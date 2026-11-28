import os
import json
import pytest
import aiosqlite
from typing import Dict, Any, List
from starlette.testclient import TestClient

@pytest.fixture
def temp_db_path(tmp_path) -> str:
    """Fixture providing a temporary SQLite database path."""
    db_file = tmp_path / "test_local_downloader.db"
    return str(db_file)

@pytest.fixture
def temp_workspace(tmp_path) -> Dict[str, str]:
    """Fixture providing temporary isolated download and workspace paths."""
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)
    job_id = "test-job-uuid-1234"
    staging_dir = downloads_dir / f".tmp_{job_id}"
    staging_dir.mkdir(parents=True, exist_ok=True)
    return {
        "job_id": job_id,
        "downloads_dir": str(downloads_dir),
        "staging_dir": str(staging_dir)
    }

@pytest.fixture
def sample_proxies() -> Dict[str, List[str]]:
    """Fixture returning categorized proxy string samples."""
    return {
        "valid_plain": [
            "192.168.1.100:8080",
            "10.0.0.1:3128"
        ],
        "valid_http": [
            "http://192.168.1.100:8080",
            "https://proxy.example.com:8443",
            "http://user:pass123@proxy.example.com:8080"
        ],
        "valid_socks": [
            "socks4://127.0.0.1:1080",
            "socks5://10.0.0.2:1080",
            "socks5h://proxyuser:securepass@socks.example.net:1080"
        ],
        "valid_provider_export": [
            "198.51.100.10:8000:admin:secretpass",
            "203.0.113.50:3128:user_a:pass_b"
        ],
        "valid_rotating_gateway": [
            "http://user-session_alpha123:pass@gateway.webshare.io:9999",
            "http://customer-user-session-rand456:secret@gate.smartproxy.com:7000"
        ],
        "invalid": [
            "",
            "   ",
            "not-a-proxy",
            "http://",
            "ftp://192.168.1.1:8080",
            "192.168.1.1:invalidport",
            "192.168.1.1:999999"  # Port out of range
        ]
    }

@pytest.fixture
def mock_ytdlp_info() -> Dict[str, Any]:
    """Fixture providing realistic yt-dlp extracted video metadata."""
    return {
        "id": "dQw4w9WgXcQ",
        "title": "Rick Astley - Never Gonna Give You Up (Official Music Video)",
        "duration": 213,
        "uploader": "Rick Astley",
        "uploader_id": "RickAstleyVEVO",
        "channel": "Rick Astley",
        "channel_id": "UCuAXFkgsw1L7xaCfnd5JJOw",
        "view_count": 1500000000,
        "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg",
        "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "ext": "mp4",
        "formats": [
            {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128},
            {"format_id": "251", "ext": "webm", "vcodec": "none", "acodec": "opus", "abr": 160},
            {"format_id": "18", "ext": "mp4", "height": 360, "vcodec": "avc1.42001E", "acodec": "mp4a.40.2"},
            {"format_id": "137", "ext": "mp4", "height": 1080, "vcodec": "avc1.640028", "acodec": "none"}
        ]
    }

@pytest.fixture
def mock_ytdlp_playlist_info() -> Dict[str, Any]:
    """Fixture providing realistic yt-dlp playlist metadata."""
    return {
        "_type": "playlist",
        "id": "PLlaN88a783Th2i0tHn1Wz_sK45wI2n-j9",
        "title": "Sample Synthwave Mix",
        "uploader": "Synthwave Collection",
        "entries": [
            {
                "id": "vid001",
                "title": "Kavinsky - Nightcall [HQ]",
                "url": "https://www.youtube.com/watch?v=vid001",
                "webpage_url": "https://www.youtube.com/watch?v=vid001",
                "duration": 259
            },
            {
                "id": "vid002",
                "title": "Carpenter Brut - Turbo Killer",
                "url": "https://www.youtube.com/watch?v=vid002",
                "webpage_url": "https://www.youtube.com/watch?v=vid002",
                "duration": 246
            },
            {
                "id": "vid003",
                "title": "The Midnight - Sunset (Official Audio)",
                "url": "https://www.youtube.com/watch?v=vid003",
                "webpage_url": "https://www.youtube.com/watch?v=vid003",
                "duration": 326
            }
        ]
    }

@pytest.fixture
def mock_canary_responses() -> Dict[str, Any]:
    """Fixture providing canary probe HTTP mock responses."""
    return {
        "cloudflare_trace": (
            "fl=123f45\n"
            "h=cloudflare.com\n"
            "ip=203.0.113.195\n"
            "ts=1700000000.123\n"
            "visit_scheme=https\n"
            "uag=Mozilla/5.0\n"
            "colo=IAD\n"
            "sliver=none\n"
            "http=http/1.1\n"
            "loc=US\n"
            "tls=TLSv1.3\n"
            "sni=plaintext\n"
            "warp=off\n"
            "gateway=off\n"
            "rbi=off\n"
            "kex=X25519\n"
        ),
        "youtube_204_status": 204,
        "youtube_429_status": 429,
        "youtube_403_status": 403,
        "youtube_captcha_html": "<html><title>YouTube - Verify you are human</title><body>Our systems have detected unusual traffic</body></html>"
    }

@pytest.fixture
def sample_legacy_files(tmp_path) -> Dict[str, str]:
    """Fixture creating mock legacy files for auto-migration tests."""
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    
    # history.txt with duplicate lines
    history_file = legacy_dir / "history.txt"
    history_file.write_text(
        "youtube dQw4w9WgXcQ\n"
        "youtube oHg5SJYRHA0\n"
        "youtube dQw4w9WgXcQ\n"  # Duplicate
        "youtube vid12345678\n",
        encoding="utf-8"
    )
    
    # settings.json
    settings_file = legacy_dir / "settings.json"
    settings_file.write_text(
        json.dumps({
            "download_path": str(legacy_dir / "downloads"),
            "allow_direct_fallback": True,
            "max_concurrency": 2
        }, indent=4),
        encoding="utf-8"
    )
    
    # proxies.txt
    proxies_file = legacy_dir / "proxies.txt"
    proxies_file.write_text(
        "http://10.0.0.1:8080\n"
        "socks5://192.168.1.50:1080\n"
        "198.51.100.10:8000:admin:secretpass\n",
        encoding="utf-8"
    )
    
    return {
        "dir": str(legacy_dir),
        "history_file": str(history_file),
        "settings_file": str(settings_file),
        "proxies_file": str(proxies_file)
    }

@pytest.fixture
def api_client():
    """Fixture providing TestClient for FastAPI app."""
    try:
        from app import app
        with TestClient(app) as client:
            yield client
    except Exception as e:
        pytest.fail(f"Could not initialize TestClient with app: {e}")
