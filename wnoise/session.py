"""播放会话、计时与键盘操作。"""

from __future__ import annotations

import signal
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType

from .library import Track, remember_track
from .loudness import LoudnessNormalizer
from .mpris import PlayerState, now_playing, playback_position_us, start_media_service
from .native_player import NativeLayer, selected_native_player
from .player import FallbackLayer, LayerControls, PlaybackError
from .terminal import STYLE, PlaybackView, TerminalInput, configure, format_duration

FADE_SECONDS = 15.0
TIMER_EXTENSION_SECONDS = 15 * 60.0


@dataclass(frozen=True)
class LayerConfig:
    track: Track
    volume: int


@contextmanager
def open_playback(
    configs: Sequence[LayerConfig],
    gains: Sequence[float],
) -> Iterator[tuple[Sequence[LayerControls], str, Callable[[], bool]]]:
    """启动播放后端并在会话结束时清理播放器进程。"""
    native = selected_native_player()
    if native is not None:
        native_layers = [
            NativeLayer(config.track, config.volume, index, native)
            for index, config in enumerate(configs)
        ]
        # C 后端启动失败时，退出这个清理范围后再启动备用播放器。
        with ExitStack() as cleanup:
            cleanup.callback(native.stop)
            try:
                native.start(native_layers, gains)
            except (PlaybackError, OSError) as error:
                print(f"切换备用播放器（{error}）", file=sys.stderr)
            else:
                yield native_layers, "C 混音播放器", native.is_alive
                return

    fallback_layers = [FallbackLayer(config.track, config.volume) for config in configs]
    with ExitStack() as cleanup:
        for layer, gain in zip(fallback_layers, gains):
            cleanup.callback(layer.stop)
            layer.start(gain_db=gain)
        backend = "mpv 无缝循环" if fallback_layers[0].use_mpv else "ffplay 基础循环"
        yield fallback_layers, backend, lambda: any(layer.is_alive() for layer in fallback_layers)


def run_session(
    configs: Sequence[LayerConfig],
    tracks: list[Track],
    lib_dir: Path,
    timer_seconds: float | None,
    *,
    mix_mode: bool,
    normalize: bool = True,
) -> int:
    stop_flag = False
    normalizer = LoudnessNormalizer(lib_dir) if normalize else None

    def track_gain(track: Track) -> float:
        if normalizer is None:
            return 0.0
        gain = normalizer.gain_for(track)
        if gain is None:
            print(f"「{track.name}」未能分析响度，按原始响度播放。", file=sys.stderr)
            return 0.0
        return gain

    # 所有混音层先完成分析，再开始播放和计时。
    gains = [track_gain(config.track) for config in configs]

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stop_flag
        stop_flag = True

    selected = 0
    is_tty = sys.stdout.isatty()
    elapsed_playback = 0.0
    fade_window = 0.0
    if timer_seconds is not None and timer_seconds >= 5.0:
        fade_window = min(FADE_SECONDS, timer_seconds * 0.25)
    track_number = 1
    track_origin = 0.0
    last_media_position = 0

    def switch_track(layer: LayerControls, track: Track) -> None:
        nonlocal track_number, track_origin, last_media_position
        layer.switch_track(track, gain_db=track_gain(track))
        remember_track(lib_dir, track.filename)
        track_number += 1
        track_origin = elapsed_playback
        last_media_position = 0

    exit_reason = "已停止"
    with ExitStack() as cleanup:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handler = signal.signal(signum, request_stop)
            cleanup.callback(signal.signal, signum, previous_handler)
        layers, backend, is_alive = cleanup.enter_context(open_playback(configs, gains))
        if not mix_mode:
            remember_track(lib_dir, layers[0].track.filename)
        media = start_media_service()
        if media is not None:
            cleanup.callback(media.close)

        def step_track(offset: int) -> None:
            current = layers[0].track.index - 1
            switch_track(layers[0], tracks[(current + offset) % len(tracks)])

        def set_paused(paused: bool | None) -> None:
            # paused 为 None 时切换：混音模式整体反向切换，单轨模式切换当前层。
            if mix_mode:
                target = not all(layer.paused for layer in layers) if paused is None else paused
                for layer in layers:
                    if layer.paused != target:
                        layer.toggle_pause()
            elif paused is None or layers[0].paused != paused:
                layers[0].toggle_pause()

        def publish_media_state() -> None:
            nonlocal last_media_position
            if media is None:
                return
            length_us = 0
            if not mix_mode and layers[0].track.duration and layers[0].track.duration > 0:
                length_us = int(round(layers[0].track.duration * 1_000_000))
            position_us = playback_position_us(elapsed_playback - track_origin, length_us)
            if length_us and position_us < last_media_position:
                media.notify_seeked(position_us)
            last_media_position = position_us
            all_paused = all(layer.paused for layer in layers)
            media.update(
                PlayerState(
                    info=now_playing(layers, track_number),
                    playback_status="Paused" if all_paused else "Playing",
                    volume=layers[selected].base_volume / 100.0,
                    position_us=position_us,
                    can_next=not mix_mode and len(tracks) > 1,
                    can_previous=not mix_mode and len(tracks) > 1,
                )
            )

        def apply_media_command(command: tuple) -> bool:
            """执行一条媒体接口命令，返回是否结束会话。"""
            nonlocal exit_reason
            name = command[0]
            if name == "playpause":
                set_paused(None)
            elif name == "play":
                set_paused(False)
            elif name == "pause":
                set_paused(True)
            elif name in ("stop", "quit"):
                exit_reason = "媒体控制已停止"
                return True
            elif name == "next" and not mix_mode:
                step_track(1)
            elif name == "previous" and not mix_mode:
                step_track(-1)
            elif name == "volume" and len(command) > 1:
                layers[selected].set_volume(float(command[1]) * 100)
            return False

        last_tick = time.monotonic()
        # 暂停只影响播放时长，定时仍按单调时钟倒计时。
        timer_deadline = last_tick + timer_seconds if timer_seconds is not None else None

        view = PlaybackView(layers, mix_mode=mix_mode, backend=backend) if is_tty else None
        if not is_tty:
            names = " + ".join(f"{layer.track.name}({layer.base_volume}%)" for layer in layers)
            timer_note = f"，定时 {format_duration(timer_seconds)}" if timer_seconds else ""
            kind = "混音" if mix_mode else "循环"
            print(f"{kind}播放已启动（{backend}）：{names}{timer_note}", flush=True)

        try:
            with TerminalInput() as term:
                while not stop_flag:
                    now = time.monotonic()
                    if not all(layer.paused for layer in layers):
                        elapsed_playback += now - last_tick
                    last_tick = now

                    remaining: float | None = None
                    if timer_deadline is not None:
                        remaining = max(0.0, timer_deadline - now)
                        if remaining <= 0.0:
                            exit_reason = "定时已到，已优雅停播"
                            break
                        if fade_window > 0.0 and remaining <= fade_window:
                            scale = remaining / fade_window
                            for layer in layers:
                                layer.set_fade(scale)
                        else:
                            for layer in layers:
                                if layer.fade_scale != 1.0:
                                    layer.set_fade(1.0)

                    if not is_alive():
                        exit_reason = "播放器已退出"
                        break

                    if media is not None:
                        stop_requested = False
                        for command in media.poll():
                            if apply_media_command(command):
                                stop_requested = True
                                break
                        if stop_requested:
                            break
                        publish_media_state()

                    if view is not None:
                        view.draw(elapsed=elapsed_playback, remaining=remaining, selected=selected)
                    key = term.read_key(0.25)
                    if not key:
                        continue

                    if key in ("q", "Q"):
                        exit_reason = "已退出播放"
                        break
                    if key in (" ", "p", "P"):
                        set_paused(None)
                    elif key in ("+", "=", "UP"):
                        layers[selected].nudge_volume(5)
                    elif key in ("-", "_", "DOWN"):
                        layers[selected].nudge_volume(-5)
                    elif key in ("m", "M"):
                        layers[selected].toggle_mute()
                    elif key in ("t", "T"):
                        if timer_deadline is None:
                            timer_deadline = time.monotonic()
                        timer_deadline += TIMER_EXTENSION_SECONDS
                        fade_window = FADE_SECONDS
                    elif key.isdigit() and key != "0":
                        num = int(key)
                        if mix_mode:
                            if 1 <= num <= len(layers):
                                selected = num - 1
                        elif 1 <= num <= len(tracks):
                            switch_track(layers[0], tracks[num - 1])
                    elif not mix_mode and key in ("n", "N", "RIGHT", "b", "B", "LEFT"):
                        step_track(1 if key in ("n", "N", "RIGHT") else -1)
        finally:
            if view is not None:
                view.close()
    if is_tty:
        configure(sys.stdout)
        print(
            STYLE.good("■ ") + STYLE.strong(exit_reason)
            + STYLE.muted(f"  ·  本次播放 {format_duration(elapsed_playback)}"),
            flush=True,
        )
    else:
        print(f"{exit_reason}（本次播放 {format_duration(elapsed_playback)}）", flush=True)
    return 0
