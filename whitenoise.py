#!/usr/bin/env python3
"""自动循环播放白噪音的轻量 CLI 工具（纯 Python 标准库 + mpv/ffplay）。"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import termios
    import tty
except ImportError:  # pragma: no cover - 非 POSIX 兜底
    termios = None
    tty = None

SCRIPT_DIR = Path(__file__).resolve().parent
# 工作区里的脚本继续使用原音库，独立安装使用用户数据目录。
default_library_dir = Path.home() / ".local" / "share" / "wnoise"
if SCRIPT_DIR.parts[-3:] == ("Assets", "tools", "whitenoise"):
    default_library_dir = SCRIPT_DIR.parent.parent / "audio"
DEFAULT_LIBRARY_DIR = Path(os.environ.get("WHITENOISE_DIR") or default_library_dir).expanduser()
META_FILENAME = ".whitenoise.json"
AUDIO_EXTS = {
    ".m4a",
    ".mp3",
    ".flac",
    ".ogg",
    ".opus",
    ".wav",
    ".aac",
    ".webm",
    ".mka",
    ".m4s",
}
MIN_VOL = 0
MAX_VOL = 130
DEFAULT_VOL = 80
FADE_SECONDS = 15.0


# ─────────────────────────── 显示与格式化工具 ───────────────────────────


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


def clamp_vol(vol: int | float) -> int:
    return max(MIN_VOL, min(MAX_VOL, int(round(vol))))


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


def vol_bar(vol: int, width: int = 8) -> str:
    ratio = min(1.0, max(0.0, vol / 100.0))
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


# ─────────────────────────── 音库与元数据 ───────────────────────────


@dataclass
class Track:
    index: int
    filename: str
    path: Path
    name: str
    size: int
    duration: float | None = None
    volume: int = DEFAULT_VOL
    tags: list[str] = field(default_factory=list)


def meta_path_for(lib_dir: Path) -> Path:
    return lib_dir / META_FILENAME


def load_meta(lib_dir: Path) -> dict[str, Any]:
    path = meta_path_for(lib_dir)
    if not path.exists():
        return {"tracks": {}, "last_played": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"tracks": {}, "last_played": None}
        data.setdefault("tracks", {})
        data.setdefault("last_played", None)
        return data
    except (OSError, json.JSONDecodeError):
        return {"tracks": {}, "last_played": None}


def save_meta(lib_dir: Path, meta: dict[str, Any]) -> None:
    lib_dir.mkdir(parents=True, exist_ok=True)
    path = meta_path_for(lib_dir)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def probe_audio(path: Path) -> tuple[bool, float | None]:
    """用 ffprobe 检查是否含音频流并获取时长（秒）。"""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return True, None
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_type:format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if res.returncode != 0:
            return False, None
        info = json.loads(res.stdout or "{}")
        has_audio = bool(info.get("streams"))
        dur_raw = (info.get("format") or {}).get("duration")
        dur = float(dur_raw) if dur_raw not in (None, "N/A", "") else None
        return has_audio, dur
    except (OSError, ValueError, subprocess.SubprocessError):
        return True, None


def scan_library(lib_dir: Path, probe_missing: bool = True) -> tuple[list[Track], dict[str, Any]]:
    meta = load_meta(lib_dir)
    tracks_meta: dict[str, Any] = meta.setdefault("tracks", {})
    if not lib_dir.exists():
        return [], meta

    files = sorted(
        (
            p
            for p in lib_dir.iterdir()
            if (p.is_file() or p.is_symlink())
            and not p.name.startswith(".")
            and p.suffix.lower() in AUDIO_EXTS
            and p.exists()
        ),
        key=lambda p: p.name.lower(),
    )

    dirty = False
    tracks: list[Track] = []
    for i, path in enumerate(files, start=1):
        stat = path.stat()
        entry = tracks_meta.get(path.name) or {}
        duration = entry.get("duration")
        cached_size = entry.get("size")
        cached_mtime = entry.get("mtime_ns")
        if probe_missing and (
            duration is None or cached_size != stat.st_size or cached_mtime != stat.st_mtime_ns
        ):
            _, probed = probe_audio(path)
            if probed is not None:
                duration = probed
                entry = dict(entry)
                entry["duration"] = probed
                entry["size"] = stat.st_size
                entry["mtime_ns"] = stat.st_mtime_ns
                tracks_meta[path.name] = entry
                dirty = True

        display_name = str(entry.get("name") or path.stem).strip() or path.stem
        vol = clamp_vol(entry.get("volume", DEFAULT_VOL))
        raw_tags = entry.get("tags") or []
        tags = [str(t) for t in raw_tags if str(t).strip()]
        tracks.append(
            Track(
                index=i,
                filename=path.name,
                path=path,
                name=display_name,
                size=stat.st_size,
                duration=duration,
                volume=vol,
                tags=tags,
            )
        )

    if dirty:
        save_meta(lib_dir, meta)
    return tracks, meta


def resolve_track(tracks: list[Track], target: str) -> Track:
    if not tracks:
        raise SystemExit("音库里还没有音频喵，先用 `wnoise add <文件>` 加一条吧。")
    q = target.strip()
    if q.isdigit():
        idx = int(q)
        if 1 <= idx <= len(tracks):
            return tracks[idx - 1]
        raise SystemExit(f"找不到编号 #{idx}（当前共 {len(tracks)} 条）。")

    ql = q.lower()
    exact = [
        t
        for t in tracks
        if t.name.lower() == ql or t.filename.lower() == ql or t.path.stem.lower() == ql
    ]
    if len(exact) == 1:
        return exact[0]

    matches = [
        t
        for t in tracks
        if ql in t.name.lower()
        or ql in t.filename.lower()
        or any(ql in tag.lower() for tag in t.tags)
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise SystemExit(f"没找到匹配「{target}」的音轨，运行 `wnoise ls` 看看列表吧。")
    lines = [f"「{target}」匹配到多条，请用编号指定："]
    for t in matches:
        lines.append(f"  {t.index}. {t.name} ({t.filename})")
    raise SystemExit("\n".join(lines))


def parse_mix_spec(spec: str) -> tuple[str, int | None]:
    if ":" in spec:
        left, right = spec.rsplit(":", 1)
        if left and right.isdigit():
            return left, clamp_vol(int(right))
    return spec, None


# ─────────────────────────── 播放器后端 ───────────────────────────


class MpvLayer:
    """单个无限循环的音频层（优先 mpv + JSON IPC，缺失时降级 ffplay）。"""

    def __init__(self, track: Track, volume: int):
        self.track = track
        self.base_volume = clamp_vol(volume)
        self.fade_scale = 1.0
        self.paused = False
        self.muted = False
        self.proc: subprocess.Popen[bytes] | None = None
        self.sock_path: Path | None = None
        self.use_mpv = shutil.which("mpv") is not None
        self._tmp_dir: str | None = None

    def effective_volume(self) -> int:
        if self.muted:
            return 0
        return clamp_vol(self.base_volume * self.fade_scale)

    def start(self) -> None:
        if self.use_mpv:
            self._tmp_dir = tempfile.mkdtemp(prefix="wnoise-")
            self.sock_path = Path(self._tmp_dir) / "mpv.sock"
            cmd = [
                "mpv",
                "--no-video",
                "--no-terminal",
                "--really-quiet",
                "--loop-file=inf",
                "--gapless-audio=yes",
                "--volume-max=130",
                f"--volume={self.effective_volume()}",
                f"--input-ipc-server={self.sock_path}",
            ]
            ao = os.environ.get("WHITENOISE_AO")
            if ao:
                cmd.append(f"--ao={ao}")
            cmd.append(str(self.track.path))
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"mpv 启动失败（退出码 {self.proc.returncode}）")
                if self.sock_path.exists():
                    break
                time.sleep(0.05)
        else:
            ffplay = shutil.which("ffplay")
            if not ffplay:
                raise RuntimeError("未找到 mpv 或 ffplay，请先安装其中一个。")
            cmd = [
                ffplay,
                "-nodisp",
                "-autoexit",
                "-loop",
                "0",
                "-loglevel",
                "quiet",
                "-volume",
                str(min(100, self.effective_volume())),
                str(self.track.path),
            ]
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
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

    def set_volume(self, volume: int) -> None:
        self.base_volume = clamp_vol(volume)
        self.sync_volume()

    def nudge_volume(self, delta: int) -> None:
        self.set_volume(self.base_volume + delta)

    def toggle_mute(self) -> None:
        self.muted = not self.muted
        self.sync_volume()

    def toggle_pause(self) -> None:
        if not self.use_mpv:
            return
        self.paused = not self.paused
        self._ipc_send(["set_property", "pause", self.paused])

    def set_fade(self, scale: float) -> None:
        self.fade_scale = max(0.0, min(1.0, scale))
        self.sync_volume()

    def switch_track(self, track: Track) -> None:
        self.track = track
        if self.use_mpv and self._ipc_send(["loadfile", str(track.path), "replace"]):
            self._ipc_send(["set_property", "loop-file", "inf"])
            self.paused = False
            self._ipc_send(["set_property", "pause", False])
            self.sync_volume()
        else:
            self.stop()
            self.start()

    def stop(self) -> None:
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
        self.proc = None
        if self._tmp_dir:
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            self._tmp_dir = None
            self.sock_path = None


# ─────────────────────────── 交互与事件循环 ───────────────────────────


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


def run_session(
    layers: list[MpvLayer],
    tracks: list[Track],
    lib_dir: Path,
    meta: dict[str, Any],
    timer_seconds: float | None,
    mix_mode: bool,
) -> int:
    stop_flag = False

    def handle_sig(signum: int, frame: Any) -> None:  # noqa: ARG001
        nonlocal stop_flag
        stop_flag = True

    old_sigint = signal.signal(signal.SIGINT, handle_sig)
    old_sigterm = signal.signal(signal.SIGTERM, handle_sig)

    selected = 0
    is_tty = sys.stdout.isatty()
    start_time = time.monotonic()
    elapsed_active = 0.0
    last_tick = start_time
    fade_window = 0.0
    if timer_seconds is not None and timer_seconds >= 5.0:
        fade_window = min(FADE_SECONDS, timer_seconds * 0.25)

    for layer in layers:
        layer.start()

    if not mix_mode and layers:
        meta["last_played"] = layers[0].track.filename
        save_meta(lib_dir, meta)

    backend = "mpv 无缝循环" if layers[0].use_mpv else "ffplay 基础循环"
    if mix_mode:
        print(f"混音循环已启动（{backend}）｜按键：1-9 选层  +/- 或 ↑↓ 调音量  m 静音  空格 暂停  t +15m定时  q 退出")
        for i, layer in enumerate(layers, start=1):
            print(f"  层 {i}: {layer.track.name}  [音量 {layer.base_volume}%]")
    else:
        print(f"循环播放已启动（{backend}）｜按键：空格 暂停  +/- 或 ↑↓ 调音量  m 静音  n/b 切歌  1-9 跳转  t +15m定时  q 退出")

    if not is_tty:
        names = " + ".join(f"{l.track.name}({l.base_volume}%)" for l in layers)
        timer_note = f"，定时 {format_duration(timer_seconds)}" if timer_seconds else ""
        print(f"正在循环：{names}{timer_note}", flush=True)

    last_line_len = 0

    def render_status(remaining: float | None) -> None:
        nonlocal last_line_len
        if not is_tty:
            return
        cols = max(40, shutil.get_terminal_size((80, 24)).columns - 1)
        all_paused = all(l.paused for l in layers)
        state = "⏸" if all_paused else "∞"
        timer_part = f"  定时 {format_duration(remaining)}" if remaining is not None else ""
        elapsed_part = format_duration(elapsed_active)
        if mix_mode:
            segs = []
            for idx, l in enumerate(layers):
                mark = ">" if idx == selected else " "
                v_txt = "M" if l.muted else f"{l.base_volume}%"
                short_name = truncate_display(l.track.name, 14)
                segs.append(f"{mark}{idx+1}:{short_name}({v_txt})")
            line = f"{state} " + " | ".join(segs) + f"  {elapsed_part}{timer_part}"
        else:
            l = layers[0]
            v_txt = "静音" if l.muted else f"{l.base_volume}% {vol_bar(l.base_volume)}"
            name_room = max(12, cols - 34 - len(timer_part))
            title = truncate_display(l.track.name, name_room)
            line = f"{state} {title}  [{v_txt}]  {elapsed_part}{timer_part}"
        line = truncate_display(line, cols)
        cur_w = display_width(line)
        pad = " " * max(0, last_line_len - cur_w)
        sys.stdout.write("\r" + line + pad)
        sys.stdout.flush()
        last_line_len = cur_w

    exit_reason = "已停止"
    try:
        with TerminalInput() as term:
            while not stop_flag:
                now = time.monotonic()
                dt = now - last_tick
                last_tick = now
                if not all(l.paused for l in layers):
                    elapsed_active += dt

                remaining: float | None = None
                if timer_seconds is not None:
                    remaining = max(0.0, timer_seconds - (now - start_time))
                    if remaining <= 0.0:
                        exit_reason = "定时已到，已优雅停播"
                        break
                    if fade_window > 0.0 and remaining <= fade_window:
                        scale = remaining / fade_window
                        for l in layers:
                            l.set_fade(scale)
                    else:
                        for l in layers:
                            if l.fade_scale != 1.0:
                                l.set_fade(1.0)

                if not any(l.is_alive() for l in layers):
                    exit_reason = "播放器已退出"
                    break

                render_status(remaining)
                key = term.read_key(0.25)
                if not key:
                    continue

                if key in ("q", "Q"):
                    exit_reason = "已退出播放"
                    break
                if key in (" ", "p", "P"):
                    if mix_mode:
                        target_pause = not all(l.paused for l in layers)
                        for l in layers:
                            if l.paused != target_pause:
                                l.toggle_pause()
                    else:
                        layers[0].toggle_pause()
                elif key in ("+", "=", "UP"):
                    layers[selected].nudge_volume(5)
                elif key in ("-", "_", "DOWN"):
                    layers[selected].nudge_volume(-5)
                elif key in ("m", "M"):
                    layers[selected].toggle_mute()
                elif key in ("t", "T"):
                    if timer_seconds is None:
                        start_time = time.monotonic()
                        timer_seconds = 15 * 60.0
                    else:
                        timer_seconds += 15 * 60.0
                    fade_window = min(FADE_SECONDS, timer_seconds * 0.25)
                elif key.isdigit() and key != "0":
                    num = int(key)
                    if mix_mode:
                        if 1 <= num <= len(layers):
                            selected = num - 1
                    elif 1 <= num <= len(tracks):
                        new_t = tracks[num - 1]
                        layers[0].switch_track(new_t)
                        layers[0].set_volume(new_t.volume)
                        meta["last_played"] = new_t.filename
                        save_meta(lib_dir, meta)
                elif not mix_mode and key in ("n", "N", "RIGHT"):
                    cur = next((i for i, t in enumerate(tracks) if t.filename == layers[0].track.filename), 0)
                    new_t = tracks[(cur + 1) % len(tracks)]
                    layers[0].switch_track(new_t)
                    layers[0].set_volume(new_t.volume)
                    meta["last_played"] = new_t.filename
                    save_meta(lib_dir, meta)
                elif not mix_mode and key in ("b", "B", "LEFT"):
                    cur = next((i for i, t in enumerate(tracks) if t.filename == layers[0].track.filename), 0)
                    new_t = tracks[(cur - 1) % len(tracks)]
                    layers[0].switch_track(new_t)
                    layers[0].set_volume(new_t.volume)
                    meta["last_played"] = new_t.filename
                    save_meta(lib_dir, meta)
    finally:
        for layer in layers:
            layer.stop()
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)
        if is_tty:
            sys.stdout.write("\n")
        print(f"{exit_reason}（本次播放 {format_duration(elapsed_active)}）", flush=True)
    return 0


# ─────────────────────────── 子命令实现 ───────────────────────────


def print_library(tracks: list[Track], lib_dir: Path, meta: dict[str, Any]) -> None:
    print(f"音库目录：{lib_dir}")
    if not tracks:
        print("（空）使用 `wnoise add <音频文件>` 添加，或直接把音频拖进音库目录。")
        return
    last = meta.get("last_played")
    cols = max(72, shutil.get_terminal_size((96, 24)).columns)
    name_col = max(20, min(48, cols - 40))
    print(f"{'#':>2}  {pad_display('名称', name_col)}  {'时长':>8}  {'大小':>6}  {'音量':>4}  标签")
    print("─" * min(cols, name_col + 42))
    for t in tracks:
        mark = "*" if t.filename == last else " "
        name = truncate_display(t.name, name_col)
        tags = ", ".join(t.tags) if t.tags else ""
        print(
            f"{t.index:>2}{mark} {pad_display(name, name_col)}  "
            f"{format_duration(t.duration):>8}  {format_size(t.size):>6}  "
            f"{t.volume:>3}%  {tags}"
        )


def cmd_ls(args: argparse.Namespace) -> int:
    lib_dir = Path(args.dir).expanduser().resolve()
    tracks, meta = scan_library(lib_dir)
    print_library(tracks, lib_dir, meta)
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    lib_dir = Path(args.dir).expanduser().resolve()
    src = Path(args.file).expanduser().resolve()
    if not src.exists() or not src.is_file():
        raise SystemExit(f"找不到文件：{src}")
    has_audio, duration = probe_audio(src)
    if not has_audio:
        raise SystemExit(f"文件里没有检测到音频流：{src}")
    if src.suffix.lower() not in AUDIO_EXTS:
        print(f"提示：扩展名 {src.suffix or '(无)'} 不在默认扫描列表里，可能无法被自动发现。")

    lib_dir.mkdir(parents=True, exist_ok=True)
    dest_name = Path(args.filename).name if args.filename else src.name
    if not dest_name or dest_name in (".", ".."):
        raise SystemExit(f"无效的文件名：{args.filename}")
    dest = lib_dir / dest_name
    if dest.exists() or dest.is_symlink():
        if dest.resolve() == src:
            print(f"文件已在音库中：{dest.name}")
        elif not args.force:
            raise SystemExit(f"音库里已存在同名文件：{dest.name}（如需覆盖请加 --force）")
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

    meta = load_meta(lib_dir)
    entry = dict(meta.setdefault("tracks", {}).get(dest.name) or {})
    if args.name:
        entry["name"] = args.name.strip()
    if args.volume is not None:
        entry["volume"] = clamp_vol(args.volume)
    if args.tag:
        existing = [str(t) for t in entry.get("tags") or []]
        for tag in args.tag:
            for item in tag.split(","):
                item = item.strip()
                if item and item not in existing:
                    existing.append(item)
        entry["tags"] = existing
    if duration is not None:
        stat = dest.stat()
        entry["duration"] = duration
        entry["size"] = stat.st_size
        entry["mtime_ns"] = stat.st_mtime_ns
    meta["tracks"][dest.name] = entry
    save_meta(lib_dir, meta)

    display_name = entry.get("name") or dest.stem
    print(f"{action}：{display_name} -> {dest}")
    if duration is not None:
        print(f"时长：{format_duration(duration)}｜默认音量：{entry.get('volume', DEFAULT_VOL)}%")
    return 0


def cmd_meta(args: argparse.Namespace) -> int:
    lib_dir = Path(args.dir).expanduser().resolve()
    tracks, meta = scan_library(lib_dir)
    track = resolve_track(tracks, args.target)
    entry = dict(meta.setdefault("tracks", {}).get(track.filename) or {})
    if args.name is not None:
        if args.name.strip():
            entry["name"] = args.name.strip()
        else:
            entry.pop("name", None)
    if args.volume is not None:
        entry["volume"] = clamp_vol(args.volume)
    if args.clear_tags:
        entry["tags"] = []
    if args.tag:
        tags = list(entry.get("tags") or [])
        for raw in args.tag:
            for item in raw.split(","):
                item = item.strip()
                if item and item not in tags:
                    tags.append(item)
        entry["tags"] = tags
    meta["tracks"][track.filename] = entry
    save_meta(lib_dir, meta)
    print(f"已更新元数据：{entry.get('name') or track.path.stem}（{track.filename}）")
    print(f"默认音量：{entry.get('volume', DEFAULT_VOL)}%｜标签：{', '.join(entry.get('tags') or []) or '无'}")
    return 0


def cmd_rm(args: argparse.Namespace) -> int:
    lib_dir = Path(args.dir).expanduser().resolve()
    tracks, meta = scan_library(lib_dir, probe_missing=False)
    track = resolve_track(tracks, args.target)
    removed_meta = meta.get("tracks", {}).pop(track.filename, None) is not None
    if meta.get("last_played") == track.filename:
        meta["last_played"] = None
    save_meta(lib_dir, meta)
    if args.delete:
        track.path.unlink()  # 软链接只删链接本身，不动原文件
        print(f"已从音库删除：{track.name}（{track.filename}）")
    else:
        status = "已清除自定义元数据" if removed_meta else "该音轨没有自定义元数据"
        print(f"{status}：{track.name}。如需同时删除文件/软链接，请加 `--delete`。")
    return 0


def cmd_play(args: argparse.Namespace) -> int:
    lib_dir = Path(args.dir).expanduser().resolve()
    tracks, meta = scan_library(lib_dir)
    if not tracks:
        raise SystemExit(f"音库 {lib_dir} 里还没有音频，先用 `wnoise add <文件>` 加一条吧。")
    if args.target:
        track = resolve_track(tracks, args.target)
    elif meta.get("last_played"):
        track = next((t for t in tracks if t.filename == meta["last_played"]), tracks[0])
    else:
        track = tracks[0]
    volume = clamp_vol(args.volume if args.volume is not None else track.volume)
    timer = parse_timer(args.timer)
    return run_session([MpvLayer(track, volume)], tracks, lib_dir, meta, timer, mix_mode=False)


def cmd_mix(args: argparse.Namespace) -> int:
    lib_dir = Path(args.dir).expanduser().resolve()
    tracks, meta = scan_library(lib_dir)
    layers: list[MpvLayer] = []
    for spec in args.targets:
        key, vol = parse_mix_spec(spec)
        track = resolve_track(tracks, key)
        layers.append(MpvLayer(track, vol if vol is not None else track.volume))
    timer = parse_timer(args.timer)
    return run_session(layers, tracks, lib_dir, meta, timer, mix_mode=True)


def cmd_interactive(lib_dir_raw: str) -> int:
    lib_dir = Path(lib_dir_raw).expanduser().resolve()
    tracks, meta = scan_library(lib_dir)
    print_library(tracks, lib_dir, meta)
    if not tracks or not sys.stdin.isatty():
        return 0
    default_idx = 1
    if meta.get("last_played"):
        for t in tracks:
            if t.filename == meta["last_played"]:
                default_idx = t.index
                break
    try:
        raw = input(f"\n输入编号/关键词播放（回车默认 #{default_idx}，多个用空格混音，q 退出）：").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return 0
    if raw.lower() in ("q", "quit", "exit"):
        return 0
    if not raw:
        chosen = tracks[default_idx - 1]
        return run_session([MpvLayer(chosen, chosen.volume)], tracks, lib_dir, meta, None, mix_mode=False)
    parts = raw.split()
    if len(parts) > 1:
        layers = []
        for p in parts:
            key, vol = parse_mix_spec(p)
            t = resolve_track(tracks, key)
            layers.append(MpvLayer(t, vol if vol is not None else t.volume))
        return run_session(layers, tracks, lib_dir, meta, None, mix_mode=True)
    key, vol = parse_mix_spec(parts[0])
    chosen = resolve_track(tracks, key)
    return run_session(
        [MpvLayer(chosen, vol if vol is not None else chosen.volume)],
        tracks,
        lib_dir,
        meta,
        None,
        mix_mode=False,
    )


def cmd_dir(args: argparse.Namespace) -> int:
    lib_dir = Path(args.dir).expanduser().resolve()
    print(lib_dir)
    return 0


def build_parser() -> argparse.ArgumentParser:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument(
        "--dir",
        default=str(DEFAULT_LIBRARY_DIR),
        help=f"指定音库目录（默认：{DEFAULT_LIBRARY_DIR}，也可用环境变量 WHITENOISE_DIR）",
    )
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--dir",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )

    parser = argparse.ArgumentParser(
        prog="wnoise",
        description="自动无缝循环播放白噪音的轻量 CLI 工具，支持随时添加音频、混音叠层与定时淡出。",
        parents=[root_common],
    )
    sub = parser.add_subparsers(dest="command")

    p_ls = sub.add_parser("ls", aliases=["list"], parents=[sub_common], help="列出音库里的所有白噪音")
    p_ls.set_defaults(func=cmd_ls)

    p_play = sub.add_parser("play", parents=[sub_common], help="无限循环播放指定音轨（默认上次播放或第 1 条）")
    p_play.add_argument("target", nargs="?", help="编号、显示名、文件名关键词或标签")
    p_play.add_argument("-v", "--volume", type=int, help="初始音量（0-130，默认读取音轨配置）")
    p_play.add_argument("-t", "--timer", help="定时停止并淡出（如 30 / 30m / 1h30m / 45s / 01:00:00）")
    p_play.set_defaults(func=cmd_play)

    p_mix = sub.add_parser("mix", parents=[sub_common], help="同时循环叠加多条白噪音（如 wnoise mix 1:70 2:45）")
    p_mix.add_argument("targets", nargs="+", help="音轨列表，支持 `目标:音量` 指定每层初始音量")
    p_mix.add_argument("-t", "--timer", help="定时停止并淡出")
    p_mix.set_defaults(func=cmd_mix)

    p_add = sub.add_parser("add", parents=[sub_common], help="往音库添加本地音频文件")
    p_add.add_argument("file", help="要添加的音频文件路径")
    p_add.add_argument("-n", "--name", help="自定义显示名称")
    p_add.add_argument("-v", "--volume", type=int, help="默认播放音量（0-130）")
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
    p_meta.add_argument("-v", "--volume", type=int, help="默认播放音量（0-130）")
    p_meta.add_argument("--tag", action="append", help="追加标签")
    p_meta.add_argument("--clear-tags", action="store_true", help="清空原有标签")
    p_meta.set_defaults(func=cmd_meta)

    p_rm = sub.add_parser("rm", parents=[sub_common], help="清除音轨元数据，或加 --delete 删除文件/软链接")
    p_rm.add_argument("target", help="编号或关键词")
    p_rm.add_argument("--delete", action="store_true", help="同时删除音库中的文件或软链接（软链接不动原文件）")
    p_rm.set_defaults(func=cmd_rm)

    p_dir = sub.add_parser("dir", parents=[sub_common], help="打印当前音库目录路径")
    p_dir.set_defaults(func=cmd_dir)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        return cmd_interactive(args.dir)
    try:
        return args.func(args)
    except ValueError as e:
        print(f"参数错误：{e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
