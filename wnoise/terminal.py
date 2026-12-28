"""终端按键读取、字符宽度和音库列表显示。"""

from __future__ import annotations

import os
import select
import shutil
import sys
import time
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .library import Track
from .player import LayerControls
from .settings import MAX_VOL, clamp_vol

try:
    import termios
    import tty
except ImportError:  # pragma: no cover - 非 POSIX 兜底
    termios = None
    tty = None


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def pad_display(text: str, width: int) -> str:
    extra = width - display_width(text)
    return text + (" " * extra if extra > 0 else "")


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


def vol_bar(vol: int, width: int = 8) -> str:
    ratio = clamp_vol(vol) / MAX_VOL
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


def print_playback_status(
    layers: Sequence[LayerControls],
    *,
    mix_mode: bool,
    selected: int,
    elapsed: float,
    remaining: float | None,
    previous_width: int,
) -> int:
    columns = max(40, shutil.get_terminal_size((80, 24)).columns - 1)
    state = "⏸" if all(layer.paused for layer in layers) else "∞"
    timer = f"  定时 {format_duration(remaining)}" if remaining is not None else ""

    if mix_mode:
        segments = []
        for index, layer in enumerate(layers):
            mark = ">" if index == selected else " "
            volume = "M" if layer.muted else f"{layer.base_volume}%"
            name = truncate_display(layer.track.name, 14)
            segments.append(f"{mark}{index+1}:{name}({volume})")
        title = " | ".join(segments)
    else:
        layer = layers[0]
        volume = "静音" if layer.muted else f"{layer.base_volume}% {vol_bar(layer.base_volume)}"
        name = truncate_display(layer.track.name, max(12, columns - 34 - len(timer)))
        title = f"{name}  [{volume}]"

    line = truncate_display(f"{state} {title}  {format_duration(elapsed)}{timer}", columns)
    width = display_width(line)
    sys.stdout.write("\r" + line + " " * max(0, previous_width - width))
    sys.stdout.flush()
    return width


class TerminalInput:
    """在 POSIX TTY 下启用 cbreak 单键读取；非 TTY 环境安全退化。"""

    def __init__(self) -> None:
        self.enabled = False
        self._fd: int | None = None
        self._old: Any = None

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
        readable, _, _ = select.select([self._fd], [], [], timeout)
        if not readable:
            return None
        ch = os.read(self._fd, 1)
        if not ch:
            return None
        if ch == b"\x1b":
            r2, _, _ = select.select([self._fd], [], [], 0.03)
            if r2:
                seq = os.read(self._fd, 2)
                if seq == b"[A":
                    return "UP"
                if seq == b"[B":
                    return "DOWN"
                if seq == b"[C":
                    return "RIGHT"
                if seq == b"[D":
                    return "LEFT"
            return "ESC"
        return ch.decode("utf-8", errors="ignore")


def print_library(tracks: list[Track], lib_dir: Path, last_played: str | None) -> None:
    print(f"音库目录：{lib_dir}")
    if not tracks:
        print("（空）使用 `wnoise add <音频文件>` 添加，或直接把音频拖进音库目录。")
        return
    cols = max(72, shutil.get_terminal_size((96, 24)).columns)
    name_col = max(20, min(48, cols - 40))
    print(f"{'#':>2}  {pad_display('名称', name_col)}  {'时长':>8}  {'大小':>6}  {'音量':>4}  标签")
    print("─" * min(cols, name_col + 42))
    for t in tracks:
        mark = "*" if t.filename == last_played else " "
        name = truncate_display(t.name, name_col)
        tags = ", ".join(t.tags) if t.tags else ""
        print(
            f"{t.index:>2}{mark} {pad_display(name, name_col)}  "
            f"{format_duration(t.duration):>8}  {format_size(t.size):>6}  "
            f"{t.volume:>3}%  {tags}"
        )
