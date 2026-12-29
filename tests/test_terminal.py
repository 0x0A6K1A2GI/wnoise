import io
import re
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from wnoise.browser import Browser
from wnoise.library import Track
from wnoise.player import FallbackLayer
from wnoise.terminal import (
    SGR_RE, InlinePanel, TerminalInput, configure, display_width, reflowed_rows,
    set_color_mode, truncate_display,
)
from wnoise.views import Playback, View


def make_tracks(count: int) -> list[Track]:
    return [
        Track(
            index=i + 1,
            filename=f"track{i}.wav",
            path=Path(f"/tmp/track{i}.wav"),
            name=f"白噪音音轨 {i + 1}",
            size=1024 * (i + 1),
            duration=60.0 * (i + 1),
            volume=70 + i % 30,
            tags=["雨声"] if i % 2 else [],
        )
        for i in range(count)
    ]


class BrowserTests(unittest.TestCase):
    def test_wrap_scroll_and_selection_in_library_order(self):
        browser = Browser(make_tracks(12))
        browser.navigate("UP")
        browser.navigate(" ")
        self.assertEqual(browser.window(3)[-1].index, 12)
        browser.navigate("j")
        self.assertEqual(browser.window(3)[0].index, 1)
        browser.navigate(" ")
        self.assertEqual([t.index for t in browser.chosen()], [1, 12])
        browser.navigate("c")
        self.assertEqual(browser.chosen(), [browser.current])

    def test_search_keeps_original_numbers_selection_and_position(self):
        browser = Browser(make_tracks(6), cursor=4)
        browser.navigate(" ")
        browser.navigate("/")
        browser.edit("PASTE:雨声q")
        self.assertIsNone(browser.current)
        browser.edit("\x7f")
        browser.edit("\r")
        self.assertEqual([t.index for t in browser.visible], [2, 4, 6])
        browser.navigate(" ")
        browser.navigate("ESC")
        self.assertEqual(browser.current.index, 5)
        self.assertEqual(browser.selected, {2, 5})
        browser.navigate("/")
        browser.edit("PASTE:TRACK3.WAV")
        self.assertEqual(browser.current.index, 4)

    def test_split_utf8_paste_and_adjacent_keys(self):
        term = TerminalInput()
        term.enabled, term._fd = True, 7
        data = "雪".encode()
        with patch("wnoise.terminal.select.select", return_value=([7], [], [])), \
                patch("wnoise.terminal.os.read", side_effect=[
                    data[:1], data[1:] + b"\x1b[B\x1b[200~q\n\x1b[201~j",
                ]):
            self.assertEqual([term.read_key(0) for _ in range(5)], [None, "雪", "DOWN", "PASTE:q ", "j"])


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.tracks = make_tracks(16)
        self.tracks[1].name = "冬季小屋雪夜" * 18 + "\n\x1b[2J"
        self.layers = [FallbackLayer(t, t.volume) for t in self.tracks]
        self.browser = Browser(self.tracks, cursor=1, selected={1, 4})
        self.mix = Playback(self.layers, "mpv", True, 14, 125, 125, 2700)
        self.single = Playback(self.layers[1:2], "C 混音播放器", False, 0, 125, 125, 2700)

    def tearDown(self):
        set_color_mode(None)
        configure()

    def test_frames_fit_and_keep_focus(self):
        for styled in (False, True):
            set_color_mode(styled)
            configure()
            for cols, rows in [(120, 28), (80, 24), (40, 10), (28, 6)]:
                view = View(cols, rows)
                for lines, expected in [
                    (view.library(self.browser, self.mix), ["已选 2 首", "冬季", "▸", "●"]),
                    (view.player(self.mix), ["▸ 15", "84%"]),
                    (view.player(self.single), ["冬季", "71%", "45:00"]),
                    (view.overlay("info", 0, self.tracks[1], self.single, False)[0], ["冬季"]),
                ]:
                    self.assertLess(len(lines), rows)
                    plain = [SGR_RE.sub("", line) for line in lines]
                    self.assertLess(max(map(display_width, plain)), cols)
                    text = "\n".join(plain)
                    self.assertNotIn("\x1b", text)
                    for fragment in expected:
                        self.assertIn(fragment, text)
                    self.assertEqual("\x1b" in "".join(lines), styled)

    def test_spectrum_reuses_progress_row_and_tracks_audible_layers(self):
        view = View(80, 24)
        plain = view.player(self.single)
        self.single.spectrum = self.mix.spectrum = bytes([0, 255] * 20)
        animated = view.player(self.single)
        self.assertEqual(len(plain), len(animated))
        bar = SGR_RE.sub("", next(line for line in animated if "●" in line))
        original = SGR_RE.sub("", next(line for line in plain if "●" in line))
        self.assertEqual(bar.index("●"), original.index("●"))
        self.assertIn("█", bar)
        self.single.layer.muted = True
        self.assertNotIn("█", "".join(view.player(self.single)))
        self.assertIn("█", "".join(view.player(self.mix)))
        self.mix.show_spectrum = False
        self.assertNotIn("█", "".join(view.player(self.mix)))

    def test_loop_position_and_playback_states(self):
        layer = self.single.layer
        layer.muted = layer.paused = True
        layer.fade_scale = 0.5
        view = View(80, 24)
        text = "\n".join(view.player(self.single))
        for fragment in ("已暂停", "已静音", "淡出 50%", "00:05 / 02:00", "已播 02:05"):
            self.assertIn(fragment, text)
        layer.track.duration = None
        self.single.backend = "ffplay 基础循环"
        text = "\n".join(view.player(self.single))
        self.assertIn("已播 02:05", text)
        self.assertNotIn("↑↓", text)
        self.assertNotIn("淡出", text)


class TextHelperTests(unittest.TestCase):
    def test_truncate_respects_wide_characters(self):
        self.assertEqual(truncate_display("雪夜", 4), "雪夜")
        self.assertEqual(truncate_display("雪夜风", 4), "雪…")

    def test_reflowed_rows_counts_soft_wrapped_and_styled_lines(self):
        self.assertEqual(reflowed_rows(["x" * 10, "abc", ""], 5), 4)
        self.assertEqual(reflowed_rows(["\x1b[1m" + "x" * 10 + "\x1b[0m"], 6), 2)
        self.assertEqual(reflowed_rows(["雪" * 3], 6), 1)
        self.assertEqual(reflowed_rows(["雪" * 4], 6), 2)

    def test_reflowed_rows_handles_wide_characters_at_odd_columns(self):
        # 21 个双宽字符在 21 列里每行只能放 10 个（剩 1 列放不下下一个），共占 3 行。
        self.assertEqual(reflowed_rows(["雪" * 21], 21), 3)
        self.assertEqual(reflowed_rows(["\x1b[1m" + "雪" * 21 + "\x1b[0m"], 21), 3)
        self.assertEqual(reflowed_rows(["雪" * 10], 21), 1)
        self.assertEqual(reflowed_rows(["雪" * 11], 21), 2)
        self.assertEqual(reflowed_rows(["a" + "雪" * 10], 21), 1)
        self.assertEqual(reflowed_rows(["a" + "雪" * 11], 21), 2)
        self.assertEqual(reflowed_rows(["雪" * 3], 5), 2)


class ResizeRedrawTests(unittest.TestCase):
    def test_changed_rows_only_and_narrowing(self):
        panel = InlinePanel()
        with redirect_stdout(io.StringIO()) as out:
            panel.draw(["雪" * 40, "旧"], 90, 24)
            out.seek(0)
            out.truncate()
            panel.draw(["雪" * 40, "新"], 100, 24)
            self.assertNotIn("雪", out.getvalue())
            self.assertIn("新", out.getvalue())
            with patch("wnoise.terminal._clear_block") as clear:
                panel.draw(["短"], 41, 24)
                clear.assert_called_once_with(out, 3)

    def test_exit_after_narrowing_restores_cursor_on_error(self):
        with redirect_stdout(io.StringIO()) as out, \
                patch("wnoise.terminal.terminal_size", return_value=(41, 20)), \
                patch("wnoise.terminal._clear_block") as clear:
            with self.assertRaises(RuntimeError), InlinePanel() as panel:
                panel.draw(["雪" * 41, "b", "c"], 120, 24)
                raise RuntimeError()
            clear.assert_called_once_with(out, 5)
            self.assertTrue(out.getvalue().endswith("\x1b[?25h"))
