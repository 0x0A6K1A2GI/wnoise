import signal
import unittest
from pathlib import Path
from unittest.mock import Mock

from wnoise.player import PlaybackError, PlaybackLayer
from wnoise.session import run_session


class PlaybackSessionTests(unittest.TestCase):
    def test_partial_startup_stops_layers_and_restores_signals(self):
        started = Mock(spec=PlaybackLayer)
        failed = Mock(spec=PlaybackLayer)
        failed.start.side_effect = PlaybackError("mpv 启动失败")
        old_sigint = signal.getsignal(signal.SIGINT)
        old_sigterm = signal.getsignal(signal.SIGTERM)

        with self.assertRaises(PlaybackError):
            run_session([started, failed], [], Path.cwd(), None, mix_mode=True, normalize=False)

        started.start.assert_called_once_with(gain_db=0.0)
        started.stop.assert_called_once_with()
        failed.stop.assert_called_once_with()
        self.assertEqual(signal.getsignal(signal.SIGINT), old_sigint)
        self.assertEqual(signal.getsignal(signal.SIGTERM), old_sigterm)
