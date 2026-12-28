"""测量音轨的感知响度并计算固定的播放增益。"""

from __future__ import annotations

import json
import math
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from .library import Track

TARGET_LUFS = -20.0
PEAK_LIMIT_DB = -2.0
MAX_BOOST_DB = 18.0
SAMPLE_SECONDS = 15
ANALYSIS_TIMEOUT = 10
CACHE_FILENAME = ".wnoise-loudness.sqlite3"
CACHE_VERSION = 1
LOUDNESS_FILTER = "loudnorm=dual_mono=true:print_format=json"


def gain_from_readings(loudness: float, true_peak: float) -> float:
    # 静音或未达到响度门限的片段不放大。
    if not (math.isfinite(loudness) and math.isfinite(true_peak)) or loudness <= -70.0:
        return 0.0
    return round(min(TARGET_LUFS - loudness, PEAK_LIMIT_DB - true_peak, MAX_BOOST_DB), 2)


def measure_gain(ffmpeg: str, track: Track) -> float | None:
    duration = track.duration or 0.0
    command = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info"]
    # 长录音分开采样起始、中段和后段，并在同一次 EBU R128 分析中计算综合响度。
    sample_budget = 3 * SAMPLE_SECONDS
    if duration > sample_budget:
        span = duration - SAMPLE_SECONDS
        for start in (0.0, span / 2, span * 0.9):
            command.extend([
                "-protocol_whitelist", "file", "-ss", f"{start:.3f}",
                "-t", str(SAMPLE_SECONDS), "-i", str(track.path),
            ])
        command.extend([
            "-filter_complex",
            f"[0:a:0][1:a:0][2:a:0]concat=n=3:v=0:a=1,{LOUDNESS_FILTER}[measured]",
            "-map", "[measured]",
        ])
    else:
        command.extend([
            "-protocol_whitelist", "file", "-t", str(sample_budget), "-i", str(track.path),
            "-map", "0:a:0", "-af", LOUDNESS_FILTER,
        ])
    command.extend(["-f", "null", "-"])

    try:
        result = subprocess.run(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            errors="replace", timeout=ANALYSIS_TIMEOUT, check=True,
        )
        # loudnorm 在标准错误的末尾输出 JSON，之后可能还有 FFmpeg 的日志。
        _, delimiter, tail = result.stderr.rpartition("\n{")
        if not delimiter:
            return None
        stats, _ = json.JSONDecoder().raw_decode("{" + tail)
        return gain_from_readings(float(stats["input_i"]), float(stats["input_tp"]))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return None


class LoudnessNormalizer:
    def __init__(self, library_dir: Path):
        self.cache_path = library_dir / CACHE_FILENAME
        self.ffmpeg = shutil.which("ffmpeg")

    def gain_for(self, track: Track) -> float | None:
        stat = track.path.stat()
        stamp = f"{CACHE_VERSION}:{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"
        if self.cache_path.is_file():
            try:
                with closing(sqlite3.connect(self.cache_path, timeout=0.2)) as cache:
                    row = cache.execute(
                        "SELECT gain FROM loudness WHERE filename = ? AND stamp = ?",
                        (track.filename, stamp),
                    ).fetchone()
                if row is not None:
                    return row[0]
            except sqlite3.Error:
                pass  # 缓存异常时仍可重新测量。

        if not self.ffmpeg:
            return None
        gain = measure_gain(self.ffmpeg, track)
        if gain is not None:
            self._store_gain(track.filename, stamp, gain)
        return gain

    def _store_gain(self, filename: str, stamp: str, gain: float) -> None:
        try:
            with closing(sqlite3.connect(self.cache_path, timeout=0.2)) as cache, cache:
                cache.execute(
                    "CREATE TABLE IF NOT EXISTS loudness (filename TEXT PRIMARY KEY, stamp TEXT, gain REAL)"
                )
                cache.execute("INSERT OR REPLACE INTO loudness VALUES (?, ?, ?)", (filename, stamp, gain))
        except sqlite3.Error:
            pass  # 音库不可写或缓存被占用时，仍使用本次测量值播放。
