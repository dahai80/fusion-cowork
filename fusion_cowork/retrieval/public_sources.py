# issue #935: real public source retrieval for the deck research corpus.
# Public leg of fusion_retrieval_search: Bing HTML web search (reachable from
# the cn deployment; DuckDuckGo/Google are not) plus direct arXiv API queries.
# All HTTP clients use trust_env=False — the macOS system proxy silently
# swallows loopback/hostile-routed requests (2026-12-27 editor-role hang).
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus, urlparse

import httpx

logger = logging.getLogger(__name__)

_MAX_RESULTS = 10
_SEARCH_TIMEOUT = 12.0
_FETCH_TIMEOUT = 10.0
_MAX_FETCH_CHARS = 5000
_MAX_PAGE_BYTES = 2 * 1024 * 1024
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
_ARXIV_API_URL = "https://export.arxiv.org/api/query"
_ARXIV_TIMEOUT = 30.0
_BING_HOSTS = ("https://www.bing.com", "https://cn.bing.com")

# issue #969: arXiv min-interval throttle — concurrent academic-leg queries
# queue behind this lock instead of bursting into 429s. Test seam: tests
# override the interval attribute to keep runtime short.
_ARXIV_MIN_INTERVAL = 3.0
_arxiv_lock: asyncio.Lock | None = None
_arxiv_last_request = 0.0


def _arxiv_throttle() -> _ArxivThrottle:
    global _arxiv_lock
    if _arxiv_lock is None:
        _arxiv_lock = asyncio.Lock()
    return _ArxivThrottle(_arxiv_lock)


class _ArxivThrottle:
    def __init__(self, lock: asyncio.Lock):
        self._lock = lock

    async def __aenter__(self) -> _ArxivThrottle:
        global _arxiv_last_request
        await self._lock.acquire()
        wait = _arxiv_last_request + _ARXIV_MIN_INTERVAL - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        return self

    async def __aexit__(self, *exc) -> None:
        global _arxiv_last_request
        _arxiv_last_request = time.monotonic()
        self._lock.release()


_PROBE_URLS = ("https://www.bing.com", "https://cn.bing.com", "https://arxiv.org")

_TAG_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_ANY_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s{2,}")
_ALGO_BLOCK_RE = re.compile(r'<li class="b_algo".*?</li>', re.DOTALL)
_HREF_RE = re.compile(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
_SNIPPET_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.DOTALL)
_ENTITY_RE = re.compile(r"&(#?\w+);")

_ARXIV_NS = "http://arxiv.org/schemas/atom"
_ATOM_NS = "http://www.w3.org/2005/Atom"


def _client_kwargs() -> dict:
    # issue #971: trust_env=False stays — the macOS system proxy hijacks
    # loopback traffic. External academic hosts (arXiv) are unreachable by
    # direct connection from the cn network, so an EXPLICIT proxy can be
    # provided via FUSION_RETRIEVAL_PROXY. Only public-internet hosts use
    # this client; loopback services never go through public_sources.
    kwargs: dict = {
        "timeout": httpx.Timeout(_SEARCH_TIMEOUT),
        "headers": {"User-Agent": _UA},
        "trust_env": False,
        "follow_redirects": True,
        "limits": httpx.Limits(max_connections=6, max_keepalive_connections=3),
    }
    proxy = os.environ.get("FUSION_RETRIEVAL_PROXY", "").strip()
    if proxy:
        kwargs["proxy"] = proxy
    return kwargs


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(**_client_kwargs())


def strip_html(raw: str) -> str:
    text = _TAG_RE.sub(" ", raw)
    text = _COMMENT_RE.sub(" ", text)
    text = _ANY_TAG_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def _unescape(text: str) -> str:
    # minimal HTML entity handling; html.unescape pulls in the full map which
    # is fine, but keep the hot path allocation-free for the common cases
    def _sub(match: re.Match[str]) -> str:
        entity = match.group(1)
        if entity == "amp":
            return "&"
        if entity == "lt":
            return "<"
        if entity == "gt":
            return ">"
        if entity == "quot":
            return '"'
        if entity == "nbsp":
            return " "
        if entity.startswith("#"):
            try:
                code = int(entity[1:], 16) if entity[1].lower() == "x" else int(entity[1:])
                return chr(code) if 32 <= code < 0x110000 else " "
            except ValueError:
                return " "
        return " "

    return _ENTITY_RE.sub(_sub, text)


def parse_bing_results(html: str, max_results: int = _MAX_RESULTS) -> list[dict[str, str]]:
    hits: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for block in _ALGO_BLOCK_RE.findall(html)[: max_results * 2]:
        href_match = _HREF_RE.search(block)
        if not href_match:
            continue
        url = _unescape(href_match.group(1)).strip()
        title = strip_html(href_match.group(2))
        snippet_match = _SNIPPET_RE.search(block)
        snippet = strip_html(snippet_match.group(1)) if snippet_match else ""
        if not url.startswith("http") or not title:
            continue
        host = urlparse(url).netloc.lower()
        if host in seen_urls:
            continue
        seen_urls.add(host)
        hits.append({"title": title[:512], "url": url[:1024], "snippet": snippet[:2000]})
        if len(hits) >= max_results:
            break
    return hits


def parse_arxiv_feed(xml_bytes: bytes, max_results: int = _MAX_RESULTS) -> list[dict[str, str]]:
    hits: list[dict[str, str]] = []
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        logger.warning(f"public arxiv feed parse failed: {exc}")
        return hits
    for entry in root.findall(f"{{{_ATOM_NS}}}entry"):
        title = " ".join((entry.findtext(f"{{{_ATOM_NS}}}title") or "").split())
        summary = " ".join((entry.findtext(f"{{{_ATOM_NS}}}summary") or "").split())
        url = entry.findtext(f"{{{_ATOM_NS}}}id") or ""
        if not title or not summary or not url.startswith("http"):
            continue
        if url.startswith("http://arxiv.org/"):
            url = "https://arxiv.org/" + url[len("http://arxiv.org/") :]
        url = re.sub(r"v\d+$", "", url)
        authors = ", ".join(
            name
            for name in (
                " ".join((a.findtext(f"{{{_ATOM_NS}}}name") or "").split())
                for a in entry.findall(f"{{{_ATOM_NS}}}author")
            )
            if name
        )
        hits.append(
            {
                "title": (f"{authors}: {title}" if authors else title)[:512],
                "url": url[:1024],
                "snippet": summary[:2000],
            }
        )
        if len(hits) >= max_results:
            break
    return hits


async def search_web(query: str, max_results: int = 6) -> list[dict[str, str]]:
    normalized = query.strip()
    if not normalized:
        return []
    cap = max(1, min(max_results, _MAX_RESULTS))
    encoded = quote_plus(normalized[:400])
    async with _client() as client:
        for host in _BING_HOSTS:
            try:
                resp = await client.get(f"{host}/search?q={encoded}")
                if resp.status_code != 200 or not resp.text:
                    logger.warning(f"public bing search bad response host={host} status={resp.status_code}")
                    continue
                hits = parse_bing_results(resp.text, cap)
                if hits:
                    logger.info(f"public bing search done host={host} q={normalized[:60]!r} hits={len(hits)}")
                    return hits
            except httpx.HTTPError as exc:
                logger.warning(f"public bing search failed host={host} error={exc}")
    logger.info(f"public web search yielded no results q={normalized[:60]!r}")
    return []


async def search_arxiv(query: str, max_results: int = 4) -> list[dict[str, str]]:
    # issue #969: arXiv's API terms ask for ~1 request/3s per client. The
    # researcher's academic leg fires several queries concurrently; without a
    # throttle the burst gets 429-throttled and the paper facet comes back
    # empty. Serialize all arXiv access behind one lock with a min interval.
    normalized = query.strip()
    if not normalized:
        return []
    cap = max(1, min(max_results, _MAX_RESULTS))
    params = {
        "search_query": f"all:{normalized[:400]}",
        "start": 0,
        "max_results": cap,
        "sortBy": "relevance",
        "sortOrder": "descending",
    }
    async with _arxiv_throttle(), _client() as client:
        try:
            # issue #971: arXiv via an explicit proxy is slow (>20s cold);
            # the shared 12s search timeout aborts valid responses.
            resp = await client.get(_ARXIV_API_URL, params=params, timeout=_ARXIV_TIMEOUT)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning(f"public arxiv search failed q={normalized[:60]!r} error={type(exc).__name__}: {exc}")
            return []
    hits = parse_arxiv_feed(resp.content, cap)
    logger.info(f"public arxiv search done q={normalized[:60]!r} hits={len(hits)}")
    return hits


async def fetch_page_text(url: str, max_chars: int = _MAX_FETCH_CHARS) -> str:
    normalized = url.strip()
    if not normalized.startswith("http"):
        return ""
    async with _client() as client:
        try:
            resp = await client.get(normalized)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning(f"public page fetch failed url={normalized[:120]} error={type(exc).__name__}: {exc}")
            return ""
        content_type = resp.headers.get("content-type", "")
        if "html" not in content_type and "xml" not in content_type and "text" not in content_type:
            logger.info(f"public page fetch skipped non-text url={normalized[:120]} type={content_type[:60]}")
            return ""
        body = resp.content[:_MAX_PAGE_BYTES]
        encoding = resp.encoding or "utf-8"
    text = body.decode(encoding, errors="replace")
    return strip_html(text)[:max_chars]


async def probe_public_reachable(timeout: float = 5.0) -> bool:
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout), trust_env=False, follow_redirects=True) as client:
        for url in _PROBE_URLS:
            try:
                resp = await client.head(url)
                if resp.status_code < 500:
                    return True
            except httpx.HTTPError:
                continue
    return False


async def gather_public_hits(queries: list[str], per_query: int = 6) -> list[dict[str, str]]:
    tasks = []
    for query in queries:
        tasks.append(search_web(query, max_results=per_query))
        tasks.append(search_arxiv(query, max_results=max(2, per_query // 2)))
    batches = await asyncio.gather(*tasks, return_exceptions=True)
    hits: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for batch in batches:
        if isinstance(batch, BaseException):
            logger.warning(f"public search batch failed: {batch}")
            continue
        for hit in batch:
            key = hit["url"].rstrip("/").lower()
            if key in seen_urls:
                continue
            seen_urls.add(key)
            hits.append(hit)
    return hits
