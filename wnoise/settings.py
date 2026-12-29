"""默认音库路径和音量设置。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

MIN_VOL = 0
MAX_VOL = 150
DEFAULT_VOL = 80


def default_library_dir() -> Path:
    override = os.environ.get("WHITENOISE_DIR")
    if override:
        return Path(override).expanduser()
    # 通过旧软链接运行工作区源码时，继续使用 Assets/audio。
    source_dir = Path(__file__).resolve().parents[1]
    if source_dir.parts[-3:] == ("Assets", "tools", "whitenoise"):
        return source_dir.parent.parent / "audio"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "wnoise"
    return Path.home() / ".local" / "share" / "wnoise"


def clamp_vol(vol: int | float) -> int:
    return max(MIN_VOL, min(MAX_VOL, int(round(vol))))


def audio_process_env() -> dict[str, str]:
    env = os.environ.copy()
    if sys.platform == "linux":
        # 避免 glibc 在大文件解复用后提高回收门槛，让子进程释放闲置的堆页。
        env.setdefault("MALLOC_TRIM_THRESHOLD_", "131072")
    return env
