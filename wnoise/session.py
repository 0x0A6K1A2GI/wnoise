"""播放会话、计时与键盘操作。"""

from __future__ import annotations

import shutil
import signal
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from types import FrameType

from .library import Track, remember_track
from .loudness import LoudnessNormalizer
from .native_player import NativeLayer, selected_native_player
from .player import PlaybackError, PlaybackLayer
from .terminal import TerminalInput, display_width, format_duration, truncate_display, vol_bar

FADE_SECONDS = 15.0


def run_session(
    playback_layers: list[PlaybackLayer],
    tracks: list[Track],
    lib_dir: Path,
    timer_seconds: float | None,
    *,
    mix_mode: bool,
    normalize: bool = True,
) -> int:
    stop_flag = False
    normalizer = LoudnessNormalizer(lib_dir) if normalize else None
    layers: list[PlaybackLayer] | list[NativeLayer] = playback_layers

    def track_gain(track: Track) -> float:
        if normalizer is None:
            return 0.0
        gain = normalizer.gain_for(track)
        if gain is None:
            print(f"「{track.name}」未能分析响度，按原始响度播放。", file=sys.stderr)
            return 0.0
        return gain

    # 所有混音层先完成分析，再开始播放和计时。
    gains = [track_gain(layer.track) for layer in playback_layers] if normalizer else [0.0] * len(playback_layers)

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stop_flag
        stop_flag = True

    selected = 0
    is_tty = sys.stdout.isatty()
    elapsed_active = 0.0
    fade_window = 0.0
    if timer_seconds is not None and timer_seconds >= 5.0:
        fade_window = min(FADE_SECONDS, timer_seconds * 0.25)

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

    def switch_track(track: Track) -> None:
        layers[0].switch_track(track, gain_db=track_gain(track))
        remember_track(lib_dir, track.filename)

    exit_reason = "已停止"
    with ExitStack() as cleanup:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handler = signal.signal(signum, request_stop)
            cleanup.callback(signal.signal, signum, previous_handler)
        native = selected_native_player()
        if native is not None:
            native_layers = [NativeLayer(layer, index, native) for index, layer in enumerate(playback_layers)]
            # C 后端启动失败时，先回收进程和控制连接，再打开备用播放器。
            with ExitStack() as attempt:
                attempt.callback(native.stop)
                try:
                    native.start(native_layers, gains)
                except (PlaybackError, OSError) as error:
                    print(f"切换备用播放器（{error}）", file=sys.stderr)
                    native = None
                else:
                    cleanup.callback(attempt.pop_all().close)
                    layers = native_layers

        if native is None:
            for layer, gain in zip(playback_layers, gains):
                cleanup.callback(layer.stop)
                layer.start(gain_db=gain)
            backend = "mpv 无缝循环" if playback_layers[0].use_mpv else "ffplay 基础循环"
        else:
            backend = "C 混音播放器"
        if not mix_mode:
            remember_track(lib_dir, layers[0].track.filename)

        start_time = last_tick = time.monotonic()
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
                        switch_track(tracks[num - 1])
                elif not mix_mode and key in ("n", "N", "RIGHT", "b", "B", "LEFT"):
                    offset = 1 if key in ("n", "N", "RIGHT") else -1
                    current = layers[0].track.index - 1
                    switch_track(tracks[(current + offset) % len(tracks)])
    if is_tty:
        sys.stdout.write("\n")
    print(f"{exit_reason}（本次播放 {format_duration(elapsed_active)}）", flush=True)
    return 0
