"""Bilibili 白噪音搜索与音频下载（直接调用 B 站 Web API；默认匿名，显式开启后复用 Firefox 登录态）。"""

from __future__ import annotations

import contextlib
import glob
import html as htmllib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
SEARCH_URL = "https://api.bilibili.com/x/web-interface/search/type"
VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
PLAYURL_URL = "https://api.bilibili.com/x/player/playurl"
TAGS_URL = "https://api.bilibili.com/x/tag/archive/tags"

COOKIE_GLOBS = (
    "~/.config/mozilla/firefox/*/cookies.sqlite",
    "~/.mozilla/firefox/*/cookies.sqlite",
    "~/.var/app/org.mozilla.firefox/.mozilla/firefox/*/cookies.sqlite",
    "~/snap/firefox/common/.mozilla/firefox/*/cookies.sqlite",
    "~/Library/Application Support/Firefox/Profiles/*/cookies.sqlite",
)
WANTED_COOKIES = (
    "SESSDATA", "bili_jct", "DedeUserID", "buvid3", "buvid4",
    "buvid_fp", "b_nut", "_uuid", "bili_ticket", "LIVE_BUVID",
)
MIME_EXTENSIONS = {
    "audio/mp4": ".m4a",
    "audio/flac": ".flac",
    "audio/webm": ".webm",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
}
DOWNLOAD_CHUNK = 64 * 1024


class BilibiliError(Exception):
    """B 站接口或下载失败，错误消息可直接显示给用户。"""


@dataclass(frozen=True)
class Video:
    bvid: str
    title: str
    author: str
    duration: int | None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class VideoPage:
    cid: int
    duration: int | None
    title: str


@dataclass(frozen=True)
class AudioStream:
    url: str
    backup_urls: tuple[str, ...]
    bandwidth: int
    mime: str
    codecs: str

    @property
    def extension(self) -> str:
        return MIME_EXTENSIONS.get(self.mime.split(";", 1)[0].strip().lower(), ".m4a")


def clean_title(text: str) -> str:
    text = htmllib.unescape(text or "")
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", text.replace("\t", " ").replace("\n", " ")).strip()


def parse_duration(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    parts = value.strip().split(":")
    if not all(part.isdigit() for part in parts) or len(parts) > 3:
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds or None


def parse_video_target(target: str) -> dict[str, Any] | None:
    """识别 BV 号、av 号或视频链接；普通文本返回 None 交给搜索处理。"""
    text = target.strip()
    match = re.search(r"BV[0-9A-Za-z]{10}", text)
    if match:
        return {"bvid": match.group(0)}
    match = re.search(r"(?:^|[/?&=])(?:av|aid=)(\d+)", text, re.IGNORECASE)
    if match:
        return {"aid": int(match.group(1))}
    if text.isdigit():
        return {"aid": int(text)}
    return None


def safe_stem(
    title: str, bvid: str, *, part: int | None = None, cid: int | None = None, max_bytes: int = 200
) -> str:
    """生成音库文件名主体：清理非法字符并按 UTF-8 字节数截断，结尾附 [BV号]（多 P 附 [BV号_cid]）。"""
    base = re.sub(r'[\x00-\x1f/\\:*?"<>|]', " ", title)
    base = re.sub(r"\s+", " ", base).strip(" .")
    label = f"{bvid}_{cid}" if cid is not None else bvid
    suffix = f" P{part} [{label}]" if part else f" [{label}]"
    budget = max(1, max_bytes - len(suffix.encode("utf-8")))
    encoded = base.encode("utf-8")
    if len(encoded) > budget:
        base = encoded[:budget].decode("utf-8", "ignore").rstrip(" .")
    if not base:
        return f"P{part} [{label}]" if part else bvid
    return f"{base}{suffix}"


def load_cookies() -> dict[str, str]:
    """读取本机 Firefox 的 bilibili.com 登录 cookie（临时拷贝读取，不落盘）。

    默认匿名：只有设置 WHITENOISE_COOKIES=1，或用 WHITENOISE_COOKIES_DB 指定
    cookies.sqlite 路径时才会读取。返回的 cookie 只发送给 Bilibili API 域名。
    """
    override = os.environ.get("WHITENOISE_COOKIES_DB") or os.environ.get("BILI_COOKIES_DB")
    if not override and os.environ.get("WHITENOISE_COOKIES") != "1":
        return {}
    patterns = [os.path.expanduser(override)] if override else [os.path.expanduser(p) for p in COOKIE_GLOBS]
    paths: list[str] = []
    for pattern in patterns:
        paths.extend(sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True))
    for path in paths:
        if not os.path.isfile(path):
            continue
        with tempfile.TemporaryDirectory(prefix="wnoise-cookies-") as tmp:
            target = os.path.join(tmp, "cookies.sqlite")
            try:
                for suffix in ("", "-wal", "-shm"):
                    if os.path.exists(path + suffix):
                        shutil.copy2(path + suffix, target + suffix)
                now = time.time()
                marks = ",".join("?" for _ in WANTED_COOKIES)
                with contextlib.closing(sqlite3.connect(target)) as con:
                    rows = con.execute(
                        f"select name, value, expiry from moz_cookies "
                        f"where host like '%bilibili.com' and name in ({marks})",
                        WANTED_COOKIES,
                    ).fetchall()
            except (OSError, sqlite3.Error):
                continue
        cookies: dict[str, str] = {}
        for name, value, expiry in rows:
            expires = expiry / 1000 if expiry > 1e11 else expiry
            if expiry == 0 or expires > now:
                cookies[name] = value
        if cookies:
            return cookies
    return {}


API_COOKIE_DOMAINS = ("bilibili.com",)


def _cookie_domain_allowed(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in API_COOKIE_DOMAINS)


def _headers(url: str, cookies: dict[str, str] | None, *, accept: str | None = "application/json, text/plain, */*") -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Referer": "https://www.bilibili.com/"}
    if accept:
        headers["Accept"] = accept
    if cookies and _cookie_domain_allowed(url):
        headers["Cookie"] = "; ".join(f"{name}={value}" for name, value in cookies.items())
    return headers


class _CookieSafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and not _cookie_domain_allowed(newurl):
            redirected.remove_header("Cookie")
        return redirected


_API_OPENER = urllib.request.build_opener(_CookieSafeRedirectHandler())


def _get_json(url: str, params: dict[str, Any] | None = None, *, cookies: dict[str, str] | None = None, timeout: float = 15.0) -> Any:
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers=_headers(url, cookies))
    try:
        with _API_OPENER.open(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        if error.code == 412:
            raise BilibiliError("被 B 站风控拦截（HTTP 412），请稍后重试或降低请求频率。") from error
        if error.code == 429:
            raise BilibiliError("请求过于频繁（HTTP 429），请稍后再试。") from error
        raise BilibiliError(f"B 站接口请求失败：HTTP {error.code}") from error
    except (urllib.error.URLError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise BilibiliError(f"网络请求失败：{reason}") from error
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError as error:
        raise BilibiliError("B 站接口返回了无法解析的响应。") from error
    if not isinstance(payload, dict):
        raise BilibiliError("B 站接口返回了预期之外的数据。")
    if payload.get("code") != 0:
        message = payload.get("message") or payload.get("msg") or "未知错误"
        raise BilibiliError(f"B 站接口错误（code {payload.get('code')}）：{message}")
    return payload.get("data") or {}


def search_videos(
    keyword: str, *, limit: int = 10, page: int = 1, cookies: dict[str, str] | None = None
) -> list[Video]:
    data = _get_json(
        SEARCH_URL,
        {"search_type": "video", "keyword": keyword, "page": max(1, page), "page_size": 30},
        cookies=cookies,
    )
    results: list[Video] = []
    for item in data.get("result") or []:
        bvid = str(item.get("bvid") or "")
        if not bvid:
            continue
        raw_tags = str(item.get("tag") or "")
        tags = tuple(tag.strip() for tag in raw_tags.split(",") if tag.strip())
        results.append(
            Video(
                bvid=bvid,
                title=clean_title(str(item.get("title") or "")),
                author=clean_title(str(item.get("author") or "")),
                duration=parse_duration(item.get("duration")),
                tags=tags,
            )
        )
        if len(results) >= limit:
            break
    return results


def get_video(
    *, bvid: str | None = None, aid: int | None = None, cookies: dict[str, str] | None = None
) -> tuple[Video, list[VideoPage]]:
    params: dict[str, Any] = {"bvid": bvid} if bvid else {"aid": aid}
    data = _get_json(VIEW_URL, params, cookies=cookies)
    owner = data.get("owner") or {}
    video = Video(
        bvid=str(data.get("bvid") or bvid or ""),
        title=clean_title(str(data.get("title") or "")),
        author=clean_title(str(owner.get("name") or "")),
        duration=parse_duration(data.get("duration")),
    )
    pages = [
        VideoPage(
            cid=int(page.get("cid") or 0),
            duration=parse_duration(page.get("duration")),
            title=clean_title(str(page.get("part") or "")),
        )
        for page in data.get("pages") or []
    ]
    if not video.bvid or not pages or any(page.cid <= 0 for page in pages):
        raise BilibiliError("视频信息不完整，无法获取音频地址。")
    return video, pages


def get_video_tags(bvid: str, *, cookies: dict[str, str] | None = None) -> tuple[str, ...]:
    data = _get_json(TAGS_URL, {"bvid": bvid}, cookies=cookies)
    tags: list[str] = []
    for item in data if isinstance(data, list) else []:
        tag = clean_title(str((item or {}).get("tag_name") or ""))
        if tag and tag not in tags:
            tags.append(tag)
    return tuple(tags)


def choose_audio_stream(data: dict[str, Any]) -> AudioStream:
    """从 playurl 响应中挑选音质最高的音频流，优先 AAC（audio/mp4）。"""
    dash = data.get("dash") or {}
    entries: list[dict[str, Any]] = list(dash.get("audio") or [])
    flac = (dash.get("flac") or {}).get("audio")
    if flac:
        entries.append(flac)
    for entry in (dash.get("dolby") or {}).get("audio") or []:
        entries.append(entry)

    candidates: list[tuple[tuple[bool, int, int], AudioStream]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        url = entry.get("baseUrl") or entry.get("base_url")
        if not url:
            continue
        mime = str(entry.get("mimeType") or entry.get("mime_type") or "")
        codecs = str(entry.get("codecs") or "")
        stream = AudioStream(
            url=str(url),
            backup_urls=tuple(str(u) for u in entry.get("backupUrl") or entry.get("backup_url") or [] if u),
            bandwidth=int(entry.get("bandwidth") or 0),
            mime=mime,
            codecs=codecs,
        )
        # AAC（mp4a）兼容性最好：C 后端可直接分页解析，其余编码交给 FFmpeg 解复用。
        is_aac = mime.startswith("audio/mp4") and codecs.lower().startswith("mp4a")
        score = (is_aac, stream.bandwidth, int(entry.get("id") or 0))
        candidates.append((score, stream))
    if not candidates:
        raise BilibiliError("该视频没有可下载的音频流（可能需要登录或大会员）。")
    return max(candidates, key=lambda item: item[0])[1]


def get_audio_stream(
    bvid: str, cid: int, *, cookies: dict[str, str] | None = None
) -> AudioStream:
    data = _get_json(
        PLAYURL_URL,
        {"bvid": bvid, "cid": cid, "qn": 127, "fnval": 16, "fnver": 0, "fourk": 1},
        cookies=cookies,
    )
    return choose_audio_stream(data)


def download_audio(
    stream: AudioStream,
    dest: Path,
    *,
    progress: Callable[[int, int | None], None] | None = None,
) -> int:
    """下载音频到 dest（先写 .part，支持断点续传与备用地址），返回文件字节数。

    下载请求默认匿名，不携带任何登录 cookie。
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    errors: list[str] = []
    for url in (stream.url, *stream.backup_urls):
        try:
            _download_from(url, part, progress=progress)
        except (BilibiliError, OSError, urllib.error.URLError) as error:
            errors.append(str(error))
            continue
        if part.stat().st_size <= 0:
            errors.append("下载结果为空文件")
            continue
        _clear_part_meta(part)
        part.replace(dest)
        return dest.stat().st_size
    detail = errors[-1] if errors else "未知错误"
    raise BilibiliError(f"音频下载失败：{detail}")


def _parse_content_range(value: str | None) -> tuple[int | None, int | None]:
    """解析 Content-Range，返回 (起始字节, 完整长度)；缺失或非法部分为 None。"""
    if not value:
        return None, None
    unit, _, spec = value.strip().partition(" ")
    if unit.lower() != "bytes" or not spec.strip():
        return None, None
    spec = spec.strip()
    if spec.startswith("*/"):
        total_text = spec[2:].strip()
        return None, int(total_text) if total_text.isdigit() else None
    range_part, _, total_part = spec.partition("/")
    start_text, sep, _ = range_part.partition("-")
    total = int(total_part.strip()) if total_part.strip().isdigit() else None
    start = int(start_text) if sep and start_text.isdigit() else None
    return start, total


def _part_meta_path(part: Path) -> Path:
    return part.with_name(part.name + ".json")


def _read_part_meta(part: Path) -> dict[str, Any]:
    try:
        data = json.loads(_part_meta_path(part).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _clear_part_meta(part: Path) -> None:
    _part_meta_path(part).unlink(missing_ok=True)


def _write_part_meta(part: Path, etag: str | None, last_modified: str | None, total: int | None) -> None:
    if not etag and not last_modified:
        _clear_part_meta(part)
        return
    payload = {"etag": etag, "last_modified": last_modified, "total": total}
    _part_meta_path(part).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _validator_matches(headers: Any, etag: str | None, last_modified: str | None) -> bool:
    if etag:
        return headers.get("ETag") == etag
    if last_modified:
        return headers.get("Last-Modified") == last_modified
    return False


def _download_from(
    url: str, part: Path, *, progress: Callable[[int, int | None], None] | None
) -> None:
    existing = part.stat().st_size if part.exists() else 0
    stored_etag: str | None = None
    stored_modified: str | None = None
    if existing:
        meta = _read_part_meta(part)
        raw_etag = meta.get("etag")
        raw_modified = meta.get("last_modified")
        stored_etag = raw_etag if isinstance(raw_etag, str) and raw_etag else None
        stored_modified = raw_modified if isinstance(raw_modified, str) and raw_modified else None
        if not (stored_etag or stored_modified):
            # 没有资源标识的旧 .part 无法确认版本，丢弃后从头下载。
            part.unlink(missing_ok=True)
            existing = 0
    if not existing:
        _clear_part_meta(part)

    def discard_part() -> None:
        nonlocal existing, stored_etag, stored_modified
        part.unlink(missing_ok=True)
        _clear_part_meta(part)
        existing = 0
        stored_etag = None
        stored_modified = None

    for _ in range(2):
        headers = _headers(url, None, accept=None)
        if existing:
            headers["Range"] = f"bytes={existing}-"
            headers["If-Range"] = stored_etag or stored_modified
        request = urllib.request.Request(url, headers=headers)
        try:
            response = urllib.request.urlopen(request, timeout=30)
        except urllib.error.HTTPError as error:
            if error.code == 416 and existing:
                _, total = _parse_content_range(error.headers.get("Content-Range") if error.headers else None)
                if (
                    total is not None
                    and existing == total
                    and error.headers is not None
                    and _validator_matches(error.headers, stored_etag, stored_modified)
                ):
                    return  # 本地 .part 已与同一资源的完整长度一致
                discard_part()
                continue
            raise BilibiliError(f"HTTP {error.code}") from error
        with response:
            status = getattr(response, "status", 200)
            start, total = _parse_content_range(response.headers.get("Content-Range"))
            if existing and status == 206:
                if start != existing or not _validator_matches(response.headers, stored_etag, stored_modified):
                    # 服务器返回的区间或资源标识与 .part 不一致，丢弃后重新下载。
                    discard_part()
                    continue
            elif existing and status != 206:
                # If-Range 判定资源已变化，或服务器忽略了 Range：从头下载完整内容。
                discard_part()
            elif not existing and status == 206 and start not in (None, 0):
                discard_part()
                raise BilibiliError("服务器返回了不完整的音频范围")
            if not existing:
                etag = response.headers.get("ETag")
                modified = response.headers.get("Last-Modified")
                stored_etag = etag if isinstance(etag, str) and etag else None
                stored_modified = modified if isinstance(modified, str) and modified else None
            length = response.headers.get("Content-Length")
            if total is None and length and length.isdigit():
                total = existing + int(length)
            _write_part_meta(part, stored_etag, stored_modified, total)
            done = existing
            if progress:
                progress(done, total)
            with open(part, "ab" if existing else "wb") as output:
                while True:
                    chunk = response.read(DOWNLOAD_CHUNK)
                    if not chunk:
                        break
                    output.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
        if total is not None and done != total:
            if done < total:
                raise BilibiliError(f"下载中断（{done}/{total} 字节），已保留进度可重试")
            discard_part()
            raise BilibiliError(f"下载长度异常（{done}/{total} 字节）")
        return
    raise BilibiliError("下载未完成")
