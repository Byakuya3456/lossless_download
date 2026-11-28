"""
core/extractor.py - Asynchronous Non-Blocking Metadata Extractor and Error Taxonomy for yt-dlp.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple, Union

import yt_dlp
import yt_dlp.networking.exceptions as net_exc
from yt_dlp.utils import (
    DownloadError,
    ExtractorError,
    GeoRestrictedError,
    UnavailableVideoError,
    YoutubeDLError,
)

logger = logging.getLogger("local_downloader.extractor")


# ============================================================================
# 1. Structured Error Taxonomy
# ============================================================================

class DownloaderError(Exception):
    """Base exception for all downloader and metadata extraction errors."""
    def __init__(
        self,
        message: str,
        original_error: Optional[Exception] = None,
        url: Optional[str] = None,
        proxy_url: Optional[str] = None,
    ):
        super().__init__(message)
        self.message = message
        self.original_error = original_error
        self.url = url
        self.proxy_url = proxy_url


# Alias for compatibility
ExtractorException = DownloaderError


class ProxyFailure(DownloaderError):
    """Proxy connectivity, ban, rate-limit, or handshake failure."""
    def __init__(self, message: str, status_code: Optional[int] = None, **kwargs):
        super().__init__(message, **kwargs)
        self.status_code = status_code


class ContentUnavailable(DownloaderError):
    """Video deleted, private, geo-blocked, or age-restricted."""
    def __init__(self, message: str, reason: str = "unavailable", **kwargs):
        super().__init__(message, **kwargs)
        self.reason = reason


class NetworkFailure(DownloaderError):
    """General network routing or DNS resolution failure."""
    pass


class ExtractionCancelledError(DownloaderError):
    """Extraction was explicitly cancelled or timed out."""
    pass


class SystemFailure(DownloaderError):
    """Local disk, permission, or FFmpeg binary failure."""
    pass


# ============================================================================
# 2. Error Classification Function & Anti-Bot Normalization
# ============================================================================

def normalize_error_message(text: str) -> str:
    """Normalize text by converting Unicode curly apostrophes/quotes, spaces,
    and accents to standard ASCII equivalents, collapsing whitespace, and lowercasing."""
    if not text:
        return ""
    # Map Unicode curly and accented apostrophes to ASCII single quote
    for ch in ("\u2019", "\u2018", "\u201a", "\u201b", "\u0060", "\u00b4", "\u02bb", "\u02bc"):
        text = text.replace(ch, "'")
    # Map Unicode curly double quotes to ASCII double quote
    for ch in ("\u201c", "\u201d", "\u201e", "\u00ab", "\u00bb"):
        text = text.replace(ch, '"')
    # Map Unicode non-breaking and special spaces to standard space
    for ch in ("\u00a0", "\u2000", "\u2001", "\u2002", "\u2003", "\u2004", "\u2005", "\u2006", "\u2007", "\u2008", "\u2009", "\u200a", "\u202f", "\u205f", "\u3000"):
        text = text.replace(ch, " ")
    return re.sub(r"\s+", " ", text.lower()).strip()


# Compiled regular expressions for anti-bot & CAPTCHA detection
ANTIBOT_PATTERNS: List[re.Pattern] = [
    # "sign in to confirm you're not a bot", "sign in to confirm you’re not a bot", "sign in to confirm your not a bot", "sign in to confirm that you're not a bot"
    re.compile(r"sign in to confirm\s+(?:that\s+)?(?:you['\u2019]?re|your|you\s+are)\s+not\s+a\s+bot", re.IGNORECASE),
    # "confirm you are not a robot", "confirm you're not a robot", "confirm you are not a bot"
    re.compile(r"confirm\s+(?:that\s+)?(?:you['\u2019]?re|your|you\s+are)\s+not\s+a\s+(?:bot|robot)", re.IGNORECASE),
    # "our systems have detected unusual traffic"
    re.compile(r"our systems have detected unusual traffic", re.IGNORECASE),
    # "please solve this captcha", "solve this captcha", "solve captcha"
    re.compile(r"(?:please\s+)?solve\s+(?:this\s+)?captcha", re.IGNORECASE),
    # "verify you are human", "verify that you are human", "verify you're human"
    re.compile(r"verify\s+(?:that\s+)?(?:you\s+are|you['\u2019]?re)\s+human", re.IGNORECASE),
    # "recaptcha", "hcaptcha", "turnstile", "funcaptcha"
    re.compile(r"\b(?:re)?captcha\b|\bhcaptcha\b|\bfuncaptcha\b|\bturnstile\b", re.IGNORECASE),
    # "automated queries"
    re.compile(r"automated queries", re.IGNORECASE),
    # "bot verification"
    re.compile(r"bot verification", re.IGNORECASE),
    # "unusual traffic"
    re.compile(r"unusual traffic", re.IGNORECASE),
]

ANTIBOT_TOKENS: Tuple[str, ...] = (
    "unusual traffic",
    "captcha",
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "verify you are human",
    "confirm you are not a robot",
    "confirm you're not a robot",
    "confirm you are not a bot",
    "confirm you're not a bot",
    "bot verification",
    "automated queries",
)

PROXY_FAILURE_TOKENS: Tuple[str, ...] = (
    "429", "too many requests", "403", "forbidden",
    "proxy", "tunnel", "socks", "connection refused",
    "connect timeout", "connecttimeouterror", "timed out", "timeout",
    "remotedisconnected", "connection reset",
)


def classify_ytdlp_error(
    exc: Exception,
    proxy_url: Optional[str] = None,
    url: Optional[str] = None,
) -> DownloaderError:
    """Classifies yt-dlp exceptions into structured DownloaderError hierarchy."""
    if isinstance(exc, DownloaderError):
        return exc

    if isinstance(exc, asyncio.CancelledError):
        return ExtractionCancelledError(
            "Extraction cancelled", original_error=exc, url=url, proxy_url=proxy_url
        )

    raw_msg = str(exc)
    norm_msg = normalize_error_message(raw_msg)

    # Extract HTTP status code if present
    status_code: Optional[int] = None
    if hasattr(exc, "status") and isinstance(getattr(exc, "status"), int):
        status_code = getattr(exc, "status")
    elif hasattr(exc, "code") and isinstance(getattr(exc, "code"), int):
        status_code = getattr(exc, "code")
    elif hasattr(exc, "response") and hasattr(getattr(exc, "response"), "status_code"):
        resp_code = getattr(getattr(exc, "response"), "status_code")
        if isinstance(resp_code, int):
            status_code = resp_code
    else:
        status_match = re.search(r"\b(?:http\s+error\s+|status[:\s]+)(\d{3})\b", norm_msg)
        if status_match:
            try:
                status_code = int(status_match.group(1))
            except ValueError:
                pass

    # 1. Anti-Bot and CAPTCHA Challenge Detection
    # Detects YouTube bot defenses, Cloudflare turnstile, hCaptcha, reCaptcha, etc.
    is_antibot = (
        any(pat.search(raw_msg) or pat.search(norm_msg) for pat in ANTIBOT_PATTERNS)
        or any(tok in norm_msg for tok in ANTIBOT_TOKENS)
    )
    if is_antibot:
        # Guarantee status_code is 403 or 429 so circuit breaker can immediately quarantine proxy
        if status_code in (403, 429):
            effective_status = status_code
        elif "403" in norm_msg or "forbidden" in norm_msg:
            effective_status = 403
        else:
            effective_status = 429
        return ProxyFailure(
            raw_msg,
            status_code=effective_status,
            original_error=exc,
            url=url,
            proxy_url=proxy_url,
        )

    # 2. General Proxy / Rate-Limit / Connection Failures
    if any(token in norm_msg for token in PROXY_FAILURE_TOKENS):
        # Distinguish between private video 403 vs proxy 403
        if "private video" in norm_msg or "members-only" in norm_msg:
            return ContentUnavailable(raw_msg, reason="private", original_error=exc, url=url, proxy_url=proxy_url)
        return ProxyFailure(raw_msg, status_code=status_code, original_error=exc, url=url, proxy_url=proxy_url)

    # 3. Content unavailable (deleted, private, geo-blocked, age-restricted)
    if isinstance(exc, (UnavailableVideoError, GeoRestrictedError)):
        reason = "geo_blocked" if isinstance(exc, GeoRestrictedError) else "unavailable"
        return ContentUnavailable(raw_msg, reason=reason, original_error=exc, url=url, proxy_url=proxy_url)

    if any(token in norm_msg for token in [
        "unavailable", "not available", "private video", "has been removed",
        "copyright", "sign in to confirm your age", "members-only",
        "does not exist", "removed by the uploader"
    ]):
        reason = "unavailable"
        if "removed" in norm_msg or "does not exist" in norm_msg:
            reason = "deleted"
        elif "private" in norm_msg or "members-only" in norm_msg:
            reason = "private"
        elif "age" in norm_msg:
            reason = "age_restricted"
        elif "country" in norm_msg or "copyright" in norm_msg:
            reason = "geo_blocked"
        return ContentUnavailable(raw_msg, reason=reason, original_error=exc, url=url, proxy_url=proxy_url)

    # 4. Host network failures (DNS, route unreachable)
    if any(token in norm_msg for token in [
        "getaddrinfo failed", "name or service not known",
        "network is unreachable", "temporary failure in name resolution",
        "no route to host"
    ]):
        return NetworkFailure(raw_msg, original_error=exc, url=url, proxy_url=proxy_url)

    # 5. System / filesystem failures
    if isinstance(exc, (FileNotFoundError, PermissionError, OSError)):
        return SystemFailure(raw_msg, original_error=exc, url=url, proxy_url=proxy_url)

    return DownloaderError(raw_msg, original_error=exc, url=url, proxy_url=proxy_url)


# Alias
classify_error = classify_ytdlp_error


# ============================================================================
# 3. In-Memory Thread-Safe TTL Cache
# ============================================================================

class MetadataCache:
    """Thread-safe in-memory cache with TTL and LRU-style eviction."""
    def __init__(self, ttl_seconds: int = 300, max_entries: int = 256):
        self.ttl = ttl_seconds
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._cache: Dict[str, Tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def _make_key(self, url: str, flat: bool = True, proxy: Optional[str] = None) -> str:
        return f"{url}::flat={flat}::proxy={proxy}"

    def get(self, key_or_url: str, flat: Optional[bool] = None, proxy: Optional[str] = None) -> Optional[Any]:
        if flat is not None:
            key = self._make_key(key_or_url, flat=flat, proxy=proxy)
        else:
            key = key_or_url

        with self._lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            ts, data = entry
            if time.time() - ts > self.ttl:
                del self._cache[key]
                return None
            return data

    def set(self, key_or_url: str, data: Any, flat: Optional[bool] = None, proxy: Optional[str] = None) -> None:
        if flat is not None:
            key = self._make_key(key_or_url, flat=flat, proxy=proxy)
        else:
            key = key_or_url

        with self._lock:
            if len(self._cache) >= self.max_entries and key not in self._cache:
                sorted_keys = sorted(self._cache.keys(), key=lambda k: self._cache[k][0])
                evict_count = max(1, int(self.max_entries * 0.15))
                for k in sorted_keys[:evict_count]:
                    del self._cache[k]
            self._cache[key] = (time.time(), data)

    def invalidate(self, url: str) -> None:
        with self._lock:
            keys_to_remove = [k for k in self._cache if url in k]
            for k in keys_to_remove:
                del self._cache[k]

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()


# Alias
InMemoryExtractorCache = MetadataCache


# ============================================================================
# 4. AsyncExtractor Subsystem
# ============================================================================

class AsyncExtractor:
    """Non-blocking async wrapper around yt-dlp metadata extraction."""
    def __init__(
        self,
        cache_ttl: int = 300,
        max_workers: int = 4,
        max_cache_entries: int = 256,
        cookies_path: Optional[str] = None,
        ffmpeg_location: Optional[str] = None,
    ):
        self.cache = MetadataCache(ttl_seconds=cache_ttl, max_entries=max_cache_entries)
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="extractor-worker")
        self.cookies_path = cookies_path
        self.ffmpeg_location = ffmpeg_location

    def _build_ydl_opts(self, flat: bool, proxy: Optional[str] = None) -> Dict[str, Any]:
        opts: Dict[str, Any] = {
            "extract_flat": flat,
            "quiet": True,
            "no_warnings": True,
            "nocolor": True,
            "skip_download": True,
            "nocheckcertificate": True,
            "extractor_args": {
                "youtube": {
                    "player_client": ["android", "ios", "web_embedded"],
                }
            },
            "http_headers": {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            },
        }
        if proxy:
            opts["proxy"] = proxy
        if self.cookies_path and os.path.exists(self.cookies_path):
            opts["cookiefile"] = self.cookies_path
        if self.ffmpeg_location and os.path.exists(self.ffmpeg_location):
            opts["ffmpeg_location"] = self.ffmpeg_location
        return opts

    def _sync_extract(self, url: str, flat: bool, proxy: Optional[str]) -> Dict[str, Any]:
        opts = self._build_ydl_opts(flat=flat, proxy=proxy)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not info:
                    raise ContentUnavailable(f"No media information found for {url}")
                # If entries is a generator, exhaust it into a list
                if "entries" in info and not isinstance(info["entries"], list):
                    info["entries"] = list(info["entries"])
                return info
        except Exception as e:
            raise classify_ytdlp_error(e, proxy_url=proxy, url=url) from e

    async def extract_info(
        self,
        url: str,
        flat: bool = True,
        proxy: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Async non-blocking metadata extraction with caching."""
        cache_key = f"{url}::flat={flat}::proxy={proxy}"
        cached = self.cache.get(cache_key)
        if cached:
            return cached

        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(
                self._executor,
                self._sync_extract,
                url,
                flat,
                proxy,
            )
            self.cache.set(cache_key, result)
            return result
        except asyncio.CancelledError:
            raise ExtractionCancelledError("Async task was cancelled while extracting.")
        except DownloaderError:
            raise
        except Exception as e:
            raise classify_ytdlp_error(e, proxy_url=proxy, url=url) from e

    async def extract_flat(self, url: str, proxy: Optional[str] = None) -> Dict[str, Any]:
        """Convenience alias for flat extraction."""
        return await self.extract_info(url, flat=True, proxy=proxy)

    async def inspect_media(self, url: str, proxy: Optional[str] = None) -> Dict[str, Any]:
        """Convenience alias for non-flat extraction."""
        return await self.extract_info(url, flat=False, proxy=proxy)

    def invalidate_cache(self, url: str) -> None:
        self.cache.invalidate(url)

    async def close(self) -> None:
        """Gracefully shut down the executor pool."""
        self._executor.shutdown(wait=False)
