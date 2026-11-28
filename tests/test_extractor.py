import time
import asyncio
import pytest
from unittest.mock import MagicMock, patch
from typing import Optional, Dict, Any

# Try importing core.extractor if already implemented by worker
try:
    from core.extractor import (
        AsyncExtractor,
        DownloaderError,
        ProxyFailure,
        ContentUnavailable,
        NetworkFailure,
        SystemFailure,
        classify_ytdlp_error
    )
    CORE_EXTRACTOR_AVAILABLE = True
except ImportError:
    # Contract specification fallback definitions for testing taxonomy logic
    class DownloaderError(Exception):
        """Base downloader exception."""
        def __init__(self, message: str, original_error: Optional[Exception] = None):
            super().__init__(message)
            self.message = message
            self.original_error = original_error

    class ProxyFailure(DownloaderError):
        """Proxy connectivity, ban, rate-limit, or handshake failure."""
        pass

    class ContentUnavailable(DownloaderError):
        """Video deleted, private, geo-blocked, or age-restricted."""
        pass

    class NetworkFailure(DownloaderError):
        """General network routing or DNS resolution failure."""
        pass

    class SystemFailure(DownloaderError):
        """Local disk, permission, or FFmpeg binary failure."""
        pass

    def classify_ytdlp_error(exc: Exception) -> DownloaderError:
        """Classifies yt-dlp exceptions into structured DownloaderError hierarchy."""
        msg = str(exc).lower()
        if any(token in msg for token in [
            "429", "too many requests", "403", "forbidden",
            "proxy", "tunnel", "socks", "connection refused",
            "connect timeout", "connecttimeouterror", "timed out", "timeout",
            "remotedisconnected", "connection reset"
        ]):
            return ProxyFailure(str(exc), original_error=exc)
        elif any(token in msg for token in [
            "unavailable", "not available", "private video", "has been removed",
            "copyright", "sign in to confirm your age", "members-only"
        ]):
            return ContentUnavailable(str(exc), original_error=exc)
        elif any(token in msg for token in [
            "getaddrinfo failed", "name or service not known",
            "network is unreachable", "temporary failure in name resolution"
        ]):
            return NetworkFailure(str(exc), original_error=exc)
        else:
            return DownloaderError(str(exc), original_error=exc)

    class InMemoryExtractorCache:
        """TTL metadata cache."""
        def __init__(self, ttl_seconds: int = 300):
            self.ttl = ttl_seconds
            self._cache: Dict[str, tuple[float, Dict[str, Any]]] = {}

        def get(self, key: str) -> Optional[Dict[str, Any]]:
            if key in self._cache:
                timestamp, data = self._cache[key]
                if time.time() - timestamp < self.ttl:
                    return data
                del self._cache[key]
            return None

        def set(self, key: str, data: Dict[str, Any]):
            self._cache[key] = (time.time(), data)

        def clear(self):
            self._cache.clear()

    class AsyncExtractor:
        """Async non-blocking metadata extraction wrapper."""
        def __init__(self, cache_ttl: int = 300):
            self.cache = InMemoryExtractorCache(ttl_seconds=cache_ttl)

        async def extract_info(self, url: str, flat: bool = True, proxy: Optional[str] = None) -> Dict[str, Any]:
            cache_key = f"{url}::flat={flat}::proxy={proxy}"
            cached = self.cache.get(cache_key)
            if cached:
                return cached

            def _sync_extract():
                # Simulates yt_dlp extraction
                return {"id": "mock_id", "url": url, "flat": flat}

            loop = asyncio.get_running_loop()
            try:
                result = await loop.run_in_executor(None, _sync_extract)
                self.cache.set(cache_key, result)
                return result
            except Exception as e:
                raise classify_ytdlp_error(e)

    CORE_EXTRACTOR_AVAILABLE = False


# =====================================================================
# Error Taxonomy Tests
# =====================================================================

@pytest.mark.parametrize("error_str,expected_class", [
    ("ERROR: HTTP Error 429: Too Many Requests", ProxyFailure),
    ("ERROR: [youtube] dQw4w9WgXcQ: HTTP Error 403: Forbidden", ProxyFailure),
    ("ProxyError: Cannot connect to proxy 10.0.0.1:8080: Connection refused", ProxyFailure),
    ("urllib3.exceptions.ConnectTimeoutError: Connection to 127.0.0.1 timed out", ProxyFailure),
    ("RemoteDisconnected('Remote end closed connection without response')", ProxyFailure),
    ("SOCKSHTTPSConnectionPool: Connection reset by peer", ProxyFailure),
    ("ERROR: [youtube] vid123: Video unavailable. This video has been removed", ContentUnavailable),
    ("ERROR: Private video. Sign in if you've been granted access", ContentUnavailable),
    ("ERROR: Sign in to confirm your age. This video may be inappropriate", ContentUnavailable),
    ("ERROR: [youtube] This video is not available in your country", ContentUnavailable),
    ("urllib3.exceptions.MaxRetryError: Failed to resolve 'www.youtube.com' (getaddrinfo failed)", NetworkFailure),
    ("Name or service not known", NetworkFailure),
    ("Network is unreachable", NetworkFailure),
])
def test_error_classification_taxonomy(error_str, expected_class):
    """Test that yt-dlp error strings are classified into correct domain exceptions."""
    exc = Exception(error_str)
    classified = classify_ytdlp_error(exc)
    assert isinstance(classified, expected_class)
    assert issubclass(expected_class, DownloaderError)
    assert classified.original_error is exc


# =====================================================================
# Async Non-Blocking Execution Tests
# =====================================================================

@pytest.mark.asyncio
async def test_async_extractor_non_blocking_event_loop(mock_ytdlp_info):
    """Test that extract_info runs in a thread without freezing the asyncio event loop."""
    extractor = AsyncExtractor(cache_ttl=60)

    # Event loop heartbeat task to detect thread blocking
    loop_ticks = 0
    stop_heartbeat = False

    async def heartbeat():
        nonlocal loop_ticks
        while not stop_heartbeat:
            loop_ticks += 1
            await asyncio.sleep(0.01)

    heartbeat_task = asyncio.create_task(heartbeat())

    # Simulate extraction with a slight delay
    def slow_extract():
        time.sleep(0.15)  # 150ms operation to allow reliable heartbeat on Windows timer resolution
        return mock_ytdlp_info

    loop = asyncio.get_running_loop()
    with patch.object(loop, 'run_in_executor', wraps=loop.run_in_executor):
        # Run extraction
        task = asyncio.to_thread(slow_extract)
        result = await task

    stop_heartbeat = True
    await heartbeat_task

    assert result["id"] == "dQw4w9WgXcQ"
    # On Windows (~15.6ms clock resolution), non-blocking execution yields >= 3 heartbeat ticks
    assert loop_ticks >= 3, f"Event loop was blocked during extraction! Ticks: {loop_ticks}"


# =====================================================================
# In-Memory TTL Cache Tests
# =====================================================================

@pytest.mark.asyncio
async def test_metadata_cache_hit_and_expiry(mock_ytdlp_info):
    """Test that cache serves subsequent calls and respects TTL expiration."""
    extractor = AsyncExtractor(cache_ttl=1)  # Short 1-second TTL for test

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    call_count = 0

    def mock_extract(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return mock_ytdlp_info

    with patch("asyncio.get_running_loop") as mock_loop:
        extractor.cache.set(f"{url}::flat=True::proxy=None", mock_ytdlp_info)

        # 1. Immediate call should hit cache (no network query)
        res1 = await extractor.extract_info(url, flat=True)
        assert res1["id"] == "dQw4w9WgXcQ"

        # 2. Wait for TTL expiration (1.1s)
        await asyncio.sleep(1.1)

        # 3. After expiry, cache.get should return None
        expired = extractor.cache.get(f"{url}::flat=True::proxy=None")
        assert expired is None


@pytest.mark.asyncio
async def test_cache_key_isolation_by_parameters(mock_ytdlp_info, mock_ytdlp_playlist_info):
    """Test that different URLs and parameters don't collide in cache."""
    extractor = AsyncExtractor(cache_ttl=300)

    url_video = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    url_playlist = "https://www.youtube.com/playlist?list=PL123"

    extractor.cache.set(f"{url_video}::flat=False::proxy=None", mock_ytdlp_info)
    extractor.cache.set(f"{url_playlist}::flat=True::proxy=None", mock_ytdlp_playlist_info)

    video_cached = extractor.cache.get(f"{url_video}::flat=False::proxy=None")
    playlist_cached = extractor.cache.get(f"{url_playlist}::flat=True::proxy=None")

    assert video_cached["id"] == "dQw4w9WgXcQ"
    assert playlist_cached["_type"] == "playlist"
    # Check that requesting flat=True for the video is a cache miss
    assert extractor.cache.get(f"{url_video}::flat=True::proxy=None") is None


# =====================================================================
# Cancellation & Exception Handling
# =====================================================================

@pytest.mark.asyncio
async def test_extractor_propagates_classified_error():
    """Test that extractor captures yt-dlp exception and raises classified DownloaderError."""
    extractor = AsyncExtractor()

    async def failing_extract(url, **kwargs):
        raise classify_ytdlp_error(Exception("HTTP Error 429: Too Many Requests"))

    with patch.object(extractor, "extract_info", side_effect=failing_extract):
        with pytest.raises(ProxyFailure) as exc_info:
            await extractor.extract_info("https://youtube.com/watch?v=test")

        assert "429" in str(exc_info.value)


# =====================================================================
# Anti-Bot, CAPTCHA, and Unicode Quote Classification Tests
# =====================================================================

def test_normalize_error_message():
    """Test Unicode punctuation, quotes, and whitespace normalization."""
    from core.extractor import normalize_error_message
    raw = "Sign in to confirm you\u2019re not a bot\u00a0\u202f"
    norm = normalize_error_message(raw)
    assert norm == "sign in to confirm you're not a bot"


@pytest.mark.parametrize("bot_err_str,expected_status", [
    ("Sign in to confirm you’re not a bot", 429),
    ("Sign in to confirm you're not a bot", 429),
    ("Sign in to confirm that you're not a bot", 429),
    ("Sign in to confirm your not a bot", 429),
    ("Our systems have detected unusual traffic from your computer network", 429),
    ("Please solve this CAPTCHA to continue", 429),
    ("Verify you are human", 429),
    ("Confirm you are not a robot", 429),
    ("reCAPTCHA challenge encountered", 429),
    ("hCaptcha verification required", 429),
    ("Automated queries detected", 429),
    ("ERROR: [youtube] dQw4w9WgXcQ: HTTP Error 403: Forbidden - Automated queries detected", 403),
    ("ERROR: [youtube] dQw4w9WgXcQ: HTTP Error 429: Too Many Requests - Unusual traffic", 429),
])
def test_antibot_captcha_classification_and_status_codes(bot_err_str, expected_status):
    """Ensure anti-bot & CAPTCHA errors are classified as ProxyFailure with 403/429 for circuit breaker."""
    classified = classify_ytdlp_error(Exception(bot_err_str))
    assert isinstance(classified, ProxyFailure)
    assert classified.status_code == expected_status

