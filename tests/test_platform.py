import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wnoise import native_player, settings
from wnoise.native_player import NativePlayer, selected_native_player
from wnoise.player import MPV_SOCKET_PATH_MAX, mpv_socket_dir


class DefaultLibraryDirTests(unittest.TestCase):
    def test_env_override_wins(self):
        with patch.dict(os.environ, {"WHITENOISE_DIR": "/data/noise"}):
            self.assertEqual(settings.default_library_dir(), Path("/data/noise"))

    def test_installed_macos_uses_application_support(self):
        with (
            patch.dict(os.environ, {"WHITENOISE_DIR": ""}),
            patch.object(settings, "__file__", "/opt/homebrew/lib/python3.12/site-packages/wnoise/settings.py"),
            patch.object(settings.sys, "platform", "darwin"),
            patch.object(Path, "home", return_value=Path("/Users/tester")),
        ):
            self.assertEqual(
                settings.default_library_dir(),
                Path("/Users/tester/Library/Application Support/wnoise"),
            )

    def test_installed_linux_uses_local_share(self):
        with (
            patch.dict(os.environ, {"WHITENOISE_DIR": ""}),
            patch.object(settings, "__file__", "/usr/lib/python3.12/site-packages/wnoise/settings.py"),
            patch.object(settings.sys, "platform", "linux"),
            patch.object(Path, "home", return_value=Path("/home/tester")),
        ):
            self.assertEqual(
                settings.default_library_dir(),
                Path("/home/tester/.local/share/wnoise"),
            )


class MpvSocketDirTests(unittest.TestCase):
    def test_short_tempdir_used_directly(self):
        with tempfile.TemporaryDirectory() as base:
            with patch.object(tempfile, "tempdir", base):
                directory = mpv_socket_dir()
                try:
                    self.assertEqual(Path(directory.name).parent, Path(base))
                finally:
                    directory.cleanup()

    @unittest.skipUnless(Path("/tmp").is_dir() and os.access("/tmp", os.W_OK), "需要可写的 /tmp")
    def test_long_tempdir_falls_back_to_tmp(self):
        with tempfile.TemporaryDirectory() as base:
            deep = Path(base) / ("x" * 60) / ("y" * 30)
            deep.mkdir(parents=True)
            with patch.object(tempfile, "tempdir", str(deep)):
                directory = mpv_socket_dir()
                try:
                    self.assertEqual(Path(directory.name).parent, Path("/tmp"))
                    self.assertLessEqual(
                        len(os.fsencode(str(Path(directory.name) / "mpv.sock"))),
                        MPV_SOCKET_PATH_MAX,
                    )
                finally:
                    directory.cleanup()


class NativePlayerSelectionTests(unittest.TestCase):
    def select(self, platform, output="", supported=True):
        with (
            patch.dict(os.environ, {"WHITENOISE_PLAYER": "", "WHITENOISE_AO": output}),
            patch.object(native_player.sys, "platform", platform),
            patch.object(native_player.shutil, "which", return_value="/usr/local/bin/wnoise-player"),
            patch.object(native_player, "helper_protocol_supported", return_value=supported),
        ):
            return selected_native_player()

    def test_darwin_prefers_coreaudio(self):
        player = self.select("darwin")
        self.assertIsInstance(player, NativePlayer)
        self.assertEqual(player.output, "coreaudio")

    def test_linux_prefers_pulse(self):
        player = self.select("linux")
        self.assertIsInstance(player, NativePlayer)
        self.assertEqual(player.output, "pulse")

    def test_old_helper_without_protocol_is_skipped(self):
        self.assertIsNone(self.select("linux", supported=False))

    def test_incompatible_built_helper_falls_back_to_path_candidate(self):
        def which(name):
            return "/repo/build/wnoise-player" if str(name).endswith("build/wnoise-player") else "/usr/bin/wnoise-player"

        with (
            patch.dict(os.environ, {"WHITENOISE_PLAYER": "", "WHITENOISE_AO": ""}),
            patch.object(native_player.sys, "platform", "linux"),
            patch.object(native_player.shutil, "which", side_effect=which),
            patch.object(
                native_player,
                "helper_protocol_supported",
                side_effect=lambda path: path == "/usr/bin/wnoise-player",
            ),
        ):
            player = selected_native_player()
        self.assertIsInstance(player, NativePlayer)
        self.assertEqual(player.executable, "/usr/bin/wnoise-player")

    def test_compatible_built_helper_is_preferred_over_path(self):
        def which(name):
            return "/repo/build/wnoise-player" if str(name).endswith("build/wnoise-player") else "/usr/bin/wnoise-player"

        with (
            patch.dict(os.environ, {"WHITENOISE_PLAYER": "", "WHITENOISE_AO": ""}),
            patch.object(native_player.sys, "platform", "linux"),
            patch.object(native_player.shutil, "which", side_effect=which),
            patch.object(native_player, "helper_protocol_supported", return_value=True),
        ):
            player = selected_native_player()
        self.assertEqual(player.executable, "/repo/build/wnoise-player")

    def test_all_incompatible_helpers_fall_back_to_mpv(self):
        with (
            patch.dict(os.environ, {"WHITENOISE_PLAYER": "", "WHITENOISE_AO": ""}),
            patch.object(native_player.sys, "platform", "linux"),
            patch.object(native_player.shutil, "which", return_value="/usr/bin/wnoise-player"),
            patch.object(native_player, "helper_protocol_supported", return_value=False),
        ):
            self.assertIsNone(selected_native_player())

    def test_protocol_probe_rejects_binaries_that_do_not_answer(self):
        self.assertFalse(native_player.helper_protocol_supported("/nonexistent/wnoise-player"))
        self.assertFalse(native_player.helper_protocol_supported(sys.executable))

    def test_other_output_driver_is_left_to_mpv(self):
        self.assertIsNone(self.select("darwin", "pulse"))
        self.assertIsNone(self.select("linux", "coreaudio"))
        self.assertIsNone(self.select("win32"))


if __name__ == "__main__":
    unittest.main()
