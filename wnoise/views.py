"""行内界面。按可用行列安排内容，所有页面共用同一组文字、刻度和按键样式。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .browser import Browser
from .library import Track
from .player import LayerControls
from .settings import MAX_VOL
from .terminal import (
    STYLE as S, Paint, Segment, char_width, clean, compose, display_width,
    format_duration, format_size, pad_display, split_row, truncate_display,
)


@dataclass
class Playback:
    layers: Sequence[LayerControls]
    backend: str
    mix: bool
    selected: int
    elapsed: float
    track_elapsed: float
    remaining: float | None
    spectrum: bytes = b""
    show_spectrum: bool = True

    @property
    def visualizing(self) -> bool:
        return bool(self.spectrum) and self.show_spectrum and any(
            not layer.paused and layer.effective_volume() > 0 for layer in self.layers
        )

    @property
    def layer(self) -> LayerControls:
        return self.layers[self.selected]

    @property
    def paused(self) -> bool:
        return all(layer.paused for layer in self.layers)

    @property
    def basic(self) -> bool:
        return self.backend.startswith("ffplay")

    @property
    def timer(self) -> str:
        if self.remaining is None:
            return ""
        if self.layer.fade_scale < 1 and not self.basic:
            return f"淡出 {self.layer.fade_scale:.0%} · {format_duration(self.remaining)}"
        return "定时 " + format_duration(self.remaining)


def wrap(text: str, width: int) -> list[str]:
    """按显示列折行，保留标题中的空格以及中英混排。"""
    lines = []
    current = ""
    used = 0
    for ch in clean(text):
        size = char_width(ch)
        if used + size > width and current:
            lines.append(current)
            current, used = "", 0
        if size <= width:
            current += ch
            used += size
    return [*lines, current]


def gauge(value: float, width: int, *, volume: bool = False) -> list[Segment]:
    """百分百音量位于量程的三分之二处，播放与下载进度共用另一种标记。"""
    if width < 1:
        return []
    filled = min(width, max(0, round(value * width)))
    if not volume:
        pos = min(width - 1, filled)
        return [("━" * pos, S.accent), ("●", S.accent), ("─" * (width - pos - 1), S.border)]
    mark = round(width * 100 / MAX_VOL) - 1
    return [
        ("━" * min(filled, mark), S.accent), ("─" * max(0, mark - filled), S.border),
        ("┊", S.muted),
        ("━" * max(0, filled - mark - 1), S.warm),
        ("─" * (width - max(filled, mark + 1)), S.border),
    ]


def spectrum_bar(bands: bytes, width: int, progress: float | None = None) -> str:
    """把低频到高频铺满一行。已播部分着色，单色终端仍能靠圆点读出位置。"""
    bars = "▁▂▃▄▅▆▇█"
    # 柱间留一格，避免相近高度的频带连成一整块。
    columns = (width + 1) // 2
    levels = []
    for col in range(columns):
        # 窄屏合并相邻频带时保留峰值，避免漏掉细窄的频率峰。
        start = col * len(bands) // columns
        end = (col + 1) * len(bands) // columns
        level = max(bands[start:max(start + 1, end)])
        levels.append(bars[round(7 * (level / 255) ** 0.8)])
    text = " ".join(levels).ljust(width)
    if progress is None:
        return S.accent(text)
    cursor = min(width - 1, round(progress * width))
    return S.accent(text[:cursor]) + S.strong("●") + S.border(text[cursor + 1:])


def _volume(layer: LayerControls, width: int) -> list[Segment]:
    if layer.muted:
        return [("─" * width + "  ", S.border), ("静音", S.warm)]
    return [*gauge(layer.base_volume / MAX_VOL, width, volume=True),
            (f"  {layer.base_volume:>3}%", S.strong)]


def hints(width: int, actions: list[tuple[str, str]]) -> str:
    """按优先级放入完整快捷键，给帮助入口留位。"""
    gap = "   " if width >= 58 else "  "
    help_text = "? 帮助" if width >= 36 else "?"
    room = width - display_width(help_text) - len(gap)
    parts: list[Segment] = []
    for key, label in actions:
        need = display_width(key + " " + label)
        if need > room:
            continue
        parts.extend([(key, S.accent), (" " + label + gap, S.muted)])
        room -= need + len(gap)
    return compose([*parts, (help_text, S.muted)], width)[0]


class View:
    def __init__(self, cols: int, rows: int):
        # 避免写入最右格触发自动折行，底部留一行停放光标。
        self.margin = "  " if cols >= 40 else ""
        self.width = max(1, min(112, cols - 1) - 2 * len(self.margin))
        self.height = max(1, rows - 1)
        self.compact = cols < 60
        self.tiny = cols < 40
        self.wide = cols >= 96

    def line(self, text: str, paint: Paint | None = None) -> str:
        return compose([(text, paint)], self.width)[0]

    def heading(self, name: str, note: str = "") -> str:
        left: list[Segment] = [("wnoise    ", S.title)] if not self.tiny else []
        left.append((name, S.strong))
        return split_row(left, [(note, S.muted)] if note else [], self.width).rstrip()

    def frame(self, lines: list[str]) -> list[str]:
        return [self.margin + line if line else "" for line in lines[:self.height]]

    def mini_player(self, playing: Playback) -> str:
        state = "暂停" if playing.paused else "▶"
        name = playing.layer.track.name
        if playing.mix:
            sounds = " + ".join(truncate_display(layer.track.name, 15) for layer in playing.layers)
            name = f"混音 {len(playing.layers)} 层 · {sounds}"
        vol = "静音" if playing.layer.muted else f"{playing.layer.base_volume}%"
        right: list[Segment] = [] if playing.mix else [(vol, S.muted)]
        if playing.timer:
            if self.compact:
                right = []
            right.append(("  " + playing.timer, S.warm))
        if self.width < 24:
            right = []
        return split_row([(state + "  ", S.accent), (name, None)], right, self.width)

    def library(self, browser: Browser, playing: Playback | None, notice: str = "") -> list[str]:
        w, h = self.width, self.height
        focus = browser.current
        count = len(browser.selected)
        filtering = browser.editing or bool(browser.query)
        live = {layer.track.index for layer in playing.layers} if playing else set()
        bottom: list[str] = []
        if notice:
            bottom.append(self.line(notice, S.warm))
        if playing and h >= 3:
            bottom.append(self.mini_player(playing))
        if h >= 5:
            if browser.editing:
                bottom.append(self.line("Enter 确认筛选    Esc 清除", S.muted))
            else:
                action = "应用混音" if count > 1 else "播放"
                keys = [("Enter", action)]
                if playing:
                    keys.append(("Tab", "播控"))
                keys += [("/", "搜索"), ("空格", "勾选"), ("↑↓", "移动"),
                         ("c", "清空") if count else ("i", "详情"), ("q", "退出")]
                bottom.append(hints(w, keys))

        # 先为操作和列表分配空间，剩余高度才用于详情。
        roomy = h >= 14 and not self.compact
        head_rows = int(h >= 4 or filtering)
        if roomy:
            head_rows += 2
        if roomy and not filtering and focus:
            title = wrap(focus.name, w)
            title_rows = min(len(title), 3 if h >= 20 else 2)
            if len(title) > title_rows:
                title[title_rows - 1] = truncate_display("".join(title[title_rows - 1:]), w)
            details = [S.strong(line) for line in title[:title_rows]]
            details.append(split_row([(" · ".join(focus.tags) or "无标签", S.muted)],
                                     [(f"默认音量 {focus.volume}%", S.muted)], w))
            bottom = [S.border("─" * w), *details, "", *bottom]

        visible = browser.window(max(1, h - head_rows - len(bottom)))
        total = len(browser.visible)
        note = f"匹配 {total} 首" if filtering else f"共 {total} 首"
        if len(visible) < total:
            note = f"{browser.start + 1}–{browser.start + len(visible)} / {total} 首"
        if count:
            note = f"已选 {count} 首" + (f"  ·  {note}" if not self.compact else "")
        top: list[str] = []
        if filtering:
            cursor = "▏" if browser.editing else ""
            query = browser.query
            space = max(1, w - display_width(note + cursor) - 4)
            if display_width(query) > space:
                query = truncate_display(query[::-1], space)[::-1]
            top.append(split_row([("/ ", S.accent), (query + cursor, S.strong)], [(note, S.muted)], w))
        elif head_rows:
            top.append(self.heading("音库", note))
        if roomy:
            top += ["", S.border("─" * w)]

        rows = []
        digits = max(2, len(str(len(browser.tracks))))
        for track in visible:
            focused = track is focus
            left: list[Segment] = [
                ("▸ " if focused else "  ", S.accent),
                ("● " if track.index in browser.selected else "  ", S.warm),
                (f"{track.index:0{digits}}  ", S.accent if focused else S.muted),
                ("▶ " if track.index in live else "  ", S.accent),
                (track.name, S.title if focused else None),
            ]
            right: list[Segment] = []
            if self.wide and track.tags:
                tags = truncate_display(" · ".join(track.tags), 20)
                right.append((pad_display(tags, 20) + "  ", S.muted))
            if not self.tiny:
                right.append((f"{format_duration(track.duration):>8}", S.muted))
            rows.append(split_row(left, right, w).rstrip())
        if not rows:
            rows.append(self.line("没有匹配的音轨，Esc 清除搜索", S.muted))
        return self.frame(top + rows + bottom)

    def player(self, p: Playback, notice: str = "") -> list[str]:
        w, h = self.width, self.height
        state = "已暂停" if p.paused else "正在播放"
        title = "混音" if p.mix else state
        note = f"{len(p.layers)} 层" if p.mix else "循环"
        if p.mix and p.paused:
            note = "已暂停 · " + note
        if p.basic:
            note = "ffplay 基础" if self.tiny else note + " · ffplay 基础"
        head = [self.heading(title, note)] if h >= 4 else []
        foot = [self.line(notice, S.warm)] if notice else []
        if h >= 5:
            keys = [("Esc", "音库")]
            if not p.basic:
                keys += [("空格", "继续" if p.paused else "暂停"), ("↑↓", "音量")]
            keys += [("←→", "选层" if p.mix else "切歌")]
            if not p.basic:
                keys.append(("m", "静音"))
            keys.extend([("t", "+15m"), ("q", "退出")])
            foot.append(hints(w, keys))

        roomy = h >= 12 and not self.compact
        if roomy:
            head.append("")
            foot.insert(0, "")
        clock = "已播 " + format_duration(p.elapsed)
        if not p.mix and p.layer.track.duration:
            duration = p.layer.track.duration
            progress = p.track_elapsed % duration
            clock = f"{format_duration(progress)} / {format_duration(duration)}"
            if not self.compact and p.elapsed >= duration:
                clock += "    已播 " + format_duration(p.elapsed)
        time_line = split_row([(clock, S.muted)], [(p.timer, S.warm)] if p.timer else [], w).rstrip()
        body = []
        if p.mix:
            if h >= 3:
                foot.insert(0, time_line)
            if roomy:
                head.append(S.border("─" * w))
                foot.insert(0, spectrum_bar(p.spectrum, w) if p.visualizing else S.border("─" * w))
            room = max(1, h - len(head) - len(foot))
            start = max(0, min(p.selected - room // 2, len(p.layers) - room))
            bar = 0 if self.tiny else min(28, w // 3)
            for i, layer in enumerate(p.layers[start:start + room], start):
                active = i == p.selected
                left: list[Segment] = [
                    ("▸ " if active else "  ", S.accent),
                    (f"{i + 1}  ", S.accent if active else S.muted),
                    (layer.track.name, S.title if active else None),
                ]
                body.append(split_row(left, _volume(layer, bar), w))
        else:
            track = p.layer.track
            title_lines = wrap(track.name, w)
            limit = 3 if roomy else 1
            if len(title_lines) > limit:
                title_lines[limit - 1] = truncate_display("".join(title_lines[limit - 1:]), w)
            body.extend(S.strong(t) for t in title_lines[:limit])
            if roomy:
                if track.tags:
                    body.append(self.line(" · ".join(track.tags), S.muted))
                body.append("")
            if h - len(head + body + foot) >= 3:
                if p.visualizing:
                    body.append(spectrum_bar(p.spectrum, w, progress / duration if track.duration else None))
                elif track.duration:
                    body.append(compose(gauge(progress / duration, w), w)[0])
            if h >= 3:
                body.append(time_line)
            if h >= 2:
                bar = min(30, max(0, w - 14))
                label = "已静音" if p.layer.muted else "音量"
                parts: list[Segment] = [(label + "  ", S.warm if p.layer.muted else S.muted)]
                if p.layer.muted:
                    parts.append(("─" * bar, S.border))
                else:
                    parts += gauge(p.layer.base_volume / MAX_VOL, bar, volume=True)
                parts.append((f"  {p.layer.base_volume:>3}%", S.strong))
                body.append(compose(parts, w)[0])
        return self.frame(head + body + foot)

    def overlay(self, page: str, offset: int, track: Track | None, p: Playback | None,
                browsing: bool) -> tuple[list[str], int]:
        if page == "info" and track:
            heading = "音轨详情"
            fields = [
                ("名称", track.name), ("标签", " · ".join(track.tags) or "无"),
                ("时长", format_duration(track.duration)), ("大小", format_size(track.size)),
                ("默认音量", f"{track.volume}%"), ("文件", str(track.path)),
            ]
            if p:
                fields.append(("播放后端", p.backend))
        else:
            heading = "快捷键"
            fields = [("Esc", "返回"), ("i", "音轨详情"), ("q / Ctrl+C", "退出")]
            if browsing:
                fields = [
                    ("↑↓ / j k", "移动焦点"), ("Home / End", "首尾"), ("1–9", "定位编号"),
                    ("/", "搜索名称、文件名、标签"), ("空格 / c", "勾选 / 清空勾选"),
                    ("Enter", "播放或应用勾选组合"),
                ] + ([("Tab", "返回播控")] if p else []) + fields
            elif p:
                controls = [] if p.basic else [
                    ("空格 / p", "暂停或继续"), ("↑↓ / + -", "音量 ±5%"), ("m", "静音"),
                ]
                if p.spectrum:
                    controls.append(("v", "隐藏频谱" if p.show_spectrum else "显示频谱"))
                switch = [("←→ / 1–9", "切换调节层")] if p.mix else [
                    ("←→ / b n", "上一首 / 下一首"), ("1–9", "切换音轨"),
                ]
                fields = controls + switch + [("t / T", "定时增加 15 分钟")] + fields

        label_w = min(14, self.width // 2)
        content = []
        for key, value in fields:
            for i, part in enumerate(wrap(value, self.width - label_w)):
                label = truncate_display(key, label_w) if not i else ""
                content.append(S.accent(label) + " " * (label_w - display_width(label)) + part)
        room = max(1, self.height - 2)
        offset = max(0, min(offset, len(content) - room))
        note = "↑↓ 滚动" if len(content) > room else ""
        lines = [self.heading(heading, note)] if self.height > 1 else []
        lines += content[offset:offset + room] + [self.line("Esc 返回", S.muted)]
        return self.frame(lines), offset
