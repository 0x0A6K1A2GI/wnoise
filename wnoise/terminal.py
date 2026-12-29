"""终端能力、文本宽度、行内面板和 UTF-8 按键读取。"""

from __future__ import annotations

import codecs
import os
import re
import select
import shutil
import sys
import time
import unicodedata
from collections.abc import Callable, Sequence
from typing import Any

try:
    import termios
    import tty
except ImportError:  # pragma: no cover - 非 POSIX 兜底
    termios = None
    tty = None

RESET = "\x1b[0m"
Paint = Callable[[str], str]
Segment = tuple[str, "Paint | None"]


class Style:
    """ANSI 配色；关闭时所有函数原样返回文本。"""

    _TRUE = {
        "accent": (142, 203, 196),
        "warm": (221, 187, 134),
        "muted": (137, 150, 159),
        "border": (67, 82, 85),
        "danger": (220, 133, 133),
    }
    _XTERM = {"accent": 115, "warm": 180, "muted": 246, "border": 239, "danger": 174}

    def __init__(self, enabled: bool):
        self.enabled = enabled
        self._codes: dict[str, str] = {}
        self._refresh_codes()

    def _refresh_codes(self) -> None:
        truecolor = os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
        self._codes = {
            name: (f"\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m" if truecolor else f"\x1b[38;5;{self._XTERM[name]}m")
            for name, rgb in self._TRUE.items()
        }

    def _paint(self, code: str, text: str) -> str:
        if not self.enabled or not text:
            return text
        return f"{code}{text}{RESET}"

    def accent(self, text: str) -> str:
        return self._paint(self._codes["accent"], text)

    def warm(self, text: str) -> str:
        return self._paint(self._codes["warm"], text)

    def muted(self, text: str) -> str:
        return self._paint(self._codes["muted"], text)

    def border(self, text: str) -> str:
        return self._paint(self._codes["border"], text)

    def danger(self, text: str) -> str:
        return self._paint(self._codes["danger"], text)

    def strong(self, text: str) -> str:
        return self._paint("\x1b[1m", text)

    def title(self, text: str) -> str:
        return self._paint("\x1b[1m" + self._codes["accent"], text)


_FORCE_COLOR: bool | None = None
STYLE = Style(False)


def set_color_mode(enabled: bool | None) -> None:
    """显式强制开启/关闭颜色；None 恢复自动检测。"""
    global _FORCE_COLOR
    _FORCE_COLOR = enabled


def supports_panel(stream: Any = None) -> bool:
    stream = sys.stdout if stream is None else stream
    return bool(getattr(stream, "isatty", lambda: False)()) and os.environ.get("TERM") != "dumb"


def configure(stream: Any = None) -> Style:
    """根据输出流是否为 TTY 及 NO_COLOR 环境变量刷新全局配色。"""
    stream = sys.stdout if stream is None else stream
    if _FORCE_COLOR is not None:
        enabled = _FORCE_COLOR
    else:
        enabled = supports_panel(stream) and "NO_COLOR" not in os.environ
    # 原地更新，已导入 STYLE 的模块也能看到新状态。
    STYLE.enabled = enabled
    STYLE._refresh_codes()
    return STYLE


def clean(text: str) -> str:
    """文件名和外部标题中的控制字符不能影响终端光标或颜色。"""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text)


def char_width(ch: str) -> int:
    if unicodedata.combining(ch) or ch in "\u200d\ufe0e\ufe0f":
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def pad_display(text: str, width: int) -> str:
    extra = width - display_width(text)
    return text + (" " * extra if extra > 0 else "")


def right_pad(text: str, width: int) -> str:
    extra = width - display_width(text)
    return (" " * extra if extra > 0 else "") + text


def truncate_display(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if max_width <= 1:
        return "…"
    out: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > max_width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def compose(segments: Sequence[Segment], width: int) -> tuple[str, int]:
    """拼接带样式片段并截断到可见宽度，返回 (字符串, 实际宽度)。"""
    out: list[str] = []
    used = 0
    for text, paint in segments:
        room = width - used
        if room <= 0 or not text:
            continue
        part = truncate_display(clean(text), room)
        if not part:
            continue
        out.append(paint(part) if paint else part)
        used += display_width(part)
        if display_width(part) < display_width(text):
            break
    return "".join(out), used


def split_row(left: Sequence[Segment], right: Sequence[Segment], width: int) -> str:
    if not right:
        text, used = compose(left, width)
        return text + " " * max(0, width - used)
    right_text, rw = compose(right, width)
    if rw >= width:
        return right_text + " " * max(0, width - rw)
    left_text, lw = compose(left, width - rw - 1)
    return left_text + " " * (width - lw - rw) + right_text


def terminal_size() -> tuple[int, int]:
    size = shutil.get_terminal_size((80, 24))
    return max(1, size.columns), max(1, size.lines)


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_size(size_bytes: int) -> str:
    val = float(size_bytes)
    for unit in ("B", "K", "M", "G"):
        if val < 1024 or unit == "G":
            return f"{int(val)}{unit}" if unit == "B" else f"{val:.1f}{unit}"
        val /= 1024
    return f"{val:.1f}G"


SGR_RE = re.compile(r"\x1b\[[0-9;]*m")


def _wrapped_rows(line: str, cols: int) -> int:
    rows = 1
    used = 0
    for ch in SGR_RE.sub("", line):
        width = char_width(ch)
        if width == 0:
            continue
        if used + width > cols:
            rows += 1
            used = 0
        used += width
    return rows


def reflowed_rows(lines: Sequence[str], cols: int) -> int:
    """终端变窄后旧内容被软换行占用的物理行数（用于修正光标位置）。

    宽字符不能跨行拆分，所以逐字符累计宽度：行尾剩 1 列时放不下 2 列宽的汉字，会提前换行。
    """
    cols = max(1, cols)
    return sum(_wrapped_rows(line, cols) for line in lines)


def _clear_block(out: Any, lines: int) -> None:
    if lines <= 0:
        return
    out.write(f"\x1b[{lines}A\r")
    for i in range(lines):
        out.write("\x1b[2K")
        if i + 1 < lines:
            out.write("\r\n")
    out.write(f"\x1b[{lines - 1}A\r" if lines > 1 else "\r")
    out.flush()


class InlinePanel:
    """始终将光标停在面板下一行。只写变化的行，不清空终端历史。"""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.cols = 0

    def __enter__(self) -> InlinePanel:
        sys.stdout.write("\x1b[?25l\x1b[?2004h")
        sys.stdout.flush()
        return self

    def __exit__(self, *_: Any) -> None:
        try:
            self.clear(*terminal_size())
        finally:
            sys.stdout.write("\x1b[?2004l\x1b[?25h")
            sys.stdout.flush()

    def clear(self, cols: int, height: int) -> None:
        if self.lines:
            # 缩小高度后，滚出可见区的行已无法擦除，避免清理时再次滚屏。
            rows = min(reflowed_rows(self.lines, cols), max(1, height - 1))
            _clear_block(sys.stdout, rows)
            self.lines = []

    def draw(self, lines: list[str], cols: int, height: int) -> None:
        if self.lines and (cols < self.cols or len(self.lines) >= height):
            # 旧帧可能已被终端软换行，按当前物理行数重新定位。
            self.clear(cols, height)
        old = self.lines
        if lines == old:
            self.cols = cols
            return

        # 相同的行只跨过，不重刷。向下新增行用换行符，让终端自然滚动。
        changes = []
        cursor = len(old)
        for i in range(max(len(lines), len(old))):
            line = lines[i] if i < len(lines) else ""
            if i < min(len(lines), len(old)) and line == old[i]:
                continue
            if i < cursor:
                changes.append(f"\x1b[{cursor - i}A")
            elif i > cursor:
                changes.append(f"\x1b[{i - cursor}B")
            changes.append("\r\x1b[2K" + line + "\r\n")
            cursor = i + 1
        if cursor != len(lines):
            changes.append(f"\x1b[{abs(cursor - len(lines))}{'A' if cursor > len(lines) else 'B'}")
        sys.stdout.write("".join(changes))
        sys.stdout.flush()
        self.lines = lines
        self.cols = cols


_KEYS = {
    "[A": "UP", "[B": "DOWN", "[C": "RIGHT", "[D": "LEFT",
    "[H": "HOME", "[F": "END", "OH": "HOME", "OF": "END",
    "[1~": "HOME", "[4~": "END", "[5~": "PAGE_UP", "[6~": "PAGE_DOWN",
}


class TerminalInput:
    """在 POSIX TTY 下启用 cbreak 单键读取；非 TTY 环境安全退化。"""

    def __init__(self) -> None:
        self.enabled = False
        self._fd: int | None = None
        self._old: Any = None
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._pending = ""

    def __enter__(self) -> TerminalInput:
        if termios and tty and sys.stdin.isatty():
            try:
                self._fd = sys.stdin.fileno()
                self._old = termios.tcgetattr(self._fd)
                tty.setcbreak(self._fd)
                self.enabled = True
            except (OSError, termios.error):
                self.enabled = False
        return self

    def __exit__(self, *_: Any) -> None:
        if self.enabled and termios and self._fd is not None and self._old is not None:
            try:
                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old)
            except (OSError, termios.error):
                pass

    def read_key(self, timeout: float) -> str | None:
        if not self.enabled or self._fd is None:
            time.sleep(timeout)
            return None
        if not self._pending and not self._read(timeout):
            return None
        if self._pending[0] != "\x1b":
            key, self._pending = self._pending[0], self._pending[1:]
            return key

        # 只消费当前转义序列，保留一次 read 中紧随其后的按键。
        self._pending = self._pending[1:]
        if not self._pending and not self._read(0.03):
            return "ESC"
        if self._pending[0] not in "[O":
            return "ESC"
        while not (match := re.match(r"(?:\[|O)[0-?]*[ -/]*[@-~]", self._pending)):
            if not self._read(0.03):
                self._pending = ""
                return "UNKNOWN"
        seq = match.group()
        self._pending = self._pending[len(seq):]
        if seq == "[200~":
            end = "\x1b[201~"
            while end not in self._pending and self._read(0.1):
                pass
            pasted, _, self._pending = self._pending.partition(end)
            return "PASTE:" + clean(pasted)
        return _KEYS.get(seq, "UNKNOWN")

    def _read(self, timeout: float) -> bool:
        assert self._fd is not None
        if not select.select([self._fd], [], [], timeout)[0]:
            return False
        data = os.read(self._fd, 4096)
        if not data:
            self._pending += "\x04"
        else:
            self._pending += self._decoder.decode(data)
        return bool(self._pending)
