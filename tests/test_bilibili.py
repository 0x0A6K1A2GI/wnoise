import io
import json
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from wnoise import bilibili
from wnoise.bilibili import (
    AudioStream,
    BilibiliError,
    Video,
    VideoPage,
    choose_audio_stream,
    clean_title,
    download_audio,
    get_video,
    parse_duration,
    parse_video_target,
    safe_stem,
    search_videos,
)
from wnoise.cli import main
from wnoise.library import load_meta


class FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200, headers: dict[str, str] | None = None):
        self._buffer = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, size: int = -1) -> bytes:
        return self._buffer.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class BilibiliHelperTests(unittest.TestCase):
    def test_clean_title_strips_html_and_unescapes(self):
        self.assertEqual(clean_title('【助眠<em class="keyword">白噪音</em>】森林 &amp; 雨声'), "【助眠白噪音】森林 & 雨声")

    def test_parse_duration(self):
        self.assertEqual(parse_duration("45:28"), 2728)
        self.assertEqual(parse_duration("1:02:03"), 3723)
        self.assertEqual(parse_duration(2728), 2728)
        self.assertIsNone(parse_duration("abc"))
        self.assertIsNone(parse_duration(True))

    def test_parse_video_target(self):
        self.assertEqual(parse_video_target("https://www.bilibili.com/video/BV1hmWw6HEiK/?spm_id=1"), {"bvid": "BV1hmWw6HEiK"})
        self.assertEqual(parse_video_target("BV1hmWw6HEiK"), {"bvid": "BV1hmWw6HEiK"})
        self.assertEqual(parse_video_target("av12345"), {"aid": 12345})
        self.assertEqual(parse_video_target("https://www.bilibili.com/video/av170001"), {"aid": 170001})
        self.assertEqual(parse_video_target("aid=170001"), {"aid": 170001})
        self.assertIsNone(parse_video_target("白噪音 雨声"))

    def test_safe_stem_sanitizes_and_limits_utf8_bytes(self):
        stem = safe_stem(' a/b:c? "冬夜" ', "BV1hmWw6HEiK")
        self.assertEqual(stem, "a b c 冬夜 [BV1hmWw6HEiK]")
        long_stem = safe_stem("长" * 200, "BV1hmWw6HEiK")
        self.assertTrue(long_stem.endswith(" [BV1hmWw6HEiK]"))
        self.assertLessEqual(len(long_stem.encode("utf-8")), 200)
        self.assertEqual(safe_stem("...", "BV1hmWw6HEiK"), "BV1hmWw6HEiK")

    def test_cookie_globs_cover_macos_firefox(self):
        self.assertIn(
            "~/Library/Application Support/Firefox/Profiles/*/cookies.sqlite",
            bilibili.COOKIE_GLOBS,
        )

    def test_choose_audio_stream_prefers_highest_bitrate_aac(self):
        stream = choose_audio_stream({
            "dash": {
                "audio": [
                    {"id": 30216, "baseUrl": "https://a/low.m4a", "bandwidth": 65553, "mimeType": "audio/mp4", "codecs": "mp4a.40.2"},
                    {"id": 30280, "baseUrl": "https://a/high.m4a", "backupUrl": ["https://b/high.m4a"], "bandwidth": 192000, "mimeType": "audio/mp4", "codecs": "mp4a.40.2"},
                    {"id": 30250, "base_url": "https://a/dolby.m4s", "bandwidth": 448000, "mime_type": "audio/mp4", "codecs": "ec-3"},
                ],
                "flac": {"audio": {"baseUrl": "https://a/flac.m4a", "bandwidth": 999000, "mimeType": "audio/flac"}},
            }
        })
        self.assertEqual(stream.url, "https://a/high.m4a")
        self.assertEqual(stream.backup_urls, ("https://b/high.m4a",))
        self.assertEqual(stream.extension, ".m4a")

    def test_choose_audio_stream_falls_back_to_flac_and_errors_when_empty(self):
        stream = choose_audio_stream({"dash": {"audio": [], "flac": {"audio": {"baseUrl": "https://a/flac.m4a", "mimeType": "audio/flac"}}}})
        self.assertEqual(stream.extension, ".flac")
        with self.assertRaises(BilibiliError):
            choose_audio_stream({"dash": {"audio": []}})

    def test_search_videos_parses_results(self):
        payload = {
            "result": [
                {
                    "bvid": "BV1hmWw6HEiK",
                    "title": '世界公认<em class="keyword">白噪音</em>雨声',
                    "author": "985睡务局",
                    "duration": "45:28",
                    "tag": "助眠,白噪音",
                },
                {"bvid": "", "title": "缺少 BV 号"},
            ]
        }
        with patch("wnoise.bilibili._get_json", return_value=payload) as get_json:
            videos = search_videos("白噪音", limit=5, page=2)
        get_json.assert_called_once()
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0].bvid, "BV1hmWw6HEiK")
        self.assertEqual(videos[0].title, "世界公认白噪音雨声")
        self.assertEqual(videos[0].duration, 2728)
        self.assertEqual(videos[0].tags, ("助眠", "白噪音"))

    def test_get_video_returns_pages(self):
        data = {
            "bvid": "BV1hmWw6HEiK",
            "title": "雨声",
            "duration": 2728,
            "owner": {"name": "985睡务局"},
            "pages": [{"cid": 42676784212, "duration": 2728, "part": "雨声 P1"}],
        }
        with patch("wnoise.bilibili._get_json", return_value=data):
            video, pages = get_video(bvid="BV1hmWw6HEiK")
        self.assertEqual(video.title, "雨声")
        self.assertEqual(video.author, "985睡务局")
        self.assertEqual(pages, [VideoPage(cid=42676784212, duration=2728, title="雨声 P1")])
        with patch("wnoise.bilibili._get_json", return_value={"bvid": "BV1hmWw6HEiK", "pages": []}):
            with self.assertRaises(BilibiliError):
                get_video(bvid="BV1hmWw6HEiK")


class BilibiliDownloadTests(unittest.TestCase):
    def test_download_audio_writes_file_and_reports_progress(self):
        stream = AudioStream("https://cdn/a.m4a", (), 100, "audio/mp4", "mp4a.40.2")
        progress = []
        responses = [FakeResponse(b"0123456789", headers={"Content-Length": "10"})]

        def fake_urlopen(request, timeout=0):
            return responses.pop(0)

        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                size = download_audio(stream, dest, progress=lambda done, total: progress.append((done, total)))
            self.assertEqual(size, 10)
            self.assertEqual(dest.read_bytes(), b"0123456789")
            self.assertFalse((Path(directory) / "a.m4a.part").exists())
        self.assertEqual(progress[0], (0, 10))
        self.assertEqual(progress[-1], (10, 10))

    def test_download_audio_resumes_partial_file_with_range(self):
        stream = AudioStream("https://cdn/a.m4a", (), 100, "audio/mp4", "mp4a.40.2")
        captured = []

        def fake_urlopen(request, timeout=0):
            captured.append(request)
            return FakeResponse(b"56789", status=206, headers={"Content-Range": "bytes 5-9/10"})

        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            (Path(directory) / "a.m4a.part").write_bytes(b"01234")
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                download_audio(stream, dest)
            self.assertEqual(dest.read_bytes(), b"0123456789")
        self.assertEqual(captured[0].get_header("Range"), "bytes=5-")
        self.assertEqual(captured[0].get_header("Referer"), "https://www.bilibili.com/")

    def test_download_audio_uses_backup_url_after_failure(self):
        stream = AudioStream("https://cdn/primary.m4a", ("https://cdn/backup.m4a",), 100, "audio/mp4", "mp4a.40.2")
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request.full_url)
            if "primary" in request.full_url:
                raise urllib.error.URLError("connection reset")
            return FakeResponse(b"data", headers={"Content-Length": "4"})

        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                download_audio(stream, dest)
            self.assertEqual(dest.read_bytes(), b"data")
        self.assertEqual(calls, ["https://cdn/primary.m4a", "https://cdn/backup.m4a"])

    def test_download_audio_raises_on_truncated_body(self):
        stream = AudioStream("https://cdn/a.m4a", (), 100, "audio/mp4", "mp4a.40.2")
        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            with patch("urllib.request.urlopen", return_value=FakeResponse(b"short", headers={"Content-Length": "10"})):
                with self.assertRaises(BilibiliError):
                    download_audio(stream, dest)
            self.assertFalse(dest.exists())


class BilibiliCliTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.lib_dir = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def test_search_prints_results(self):
        videos = [Video("BV1hmWw6HEiK", "世界公认白噪音雨声", "985睡务局", 2728, ("助眠",))]
        stdout = io.StringIO()
        with patch("wnoise.cli.load_cookies", return_value={}), \
                patch("wnoise.cli.search_videos", return_value=videos) as search, \
                redirect_stdout(stdout):
            result = main(["bili", "search", "白噪音", "-l", "3", "--dir", str(self.lib_dir)])
        self.assertEqual(result, 0)
        search.assert_called_once_with("白噪音", limit=3, page=1, cookies={})
        output = stdout.getvalue()
        self.assertIn("BV1hmWw6HEiK", output)
        self.assertIn("世界公认白噪音雨声", output)
        self.assertIn("45:28", output)

    def test_add_by_keyword_downloads_and_registers_metadata(self):
        candidate = Video("BV1hmWw6HEiK", "搜索标题", "UP", 2728)
        video = Video("BV1hmWw6HEiK", "世界公认白噪音雨声", "985睡务局", 2728)
        stream = AudioStream("https://cdn/a.m4a", (), 80000, "audio/mp4", "mp4a.40.2")
        pages = [VideoPage(42676784212, 2728, "P1")]

        def fake_download(stream_, dest, *, progress=None, cookies=None):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"fake-audio")
            return len(b"fake-audio")

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("wnoise.cli.load_cookies", return_value={}), \
                patch("wnoise.cli.search_videos", return_value=[candidate]) as search, \
                patch("wnoise.cli.get_video", return_value=(video, pages)), \
                patch("wnoise.cli.get_audio_stream", return_value=stream), \
                patch("wnoise.cli.download_audio", side_effect=fake_download) as download, \
                patch("wnoise.cli.get_video_tags", return_value=("白噪音", "助眠", "雨声")), \
                patch("wnoise.cli.probe_audio", return_value=(True, 2728.0)), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            result = main([
                "bili", "add", "白噪音 雨声", "--dir", str(self.lib_dir),
                "--volume", "70", "--tag", "自定义,助眠",
            ])
        self.assertEqual(result, 0, stderr.getvalue())
        search.assert_called_once_with("白噪音 雨声", limit=1, page=1, cookies={})
        download.assert_called_once()
        expected = self.lib_dir / "世界公认白噪音雨声 [BV1hmWw6HEiK].m4a"
        self.assertTrue(expected.is_file())
        meta = load_meta(self.lib_dir)
        entry = meta["tracks"][expected.name]
        self.assertEqual(entry["name"], "世界公认白噪音雨声")
        self.assertEqual(entry["volume"], 70)
        self.assertEqual(entry["tags"], ["自定义", "助眠", "白噪音", "雨声"])
        self.assertEqual(entry["bvid"], "BV1hmWw6HEiK")
        self.assertEqual(entry["source"], "bilibili")
        self.assertEqual(entry["duration"], 2728.0)
        self.assertIn("已加入音库", stdout.getvalue())

        # 再次添加同一视频时跳过下载。
        stdout = io.StringIO()
        with patch("wnoise.cli.load_cookies", return_value={}), \
                patch("wnoise.cli.get_video", return_value=(video, pages)), \
                patch("wnoise.cli.download_audio") as download_again, \
                redirect_stdout(stdout):
            result = main(["bili", "add", "BV1hmWw6HEiK", "--dir", str(self.lib_dir)])
        self.assertEqual(result, 0)
        download_again.assert_not_called()
        self.assertIn("已在音库中，跳过", stdout.getvalue())

    def test_add_rejects_missing_part_and_reports_errors(self):
        video = Video("BV1hmWw6HEiK", "单P视频", "UP", 60)
        stderr = io.StringIO()
        with patch("wnoise.cli.load_cookies", return_value={}), \
                patch("wnoise.cli.get_video", return_value=(video, [VideoPage(1, 60, "P1")])), \
                redirect_stderr(stderr):
            result = main(["bili", "add", "BV1hmWw6HEiK", "--part", "2", "--dir", str(self.lib_dir)])
        self.assertEqual(result, 1)
        self.assertIn("只有 1 个分P", stderr.getvalue())

        with patch("wnoise.cli.load_cookies", return_value={}), \
                patch("wnoise.cli.search_videos", return_value=[]), \
                redirect_stderr(stderr):
            result = main(["bili", "add", "不存在的关键词", "--dir", str(self.lib_dir)])
        self.assertEqual(result, 1)


if __name__ == "__main__":
    unittest.main()
