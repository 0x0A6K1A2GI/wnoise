"""音库扫描、音轨查找和元数据读写。"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from os import stat_result
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .settings import DEFAULT_VOL, audio_process_env, clamp_vol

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


class LibraryError(Exception):
    """音库操作失败，错误消息可直接显示给用户。"""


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
    # 在同一目录写入独立的临时文件，再替换旧文件，避免读到半写入的 JSON。
    output = NamedTemporaryFile(mode="w", encoding="utf-8", dir=lib_dir, prefix=".wnoise-", delete=False)
    temporary_path = Path(output.name)
    try:
        with output:
            json.dump(meta, output, ensure_ascii=False, indent=2)
            output.write("\n")
        temporary_path.replace(meta_path_for(lib_dir))
    finally:
        temporary_path.unlink(missing_ok=True)


def _cache_duration(entry: dict[str, Any], duration: float, stat: stat_result) -> None:
    # 文件大小和修改时间随时长一起保存，供扫描时判断缓存是否过期。
    entry.update(duration=duration, size=stat.st_size, mtime_ns=stat.st_mtime_ns)


def edit_track_metadata(
    lib_dir: Path,
    path: Path,
    *,
    name: str | None,
    volume: int | None,
    tags: list[str] | None,
    clear_tags: bool = False,
    duration: float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    meta = load_meta(lib_dir)
    entry = dict(meta["tracks"].get(path.name) or {})
    if extra:
        entry.update(extra)
    if name is not None:
        if name.strip():
            entry["name"] = name.strip()
        else:
            entry.pop("name", None)
    if volume is not None:
        entry["volume"] = clamp_vol(volume)
    if clear_tags or tags:
        updated_tags = [] if clear_tags else [str(tag) for tag in entry.get("tags") or []]
        for raw in tags or []:
            for item in raw.split(","):
                item = item.strip()
                if item and item not in updated_tags:
                    updated_tags.append(item)
        entry["tags"] = updated_tags
    if duration is not None:
        _cache_duration(entry, duration, path.stat())
    meta["tracks"][path.name] = entry
    save_meta(lib_dir, meta)
    return entry


def remove_track_metadata(lib_dir: Path, filename: str) -> bool:
    meta = load_meta(lib_dir)
    removed = meta["tracks"].pop(filename, None) is not None
    if meta["last_played"] == filename:
        meta["last_played"] = None
    save_meta(lib_dir, meta)
    return removed


def remember_track(lib_dir: Path, filename: str) -> None:
    # 会话可能运行很久，切歌时应保留其他命令期间写入的元数据。
    meta = load_meta(lib_dir)
    meta["last_played"] = filename
    save_meta(lib_dir, meta)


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
            env=audio_process_env(),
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
    """扫描音库。probe_missing 为真时探测缺失或过期的时长并写回缓存。"""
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
                _cache_duration(entry, probed, stat)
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
        raise LibraryError("音库里还没有音频喵，先用 `wnoise add <文件>` 加一条吧。")
    q = target.strip()
    if q.isdigit():
        idx = int(q)
        if 1 <= idx <= len(tracks):
            return tracks[idx - 1]
        raise LibraryError(f"找不到编号 #{idx}（当前共 {len(tracks)} 条）。")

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
        raise LibraryError(f"没找到匹配「{target}」的音轨，运行 `wnoise ls` 看看列表吧。")
    lines = [f"「{target}」匹配到多条，请用编号指定："]
    for t in matches:
        lines.append(f"  {t.index}. {t.name} ({t.filename})")
    raise LibraryError("\n".join(lines))
