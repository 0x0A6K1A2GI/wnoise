"""终端配色、按键读取、音库列表与交互式选曲界面。"""

from __future__ import annotations

import os
import re
import select
import shutil
import sys
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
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

RESET = "\x1b[0m"
Paint = Callable[[str], str]
Segment = tuple[str, "Paint | None"]

_KEY_HINTS_MIX = "空格 暂停 · ↑↓ 音量 · 1–9 选层 · m 静音 · t +15m · q 退出"
_KEY_HINTS_SINGLE = "空格 暂停 · ↑↓ 音量 · m 静音 · n/b 切歌 · 1–9 跳转 · t +15m · q 退出"
_PICKER_HINTS = "↑↓ 选择 · ␣ 多选混音 · ⏎ 播放 · 1–9 直达 · q 退出"


class Style:
    """ANSI 配色；关闭时所有函数原样返回文本。"""

    _TRUE = {
        "accent": (122, 172, 232),
        "warm": (222, 174, 104),
        "good": (126, 190, 148),
        "muted": (128, 136, 148),
        "border": (78, 86, 100),
        "danger": (214, 118, 118),
    }
    _XTERM = {"accent": 110, "warm": 179, "good": 108, "muted": 245, "border": 240, "danger": 167}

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

    def good(self, text: str) -> str:
        return self._paint(self._codes["good"], text)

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


def configure(stream: Any = None) -> Style:
    """根据输出流是否为 TTY 及 NO_COLOR 环境变量刷新全局配色。"""
    stream = sys.stdout if stream is None else stream
    if _FORCE_COLOR is not None:
        enabled = _FORCE_COLOR
    else:
        enabled = (
            bool(getattr(stream, "isatty", lambda: False)())
            and not os.environ.get("NO_COLOR")
            and os.environ.get("TERM") != "dumb"
        )
    # 原地更新，已导入 STYLE 的模块也能看到新状态。
    STYLE.enabled = enabled
    STYLE._refresh_codes()
    return STYLE


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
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
        part = truncate_display(text, room)
        if not part:
            continue
        out.append(paint(part) if paint else part)
        used += display_width(part)
        if display_width(part) < display_width(text):
            break
    return "".join(out), used


def _right_row(left: Sequence[Segment], right: Sequence[Segment], width: int) -> str:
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


def vol_bar(vol: int, width: int = 8) -> str:
    ratio = clamp_vol(vol) / MAX_VOL
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


def _short_path(path: Path) -> str:
    home = Path.home()
    try:
        return f"~/{path.relative_to(home)}"
    except ValueError:
        return str(path)


# ---------------------------------------------------------------------------
# 曲线框线
# ---------------------------------------------------------------------------

def _box_top(width: int, left: Sequence[Segment], right: Sequence[Segment]) -> str:
    ltext, lw = compose(left, max(0, width - 12))
    rtext, rw = compose(right, max(0, width - 8 - lw))
    fill = max(0, width - 8 - lw - rw)
    return "╭─ " + ltext + " " + "─" * fill + " " + rtext + " ─╮"


def _box_rule(width: int, left: str = "├", right: str = "┤") -> str:
    return left + "─" * max(0, width - 2) + right


def _box_row(width: int, left: Sequence[Segment], right: Sequence[Segment] = ()) -> str:
    return "│ " + _right_row(left, right, max(1, width - 4)) + " │"


# ---------------------------------------------------------------------------
# 音库表格
# ---------------------------------------------------------------------------

def _library_layout(content_width: int) -> tuple[bool, int, int]:
    """返回 (完整列, 名称列宽, 标签列宽)。空间太窄时退化为紧凑列。"""
    if content_width >= 52:
        tags_w = min(24, content_width - 62) if content_width >= 70 else 0
        name_w = content_width - 33 - (tags_w + 2 if tags_w else 0)
        return True, max(1, name_w), tags_w
    return False, max(1, content_width - 13), 0


def _library_header(layout: tuple[bool, int, int]) -> list[Segment]:
    full, name_w, tags_w = layout
    if not full:
        return [
            ("    #  ", STYLE.muted),
            (pad_display("名称", name_w), STYLE.muted),
            ("  ", None),
            (right_pad("音量", 4), STYLE.muted),
        ]
    segments: list[Segment] = [
        ("    #  ", STYLE.muted),
        (pad_display("名称", name_w), STYLE.muted),
        ("  ", None),
        (right_pad("时长", 8), STYLE.muted),
        ("  ", None),
        (right_pad("大小", 6), STYLE.muted),
        ("  ", None),
        (right_pad("音量", 4), STYLE.muted),
    ]
    if tags_w:
        segments += [("  ", None), ("标签", STYLE.muted)]
    return segments


def _library_row(
    track: Track,
    layout: tuple[bool, int, int],
    *,
    cursor: bool = False,
    selected: bool = False,
    last_played: bool = False,
    content_width: int = 80,
) -> tuple[str, int]:
    full, name_w, tags_w = layout
    pointer = "▸" if cursor else " "
    if selected:
        flag, flag_paint = "●", STYLE.warm
    elif last_played:
        flag, flag_paint = "♪", STYLE.good
    else:
        flag, flag_paint = " ", None
    name = truncate_display(track.name, name_w)
    segments: list[Segment] = [
        (pointer, STYLE.accent if cursor else None),
        (flag, flag_paint),
        (" ", None),
        (f"{track.index:>2}", STYLE.accent if cursor else STYLE.muted),
        ("  ", None),
        (pad_display(name, name_w), STYLE.title if cursor else None),
        ("  ", None),
    ]
    if full:
        segments += [
            (right_pad(format_duration(track.duration), 8), STYLE.muted),
            ("  ", None),
            (right_pad(format_size(track.size), 6), STYLE.muted),
            ("  ", None),
        ]
    segments += [(right_pad(f"{track.volume}%", 4), STYLE.muted)]
    if full and tags_w:
        tags = " · ".join(track.tags)
        segments += [("  ", None), (truncate_display(tags, tags_w), STYLE.muted)]
    return compose(segments, content_width)


def _library_frame(
    tracks: list[Track],
    lib_dir: Path,
    last_played: str | None,
    width: int,
    height: int,
    *,
    state: PickerState | None = None,
) -> list[str]:
    width = max(24, min(width, 100))
    content_w = width - 4
    layout = _library_layout(content_w)
    total = len(tracks)

    if state is None:
        start, shown = 0, total
    else:
        visible = max(3, height - 9)
        state.adjust_window(visible)
        start = state.start
        shown = min(visible, max(0, total - start))

    count_text = (
        f"{start + 1}–{start + shown} / {total} 首" if shown < total else f"{total} 首"
    )
    lines = [
        _box_top(
            width,
            [("♪ ", STYLE.warm), ("wnoise", STYLE.title), ("  白噪音音库", STYLE.muted)],
            [(count_text, STYLE.muted)],
        ),
        _box_row(width, [("音库  ", STYLE.muted), (_short_path(lib_dir), None)]),
        _box_rule(width),
        _box_row(width, _library_header(layout)),
        _box_row(width, [("─" * content_w, STYLE.border)]),
    ]
    for offset in range(shown):
        index = start + offset
        track = tracks[index]
        row, used = _library_row(
            track,
            layout,
            cursor=state is not None and state.cursor == index,
            selected=state is not None and index in state.selected,
            last_played=track.filename == last_played,
            content_width=content_w,
        )
        lines.append("│ " + row + " " * max(0, content_w - used) + " │")
    if state is not None:
        right: list[Segment] = []
        if state.selected:
            right = [(f"已选 {len(state.selected)} 首 · ⏎ 混音", STYLE.warm)]
        lines.append(_box_rule(width))
        lines.append(_box_row(width, [(_PICKER_HINTS, STYLE.muted)], right))
    lines.append(_box_rule(width, "╰", "╯"))
    return lines


def _print_library_plain(tracks: list[Track], lib_dir: Path, last_played: str | None) -> None:
    print(f"音库目录：{lib_dir}")
    if not tracks:
        print("（空）使用 `wnoise add <音频文件>` 添加，或直接把音频拖进音库目录。")
        return
    cols = max(72, terminal_size()[0])
    width = min(cols, 100)
    content_w = width - 4
    layout = _library_layout(content_w)
    full, name_w, tags_w = layout
    if full:
        header = (
            f"{'#':>2}  {pad_display('名称', name_w)}  {right_pad('时长', 8)}  "
            f"{right_pad('大小', 6)}  {right_pad('音量', 4)}"
            + (f"  {'标签':<{tags_w}}" if tags_w else "")
        )
        print(header.rstrip())
        print("─" * min(width, 33 + name_w + (tags_w + 2 if tags_w else 0)))
        for t in tracks:
            mark = "*" if t.filename == last_played else " "
            name = truncate_display(t.name, name_w)
            tags = " · ".join(t.tags) if tags_w else ""
            line = (
                f"{t.index:>2}{mark} {pad_display(name, name_w)}  {right_pad(format_duration(t.duration), 8)}  "
                f"{right_pad(format_size(t.size), 6)}  {right_pad(f'{t.volume}%', 4)}"
            )
            if tags_w:
                line += f"  {truncate_display(tags, tags_w)}"
            print(line.rstrip())
    else:
        print(f"{'#':>2}  {pad_display('名称', name_w)}  {right_pad('音量', 4)}")
        for t in tracks:
            mark = "*" if t.filename == last_played else " "
            print(
                f"{t.index:>2}{mark} {pad_display(truncate_display(t.name, name_w), name_w)}  "
                f"{right_pad(f'{t.volume}%', 4)}"
            )


def print_library(tracks: list[Track], lib_dir: Path, last_played: str | None) -> None:
    style = configure(sys.stdout)
    if not style.enabled:
        _print_library_plain(tracks, lib_dir, last_played)
        return
    width, height = terminal_size()
    if not tracks:
        print(style.title("♪ wnoise · 白噪音音库"))
        print(style.muted(f"音库目录：{_short_path(lib_dir)}"))
        print(
            "（空）使用 " + style.accent("wnoise add <音频文件>") + " 添加，或直接把音频拖进音库目录。"
        )
        return
    print("\n".join(_library_frame(tracks, lib_dir, last_played, width, height)))


# ---------------------------------------------------------------------------
# 交互式选曲
# ---------------------------------------------------------------------------

@dataclass
class PickerState:
    count: int
    cursor: int = 0
    selected: set[int] = field(default_factory=set)
    start: int = 0

    def move(self, delta: int) -> None:
        if self.count:
            self.cursor = (self.cursor + delta) % self.count

    def jump_to_edge(self, end: bool) -> None:
        if self.count:
            self.cursor = self.count - 1 if end else 0

    def toggle(self) -> None:
        if not self.count:
            return
        if self.cursor in self.selected:
            self.selected.remove(self.cursor)
        else:
            self.selected.add(self.cursor)

    def chosen(self) -> list[int]:
        if self.selected:
            return sorted(self.selected)
        return [self.cursor] if self.count else []

    def adjust_window(self, visible: int) -> None:
        if self.count <= visible:
            self.start = 0
            return
        if self.cursor < self.start:
            self.start = self.cursor
        if self.cursor >= self.start + visible:
            self.start = self.cursor - visible + 1
        self.start = max(0, min(self.start, self.count - visible))


def render_picker(
    tracks: list[Track],
    lib_dir: Path,
    last_played: str | None,
    state: PickerState,
    width: int,
    height: int,
) -> list[str]:
    return _library_frame(tracks, lib_dir, last_played, width, height, state=state)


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


def _clear_rows(lines: Sequence[str], last_cols: int, drawn: int) -> int:
    """退出清理时要擦除的行数；若终端列宽已变化，按当前列宽重新计算软换行后的行数。"""
    if lines and last_cols:
        cols = terminal_size()[0]
        if cols != last_cols:
            return reflowed_rows(lines, cols)
    return drawn


def _draw_block(out: Any, lines: list[str], previous: int) -> None:
    if previous:
        out.write(f"\x1b[{previous}A")
    out.write("\r")
    total = max(len(lines), previous)
    for i in range(total):
        out.write("\x1b[2K")
        if i < len(lines):
            out.write(lines[i])
        out.write("\r\n")
    if previous > len(lines):
        out.write(f"\x1b[{previous - len(lines)}A")
    out.flush()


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


def pick_tracks(
    tracks: list[Track], lib_dir: Path, last_played: str | None
) -> list[Track] | None:
    """交互式选曲；返回按音库顺序排列的选中音轨，取消返回 None。"""
    configure(sys.stdout)
    if not tracks:
        return None
    state = PickerState(len(tracks))
    out = sys.stdout
    drawn = 0
    last_lines: list[str] = []
    last_cols = 0
    out.write("\x1b[?25l")
    out.flush()
    try:
        with TerminalInput() as term:
            dirty = True
            last_size: tuple[int, int] | None = None
            while True:
                size = terminal_size()
                if dirty or size != last_size:
                    lines = render_picker(tracks, lib_dir, last_played, state, *size)
                    if last_lines and size[0] < last_cols:
                        # 窗口变窄时终端会重排旧行，按重排后的实际行数清掉再重画。
                        _clear_block(out, reflowed_rows(last_lines, size[0]))
                        _draw_block(out, lines, 0)
                    else:
                        _draw_block(out, lines, drawn)
                    drawn = len(lines)
                    last_lines = lines
                    last_cols = size[0]
                    last_size = size
                    dirty = False
                key = term.read_key(0.25)
                if key is None:
                    continue
                dirty = True
                if key in ("\r", "\n"):
                    return [tracks[i] for i in state.chosen()]
                if key in ("q", "Q", "ESC"):
                    return None
                if key in ("UP", "k", "K"):
                    state.move(-1)
                elif key in ("DOWN", "j", "J"):
                    state.move(1)
                elif key == "HOME":
                    state.jump_to_edge(False)
                elif key == "END":
                    state.jump_to_edge(True)
                elif key == " ":
                    state.toggle()
                elif key.isdigit() and key != "0":
                    index = int(key) - 1
                    if index < state.count:
                        state.cursor = index
    finally:
        _clear_block(out, _clear_rows(last_lines, last_cols, drawn))
        out.write("\x1b[?25h")
        out.flush()


# ---------------------------------------------------------------------------
# 播放状态
# ---------------------------------------------------------------------------

class PlaybackView:
    """播放会话的多行实时状态栏，原地重绘。"""

    def __init__(self, layers: Sequence[LayerControls], *, mix_mode: bool, backend: str):
        configure(sys.stdout)
        self.layers = layers
        self.mix_mode = mix_mode
        self.backend = backend
        self.drawn = 0
        self._last_lines: list[str] = []
        self._last_cols = 0

    def _volume_segments(self, layer: LayerControls, bar_width: int) -> list[Segment]:
        filled = int(round(clamp_vol(layer.base_volume) / MAX_VOL * bar_width))
        fill_paint = STYLE.muted if layer.muted else STYLE.accent
        return [
            ("█" * filled, fill_paint),
            ("░" * (bar_width - filled), STYLE.border),
            (f" {layer.base_volume:>3}%", STYLE.strong),
        ]

    def render(
        self, *, elapsed: float, remaining: float | None, selected: int, width: int
    ) -> list[str]:
        right: list[Segment] = []
        if remaining is not None:
            right += [(f"定时 {format_duration(remaining)}", STYLE.warm), ("  ·  ", STYLE.muted)]
        right += [
            (self.backend, STYLE.muted),
            ("  ·  ", STYLE.muted),
            (f"已播 {format_duration(elapsed)}", STYLE.muted),
        ]
        if self.mix_mode:
            title: list[Segment] = [
                ("  ♪ ", STYLE.warm),
                ("混音", STYLE.title),
                (f" · {len(self.layers)} 层", STYLE.muted),
            ]
        else:
            title = [("  ♪ ", STYLE.warm), (self.layers[0].track.name, STYLE.title)]
        lines = [_right_row(title, right, width)]

        if not self.mix_mode:
            layer = self.layers[0]
            paused = layer.paused
            segments: list[Segment] = [
                ("  ", None),
                ("⏸ " if paused else "▶ ", STYLE.warm if paused else STYLE.good),
                ("音量 ", STYLE.muted),
                *self._volume_segments(layer, 16),
            ]
            chips: list[Segment] = []
            if paused:
                chips.append(("已暂停", STYLE.warm))
            if layer.muted:
                chips.append(("已静音", STYLE.danger))
            if layer.fade_scale < 1.0:
                chips.append((f"淡出 {int(round(layer.fade_scale * 100))}%", STYLE.warm))
            for text, paint in chips:
                segments += [("   ", None), (text, paint)]
            lines.append(compose(segments, width)[0])
            hints = _KEY_HINTS_SINGLE
        else:
            names = [layer.track.name for layer in self.layers]
            name_w = max(8, min(max(display_width(n) for n in names), 24, width - 40))
            for index, layer in enumerate(self.layers):
                focused = index == selected
                segments = [
                    ("  ", None),
                    ("▸ " if focused else "  ", STYLE.accent if focused else None),
                    (f"{index + 1} ", STYLE.accent if focused else STYLE.muted),
                    (pad_display(truncate_display(layer.track.name, name_w), name_w),
                     STYLE.title if focused else None),
                    ("  ", None),
                    *self._volume_segments(layer, 10),
                ]
                chips = []
                if layer.paused:
                    chips.append(("已暂停", STYLE.warm))
                if layer.muted:
                    chips.append(("已静音", STYLE.danger))
                if layer.fade_scale < 1.0:
                    chips.append((f"淡出 {int(round(layer.fade_scale * 100))}%", STYLE.warm))
                for text, paint in chips:
                    segments += [("  ", None), (text, paint)]
                lines.append(compose(segments, width)[0])
            hints = _KEY_HINTS_MIX

        lines.append(compose([("  ", None), (hints, STYLE.muted)], width)[0])
        return lines

    def draw(self, *, elapsed: float, remaining: float | None, selected: int) -> None:
        cols = terminal_size()[0]
        width = max(1, cols - 1)
        lines = self.render(elapsed=elapsed, remaining=remaining, selected=selected, width=width)
        if self._last_lines and cols < self._last_cols:
            # 窗口变窄时旧状态行会被软换行成更多物理行，按实际行数清掉再重画。
            _clear_block(sys.stdout, reflowed_rows(self._last_lines, cols))
            _draw_block(sys.stdout, lines, 0)
        else:
            _draw_block(sys.stdout, lines, self.drawn)
        self.drawn = len(lines)
        self._last_lines = list(lines)
        self._last_cols = cols

    def close(self) -> None:
        out = sys.stdout
        _clear_block(out, _clear_rows(self._last_lines, self._last_cols, self.drawn))
        self.drawn = 0
        self._last_lines = []
        self._last_cols = 0


# ---------------------------------------------------------------------------
# 按键读取
# ---------------------------------------------------------------------------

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
            if not r2:
                return "ESC"
            seq = os.read(self._fd, 2)
            mapping = {
                b"[A": "UP",
                b"[B": "DOWN",
                b"[C": "RIGHT",
                b"[D": "LEFT",
                b"[H": "HOME",
                b"[F": "END",
                b"OH": "HOME",
                b"OF": "END",
            }
            if seq in mapping:
                return mapping[seq]
            # 丢弃其余转义序列字节，避免误判为退出键。
            while select.select([self._fd], [], [], 0.01)[0]:
                if not os.read(self._fd, 1):
                    break
            return "UNKNOWN"
        return ch.decode("utf-8", errors="ignore")
