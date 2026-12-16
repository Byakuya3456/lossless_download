import pytest
from starlette.testclient import TestClient
from app import app
from core.database import db

@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c

def test_inspect_media_empty_url(client):
    res = client.post("/api/inspect", json={"url": ""})
    assert res.status_code == 400
    assert "empty" in res.json()["detail"].lower()

def test_inspect_media_invalid_url(client):
    res = client.post("/api/inspect", json={"url": "https://invalid-nonexistent-domain.xyz/test"})
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "error"


def test_inspect_playlist_filters_ghost_and_unavailable_entries(client, monkeypatch):
    async def mock_extract_info(url, flat=True, proxy=None):
        return {
            "_type": "playlist",
            "title": "TEST",
            "channel": "Point Break",
            "entries": [
                {"id": "PL123", "title": None, "duration": None},
                {"id": "priv1", "title": "[Private video]", "duration": None},
                {"id": "song1", "title": "Deewaana Deewaana", "duration": 338, "uploader": "Artist"},
                {"id": "song2", "title": "Hai Rama", "duration": 407, "uploader": "Artist"},
            ],
        }

    monkeypatch.setattr("app.extractor.extract_info", mock_extract_info)
    res = client.post("/api/inspect", json={"url": "https://music.youtube.com/playlist?list=PL123"})
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "success"
    assert data["is_playlist"] is True
    assert data["track_count"] == 2
    assert [t["title"] for t in data["entries"]] == ["Deewaana Deewaana", "Hai Rama"]

def test_get_library_empty(client):
    res = client.get("/api/library")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "success"
    assert isinstance(data["items"], list)

@pytest.mark.asyncio
async def test_library_with_item_and_stream(client, tmp_path):
    # Insert a dummy history record
    dummy_file = tmp_path / "test_song.mp3"
    dummy_file.write_bytes(b"ID3" + b"\x00" * 1000)

    video_id = "test_feature_vid_001"
    await db.add_history(
        video_id=video_id,
        title="Test Feature Song",
        url="https://youtube.com/watch?v=test_feature_vid_001",
        channel="Test Channel",
        duration=180,
        format="mp3",
        file_path=str(dummy_file),
        file_size=len(dummy_file.read_bytes())
    )

    # 1. Fetch library
    res = client.get("/api/library")
    assert res.status_code == 200
    items = res.json()["items"]
    matching = [it for it in items if it["video_id"] == video_id]
    assert len(matching) == 1
    assert matching[0]["media_type"] == "audio"
    assert matching[0]["file_exists"] is True
    assert matching[0]["stream_url"] == f"/api/stream/{video_id}"

    # 2. Stream full media
    stream_res = client.get(f"/api/stream/{video_id}")
    assert stream_res.status_code == 200
    assert stream_res.headers["content-type"] == "audio/mpeg"
    assert len(stream_res.content) == 1003

    # 3. Stream with Range header (seek simulation)
    range_res = client.get(f"/api/stream/{video_id}", headers={"Range": "bytes=0-99"})
    assert range_res.status_code == 206
    assert range_res.headers["content-range"] == "bytes 0-99/1003"
    assert len(range_res.content) == 100

    # 4. Delete from library
    del_res = client.delete(f"/api/library/{video_id}?delete_file=true")
    assert del_res.status_code == 200
    assert not dummy_file.exists()


@pytest.mark.asyncio
async def test_library_clear_all(client, tmp_path):
    file_a = tmp_path / "clear_a.mp3"
    file_a.write_bytes(b"ID3" + b"\x00" * 100)

    await db.add_history(
        video_id="clear_vid_a",
        title="Clear Test A",
        url="https://youtube.com/watch?v=clear_vid_a",
        channel="Channel A",
        duration=120,
        format="mp3",
        file_path=str(file_a),
        file_size=103,
    )
    await db.add_history(
        video_id="clear_vid_b",
        title="Clear Test B (Moved)",
        url="https://youtube.com/watch?v=clear_vid_b",
        channel="Channel B",
        duration=90,
        format="mp3",
        file_path=str(tmp_path / "nonexistent.mp3"),
        file_size=0,
    )

    res = client.delete("/api/library?delete_files=true")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "success"
    assert data["cleared_count"] >= 2
    assert not file_a.exists()

    lib_res = client.get("/api/library")
    assert lib_res.status_code == 200
    assert lib_res.json()["items"] == []

def test_list_supported_cookie_browsers(client):
    res = client.get("/api/cookies/browsers")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "success"
    assert "chrome" in data["browsers"]
    assert "firefox" in data["browsers"]
    assert "edge" in data["browsers"]

def test_extract_browser_cookies_invalid_browser(client):
    res = client.post("/api/cookies/extract", json={"browser": "netscape_navigator"})
    assert res.status_code == 400
    assert "unsupported" in res.json()["detail"].lower()


def test_upload_cookies_validation_and_success(client, tmp_path, monkeypatch):
    bad_res = client.post("/api/cookies/upload", json={"content": "not a valid cookie file"})
    assert bad_res.status_code == 400

    cookie_dest = tmp_path / "cookies.txt"
    monkeypatch.setattr("app.COOKIES_FILE", str(cookie_dest))
    sample = ".youtube.com\tTRUE\t/\tTRUE\t1893456000\tSID\tabc123xyz\n"
    ok_res = client.post("/api/cookies/upload", json={"content": sample})
    assert ok_res.status_code == 200
    assert ok_res.json()["status"] == "success"
    assert cookie_dest.exists()
    assert "SID\tabc123xyz" in cookie_dest.read_text(encoding="utf-8")

def test_video_download_request_schema():
    from models.job import DownloadRequest
    req = DownloadRequest(
        url="https://youtube.com/watch?v=12345",
        media_type="video",
        video_quality="1080p",
        video_format="mp4",
        selected_ids=["12345"]
    )
    assert req.media_type == "video"
    assert req.video_quality == "1080p"
    assert req.video_format == "mp4"
    assert req.selected_ids == ["12345"]
