"""播放会话、计时与键盘操作。"""

from __future__ import annotations

import os
import signal
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING

from .background import BackgroundPlayback
from .browser import Browser
from .library import Track, remember_track
from .native_player import NativeLayer, selected_native_player
from .player import FallbackLayer, LayerControls, PlaybackError
from .terminal import (
    STYLE, InlinePanel, TerminalInput, clean, configure, format_duration, supports_panel, terminal_size,
)
from .views import Playback, View

if TYPE_CHECKING:
    from concurrent.futures import Future, ThreadPoolExecutor

    from .mpris import MediaService
    from .native_mpris import NativeMediaService

FADE_SECONDS = 15.0
TIMER_EXTENSION_SECONDS = 15 * 60.0


@dataclass(frozen=True)
class LayerConfig:
    track: Track
    volume: int
    muted: bool = False


def describe_layers(player: Playback) -> str:
    return " + ".join(f"{clean(layer.track.name)}({layer.base_volume}%)" for layer in player.layers)


def start_media_service(warn: Callable[[str], None]) -> MediaService | NativeMediaService | None:
    # 禁用媒体控制时无需把 D-Bus 和 PyGObject 加载进播放进程。
    mode = os.environ.get("WHITENOISE_MPRIS")
    if sys.platform != "linux" or mode == "0":
        return None
    if mode == "native":
        from .native_mpris import NativeMediaService, find_native_mpris

        executable = find_native_mpris()
        if executable is None:
            warn("未找到 wnoise-mpris，可用 `make c-mpris` 编译。")
            return None
        native = NativeMediaService(executable)
        if native.start():
            return native
        warn("C 媒体服务未能在当前 D-Bus 会话注册。")
        return None

    from .mpris import MediaService

    service = MediaService()
    return service if service.start() else None


@contextmanager
def open_playback(
    configs: Sequence[LayerConfig],
    gains: Sequence[float],
    warn: Callable[[str], None],
    *,
    spectrum: bool,
) -> Iterator[tuple[Sequence[LayerControls], str, Callable[[], bool]]]:
    """启动播放后端并在会话结束时清理播放器进程。"""
    native = selected_native_player()
    if native is not None:
        native_layers = [
            NativeLayer(config.track, config.volume, index, native)
            for index, config in enumerate(configs)
        ]
        for layer, config in zip(native_layers, configs):
            layer.muted = config.muted
        # C 后端启动失败时，退出这个清理范围后再启动备用播放器。
        with ExitStack() as cleanup:
            cleanup.callback(native.stop)
            try:
                native.start(native_layers, gains, spectrum=spectrum)
            except (PlaybackError, OSError) as error:
                warn(f"切换备用播放器（{error}）")
            else:
                yield native_layers, "C 混音播放器", native.is_alive
                return

    fallback_layers = [FallbackLayer(config.track, config.volume) for config in configs]
    with ExitStack() as cleanup:
        for layer, gain, config in zip(fallback_layers, gains, configs):
            layer.muted = config.muted
            cleanup.callback(layer.stop)
            layer.start(gain_db=gain)
        backend = "mpv 无缝循环" if fallback_layers[0].use_mpv else "ffplay 基础循环"
        yield fallback_layers, backend, lambda: any(layer.is_alive() for layer in fallback_layers)


class Session:
    """播放器与界面分别管理生命周期。换页不关闭后端，也不重置定时。"""

    def __init__(self, tracks: list[Track], lib_dir: Path, normalize: bool,
                 timer: float | None, cursor: int):
        self.browser = Browser(tracks, cursor)
        self.lib_dir = lib_dir
        self.normalize = normalize
        self.timer = timer
        self.deadline: float | None = None
        self.fade_window = min(FADE_SECONDS, timer * 0.25) if timer and timer >= 5 else 0.0
        self.tick = time.monotonic()
        self.player: Playback | None = None
        self.audio = ExitStack()
        self.gains: list[float] = []
        self.media: MediaService | NativeMediaService | None = None
        self.track_number = 0
        self.last_position = 0
        self.panel: InlinePanel | None = None
        self.browsing = True
        self.overlay = ""
        self.scroll = 0
        self.notice = ""
        self.exit_reason = ""
        self.worker: ThreadPoolExecutor | None = None
        self.pending: list[Future[float | None]] = []
        self.request: list[LayerConfig] = []
        self.request_mix = False
        self.stepping = False

    def close(self) -> None:
        self.audio.close()
        if self.media:
            self.media.close()
        self.close_analysis_worker()

    def close_analysis_worker(self) -> None:
        if self.worker is not None:
            self.worker.shutdown(cancel_futures=True)
            self.worker = None

    def warn(self, text: str) -> None:
        if self.panel:
            self.notice = text
        else:
            print(clean(text), file=sys.stderr)

    def prepare(self, configs: list[LayerConfig], mix: bool, *, step: bool = False) -> None:
        self.request = configs
        self.request_mix = mix
        self.stepping = step
        # 测量期间旧播放器仍可处理定时和媒体键。只有主线程能切换播放进程。
        if self.normalize:
            from concurrent.futures import ThreadPoolExecutor

            from .loudness import LoudnessNormalizer

            if self.worker is None:
                self.worker = ThreadPoolExecutor(max_workers=1)
            normalizer = LoudnessNormalizer(self.lib_dir)
            self.pending = [self.worker.submit(normalizer.gain_for, c.track) for c in configs]
        else:
            self.start([0.0] * len(configs))

    def finish_analysis(self) -> None:
        if not self.pending or not self.pending[-1].done():
            return
        pending, self.pending = self.pending, []
        # 一批测量完成后释放线程。切歌需要测量时再启动。
        self.close_analysis_worker()
        try:
            gains = [future.result() for future in pending]
        except OSError as error:
            if not self.player:
                raise
            self.warn(f"无法读取音轨，保留原播放 · {error}")
            return
        for config, gain in zip(self.request, gains):
            if gain is None:
                self.warn(f"「{config.track.name}」未能分析响度，按原始响度播放。")
        self.start([gain or 0.0 for gain in gains])

    def open(self, configs: list[LayerConfig], gains: list[float], mix: bool) -> Playback:
        layers, backend, alive = self.audio.enter_context(
            open_playback(configs, gains, self.warn, spectrum=self.panel is not None)
        )
        self.alive = alive
        elapsed = self.player.elapsed if self.player else 0.0
        remaining = self.timer if self.deadline is None else max(0.0, self.deadline - time.monotonic())
        show_spectrum = self.player.show_spectrum if self.player else True
        return Playback(layers, backend, mix, 0, elapsed, 0.0, remaining, show_spectrum=show_spectrum)

    def start(self, gains: list[float]) -> None:
        old = self.player
        configs = self.request
        was_paused = old and old.paused
        backup = [LayerConfig(layer.track, layer.base_volume, layer.muted) for layer in old.layers] if old else []
        if old and not self.stepping:
            # 在分析结束时取最新的音量，媒体键在等待期间仍可能调节它。
            retained = {c.track.filename: c for c in backup}
            configs = [retained.get(c.track.filename, c) for c in configs]
        try:
            if old and self.stepping:
                old.layer.switch_track(configs[0].track, gain_db=gains[0])
                old.track_elapsed = 0.0
            else:
                self.audio.close()
                self.player = self.open(configs, gains, self.request_mix)
        except (PlaybackError, OSError) as error:
            if not old:
                raise
            self.audio.close()
            self.player = self.open(backup, self.gains, old.mix)
            self.player.selected = old.selected
            if was_paused:
                self.pause(True)
            self.warn(f"切换失败，已恢复原播放 · {error}")
            self.tick = time.monotonic()
            self.track_number += 1
            self.last_position = 0
            return

        p = self.player
        assert p is not None
        self.gains = gains
        self.tick = time.monotonic()
        self.track_number += 1
        self.last_position = 0
        if not old:
            if self.timer is not None:
                self.deadline = self.tick + self.timer
            self.media = start_media_service(self.warn)
        if not p.mix:
            remember_track(self.lib_dir, p.layer.track.filename)
            if self.stepping and not self.browsing and not self.browser.query:
                self.browser.cursor = p.layer.track.index - 1
        if not self.stepping:
            self.browsing = False
            self.browser.selected = {layer.track.index for layer in p.layers} if p.mix else set()
        if not self.panel and not old:
            timer_note = f"，定时 {format_duration(self.timer)}" if self.timer else ""
            kind = "混音" if p.mix else "循环"
            print(f"{kind}播放已启动（{p.backend}）：{describe_layers(p)}{timer_note}", flush=True)

    def apply_selection(self) -> None:
        chosen = self.browser.chosen()
        if not chosen:
            return
        p = self.player
        if p and sorted(layer.track.index for layer in p.layers) == [t.index for t in chosen]:
            self.browsing = False
            return
        self.prepare([LayerConfig(t, t.volume) for t in chosen], len(chosen) > 1)

    def update_clock(self) -> None:
        p = self.player
        if not p:
            return
        now = time.monotonic()
        if not p.paused:
            p.elapsed += now - self.tick
            p.track_elapsed += now - self.tick
        self.tick = now
        if self.deadline is not None:
            p.remaining = max(0.0, self.deadline - now)
            if not p.remaining:
                self.exit_reason = "定时已到，已停止播放"
                return
            # 暂停只冻结播放位置。重新追加定时后必须撤销此前的淡出。
            scale = min(1.0, p.remaining / self.fade_window) if self.fade_window else 1.0
            for layer in p.layers:
                if not p.basic and layer.fade_scale != scale:
                    layer.set_fade(scale)
        if not self.alive():
            self.exit_reason = "播放器已退出"

    def pause(self, target: bool) -> None:
        if self.player and not self.player.basic:
            for layer in self.player.layers:
                if layer.paused != target:
                    layer.toggle_pause()

    def step(self, delta: int) -> None:
        p = self.player
        if p and not p.mix and not self.pending:
            tracks = self.browser.tracks
            track = tracks[(p.layer.track.index - 1 + delta) % len(tracks)]
            self.prepare([LayerConfig(track, track.volume)], False, step=True)

    def poll_media(self) -> None:
        if not self.media or not self.player:
            return
        from .media_state import PlayerState, now_playing, playback_position_us

        for command in self.media.poll():
            p = self.player
            name = command[0]
            if name in ("stop", "quit"):
                self.exit_reason = "媒体控制已停止"
                return
            if name in ("next", "previous"):
                self.step(1 if name == "next" else -1)
            elif name in ("playpause", "play", "pause"):
                self.pause(not p.paused if name == "playpause" else name == "pause")
            elif name == "volume" and not p.basic:
                p.layer.set_volume(float(command[1]) * 100)

        p = self.player
        info = now_playing(p.layers, self.track_number)
        position = playback_position_us(p.track_elapsed, info.length_us)
        if info.length_us and position < self.last_position:
            self.media.notify_seeked(position)
        self.last_position = position
        can_step = not p.mix and len(self.browser.tracks) > 1
        self.media.update(PlayerState(
            info=info, playback_status="Paused" if p.paused else "Playing",
            volume=p.layer.base_volume / 100, position_us=position,
            can_next=can_step, can_previous=can_step,
        ))

    def draw(self) -> None:
        if not self.panel:
            return
        cols, rows = terminal_size()
        view = View(cols, rows)
        p = self.player
        if p and isinstance(p.layer, NativeLayer):
            frame = p.layer.native_player.read_spectrum()
            if frame:
                p.spectrum = frame
        message = self.notice
        if self.pending:
            index = next((i for i, task in enumerate(self.pending) if not task.done()), len(self.pending) - 1)
            message = f"正在分析响度 {index + 1}/{len(self.pending)} · {self.request[index].track.name}"
        if self.overlay:
            track = self.browser.current if self.browsing or not p else p.layer.track
            lines, self.scroll = view.overlay(self.overlay, self.scroll, track, p, self.browsing)
        elif self.pending and not p:
            lines = view.frame([view.heading("准备播放"), view.line(message, STYLE.muted)])
        elif self.browsing:
            lines = view.library(self.browser, p, message)
        else:
            assert p is not None
            lines = view.player(p, message)
        self.panel.draw(lines, cols, rows)

    def handle_key(self, key: str) -> None:
        self.notice = ""
        if key == "\x04":
            self.exit_reason = "已退出播放"
            return
        if self.browsing and self.browser.editing:
            self.browser.edit(key)
            return
        if len(key) == 1:
            key = key.lower()
        if key == "q":
            self.exit_reason = "已退出播放"
        elif self.pending:
            return
        elif self.overlay:
            if key in ("ESC", "?", "i"):
                self.overlay = ""
            elif key in ("UP", "k", "DOWN", "j"):
                self.scroll += 1 if key in ("DOWN", "j") else -1
        elif key in ("?", "i"):
            if key == "i" and self.browsing and not self.browser.current:
                return
            self.overlay = "help" if key == "?" else "info"
            self.scroll = 0
        elif self.browsing:
            if key in ("\r", "\n"):
                self.apply_selection()
            elif key == "\t" and self.player:
                self.browsing = False
            elif key == "ESC" and not self.browser.query:
                if self.player:
                    self.browsing = False
                else:
                    self.exit_reason = "已取消"
            else:
                self.browser.navigate(key)
        elif key == "ESC":
            self.browsing = True
        else:
            self.control(key)

    def control(self, key: str) -> None:
        p = self.player
        assert p is not None
        if key in (" ", "p"):
            self.pause(not p.paused)
        elif key in ("+", "=", "UP", "-", "_", "DOWN") and not p.basic:
            p.layer.nudge_volume(5 if key in ("+", "=", "UP") else -5)
        elif key == "m" and not p.basic:
            p.layer.toggle_mute()
        elif key == "v" and p.spectrum:
            p.show_spectrum = not p.show_spectrum
        elif key == "t":
            self.deadline = (self.deadline or time.monotonic()) + TIMER_EXTENSION_SECONDS
            self.fade_window = FADE_SECONDS
        elif len(key) == 1 and key in "123456789":
            index = int(key) - 1
            if p.mix and index < len(p.layers):
                p.selected = index
            elif not p.mix and index < len(self.browser.tracks):
                self.step(index + 1 - p.layer.track.index)
        elif p.mix and key in ("LEFT", "RIGHT"):
            p.selected = (p.selected + (1 if key == "RIGHT" else -1)) % len(p.layers)
        elif not p.mix and key in ("n", "RIGHT", "b", "LEFT"):
            self.step(1 if key in ("n", "RIGHT") else -1)


def run_session(
    configs: Sequence[LayerConfig],
    tracks: list[Track],
    lib_dir: Path,
    timer_seconds: float | None,
    *,
    mix_mode: bool,
    normalize: bool = True,
    cursor: int = 0,
    background: BackgroundPlayback | None = None,
) -> int:
    if configs:
        cursor = configs[0].track.index - 1
    session = Session(tracks, lib_dir, normalize, timer_seconds, cursor)

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        session.exit_reason = "已停止"

    with ExitStack() as cleanup:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(signum, request_stop)
            cleanup.callback(signal.signal, signum, previous)
        configure()
        term = TerminalInput()
        if background is None and supports_panel():
            cleanup.enter_context(term)
        if term.enabled:
            session.panel = cleanup.enter_context(InlinePanel())
        elif not configs:
            from .output import print_library
            print_library(tracks, lib_dir, tracks[cursor].filename)
            return 0
        cleanup.callback(session.close)
        if configs:
            session.prepare(list(configs), mix_mode)
        while not session.exit_reason:
            session.update_clock()
            if session.exit_reason:
                break
            session.finish_analysis()
            session.poll_media()
            if session.exit_reason:
                break
            if background:
                status = "正在准备后台播放"
                if player := session.player:
                    state = "后台已暂停" if player.paused else "后台播放中"
                    timer = f"，{player.timer}" if player.timer else ""
                    status = f"{state}（{player.backend}）：{describe_layers(player)}{timer}"
                    background.report(0, status)
                if background.poll(status):
                    session.exit_reason = "后台播放已停止"
                    break
            session.draw()
            # 仅播放页有动态频谱时提高刷新率，其余界面保留低频轮询。
            animate = not session.browsing and not session.overlay and session.player and session.player.visualizing
            key = term.read_key(0.05 if session.pending or animate else 0.25)
            if key and session.panel:
                session.handle_key(key)

    if session.player:
        elapsed = format_duration(session.player.elapsed)
        if session.panel:
            print(STYLE.accent("■ ") + STYLE.strong(session.exit_reason)
                  + STYLE.muted(f"  ·  本次播放 {elapsed}"), flush=True)
        else:
            print(f"{session.exit_reason}（本次播放 {elapsed}）", flush=True)
    return 0
