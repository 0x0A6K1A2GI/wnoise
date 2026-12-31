"""一次性命令输出。重定向时保留可复制的文本，不写光标控制序列。"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from .library import Track
from .terminal import (
    STYLE as S, clean, compose, configure, display_width, format_duration, format_size,
    pad_display, right_pad, split_row, supports_panel, terminal_size, truncate_display,
)
from .views import View, gauge

if TYPE_CHECKING:
    from .bilibili import Video


class HelpFormatter(argparse.RawDescriptionHelpFormatter):
    """按用途重排根命令的帮助，参数说明仍来自 argparse。"""

    def _format_action(self, action):
        if isinstance(action, argparse._SubParsersAction) and "play" in action.choices:
            groups = [
                ("播放", ("play", "mix", "status", "stop")),
                ("音库管理", ("ls", "add", "meta", "rm", "dir")),
                ("在线资源", ("bili",)),
            ]
            commands = {cmd.dest: cmd for cmd in action._get_subactions()}
            lines = []
            for name, keys in groups:
                lines.append("  " + S.title(name))
                for key in keys:
                    cmd = commands[key]
                    label = cmd.metavar or key
                    lines.append("    " + S.accent(f"{label:<12}") + cmd.help)
                lines.append("")
            return "\n".join(lines)
        return super()._format_action(action)


class CommandParser(argparse.ArgumentParser):
    """根命令与子命令采用相同的中文帮助和颜色策略。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs, add_help=False, formatter_class=HelpFormatter)
        # Python 3.14 开始 argparse 默认自行着色，统一交给终端主题。
        if hasattr(self, "color"):
            self.color = False
        self._positionals.title = "参数"
        self._optionals.title = "选项"
        self.add_argument("-h", "--help", action="help", help="查看帮助")


def message(text: str, *, detail: bool = False, error: bool = False) -> None:
    stream = sys.stderr if error else sys.stdout
    text = clean(text)
    if S.enabled and supports_panel(stream):
        if detail:
            text = "    " + S.muted(text.strip())
        elif error:
            text = S.danger("  ! ") + text
        else:
            label, separator, body = text.partition("：")
            text = "  " + S.title(label) + ("  " + body if separator else "")
    print(text, file=stream)


def print_library(tracks: list[Track], lib_dir: Path, last_played: str | None) -> None:
    configure()
    tty = supports_panel()
    view = View(*terminal_size())
    width = view.width if tty else min(100, max(72, terminal_size()[0]))
    if tty:
        print(view.margin + view.heading("音库", f"{len(tracks)} 首"))
        print(view.margin + view.line(str(lib_dir), S.muted))
    else:
        print("音库目录：" + clean(str(lib_dir)))
    if not tracks:
        print("\n  音库还是空的，试试添加第一条声音。")
        print(S.accent("  wnoise add ~/Downloads/rain.m4a"))
        print(S.accent('  wnoise bili add "白噪音 雨声"'))
        return

    digits = max(2, len(str(len(tracks))))
    # 显示列按优先级收起。非交互输出始终保留常用元数据。
    columns = [("时长", 8), ("大小", 6), ("音量", 4)]
    if tty and not view.wide:
        columns.pop(1)
    if tty and view.compact:
        columns = columns[-1:]
    if tty and view.tiny:
        columns = []
    if view.wide or not tty:
        columns.append(("标签", min(22, width - 60)))
    right_width = sum(size + 2 for _, size in columns)
    def row(number: str, name: str, data: dict[str, str], current: bool = False) -> str:
        mark = ("♪" if tty else "*") if current else " "
        prefix = f"{number:>{digits}}{mark} "
        title = truncate_display(clean(name), width - len(prefix) - right_width)
        title = pad_display(title, width - len(prefix) - right_width)
        values = []
        for label, size in columns:
            value = truncate_display(clean(data.get(label, label)), size)
            values.append(pad_display(value, size) if label == "标签" else right_pad(value, size))
        paint = S.title if current else S.muted
        return view.margin + paint(prefix) + (S.title(title) if current else title) + S.muted(
            "".join("  " + v for v in values).rstrip()
        )

    print(row("#", "名称", {}))
    print(view.margin + S.border("─" * width))
    for t in tracks:
        print(row(str(t.index), t.name, {
            "时长": format_duration(t.duration), "大小": format_size(t.size),
            "音量": f"{t.volume}%", "标签": " · ".join(t.tags),
        }, t.filename == last_played))


def print_search(keyword: str, page: int, videos: Sequence[Video]) -> None:
    if not videos:
        message(f"Bilibili 上没有找到「{keyword}」相关的视频。")
        return
    view = View(*terminal_size())
    if not supports_panel():
        print(f"Bilibili 搜索「{clean(keyword)}」（第 {page} 页，显示 {len(videos)} 条）：")
        print(f"{'#':>2}  {pad_display('BV号', 14)}  {right_pad('时长', 8)}  {pad_display('UP主', 16)}  标题")
        for index, video in enumerate(videos, 1):
            print(
                f"{index:>2}  {video.bvid:<14}  {format_duration(video.duration):>8}  "
                f"{pad_display(truncate_display(clean(video.author), 16), 16)}  {clean(video.title)}"
            )
    else:
        print(view.margin + view.heading(f"Bilibili · {keyword}", f"第 {page} 页"))
        print(view.margin + S.border("─" * view.width))
        for index, video in enumerate(videos, 1):
            print(view.margin + split_row(
                [(f"{index:02}  ", S.muted), (video.title, S.strong)],
                [(format_duration(video.duration), S.muted)], view.width,
            ))
            print(view.margin + compose([
                ("    " + video.bvid, S.accent), ("   " + video.author, S.muted),
            ], view.width)[0])
    print(S.muted("\n  用 wnoise bili add <BV号、链接或关键词> 下载音频并加入音库。"))


class DownloadProgress:
    """节流更新单行进度，未知总大小时只显示已接收字节数。"""

    def __init__(self):
        self.last = 0.0
        self.drew = False

    def __call__(self, done: int, total: int | None) -> None:
        if not supports_panel():
            return
        now = time.monotonic()
        if (not total or done < total) and now - self.last < 0.15:
            return
        self.last = now
        self.drew = True
        width = min(112, terminal_size()[0] - 1)
        sizes = f"{done / 1048576:.1f} MB"
        parts = [("  下载中  ", S.muted)]
        if total:
            ratio = done / total
            sizes = f"{done / 1048576:.1f} / {total / 1048576:.1f} MB"
            bar = min(36, width - display_width(sizes) - 19)
            if bar >= 6:
                parts.extend(gauge(ratio, bar))
            parts.append((f" {ratio:4.0%}  ", S.accent))
        parts.append((sizes, None))
        sys.stdout.write("\r\x1b[2K" + compose(parts, width)[0])
        sys.stdout.flush()

    def finish(self) -> None:
        if self.drew:
            sys.stdout.write("\r\x1b[2K")
            sys.stdout.flush()
            self.drew = False
