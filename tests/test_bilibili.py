import io
import json
import os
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


def request_header(request, name: str):
    return next((value for key, value in request.headers.items() if key.lower() == name.lower()), None)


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
        self.assertEqual(safe_stem("雨声", "BV1hmWw6HEiK", part=2), "雨声 P2 [BV1hmWw6HEiK]")
        self.assertEqual(safe_stem("...", "BV1hmWw6HEiK", part=2), "P2 [BV1hmWw6HEiK]")
        self.assertEqual(
            safe_stem("雨声", "BV1hmWw6HEiK", part=2, cid=42676784212),
            "雨声 P2 [BV1hmWw6HEiK_42676784212]",
        )
        self.assertEqual(
            safe_stem("...", "BV1hmWw6HEiK", part=2, cid=42676784212),
            "P2 [BV1hmWw6HEiK_42676784212]",
        )
        long_part = safe_stem("长" * 200, "BV1hmWw6HEiK", part=2, cid=42676784212)
        self.assertTrue(long_part.endswith(" P2 [BV1hmWw6HEiK_42676784212]"))
        self.assertLessEqual(len(long_part.encode("utf-8")), 200)

    def test_cookie_globs_cover_macos_firefox(self):
        self.assertIn(
            "~/Library/Application Support/Firefox/Profiles/*/cookies.sqlite",
            bilibili.COOKIE_GLOBS,
        )

    def test_headers_send_cookies_only_to_bilibili_api_domains(self):
        cookies = {"SESSDATA": "secret"}
        api = bilibili._headers("https://api.bilibili.com/x/web-interface/view", cookies)
        self.assertEqual(api.get("Cookie"), "SESSDATA=secret")
        for url in (
            "https://upos-sz-mirrorcos.bilivideo.com/audio.m4a",
            "https://bilibili.com.evil.example/audio.m4a",
            "https://api.bilibili.com.evil.example/x",
            "http://api.bilibili.com/x",
        ):
            with self.subTest(url=url):
                self.assertNotIn("Cookie", bilibili._headers(url, cookies))

    def test_redirects_away_from_bilibili_drop_cookies(self):
        handler = bilibili._CookieSafeRedirectHandler()
        request = urllib.request.Request("https://api.bilibili.com/x", headers={"Cookie": "SESSDATA=secret"})
        redirected = handler.redirect_request(
            request, None, 302, "Found", {"location": "https://cdn.example/a"}, "https://cdn.example/a"
        )
        self.assertNotIn("Cookie", redirected.headers)
        same_domain = handler.redirect_request(
            request, None, 302, "Found", {"location": "https://api.bilibili.com/y"}, "https://api.bilibili.com/y"
        )
        self.assertEqual(same_domain.headers.get("Cookie"), "SESSDATA=secret")

    def test_load_cookies_requires_explicit_opt_in(self):
        with patch.dict(os.environ, {}, clear=True), patch("wnoise.bilibili.glob.glob") as glob:
            self.assertEqual(bilibili.load_cookies(), {})
        glob.assert_not_called()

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
            return FakeResponse(
                b"56789",
                status=206,
                headers={"Content-Range": "bytes 5-9/10", "ETag": '"v1"'},
            )

        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            (Path(directory) / "a.m4a.part").write_bytes(b"01234")
            (Path(directory) / "a.m4a.part.json").write_text(
                json.dumps({"etag": '"v1"', "last_modified": None, "total": 10}), encoding="utf-8"
            )
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                download_audio(stream, dest)
            self.assertEqual(dest.read_bytes(), b"0123456789")
            self.assertFalse((Path(directory) / "a.m4a.part.json").exists())
        self.assertEqual(captured[0].get_header("Range"), "bytes=5-")
        self.assertEqual(request_header(captured[0], "If-Range"), '"v1"')
        self.assertEqual(captured[0].get_header("Referer"), "https://www.bilibili.com/")
        self.assertIsNone(captured[0].get_header("Cookie"))

    def test_download_audio_discards_part_without_resource_validator(self):
        stream = AudioStream("https://cdn/a.m4a", (), 100, "audio/mp4", "mp4a.40.2")
        captured = []

        def fake_urlopen(request, timeout=0):
            captured.append(request)
            return FakeResponse(b"abcdefghij", headers={"Content-Length": "10", "ETag": '"v2"'})

        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            (Path(directory) / "a.m4a.part").write_bytes(b"01234")
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                download_audio(stream, dest)
            self.assertEqual(dest.read_bytes(), b"abcdefghij")
        self.assertEqual(len(captured), 1)
        self.assertIsNone(captured[0].get_header("Range"))
        self.assertIsNone(captured[0].get_header("If-Range"))

    def test_download_audio_restarts_when_resource_version_changes(self):
        stream = AudioStream("https://cdn/a.m4a", (), 100, "audio/mp4", "mp4a.40.2")
        captured = []

        def fake_urlopen(request, timeout=0):
            captured.append(request)
            if request.get_header("Range"):
                # 忽略 If-Range 的服务端返回了新版本的后半段，不能拼进旧前缀。
                return FakeResponse(
                    b"56789", status=206, headers={"Content-Range": "bytes 5-9/10", "ETag": '"v2"'}
                )
            return FakeResponse(b"abcdefghij", headers={"Content-Length": "10", "ETag": '"v2"'})

        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            (Path(directory) / "a.m4a.part").write_bytes(b"01234")
            (Path(directory) / "a.m4a.part.json").write_text(
                json.dumps({"etag": '"v1"', "last_modified": None, "total": 10}), encoding="utf-8"
            )
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                download_audio(stream, dest)
            self.assertEqual(dest.read_bytes(), b"abcdefghij")
        self.assertEqual(len(captured), 2)
        self.assertEqual(request_header(captured[0], "If-Range"), '"v1"')
        self.assertIsNone(captured[1].get_header("Range"))

    def test_download_audio_keeps_version_metadata_and_resumes_after_truncation(self):
        stream = AudioStream("https://cdn/a.m4a", (), 100, "audio/mp4", "mp4a.40.2")
        captured = []

        def fake_urlopen(request, timeout=0):
            captured.append(request)
            if request.get_header("Range"):
                return FakeResponse(
                    b"56789",
                    status=206,
                    headers={"Content-Range": "bytes 5-9/10", "ETag": '"v1"'},
                )
            return FakeResponse(b"01234", headers={"Content-Length": "10", "ETag": '"v1"'})

        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            part = Path(directory) / "a.m4a.part"
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                with self.assertRaises(BilibiliError):
                    download_audio(stream, dest)
                meta = json.loads((Path(directory) / "a.m4a.part.json").read_text(encoding="utf-8"))
                self.assertEqual(meta["etag"], '"v1"')
                self.assertEqual(part.read_bytes(), b"01234")
                download_audio(stream, dest)
            self.assertEqual(dest.read_bytes(), b"0123456789")
            self.assertFalse((Path(directory) / "a.m4a.part.json").exists())
        self.assertEqual(captured[1].get_header("Range"), "bytes=5-")
        self.assertEqual(request_header(captured[1], "If-Range"), '"v1"')

    def test_download_416_with_matching_total_accepts_complete_part(self):
        stream = AudioStream("https://cdn/a.m4a", (), 100, "audio/mp4", "mp4a.40.2")
        captured = []

        def fake_urlopen(request, timeout=0):
            captured.append(request)
            raise urllib.error.HTTPError(
                request.full_url,
                416,
                "Range Not Satisfiable",
                {"Content-Range": "bytes */10", "ETag": '"v1"'},
                None,
            )

        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            (Path(directory) / "a.m4a.part").write_bytes(b"0123456789")
            (Path(directory) / "a.m4a.part.json").write_text(
                json.dumps({"etag": '"v1"', "last_modified": None, "total": 10}), encoding="utf-8"
            )
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                size = download_audio(stream, dest)
            self.assertEqual(size, 10)
            self.assertEqual(dest.read_bytes(), b"0123456789")
            self.assertFalse((Path(directory) / "a.m4a.part").exists())
            self.assertFalse((Path(directory) / "a.m4a.part.json").exists())
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].get_header("Range"), "bytes=10-")

    def test_download_416_with_stale_part_restarts_from_scratch(self):
        stream = AudioStream("https://cdn/a.m4a", (), 100, "audio/mp4", "mp4a.40.2")
        captured = []

        def fake_urlopen(request, timeout=0):
            captured.append(request)
            if request.get_header("Range"):
                raise urllib.error.HTTPError(
                    request.full_url,
                    416,
                    "Range Not Satisfiable",
                    {"Content-Range": "bytes */10", "ETag": '"v2"'},
                    None,
                )
            return FakeResponse(b"0123456789", headers={"Content-Length": "10", "ETag": '"v2"'})

        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            (Path(directory) / "a.m4a.part").write_bytes(b"stale")
            (Path(directory) / "a.m4a.part.json").write_text(
                json.dumps({"etag": '"v1"', "last_modified": None, "total": 10}), encoding="utf-8"
            )
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                download_audio(stream, dest)
            self.assertEqual(dest.read_bytes(), b"0123456789")
        self.assertEqual(len(captured), 2)
        self.assertEqual(request_header(captured[0], "If-Range"), '"v1"')
        self.assertIsNone(captured[1].get_header("Range"))

    def test_download_416_without_total_never_promotes_stale_part(self):
        stream = AudioStream("https://cdn/a.m4a", (), 100, "audio/mp4", "mp4a.40.2")

        def fake_urlopen(request, timeout=0):
            raise urllib.error.HTTPError(request.full_url, 416, "Range Not Satisfiable", {}, None)

        with TemporaryDirectory() as directory:
            dest = Path(directory) / "a.m4a"
            (Path(directory) / "a.m4a.part").write_bytes(b"stale")
            (Path(directory) / "a.m4a.part.json").write_text(
                json.dumps({"etag": '"v1"', "last_modified": None, "total": 10}), encoding="utf-8"
            )
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                with self.assertRaises(BilibiliError):
                    download_audio(stream, dest)
            self.assertFalse(dest.exists())
            self.assertFalse((Path(directory) / "a.m4a.part").exists())
            self.assertFalse((Path(directory) / "a.m4a.part.json").exists())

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
        with patch("wnoise.bilibili.load_cookies", return_value={}), \
                patch("wnoise.bilibili.search_videos", return_value=videos) as search, \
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

        def fake_download(stream_, dest, *, progress=None):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"fake-audio")
            return len(b"fake-audio")

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("wnoise.bilibili.load_cookies", return_value={}), \
                patch("wnoise.bilibili.search_videos", return_value=[candidate]) as search, \
                patch("wnoise.bilibili.get_video", return_value=(video, pages)), \
                patch("wnoise.bilibili.get_audio_stream", return_value=stream), \
                patch("wnoise.bilibili.download_audio", side_effect=fake_download) as download, \
                patch("wnoise.bilibili.get_video_tags", return_value=("白噪音", "助眠", "雨声")), \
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
        self.assertEqual(entry["cid"], 42676784212)
        self.assertEqual(entry["source"], "bilibili")
        self.assertEqual(entry["duration"], 2728.0)
        self.assertNotIn("cookies", download.call_args.kwargs)
        self.assertIn("已加入音库", stdout.getvalue())

        # 再次添加同一视频时跳过下载。
        stdout = io.StringIO()
        with patch("wnoise.bilibili.load_cookies", return_value={}), \
                patch("wnoise.bilibili.get_video", return_value=(video, pages)) as get_details, \
                patch("wnoise.bilibili.download_audio") as download_again, \
                redirect_stdout(stdout):
            result = main(["bili", "add", "BV1hmWw6HEiK", "--dir", str(self.lib_dir)])
        self.assertEqual(result, 0)
        get_details.assert_called_once_with(bvid="BV1hmWw6HEiK", cookies={})
        download_again.assert_not_called()
        self.assertIn("已在音库中，跳过", stdout.getvalue())

    def test_multi_part_video_keeps_each_part(self):
        video = Video("BV1hmWw6HEiK", "多P白噪音", "UP", 180)
        pages = [VideoPage(101, 60, "P1"), VideoPage(202, 120, "P2")]
        stream = AudioStream("https://cdn/a.m4a", (), 80000, "audio/mp4", "mp4a.40.2")

        def fake_download(stream_, dest, *, progress=None):
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = f"audio:{dest.name}".encode("utf-8")
            dest.write_bytes(data)
            return len(data)

        def run(extra_args, pages=pages):
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch("wnoise.bilibili.load_cookies", return_value={}), \
                    patch("wnoise.bilibili.get_video", return_value=(video, pages)), \
                    patch("wnoise.bilibili.get_audio_stream", return_value=stream) as get_stream, \
                    patch("wnoise.bilibili.download_audio", side_effect=fake_download) as download, \
                    patch("wnoise.bilibili.get_video_tags", return_value=()), \
                    patch("wnoise.cli.probe_audio", return_value=(True, 60.0)), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                result = main(["bili", "add", "BV1hmWw6HEiK", "--dir", str(self.lib_dir), *extra_args])
            return result, stdout.getvalue(), stderr.getvalue(), get_stream, download

        result, _, err, get_stream, download = run(["--part", "1"])
        self.assertEqual(result, 0, err)
        download.assert_called_once()
        self.assertEqual(get_stream.call_args.args[1], 101)
        result, _, err, get_stream, download = run(["--part", "2"])
        self.assertEqual(result, 0, err)
        download.assert_called_once()
        self.assertEqual(get_stream.call_args.args[1], 202)

        p1 = self.lib_dir / "多P白噪音 P1 [BV1hmWw6HEiK_101].m4a"
        p2 = self.lib_dir / "多P白噪音 P2 [BV1hmWw6HEiK_202].m4a"
        self.assertTrue(p1.is_file())
        self.assertTrue(p2.is_file())
        meta = load_meta(self.lib_dir)
        self.assertEqual((meta["tracks"][p1.name]["bvid"], meta["tracks"][p1.name]["cid"]), ("BV1hmWw6HEiK", 101))
        self.assertEqual((meta["tracks"][p2.name]["bvid"], meta["tracks"][p2.name]["cid"]), ("BV1hmWw6HEiK", 202))

        result, out, err, get_stream, download = run(["--part", "1"])
        self.assertEqual(result, 0, err)
        download.assert_not_called()
        self.assertIn("已在音库中，跳过", out)

        result, _, err, get_stream, download = run(["--part", "2", "--force"])
        self.assertEqual(result, 0, err)
        download.assert_called_once()
        self.assertEqual(get_stream.call_args.args[1], 202)

        # 分 P 顺序调整后，新 P1（新 cid）不能覆盖旧的 P1 文件。
        reordered = [VideoPage(303, 60, "新P1"), VideoPage(101, 120, "原P1")]
        result, _, err, get_stream, download = run(["--part", "2"], pages=reordered)
        self.assertEqual(result, 0, err)
        download.assert_not_called()
        result, _, err, get_stream, download = run(["--part", "1"], pages=reordered)
        self.assertEqual(result, 0, err)
        download.assert_called_once()
        self.assertEqual(get_stream.call_args.args[1], 303)
        new_p1 = self.lib_dir / "多P白噪音 P1 [BV1hmWw6HEiK_303].m4a"
        self.assertTrue(new_p1.is_file())
        self.assertEqual(p1.read_bytes(), f"audio:{p1.name}".encode("utf-8"))
        self.assertEqual(new_p1.read_bytes(), f"audio:{new_p1.name}".encode("utf-8"))
        meta = load_meta(self.lib_dir)
        self.assertEqual(meta["tracks"][p1.name]["cid"], 101)
        self.assertEqual(meta["tracks"][new_p1.name]["cid"], 303)

    def test_add_refuses_to_overwrite_conflicting_file_without_force(self):
        video = Video("BV1hmWw6HEiK", "单P视频", "UP", 60)
        pages = [VideoPage(1, 60, "P1")]
        existing = self.lib_dir / "单P视频 [BV1hmWw6HEiK].m4a"
        existing.write_bytes(b"old-audio")
        (self.lib_dir / ".whitenoise.json").write_text(
            json.dumps({"tracks": {existing.name: {"bvid": "BV1hmWw6HEiK", "cid": 999}}, "last_played": None}),
            encoding="utf-8",
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        stream = AudioStream("https://cdn/a.m4a", (), 80000, "audio/mp4", "mp4a.40.2")
        with patch("wnoise.bilibili.load_cookies", return_value={}), \
                patch("wnoise.bilibili.get_video", return_value=(video, pages)), \
                patch("wnoise.bilibili.get_audio_stream", return_value=stream), \
                patch("wnoise.bilibili.download_audio") as download, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            result = main(["bili", "add", "BV1hmWw6HEiK", "--dir", str(self.lib_dir)])
        self.assertEqual(result, 1)
        download.assert_not_called()
        self.assertIn("同名文件", stderr.getvalue())
        self.assertEqual(existing.read_bytes(), b"old-audio")

    def test_add_rejects_missing_part_and_reports_errors(self):
        video = Video("BV1hmWw6HEiK", "单P视频", "UP", 60)
        stderr = io.StringIO()
        with patch("wnoise.bilibili.load_cookies", return_value={}), \
                patch("wnoise.bilibili.get_video", return_value=(video, [VideoPage(1, 60, "P1")])), \
                redirect_stderr(stderr):
            result = main(["bili", "add", "BV1hmWw6HEiK", "--part", "2", "--dir", str(self.lib_dir)])
        self.assertEqual(result, 1)
        self.assertIn("只有 1 个分P", stderr.getvalue())

        with patch("wnoise.bilibili.load_cookies", return_value={}), \
                patch("wnoise.bilibili.search_videos", return_value=[]), \
                redirect_stderr(stderr):
            result = main(["bili", "add", "不存在的关键词", "--dir", str(self.lib_dir)])
        self.assertEqual(result, 1)


if __name__ == "__main__":
    unittest.main()
