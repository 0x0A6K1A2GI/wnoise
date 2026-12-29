import signal
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from wnoise.library import Track
from wnoise.player import FallbackLayer, PlaybackError
from wnoise.session import LayerConfig, run_session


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
