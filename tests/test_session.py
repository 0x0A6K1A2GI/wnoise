import signal
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from wnoise.library import Track
from wnoise.player import FallbackLayer, PlaybackError
from wnoise.session import LayerConfig, Session, run_session
from wnoise.terminal import InlinePanel


class PlaybackSessionTests(unittest.TestCase):
    @patch("wnoise.session.start_media_service", return_value=None)
    @patch("wnoise.session.selected_native_player", return_value=None)
    def test_partial_startup_stops_layers_and_restores_signals(self, _select_native, _media):
        track = Track(1, "test.wav", Path("test.wav"), "test", 0)
        configs = [LayerConfig(track, 80), LayerConfig(track, 60)]
        started = Mock(spec=FallbackLayer)
        failed = Mock(spec=FallbackLayer)
        failed.start.side_effect = PlaybackError("mpv 启动失败")
        old_sigint = signal.getsignal(signal.SIGINT)
        old_sigterm = signal.getsignal(signal.SIGTERM)

        with patch("wnoise.session.FallbackLayer", side_effect=[started, failed]):
            with self.assertRaises(PlaybackError):
                run_session(configs, [track], Path.cwd(), None, mix_mode=True, normalize=False)

        started.start.assert_called_once_with(gain_db=0.0)
        started.stop.assert_called_once_with()
        failed.stop.assert_called_once_with()
        self.assertEqual(signal.getsignal(signal.SIGINT), old_sigint)
        self.assertEqual(signal.getsignal(signal.SIGTERM), old_sigterm)

    @patch("wnoise.session.start_media_service", return_value=None)
    @patch("wnoise.session.selected_native_player")
    def test_failed_native_start_is_cleaned_up_before_mpv(self, select_native, _media):
        native = select_native.return_value
        native.start.side_effect = PlaybackError("C 播放器无法打开音频输出")
        track = Track(1, "test.wav", Path("test.wav"), "test", 0)
        layer = Mock(spec=FallbackLayer, track=track, base_volume=80, paused=False, use_mpv=True)
        # 确保备用播放器启动时，C 后端已经释放资源。
        layer.start.side_effect = lambda **_: native.stop.assert_called_once_with()
        stdout, stderr = StringIO(), StringIO()

        with patch("wnoise.session.FallbackLayer", return_value=layer):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = run_session([LayerConfig(track, 80)], [track], Path.cwd(), 0, mix_mode=True, normalize=False)

        self.assertEqual(result, 0)
        layer.start.assert_called_once_with(gain_db=0.0)
        layer.stop.assert_called_once_with()
        self.assertIn("mpv 无缝循环", stdout.getvalue())


class InteractiveSessionTests(unittest.TestCase):
    def setUp(self):
        self.tracks = [Track(i, str(i), Path(str(i)), f"雨声 {i}", 0) for i in range(1, 12)]
        self.session = Session(self.tracks, Path.cwd(), False, 1800, 0)
        self.session.panel = InlinePanel()
        for name in ("selected_native_player", "start_media_service", "remember_track"):
            mock = patch("wnoise.session." + name, return_value=None)
            mock.start()
            self.addCleanup(mock.stop)
        start = patch.object(FallbackLayer, "start")
        self.started = start.start()
        self.addCleanup(start.stop)
        self.addCleanup(self.session.close)
        self.session.prepare([LayerConfig(t, 65) for t in self.tracks[:2]], True)

    def test_draft_and_replacement_preserve_live_layer_and_timer(self):
        session = self.session
        original = session.player
        deadline = session.deadline
        for key in ("UP", "m", "ESC", "\r"):
            session.handle_key(key)
        self.assertIs(session.player, original)
        for key in ("ESC", "2", " ", "3", " ", "\t", "ESC"):
            session.handle_key(key)
        self.assertIs(session.player, original)
        self.assertEqual(session.browser.selected, {1, 3})
        session.handle_key("\r")
        first, second = session.player.layers
        self.assertEqual((first.track.index, first.base_volume, first.muted), (1, 70, True))
        self.assertEqual((second.track.index, second.base_volume), (3, self.tracks[2].volume))
        self.assertEqual(session.deadline, deadline)
        session.handle_key("T")
        self.assertEqual(session.deadline, deadline + 900)
        session.handle_key("t")
        self.assertEqual(session.deadline, deadline + 1800)

    def test_media_and_countdown_while_browsing(self):
        session = self.session
        session.handle_key("ESC")
        session.media = Mock()
        session.media.poll.return_value = [("volume", 0.45)]
        session.poll_media()
        self.assertEqual(session.player.layer.base_volume, 45)
        session.alive = lambda: True
        with patch("wnoise.session.time.monotonic", return_value=session.deadline - 6):
            session.update_clock()
        self.assertAlmostEqual(session.player.layer.fade_scale, 0.4)
        with patch("wnoise.session.time.monotonic", return_value=session.deadline):
            session.update_clock()
        self.assertIn("定时已到", session.exit_reason)

    def test_recover_failed_replacement_and_select_beyond_nine(self):
        session = self.session
        session.handle_key("ESC")
        session.handle_key(" ")
        self.started.side_effect = [PlaybackError("无法打开"), None, None]
        session.handle_key("\r")
        self.assertIn("恢复", session.notice)
        self.assertEqual([layer.track.index for layer in session.player.layers], [1, 2])
        self.started.side_effect = None
        session.browser.selected = set(range(1, 12))
        session.handle_key("\r")
        session.handle_key("LEFT")
        self.assertEqual(session.player.selected, 10)
