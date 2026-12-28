"""Python 播放会话与 C 混音进程之间的控制接口。"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from .library import Track
from .player import PlaybackError, PlaybackLayer, VolumeControl
from .settings import audio_process_env


class NativePlayer:
    def __init__(self, executable: str, output: str):
        self.executable = executable
        self.output = output
        self.process: subprocess.Popen[bytes] | None = None
        self.control: socket.socket | None = None

    def start(self, layers: list[NativeLayer], gains: list[float]) -> None:
        self.control, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with child:
            fd = child.fileno()
            command = [self.executable, str(fd), self.output]
            for layer, gain in zip(layers, gains):
                layer.gain_db = gain
                command.extend([layer.gain_argument(), str(layer.track.path)])
            self.process = subprocess.Popen(
                command, pass_fds=(fd,), stdin=subprocess.DEVNULL, env=audio_process_env(),
            )
        self.control.settimeout(8)
        self._expect_ready()
        self.control.settimeout(0.25)

    def _expect_ready(self) -> None:
        assert self.control is not None
        try:
            response = self.control.recv(256).decode(errors="replace")
        except TimeoutError as error:
            raise PlaybackError("C 播放器响应超时。") from error
        if response != "ok":
            detail = response.removeprefix("error ") or "进程已退出"
            raise PlaybackError(f"C 播放器：{detail}")

    def send(self, command: bytes) -> None:
        assert self.control is not None
        # 每次 send 都是一条消息，路径中的空格和换行不会拆成多条命令。
        self.control.send(command)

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


class NativeLayer(VolumeControl):
    def __init__(self, layer: PlaybackLayer, index: int, player: NativePlayer):
        super().__init__(layer.track, layer.base_volume)
        self.index = index
        self.native_player = player
        self.gain_db = 0.0

    def gain_argument(self) -> str:
        # 延续 mpv 的立方音量曲线，响度补偿作为独立增益相乘。
        gain = (self.effective_volume() / 100) ** 3 * 10 ** (self.gain_db / 20)
        return f"{gain:.9g}"

    def is_alive(self) -> bool:
        return self.native_player.is_alive()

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


def selected_native_player() -> NativePlayer | None:
    if os.environ.get("WHITENOISE_PLAYER") != "c":
        return None
    if sys.platform != "linux":
        raise PlaybackError("实验 C 播放器目前仅支持 Linux。")
    built = Path(__file__).resolve().parents[1] / "build" / "wnoise-player"
    executable = str(built) if os.access(built, os.X_OK) else shutil.which("wnoise-player")
    if not executable:
        raise PlaybackError("找不到 wnoise-player。请在仓库目录运行 `make c-player`。")
    output = os.environ.get("WHITENOISE_AO") or "pulse"
    if output not in {"pulse", "null"}:
        raise PlaybackError("C 播放器支持的 WHITENOISE_AO 值为 pulse 和 null。")
    return NativePlayer(executable, output)
