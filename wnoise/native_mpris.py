"""Linux MPRIS C 辅助进程的状态与播控通道。"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
from pathlib import Path

from .media_state import PlayerState, clamp_volume

PACKET_SIZE = 65536
READY = b"wnoise-mpris-1"


def find_native_mpris() -> str | None:
    built = Path(__file__).resolve().parents[1] / "build" / "wnoise-mpris"
    return shutil.which(str(built)) or shutil.which("wnoise-mpris")


class NativeMediaService:
    def __init__(self, executable: str, address: str | None = None):
        self.executable = executable
        self.address = address
        self.process: subprocess.Popen[bytes] | None = None
        self.control: socket.socket | None = None
        self.previous: PlayerState | None = None

    def start(self) -> bool:
        try:
            self.control, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with child:
                env = None if self.address is None else {**os.environ, "DBUS_SESSION_BUS_ADDRESS": self.address}
                self.process = subprocess.Popen(
                    [self.executable, str(child.fileno())], pass_fds=(child.fileno(),), env=env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            self.control.settimeout(2.0)
            if self.control.recv(len(READY) + 1) == READY:
                self.control.setblocking(False)
                return True
        except OSError:
            pass
        self.close()
        return False

    def close(self) -> None:
        if self.control is not None:
            self.control.close()  # 对端收到 EOF 后释放 D-Bus 名称。
            self.control = None
        if self.process is not None:
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None
        self.previous = None

    def poll(self) -> list[tuple[str] | tuple[str, float]]:
        commands: list[tuple[str] | tuple[str, float]] = []
        if self.control is None:
            return commands
        try:
            while packet := self.control.recv(32):
                command, _, value = packet.lower().partition(b" ")
                if command == b"volume":
                    commands.append(("volume", int(value) / 1000))
                else:
                    commands.append((command.decode("ascii"),))
        except BlockingIOError:
            return commands
        except OSError:
            pass
        self.close()
        return commands

    def send(self, packet: bytes) -> bool:
        if self.control is None:
            return False
        try:
            self.control.send(packet)
            return True
        except BlockingIOError:
            return False  # 控制连接繁忙时跳过这一帧，播放和定时仍照常运行。
        except OSError:
            self.close()
            return False

    def update(self, state: PlayerState) -> None:
        if state == self.previous or self.control is None:
            return
        info = state.info
        fields = (
            "state", state.playback_status, str(round(clamp_volume(state.volume) * 1000)), str(state.position_us),
            str(int(state.can_next)), str(int(state.can_previous)), info.track_id, info.title, info.album,
            info.url or "", str(info.length_us), *info.artists,
        )
        packet = b"".join(field.replace("\0", " ").encode("utf-8", errors="replace") + b"\0" for field in fields)
        if len(packet) <= PACKET_SIZE and self.send(packet):
            self.previous = state

    def notify_seeked(self, position_us: int) -> None:
        self.send(f"seeked\0{position_us}\0".encode("ascii"))
