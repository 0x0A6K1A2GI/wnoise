import re
import unittest
from pathlib import Path
from types import SimpleNamespace

from wnoise.library import Track
from wnoise.terminal import (
    PickerState,
    PlaybackView,
    display_width,
    render_picker,
    set_color_mode,
    truncate_display,
)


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


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class PickerStateTests(unittest.TestCase):
    def test_move_wraps_around(self):
        state = PickerState(3)
        state.move(-1)
        self.assertEqual(state.cursor, 2)
        state.move(1)
        self.assertEqual(state.cursor, 0)

    def test_toggle_and_chosen_preserve_library_order(self):
        state = PickerState(4, cursor=2)
        self.assertEqual(state.chosen(), [2])
        state.toggle()
        state.move(1)
        state.toggle()
        self.assertEqual(state.chosen(), [2, 3])
        state.toggle()
        state.toggle()
        state.toggle()
        self.assertEqual(state.chosen(), [2])

    def test_adjust_window_keeps_cursor_visible(self):
        state = PickerState(10, cursor=8)
        state.adjust_window(4)
        self.assertEqual(state.start, 5)
        state.cursor = 1
        state.adjust_window(4)
        self.assertEqual(state.start, 1)
        state.jump_to_edge(False)
        state.adjust_window(4)
        self.assertEqual(state.start, 0)


class PickerRenderTests(unittest.TestCase):
    def setUp(self):
        set_color_mode(False)
        self.tracks = make_tracks(6)
        self.lib = Path("/tmp/lib")

    def tearDown(self):
        set_color_mode(None)

    def test_lines_fit_width_and_show_selection(self):
        state = PickerState(len(self.tracks), cursor=1, selected={0, 3})
        lines = render_picker(self.tracks, self.lib, None, state, 80, 24)
        self.assertLessEqual(max(display_width(line) for line in lines), 80)
        text = "\n".join(lines)
        self.assertIn("▸", text)
        self.assertIn("●", text)
        self.assertIn("已选 2 首", text)
        self.assertIn("白噪音音轨 2", text)

    def test_scrolling_window_reports_range(self):
        state = PickerState(len(self.tracks), cursor=5)
        lines = render_picker(self.tracks, self.lib, None, state, 80, 13)
        text = "\n".join(lines)
        # 13 行高时可见 4 条，光标在第 6 条 → 显示 3–6。
        self.assertIn("3–6 / 6 首", text)
        self.assertNotIn("白噪音音轨 1", text)
        self.assertIn("白噪音音轨 6", text)

    def test_compact_layout_fits_narrow_terminal(self):
        lines = render_picker(self.tracks, self.lib, None, PickerState(len(self.tracks)), 40, 24)
        self.assertLessEqual(max(display_width(line) for line in lines), 40)
        self.assertNotIn("时长", "\n".join(lines))

    def test_styled_rows_keep_full_content_and_width(self):
        set_color_mode(True)
        state = PickerState(len(self.tracks), cursor=2, selected={0, 1})
        lines = render_picker(self.tracks, self.lib, self.tracks[0].filename, state, 100, 24)
        visible = [ANSI_RE.sub("", line) for line in lines]
        self.assertLessEqual(max(display_width(line) for line in visible), 100)
        text = "\n".join(visible)
        self.assertIn("白噪音音轨 1", text)
        self.assertIn("白噪音音轨 6", text)
        # 每行正文都必须以右边框收尾，且转义序列完整未被截断。
        for line, visible_line in zip(lines, visible):
            self.assertEqual(line.count("\x1b["), len(ANSI_RE.findall(line)), line)
            if visible_line.startswith("│"):
                self.assertTrue(visible_line.endswith("│"), visible_line)
        self.assertRegex(text, r"01:00\s+1\.0K\s+70%")


class PlaybackViewTests(unittest.TestCase):
    def make_layer(self, name, volume, *, paused=False, muted=False, fade=1.0):
        track = Track(1, "a.wav", Path("/tmp/a.wav"), name, 0, 60, volume)
        return SimpleNamespace(
            track=track, base_volume=volume, paused=paused, muted=muted, fade_scale=fade
        )

    def setUp(self):
        set_color_mode(False)

    def tearDown(self):
        set_color_mode(None)

    def test_single_track_status_line(self):
        layer = self.make_layer("雪夜小屋", 75, muted=True, fade=0.5)
        view = PlaybackView([layer], mix_mode=False, backend="C 混音播放器")
        lines = view.render(elapsed=125, remaining=2700, selected=0, width=79)
        self.assertLessEqual(max(display_width(line) for line in lines), 79)
        text = "\n".join(lines)
        self.assertIn("雪夜小屋", text)
        self.assertIn("75%", text)
        self.assertIn("定时 45:00", text)
        self.assertIn("已播 02:05", text)
        self.assertIn("已静音", text)
        self.assertIn("淡出 50%", text)

    def test_paused_mix_status_marks_selected_layer(self):
        layers = [
            self.make_layer("壁炉", 70),
            self.make_layer("暴风雪", 55, paused=True, muted=True),
        ]
        view = PlaybackView(layers, mix_mode=True, backend="mpv 无缝循环")
        lines = view.render(elapsed=42, remaining=None, selected=1, width=79)
        self.assertLessEqual(max(display_width(line) for line in lines), 79)
        self.assertIn("混音", lines[0])
        self.assertIn("2 层", lines[0])
        self.assertIn("▸ 2", lines[2])
        self.assertIn("已暂停", lines[2])
        self.assertIn("已静音", lines[2])

    def test_long_names_truncate_without_wrapping(self):
        layer = self.make_layer("非常非常非常非常非常非常长的白噪音名称", 80)
        view = PlaybackView([layer], mix_mode=False, backend="很长的后端名称示例")
        for width in (40, 60, 80):
            lines = view.render(elapsed=99999, remaining=None, selected=0, width=width)
            self.assertLessEqual(max(display_width(line) for line in lines), width)


class TextHelperTests(unittest.TestCase):
    def test_truncate_respects_wide_characters(self):
        self.assertEqual(truncate_display("雪夜", 4), "雪夜")
        self.assertEqual(truncate_display("雪夜风", 4), "雪…")


if __name__ == "__main__":
    unittest.main()
