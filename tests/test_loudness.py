import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from wnoise.library import Track
from wnoise.loudness import LoudnessNormalizer, gain_from_readings


class LoudnessTests(unittest.TestCase):
    def test_gain_moves_toward_target_with_peak_and_boost_limits(self):
        self.assertEqual(gain_from_readings(-30, -20), 10)
        self.assertEqual(gain_from_readings(-10, -1), -10)
        self.assertEqual(gain_from_readings(-30, -5), 3)
        self.assertEqual(gain_from_readings(-50, -40), 18)
        self.assertEqual(gain_from_readings(float("-inf"), float("-inf")), 0)

    def test_cache_reuses_measurement_until_audio_changes(self):
        with TemporaryDirectory() as directory:
            library = Path(directory)
            path = library / "audio.wav"
            path.write_bytes(b"original")
            track = Track(1, path.name, path, path.stem, path.stat().st_size)

            with patch("wnoise.loudness.shutil.which", return_value="ffmpeg"), patch(
                "wnoise.loudness.measure_gain", side_effect=[5.0, -1.0]
            ) as measure:
                self.assertEqual(LoudnessNormalizer(library).gain_for(track), 5.0)
                self.assertEqual(LoudnessNormalizer(library).gain_for(track), 5.0)
                measure.assert_called_once_with("ffmpeg", track)

                path.write_bytes(b"replacement audio")
                self.assertEqual(LoudnessNormalizer(library).gain_for(track), -1.0)
