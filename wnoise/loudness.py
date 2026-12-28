"""测量音轨的感知响度并计算固定的播放增益。"""

from __future__ import annotations

import json
import math
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from .library import Track
from .settings import audio_process_env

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


def _sample_input(path: Path, length: int, start: float | None = None) -> list[str]:
    args = ["-protocol_whitelist", "file"]
    if start is not None:
        args.extend(["-ss", f"{start:.3f}"])
    return [*args, "-t", str(length), "-i", str(path)]


def measure_gain(ffmpeg: str, track: Track) -> float | None:
    duration = track.duration or 0.0
    command = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info"]
    env = audio_process_env()
    deadline = time.monotonic() + ANALYSIS_TIMEOUT
    sample_budget = 3 * SAMPLE_SECONDS

    def run(args: list[str]) -> str:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, ANALYSIS_TIMEOUT)
        return subprocess.run(
            [*command, *args], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            errors="replace", timeout=remaining, check=True, env=env,
        ).stderr

    def read_gain(args: list[str]) -> float | None:
        stderr = run([*args, "-f", "null", "-"])
        # loudnorm 在标准错误的末尾输出 JSON，之后可能还有 FFmpeg 的日志。
        _, delimiter, tail = stderr.rpartition("\n{")
        if not delimiter:
            return None
        stats, _ = json.JSONDecoder().raw_decode("{" + tail)
        return gain_from_readings(float(stats["input_i"]), float(stats["input_tp"]))

    try:
        if duration <= sample_budget:
            return read_gain([
                *_sample_input(track.path, sample_budget), "-map", "0:a:0", "-af", LOUDNESS_FILTER,
            ])

        span = duration - SAMPLE_SECONDS
        starts = (0.0, span / 2, span * 0.9)
        try:
            with TemporaryDirectory(prefix="wnoise-analysis-") as directory:
                root = Path(directory)
                manifest = root / "samples.ffconcat"
                segments = [f"{index}.nut" for index in range(len(starts))]
                manifest.write_text("ffconcat version 1.0\n" + "".join(f"file {name}\n" for name in segments))
                # 逐段解码释放大文件索引。浮点 PCM 保留采样率、声道和超过满幅的峰值。
                for start, segment in zip(starts, segments):
                    run([
                        "-loglevel", "error", *_sample_input(track.path, SAMPLE_SECONDS, start),
                        "-map", "0:a:0", "-c:a", "pcm_f32le", str(root / segment),
                    ])
                gain = read_gain([
                    "-protocol_whitelist", "file", "-f", "concat", "-i", str(manifest),
                    "-map", "0:a:0", "-af", LOUDNESS_FILTER,
                ])
                if gain is not None:
                    return gain
        except (OSError, subprocess.CalledProcessError):
            pass

        # 临时采样不可用时，直接在滤镜里拼接采样。
        inputs = [arg for start in starts for arg in _sample_input(track.path, SAMPLE_SECONDS, start)]
        return read_gain([
            *inputs, "-filter_complex",
            f"[0:a:0][1:a:0][2:a:0]concat=n=3:v=0:a=1,{LOUDNESS_FILTER}[measured]",
            "-map", "[measured]",
        ])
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
