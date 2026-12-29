"""单条音轨的播放器进程与 mpv IPC。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from .library import Track
from .settings import MAX_VOL, audio_process_env, clamp_vol


class PlaybackError(Exception):
    """播放器无法启动或建立控制连接。"""


MPV_SOCKET_PATH_MAX = 100  # macOS sockaddr_un.sun_path 上限 104 字节，预留终止符和余量


def mpv_socket_dir() -> tempfile.TemporaryDirectory:
    """为 mpv IPC 创建临时目录；系统临时目录路径过长时退到 /tmp。"""
    directory = tempfile.TemporaryDirectory(prefix="wnoise-")
    if len(os.fsencode(str(Path(directory.name) / "mpv.sock"))) <= MPV_SOCKET_PATH_MAX:
        return directory
    fallback = Path("/tmp")
    if fallback.is_dir() and os.access(fallback, os.W_OK):
        directory.cleanup()
        return tempfile.TemporaryDirectory(prefix="wnoise-", dir=fallback)
    return directory


class LayerControls(ABC):
    def __init__(self, track: Track, volume: int):
        self.track = track
        self.base_volume = clamp_vol(volume)
        self.fade_scale = 1.0
        self.paused = False
        self.muted = False

    def effective_volume(self) -> int:
        if self.muted:
            return 0
        return clamp_vol(self.base_volume * self.fade_scale)

    @abstractmethod
    def sync_volume(self) -> None:
        """将音量状态同步给播放器。"""

    @abstractmethod
    def toggle_pause(self) -> None:
        """暂停或继续当前播放层。"""

    @abstractmethod
    def switch_track(self, track: Track, *, gain_db: float = 0.0) -> None:
        """在当前播放层加载另一条音轨。"""

    def set_volume(self, volume: float) -> None:
        self.base_volume = clamp_vol(volume)
        self.sync_volume()

    def nudge_volume(self, delta: int) -> None:
        self.base_volume = clamp_vol(self.base_volume + delta)
        self.sync_volume()

    def toggle_mute(self) -> None:
        self.muted = not self.muted
        self.sync_volume()

    def set_fade(self, scale: float) -> None:
        self.fade_scale = max(0.0, min(1.0, scale))
        self.sync_volume()


class FallbackLayer(LayerControls):
    """通过 mpv 或 ffplay 子进程播放单个音频层。"""

    def __init__(self, track: Track, volume: int):
        super().__init__(track, volume)
        self._gain_db = 0.0
        self.proc: subprocess.Popen[bytes] | None = None
        self.sock_path: Path | None = None
        self.use_mpv = shutil.which("mpv") is not None
        self._tmp_dir: tempfile.TemporaryDirectory | None = None

    def start(self, *, gain_db: float = 0.0) -> None:
        self._gain_db = gain_db
        gain_filter = f"volume={gain_db:.2f}dB" if gain_db else None
        if self.use_mpv:
            self._tmp_dir = mpv_socket_dir()
            self.sock_path = Path(self._tmp_dir.name) / "mpv.sock"
            cmd = [
                "mpv",
                "--no-video",
                "--no-terminal",
                "--osc=no",
                "--load-stats-overlay=no",
                "--really-quiet",
                "--loop-file=inf",
                "--gapless-audio=yes",
                f"--volume-max={MAX_VOL}",
                f"--volume={self.effective_volume()}",
                f"--input-ipc-server={self.sock_path}",
            ]
            ao = os.environ.get("WHITENOISE_AO")
            if ao:
                cmd.append(f"--ao={ao}")
            if gain_filter:
                cmd.append(f"--af-add=lavfi=[{gain_filter}]")
            cmd.append(str(self.track.path))
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=audio_process_env(),
            )
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise PlaybackError(f"mpv 启动失败（退出码 {self.proc.returncode}）")
                if self.sock_path.exists():
                    return
                time.sleep(0.05)
            raise PlaybackError("mpv 启动超时，未建立控制连接。")
        else:
            ffplay = shutil.which("ffplay")
            if not ffplay:
                raise PlaybackError("未找到 mpv 或 ffplay，请先安装其中一个。")
            volume = self.effective_volume()
            cmd = [
                ffplay,
                "-nodisp",
                "-autoexit",
                "-loop",
                "0",
                "-loglevel",
                "quiet",
                "-volume",
                str(min(100, volume)),
            ]
            filters = [gain_filter] if gain_filter else []
            # ffplay 的启动音量最高为 100，超出的增益交给音频滤镜。
            if volume > 100:
                filters.append(f"volume={volume / 100:g}")
            if filters:
                cmd.extend(["-af", ",".join(filters)])
            cmd.append(str(self.track.path))
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=audio_process_env(),
            )

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _ipc_send(self, command: list[Any]) -> bool:
        if not self.use_mpv or not self.sock_path or not self.sock_path.exists():
            return False
        payload = (json.dumps({"command": command}) + "\n").encode("utf-8")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.3)
                sock.connect(str(self.sock_path))
                sock.sendall(payload)
            return True
        except OSError:
            return False

    def sync_volume(self) -> None:
        self._ipc_send(["set_property", "volume", self.effective_volume()])

    def toggle_pause(self) -> None:
        if not self.use_mpv:
            return
        self.paused = not self.paused
        self._ipc_send(["set_property", "pause", self.paused])

    def switch_track(self, track: Track, *, gain_db: float = 0.0) -> None:
        self.track = track
        self.base_volume = track.volume
        self.paused = False
        # 增益改变时重新启动，避免新音轨开头短暂套用旧音轨的增益。
        if self.use_mpv and gain_db == self._gain_db and self._ipc_send(["loadfile", str(track.path), "replace"]):
            self._ipc_send(["set_property", "loop-file", "inf"])
            self._ipc_send(["set_property", "pause", False])
            self.sync_volume()
        else:
            self.stop()
            self.start(gain_db=gain_db)

    def stop(self) -> None:
        try:
            if self.proc is not None and self.proc.poll() is None:
                if self.use_mpv:
                    self._ipc_send(["quit"])
                try:
                    self.proc.wait(timeout=0.8)
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=1.0)
        finally:
            self.proc = None
            if self._tmp_dir is not None:
                self._tmp_dir.cleanup()
                self._tmp_dir = None
                self.sock_path = None
