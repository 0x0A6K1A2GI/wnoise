"""两个 MPRIS 后端共用的播放状态。"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote_from_bytes

if TYPE_CHECKING:
    from .player import LayerControls

MAX_VOLUME = 1.5


@dataclass(frozen=True)
class TrackInfo:
    title: str
    artists: tuple[str, ...]
    album: str
    url: str | None
    length_us: int
    track_number: int

    @property
    def track_id(self) -> str:
        return f"/org/wnoise/track/{self.track_number}"


@dataclass(frozen=True)
class PlayerState:
    info: TrackInfo
    playback_status: str = "Playing"
    volume: float = 0.8
    position_us: int = 0
    can_next: bool = False
    can_previous: bool = False


def now_playing(layers: Sequence[LayerControls], track_number: int) -> TrackInfo:
    if len(layers) == 1:
        track = layers[0].track
        length_us = int(round(track.duration * 1_000_000)) if track.duration and track.duration > 0 else 0
        # MPRIS 只在 Linux 使用。直接编码绝对路径，避免 Python 3.14 的 as_uri 加载 HTTP/TLS。
        url = "file://" + quote_from_bytes(os.fsencode(track.path.resolve()))
        return TrackInfo(
            title=track.name, artists=("wnoise",), album=" · ".join(track.tags),
            url=url, length_us=length_us, track_number=track_number,
        )
    return TrackInfo(
        title=" + ".join(layer.track.name for layer in layers), artists=("wnoise",),
        album="混音", url=None, length_us=0, track_number=track_number,
    )


def playback_position_us(played_seconds: float, length_us: int) -> int:
    """播放位置（微秒）；已知时长时按循环取模。"""
    played_us = max(0, int(played_seconds * 1_000_000))
    return played_us % length_us if length_us > 0 else played_us


def clamp_volume(volume: float) -> float:
    return round(max(0.0, min(MAX_VOLUME, float(volume))), 3)
