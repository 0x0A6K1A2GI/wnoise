"""Python 播放会话与 C 混音进程之间的控制接口。"""

from __future__ import annotations

import os
import shutil
import socket
import struct
import subprocess
import sys
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path

from .library import Track
from .player import LayerControls, PlaybackError
from .settings import audio_process_env


class NativePlayer:
    def __init__(self, executable: str, output: str):
        self.executable = executable
        self.output = output
        self.process: subprocess.Popen[bytes] | None = None
        self.control: socket.socket | None = None
        self.meter: socket.socket | None = None

    def start(self, layers: Sequence[NativeLayer], gains: Sequence[float], *, spectrum: bool = False) -> None:
        self.control, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with child, ExitStack() as cleanup:
            fd = child.fileno()
            env = audio_process_env()
            env.pop("WNOISE_SPECTRUM_FD", None)
            passed = [fd]
            if spectrum:
                self.meter, writer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
                cleanup.enter_context(writer)
                self.meter.setblocking(False)
                passed.append(writer.fileno())
                env["WNOISE_SPECTRUM_FD"] = str(writer.fileno())
            command = [self.executable, str(fd), self.output]
            for layer, gain in zip(layers, gains):
                layer.gain_db = gain
                command.extend([layer.gain_argument(), str(layer.track.path)])
            self.process = subprocess.Popen(
                command, pass_fds=passed, stdin=subprocess.DEVNULL, env=env,
            )
        self.control.settimeout(8)
        self._expect_ready()
        self.control.settimeout(0.25)

    def read_spectrum(self) -> bytes | None:
        """只取最新一帧。旧版或未编译 CAVA 的播放器不会发送数据。"""
        latest = None
        if self.meter:
            try:
                while frame := self.meter.recv(256):
                    latest = frame
            except BlockingIOError:
                pass
        return latest

    def _recv_exact(self, size: int) -> bytes:
        assert self.control is not None
        chunks: list[bytes] = []
        remaining = size
        while remaining:
            data = self.control.recv(remaining)
            if not data:
                if not chunks:
                    return b""
                raise PlaybackError("C 播放器连接已中断。")
            chunks.append(data)
            remaining -= len(data)
        return b"".join(chunks)

    def _recv_message(self) -> bytes:
        header = self._recv_exact(4)
        if not header:
            return b""
        (length,) = struct.unpack(">I", header)
        return self._recv_exact(length)

    def _expect_ready(self) -> None:
        assert self.control is not None
        try:
            response = self._recv_message().decode(errors="replace")
        except TimeoutError as error:
            raise PlaybackError("C 播放器响应超时。") from error
        except OSError as error:
            raise PlaybackError(f"C 播放器：{error}") from error
        if response != "ok":
            detail = response.removeprefix("error ") or "进程已退出"
            raise PlaybackError(f"C 播放器：{detail}")

    def send(self, command: bytes) -> None:
        assert self.control is not None
        # 4 字节大端长度前缀分帧，路径中的空格和换行不会拆成多条命令。
        self.control.sendall(struct.pack(">I", len(command)) + command)

    def replace(self, layer: NativeLayer) -> None:
        assert self.control is not None
        self.send(f"l {layer.index} {layer.gain_argument()} ".encode() + os.fsencode(layer.track.path))
        self.control.settimeout(8)
        try:
            self._expect_ready()
        finally:
            self.control.settimeout(0.25)

    def is_alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def stop(self) -> None:
        if self.meter is not None:
            self.meter.close()
            self.meter = None
        if self.control is not None:
            self.control.close()  # 关闭控制连接也会让子进程退出。
            self.control = None
        if self.process is not None:
            try:
                self.process.wait(timeout=0.8)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=1)
            finally:
                self.process = None


class NativeLayer(LayerControls):
    def __init__(self, track: Track, volume: int, index: int, player: NativePlayer):
        super().__init__(track, volume)
        self.index = index
        self.native_player = player
        self.gain_db = 0.0

    def gain_argument(self) -> str:
        # 延续 mpv 的立方音量曲线，响度补偿作为独立增益相乘。
        gain = (self.effective_volume() / 100) ** 3 * 10 ** (self.gain_db / 20)
        return f"{gain:.9g}"

    def sync_volume(self) -> None:
        self.native_player.send(f"v {self.index} {self.gain_argument()}".encode())

    def toggle_pause(self) -> None:
        self.paused = not self.paused
        self.native_player.send(f"p {self.index} {int(self.paused)}".encode())

    def switch_track(self, track: Track, *, gain_db: float = 0.0) -> None:
        self.track = track
        self.base_volume = track.volume
        self.gain_db = gain_db
        self.paused = False
        self.native_player.replace(self)


HELPER_PROTOCOL = 2


def helper_protocol_supported(executable: str) -> bool:
    """确认 wnoise-player 支持当前控制协议；旧版 helper 直接跳过，避免启动时等待超时。"""
    try:
        result = subprocess.run(
            [executable, "--protocol"],
            capture_output=True,
            text=True,
            timeout=2,
            stdin=subprocess.DEVNULL,
            env=audio_process_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == str(HELPER_PROTOCOL)


def _platform_output() -> tuple[str, set[str]]:
    if sys.platform == "darwin":
        return "coreaudio", {"coreaudio", "null"}
    return "pulse", {"pulse", "null"}


def selected_native_player() -> NativePlayer | None:
    if sys.platform not in ("linux", "darwin") or os.environ.get("WHITENOISE_PLAYER") == "mpv":
        return None
    default_output, allowed = _platform_output()
    output = os.environ.get("WHITENOISE_AO") or default_output
    if output not in allowed:
        return None  # mpv 支持更多输出驱动，沿用用户选择的驱动。
    built = Path(__file__).resolve().parents[1] / "build" / "wnoise-player"
    for candidate in (str(built), "wnoise-player"):
        executable = shutil.which(candidate)
        if executable and helper_protocol_supported(executable):
            return NativePlayer(executable, output)
    return None
