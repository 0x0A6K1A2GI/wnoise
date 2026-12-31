"""wnoise 的命令行参数与子命令。"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import time
from pathlib import Path

from .background import STATUS, STOP, BackgroundPlayback, background_request, launch_background
from .library import (
    AUDIO_EXTS,
    LibraryError,
    Track,
    edit_track_metadata,
    probe_audio,
    remove_track_metadata,
    resolve_track,
    scan_library,
)
from .output import CommandParser, DownloadProgress, message, print_library, print_search
from .player import PlaybackError
from .session import LayerConfig, run_session
from .settings import DEFAULT_VOL, MAX_VOL, MIN_VOL, clamp_vol, default_library_dir
from .terminal import configure, format_duration, set_color_mode, supports_panel


def parse_timer(spec: str | None) -> float | None:
    """解析定时时长，返回秒数。纯数字默认按分钟计。

    示例：30 -> 1800s，45s -> 45s，1h30m -> 5400s，01:30:00 -> 5400s。
    """
    if spec is None:
        return None
    raw = spec.strip().lower()
    if not raw or raw in ("0", "none", "off"):
        return None
    if re.fullmatch(r"\d+(\.\d+)?", raw):
        return float(raw) * 60.0
    if ":" in raw:
        parts = raw.split(":")
        if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
            raise ValueError(f"无法识别的时长格式：{spec}")
        nums = [int(p) for p in parts]
        if len(nums) == 2:
            return float(nums[0] * 60 + nums[1])
        return float(nums[0] * 3600 + nums[1] * 60 + nums[2])
    pattern = re.compile(r"(\d+(?:\.\d+)?)(h|m|s)")
    pos = 0
    total = 0.0
    for m in pattern.finditer(raw):
        if m.start() != pos:
            raise ValueError(f"无法识别的时长格式：{spec}")
        val = float(m.group(1))
        unit = m.group(2)
        total += val * {"h": 3600.0, "m": 60.0, "s": 1.0}[unit]
        pos = m.end()
    if pos != len(raw) or total <= 0:
        raise ValueError(f"无法识别的时长格式：{spec}")
    return total


def parse_mix_spec(spec: str) -> tuple[str, int | None]:
    if ":" in spec:
        left, right = spec.rsplit(":", 1)
        if left and right.isdigit():
            return left, clamp_vol(int(right))
    return spec, None


def layer_configs_for_targets(tracks: list[Track], targets: list[str]) -> list[LayerConfig]:
    layers = []
    for target in targets:
        name, volume = parse_mix_spec(target)
        track = resolve_track(tracks, name)
        layers.append(LayerConfig(track, volume if volume is not None else track.volume))
    return layers


def preferred_track(tracks: list[Track], last_played: str | None) -> Track:
    return next((track for track in tracks if track.filename == last_played), tracks[0])


def cmd_ls(args: argparse.Namespace) -> int:
    tracks, meta = scan_library(args.dir)
    print_library(tracks, args.dir, meta["last_played"])
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    lib_dir = args.dir
    src = Path(args.file).expanduser().resolve()
    if not src.is_file():
        raise LibraryError(f"找不到文件：{src}")
    has_audio, duration = probe_audio(src)
    if not has_audio:
        raise LibraryError(f"文件里没有检测到音频流：{src}")
    if src.suffix.lower() not in AUDIO_EXTS:
        message(f"提示：扩展名 {src.suffix or '(无)'} 不在默认扫描列表里，可能无法被自动发现。")

    lib_dir.mkdir(parents=True, exist_ok=True)
    dest_name = Path(args.filename).name if args.filename else src.name
    if not dest_name or dest_name in (".", ".."):
        raise LibraryError(f"无效的文件名：{args.filename}")
    dest = lib_dir / dest_name
    if dest.exists() or dest.is_symlink():
        if dest.resolve() == src:
            message(f"文件已在音库中：{dest.name}")
        elif not args.force:
            raise LibraryError(f"音库里已存在同名文件：{dest.name}（如需覆盖请加 --force）")
        else:
            dest.unlink()

    if dest.resolve() != src:
        if args.link:
            dest.symlink_to(src)
            action = "已创建软链接"
        elif args.move:
            shutil.move(str(src), str(dest))
            action = "已移入"
        else:
            shutil.copy2(str(src), str(dest))
            action = "已复制"
    else:
        action = "已登记"

    entry = edit_track_metadata(
        lib_dir, dest, name=args.name or None, volume=args.volume, tags=args.tag, duration=duration
    )

    display_name = entry.get("name") or dest.stem
    message(f"{action}：{display_name} -> {dest}")
    if duration is not None:
        message(f"时长：{format_duration(duration)}｜默认音量：{entry.get('volume', DEFAULT_VOL)}%", detail=True)
    return 0


def cmd_meta(args: argparse.Namespace) -> int:
    tracks, _ = scan_library(args.dir)
    track = resolve_track(tracks, args.target)
    entry = edit_track_metadata(
        args.dir, track.path, name=args.name, volume=args.volume, tags=args.tag, clear_tags=args.clear_tags
    )
    message(f"已更新元数据：{entry.get('name') or track.path.stem}（{track.filename}）")
    message(f"默认音量：{entry.get('volume', DEFAULT_VOL)}%｜标签：{', '.join(entry.get('tags') or []) or '无'}", detail=True)
    return 0


def cmd_rm(args: argparse.Namespace) -> int:
    tracks, _ = scan_library(args.dir, probe_missing=False)
    track = resolve_track(tracks, args.target)
    if args.delete:
        track.path.unlink()  # 软链接只删链接本身，不动原文件
    removed_meta = remove_track_metadata(args.dir, track.filename)
    if args.delete:
        message(f"已从音库删除：{track.name}（{track.filename}）")
    else:
        status = "已清除自定义元数据" if removed_meta else "该音轨没有自定义元数据"
        message(f"{status}：{track.name}。如需同时删除文件/软链接，请加 `--delete`。")
    return 0


def cmd_play(args: argparse.Namespace) -> int:
    tracks, meta = scan_library(args.dir)
    if not tracks:
        raise LibraryError(f"音库 {args.dir} 里还没有音频，先用 `wnoise add <文件>` 加一条吧。")
    track = resolve_track(tracks, args.target) if args.target else preferred_track(tracks, meta["last_played"])
    volume = args.volume if args.volume is not None else track.volume
    timer = parse_timer(args.timer)
    return run_session(
        [LayerConfig(track, volume)], tracks, args.dir, timer,
        mix_mode=False, normalize=not args.no_normalize, background=args.background_session,
    )


def cmd_mix(args: argparse.Namespace) -> int:
    tracks, _ = scan_library(args.dir)
    layers = layer_configs_for_targets(tracks, args.targets)
    timer = parse_timer(args.timer)
    return run_session(
        layers, tracks, args.dir, timer,
        mix_mode=True, normalize=not args.no_normalize, background=args.background_session,
    )


def cmd_status(_args: argparse.Namespace) -> int:
    message(background_request(STATUS) or "没有正在运行的后台播放")
    return 0


def cmd_stop(_args: argparse.Namespace) -> int:
    message(background_request(STOP) or "没有正在运行的后台播放")
    return 0


def cmd_interactive(lib_dir: Path, *, normalize: bool) -> int:
    tracks, meta = scan_library(lib_dir)
    last_played = meta["last_played"]
    if not tracks or not sys.stdin.isatty() or not supports_panel():
        print_library(tracks, lib_dir, last_played)
        return 0
    return run_session(
        [], tracks, lib_dir, None, mix_mode=False, normalize=normalize,
        cursor=preferred_track(tracks, last_played).index - 1,
    )


def cmd_dir(args: argparse.Namespace) -> int:
    print(args.dir)
    return 0


def _existing_bilibili_track(
    tracks: list[Track], meta: dict, bvid: str, cid: int, *, single_page: bool
) -> Track | None:
    entries = meta.get("tracks") or {}
    legacy: Track | None = None
    for track in tracks:
        entry = entries.get(track.filename) or {}
        if entry.get("bvid") == bvid:
            if entry.get("cid") == cid:
                return track
            # 兼容此前只记录 bvid、未记录 cid 的旧条目；仅在单 P 视频下可确定对应关系。
            if single_page and "cid" not in entry and legacy is None:
                legacy = track
        elif single_page and not entry and f"[{bvid}]" in track.filename and legacy is None:
            legacy = track
    return legacy


def cmd_bili_search(args: argparse.Namespace) -> int:
    from . import bilibili

    keyword = args.keyword.strip()
    if not keyword:
        raise ValueError("搜索关键词不能为空")
    if args.limit < 1 or args.page < 1:
        raise ValueError("--limit 和 --page 必须大于 0")
    videos = bilibili.search_videos(keyword, limit=args.limit, page=args.page, cookies=bilibili.load_cookies())
    print_search(keyword, args.page, videos)
    return 0


def cmd_bili_add(args: argparse.Namespace) -> int:
    from . import bilibili

    target = args.target.strip()
    if not target:
        raise ValueError("下载目标不能为空")
    if args.limit < 1 or args.page < 1 or args.part < 1:
        raise ValueError("--limit、--page 和 --part 必须大于 0")
    lib_dir: Path = args.dir
    cookies = bilibili.load_cookies()
    parsed = bilibili.parse_video_target(target)
    if parsed:
        video, _ = bilibili.get_video(cookies=cookies, **parsed)
        candidates = [video]
    else:
        candidates = bilibili.search_videos(target, limit=args.limit, page=args.page, cookies=cookies)
        if not candidates:
            raise bilibili.BilibiliError(f"没有找到与「{target}」相关的视频。")

    lib_dir.mkdir(parents=True, exist_ok=True)
    added = 0
    failures = 0
    for index, candidate in enumerate(candidates, 1):
        prefix = f"[{index}/{len(candidates)}] " if len(candidates) > 1 else ""
        try:
            tracks, meta = scan_library(lib_dir, probe_missing=False)
            video, pages = bilibili.get_video(bvid=candidate.bvid, cookies=cookies)
            if args.part > len(pages):
                raise bilibili.BilibiliError(f"「{video.title}」只有 {len(pages)} 个分P，无法下载第 {args.part} P。")
            page = pages[args.part - 1]
            multi_part = len(pages) > 1
            existing = _existing_bilibili_track(
                tracks, meta, video.bvid, page.cid, single_page=not multi_part
            )
            if existing is not None and not args.force:
                message(f"{prefix}已在音库中，跳过：{existing.name}（{video.bvid}）")
                continue
            message(
                f"{prefix}{video.title}（{video.bvid}，"
                f"{format_duration(page.duration or video.duration)}，UP：{video.author}）"
            )
            stream = bilibili.get_audio_stream(video.bvid, page.cid, cookies=cookies)
            if existing is not None:
                dest = existing.path
            else:
                stem = bilibili.safe_stem(
                    video.title,
                    video.bvid,
                    part=args.part if multi_part else None,
                    cid=page.cid if multi_part else None,
                )
                dest = lib_dir / f"{stem}{stream.extension}"
                if (dest.exists() or dest.is_symlink()) and not args.force:
                    raise bilibili.BilibiliError(f"音库里已存在同名文件：{dest.name}（如需覆盖请加 --force）")
            progress = DownloadProgress()
            try:
                size = bilibili.download_audio(stream, dest, progress=progress)
            finally:
                progress.finish()
            message(f"  已下载 {size / 1048576:.1f} MB -> {dest.name}", detail=True)
            _, probed = probe_audio(dest)
            duration = probed if probed is not None else (page.duration or video.duration)
            auto_tags: tuple[str, ...] = ()
            try:
                auto_tags = bilibili.get_video_tags(video.bvid, cookies=cookies)
            except bilibili.BilibiliError:
                pass
            tags = [*(args.tag or []), *auto_tags[:8]]
            entry = edit_track_metadata(
                lib_dir,
                dest,
                name=args.name or (None if existing is not None else video.title),
                volume=args.volume,
                tags=tags or None,
                duration=duration,
                extra={"bvid": video.bvid, "cid": page.cid, "source": "bilibili"},
            )
            added += 1
            display_name = entry.get("name") or dest.stem
            message(f"已加入音库：{display_name} -> {dest}")
            message(
                f"时长：{format_duration(entry.get('duration'))}｜默认音量：{entry.get('volume', DEFAULT_VOL)}%｜"
                f"标签：{' · '.join(entry.get('tags') or []) or '无'}", detail=True,
            )
        except (bilibili.BilibiliError, OSError) as error:
            failures += 1
            message(f"{prefix}下载失败：{error}", error=True)
        if len(candidates) > 1 and index < len(candidates):
            time.sleep(0.4)
    if failures == len(candidates):
        return 1
    return 0


def cmd_bili(args: argparse.Namespace) -> int:
    # 只有 B 站命令才需要加载网络依赖。
    from .bilibili import BilibiliError

    try:
        return args.bili_func(args)
    except BilibiliError as error:
        for line in str(error).splitlines():
            message(line, error=True)
        return 1


def build_parser() -> argparse.ArgumentParser:
    default_dir = default_library_dir()
    volume_range = f"{MIN_VOL}–{MAX_VOL}%%"  # argparse 会展开帮助字符串里的百分号。
    normalize_help = "按原始响度播放（默认自动均衡）"
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument(
        "--dir",
        default=str(default_dir),
        help=f"指定音库目录（默认：{default_dir}，也可用环境变量 WHITENOISE_DIR）",
    )
    root_common.add_argument("--no-normalize", action="store_true", help=normalize_help)
    root_common.add_argument("--no-color", action="store_true", help="关闭颜色，保留键盘交互")
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--dir",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    sub_common.add_argument(
        "--no-color",
        action="store_true",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )

    parser = CommandParser(
        prog="wnoise",
        epilog=(
            "常用命令\n"
            "  wnoise                    打开音库，按 / 搜索\n"
            "  wnoise play 雨声 -b -t 30m  在后台播放半小时后淡出\n"
            "  wnoise mix 1:70 2:40      叠加两层声音"
        ),
        description="自动无缝循环播放白噪音的轻量 CLI 工具，支持随时添加音频、混音叠层与定时淡出。",
        parents=[root_common],
    )
    sub = parser.add_subparsers(dest="command", title="命令", metavar="命令")

    p_ls = sub.add_parser("ls", aliases=["list"], parents=[sub_common], help="列出音库里的所有白噪音")
    p_ls.set_defaults(func=cmd_ls)

    p_play = sub.add_parser("play", parents=[sub_common], help="无限循环播放指定音轨（默认上次播放或第 1 条）")
    p_play.add_argument("target", nargs="?", help="编号、显示名、文件名关键词或标签")
    p_play.add_argument("-v", "--volume", type=int, help=f"初始音量（{volume_range}，默认读取音轨配置）")
    p_play.add_argument("-t", "--timer", help="定时停止并淡出（如 30 / 30m / 1h30m / 45s / 01:00:00）")
    p_play.set_defaults(func=cmd_play)

    p_mix = sub.add_parser("mix", parents=[sub_common], help="同时循环叠加多条白噪音（如 wnoise mix 1:70 2:45）")
    p_mix.add_argument("targets", nargs="+", help="音轨列表，支持 `目标:音量` 指定每层初始音量")
    p_mix.add_argument("-t", "--timer", help="定时停止并淡出")
    p_mix.set_defaults(func=cmd_mix)
    for playback_parser in (p_play, p_mix):
        playback_parser.add_argument("-b", "--background", action="store_true", help="在后台播放，可关闭终端")
        playback_parser.add_argument(
            "--no-normalize", action="store_true", default=argparse.SUPPRESS, help=normalize_help
        )

    p_status = sub.add_parser("status", parents=[sub_common], help="查看后台播放状态")
    p_status.set_defaults(func=cmd_status)
    p_stop = sub.add_parser("stop", parents=[sub_common], help="停止后台播放")
    p_stop.set_defaults(func=cmd_stop)

    p_add = sub.add_parser("add", parents=[sub_common], help="往音库添加本地音频文件")
    p_add.add_argument("file", help="要添加的音频文件路径")
    p_add.add_argument("-n", "--name", help="自定义显示名称")
    p_add.add_argument("-v", "--volume", type=int, help=f"默认播放音量（{volume_range}）")
    p_add.add_argument("--tag", action="append", help="添加标签（可重复传入或用逗号分隔）")
    p_add.add_argument("--filename", help="保存到音库时的自定义文件名")
    p_add.add_argument("--force", action="store_true", help="覆盖音库里已有的同名文件")
    mode = p_add.add_mutually_exclusive_group()
    mode.add_argument("--link", action="store_true", help="创建软链接而非复制（节省磁盘）")
    mode.add_argument("--move", action="store_true", help="移动文件进音库")
    p_add.set_defaults(func=cmd_add)

    p_meta = sub.add_parser("meta", parents=[sub_common], help="修改音轨显示名、默认音量或标签")
    p_meta.add_argument("target", help="编号或关键词")
    p_meta.add_argument("-n", "--name", help="新显示名（传空字符串可恢复为文件名）")
    p_meta.add_argument("-v", "--volume", type=int, help=f"默认播放音量（{volume_range}）")
    p_meta.add_argument("--tag", action="append", help="追加标签")
    p_meta.add_argument("--clear-tags", action="store_true", help="清空原有标签")
    p_meta.set_defaults(func=cmd_meta)

    p_rm = sub.add_parser("rm", parents=[sub_common], help="清除音轨元数据，或加 --delete 删除文件/软链接")
    p_rm.add_argument("target", help="编号或关键词")
    p_rm.add_argument("--delete", action="store_true", help="同时删除音库中的文件或软链接（软链接不动原文件）")
    p_rm.set_defaults(func=cmd_rm)

    p_dir = sub.add_parser("dir", parents=[sub_common], help="打印当前音库目录路径")
    p_dir.set_defaults(func=cmd_dir)

    p_bili = sub.add_parser("bili", parents=[sub_common], help="从 Bilibili 搜索并下载白噪音到音库")
    p_bili.set_defaults(func=cmd_bili)
    bili_sub = p_bili.add_subparsers(dest="bili_command", required=True)
    p_bili_search = bili_sub.add_parser("search", parents=[sub_common], help="在 Bilibili 搜索白噪音视频")
    p_bili_search.add_argument("keyword", help="搜索关键词")
    p_bili_search.add_argument("-l", "--limit", type=int, default=10, help="显示条数（默认 10）")
    p_bili_search.add_argument("--page", type=int, default=1, help="结果页码（默认 1）")
    p_bili_search.set_defaults(bili_func=cmd_bili_search)
    p_bili_add = bili_sub.add_parser(
        "add", parents=[sub_common], help="下载 Bilibili 视频的音频并加入音库（支持 BV号、链接或关键词）"
    )
    p_bili_add.add_argument("target", help="BV号、av号、视频链接或搜索关键词")
    p_bili_add.add_argument("-l", "--limit", type=int, default=1, help="关键词搜索时下载前 N 条（默认 1）")
    p_bili_add.add_argument("--page", type=int, default=1, help="关键词搜索的页码（默认 1）")
    p_bili_add.add_argument("-p", "--part", type=int, default=1, help="下载多 P 视频的第几个分P（默认 1）")
    p_bili_add.add_argument("-n", "--name", help="自定义显示名称（默认使用视频标题）")
    p_bili_add.add_argument("-v", "--volume", type=int, help=f"默认播放音量（{volume_range}）")
    p_bili_add.add_argument("--tag", action="append", help="追加标签（可重复传入或逗号分隔）")
    p_bili_add.add_argument("--force", action="store_true", help="已在音库中时重新下载")
    p_bili_add.set_defaults(bili_func=cmd_bili_add)
    return parser


def main(argv: list[str] | None = None, *, background: BackgroundPlayback | None = None) -> int:
    # argparse 在解析 --help 时直接退出，需要提前确定帮助页配色。
    argv = sys.argv[1:] if argv is None else argv
    set_color_mode(False if "--no-color" in argv else None)
    configure()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.dir = Path(args.dir).expanduser().resolve()
        if args.command is None:
            return cmd_interactive(args.dir, normalize=not args.no_normalize)
        if getattr(args, "background", False) and background is None:
            code, detail = launch_background(argv)
            for line in detail.splitlines():
                message(line, error=bool(code))
            return code
        args.background_session = background
        return args.func(args)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130
    except (LibraryError, PlaybackError, OSError) as error:
        if background:
            background.report(1, str(error))
        else:
            for line in str(error).splitlines():
                message(line, error=True)
        return 1
    except ValueError as e:
        if background:
            background.report(2, f"参数错误：{e}")
        else:
            message(f"参数错误：{e}", error=True)
        return 2
