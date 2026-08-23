"""HTTP 取得。robots.txt 尊重・レート制限・条件付き GET・日本語文字コード判定。"""

from __future__ import annotations

import re
import time
import urllib.robotparser
from dataclasses import dataclass
from urllib.parse import urlparse

import requests

from config import USER_AGENT

_CHARSET_ALIASES = {
    "shift_jis": "cp932",
    "shift-jis": "cp932",
    "sjis": "cp932",
    "x-sjis": "cp932",
    "windows-31j": "cp932",
    "ms_kanji": "cp932",
    "euc-jp": "euc_jp",
    "eucjp": "euc_jp",
}


@dataclass
class FetchResult:
    url: str
    status: int | None = None
    html: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    error: str | None = None


class Fetcher:
    def __init__(self, *, interval_sec: float = 2.5, timeout_sec: int = 25,
                 respect_robots: bool = True) -> None:
        self.interval_sec = interval_sec
        self.timeout_sec = timeout_sec
        self.respect_robots = respect_robots
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
        })
        self._last_hit: dict[str, float] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    # -- レート制限 -------------------------------------------------------
    def _throttle(self, netloc: str) -> None:
        last = self._last_hit.get(netloc)
        if last is not None:
            wait = self.interval_sec - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_hit[netloc] = time.monotonic()

    # -- robots.txt -------------------------------------------------------
    def _robots_allows(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._robots:
            parser: urllib.robotparser.RobotFileParser | None = None
            try:
                resp = self.session.get(f"{origin}/robots.txt", timeout=10)
                if resp.status_code == 200:
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse(resp.text.splitlines())
            except requests.RequestException:
                parser = None  # 取得できなければ許可扱い
            self._robots[origin] = parser
        parser = self._robots[origin]
        if parser is None:
            return True
        return parser.can_fetch(USER_AGENT, url)

    # -- 本体 -------------------------------------------------------------
    def fetch(self, url: str, *, etag: str | None = None,
              last_modified: str | None = None) -> FetchResult:
        if not self._robots_allows(url):
            return FetchResult(url=url, error="robots.txt により取得が許可されていません")

        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        netloc = urlparse(url).netloc
        last_exc: str | None = None

        for attempt in range(3):
            self._throttle(netloc)
            try:
                resp = self.session.get(
                    url, headers=headers, timeout=self.timeout_sec, allow_redirects=True
                )
            except requests.exceptions.SSLError as exc:
                return FetchResult(url=url, error=f"SSLエラー: {exc.__class__.__name__}")
            except requests.RequestException as exc:
                last_exc = f"{exc.__class__.__name__}: {exc}"
                time.sleep(2 * (attempt + 1))
                continue

            if resp.status_code == 304:
                return FetchResult(url=resp.url, status=304, not_modified=True,
                                   etag=etag, last_modified=last_modified)

            if resp.status_code >= 500 and attempt < 2:
                last_exc = f"HTTP {resp.status_code}"
                time.sleep(2 * (attempt + 1))
                continue

            if resp.status_code >= 400:
                return FetchResult(url=resp.url, status=resp.status_code,
                                   error=f"HTTP {resp.status_code}")

            return FetchResult(
                url=resp.url,
                status=resp.status_code,
                html=_decode(resp),
                etag=resp.headers.get("ETag"),
                last_modified=resp.headers.get("Last-Modified"),
            )

        return FetchResult(url=url, error=last_exc or "取得に失敗しました")


def _decode(resp: requests.Response) -> str:
    """Content-Type → meta charset → 自動判定 の順で文字コードを決めてデコードする。"""
    raw = resp.content
    enc: str | None = None

    match = re.search(r"charset\s*=\s*[\"']?([\w\-]+)", resp.headers.get("Content-Type", ""), re.I)
    if match:
        enc = match.group(1)

    if not enc:
        match_b = re.search(rb"""charset\s*=\s*["']?([\w\-]+)""", raw[:4096], re.I)
        if match_b:
            enc = match_b.group(1).decode("ascii", "ignore")

    if not enc:
        enc = resp.apparent_encoding or "utf-8"

    enc = _CHARSET_ALIASES.get(enc.lower(), enc)
    try:
        return raw.decode(enc, errors="replace")
    except (LookupError, UnicodeDecodeError):
        return raw.decode("utf-8", errors="replace")
