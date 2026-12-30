"""脱离终端运行播放会话，并通过本地套接字管理它。"""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
from contextlib import ExitStack, suppress
from pathlib import Path

from .player import MPV_SOCKET_PATH_MAX, PlaybackError

STATUS = b"?"
STOP = b"q"


def control_path(*, create: bool = False) -> Path:
    if os.name != "posix":
        raise PlaybackError("后台播放需要 Linux 或 macOS。")
    name = f"wnoise-{os.getuid()}"
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", ""))
    path = runtime / name / "control.sock"
    if not runtime.is_absolute() or len(os.fsencode(path)) > MPV_SOCKET_PATH_MAX:
        path = Path("/tmp") / name / "control.sock"
    directory = path.parent
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PlaybackError(f"后台播放需要当前用户独占的运行目录：{directory}")
    return path


def launch_background(argv: list[str]) -> tuple[int, str]:
    control_path()  # 在创建进程前检查平台和运行目录。
    parent, child = socket.socketpair()
    with parent:
        with child:
            # 指定当前源码或安装目录，兼容从其他目录执行的旧脚本与软链接。
            entry = "import sys; sys.path.insert(0, sys.argv.pop(1)); from wnoise.background import worker_main; worker_main()"
            command = [sys.executable, "-c", entry, str(Path(__file__).resolve().parents[1]), str(child.fileno()), *argv]
            process = subprocess.Popen(
                command, start_new_session=True, pass_fds=(child.fileno(),),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        try:
            with parent.makefile("rb") as response:
                line = response.readline()
        except KeyboardInterrupt:
            with suppress(ProcessLookupError):
                process.terminate()
            raise
    if not line:
        process.wait()
        raise PlaybackError("后台播放器在启动时退出。")
    code, message = json.loads(line)
    if code:
        process.wait()
    return code, message


def background_request(command: bytes) -> str | None:
    path = control_path()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        try:
            client.connect(str(path))
            client.sendall(command)
            with client.makefile("r", encoding="utf-8") as response:
                return response.read() or None
        except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError, BrokenPipeError):
            return None


class BackgroundPlayback:
    def __init__(self, startup: socket.socket, listener: socket.socket):
        self.startup = startup
        self.listener = listener
        self.stopper: socket.socket | None = None

    def report(self, code: int, message: str) -> None:
        if self.startup.fileno() != -1:
            send_startup(self.startup, code, message)

    def poll(self, status: str) -> bool:
        try:
            connection, _ = self.listener.accept()
        except BlockingIOError:
            return False
        # 控制端发送单字节。即使连接方没有发出请求，计时也会继续。
        connection.settimeout(0.1)
        with suppress(OSError):
            command = connection.recv(1)
            if command == STOP:
                self.stopper = connection
                return True
            if command == STATUS:
                connection.sendall(status.encode("utf-8", errors="replace"))
        connection.close()
        return False

    def acknowledge_stop(self) -> None:
        if self.stopper is not None:
            with self.stopper, suppress(OSError):
                self.stopper.sendall("后台播放已停止".encode())


def send_startup(startup: socket.socket, code: int, message: str) -> None:
    with startup, suppress(OSError):
        startup.sendall(json.dumps([code, message]).encode() + b"\n")


def worker_main() -> None:
    import fcntl

    from .cli import main

    with socket.socket(fileno=int(sys.argv.pop(1))) as startup, ExitStack() as stack:
        try:
            path = control_path(create=True)
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            playback = BackgroundPlayback(startup, listener)
            # 先清理播放器、端点和锁，再让 stop 返回。目前每个用户只启动一个后台会话。
            stack.callback(playback.acknowledge_stop)
            lock = stack.enter_context(path.with_suffix(".lock").open("a"))
            stack.enter_context(listener)
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise PlaybackError("已有后台播放会话，可用 `wnoise status` 查看或 `wnoise stop` 停止。") from error
            # 只有拿到锁的进程才能清理上一次意外退出留下的套接字。
            path.unlink(missing_ok=True)
            listener.bind(str(path))
            stack.callback(path.unlink, missing_ok=True)
            listener.listen()
            listener.setblocking(False)
            code = main(background=playback)
            playback.report(code or 1, "后台播放器在启动时退出。")
        except (OSError, PlaybackError) as error:
            send_startup(startup, 1, str(error))
