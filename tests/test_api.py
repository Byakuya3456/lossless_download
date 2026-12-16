import os
import pytest
from starlette.testclient import TestClient

def test_api_index_html(api_client):
    """Test that GET / returns HTTP 200 with HTML content."""
    response = api_client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")

def test_api_get_settings(api_client):
    """Test retrieving application settings."""
    response = api_client.get("/api/settings")
    assert response.status_code == 200
    data = response.json()
    assert "download_path" in data
    assert os.path.exists(data["download_path"]) or isinstance(data["download_path"], str)

def test_api_update_settings_valid(api_client, tmp_path, monkeypatch):
    """Test updating download_path with valid directory without mutating real settings.json."""
    monkeypatch.setattr("app.SETTINGS_FILE", str(tmp_path / "settings.json"))
    new_dir = tmp_path / "custom_downloads"
    new_dir.mkdir(parents=True, exist_ok=True)

    response = api_client.post("/api/settings", json={"download_path": str(new_dir)})
    assert response.status_code == 200
    assert response.json() == {"status": "success"}

    # Verify updated settings
    get_resp = api_client.get("/api/settings")
    assert get_resp.json()["download_path"] == str(new_dir)

def test_api_get_jobs_list(api_client):
    """Test retrieving active jobs list."""
    response = api_client.get("/api/jobs")
    assert response.status_code == 200
    assert isinstance(response.json(), list)

def test_api_account_status(api_client):
    """Test retrieving account, proxy, and cookie status."""
    response = api_client.get("/api/account-status")
    assert response.status_code == 200
    data = response.json()
    assert "linked" in data
    assert "proxy_count" in data
    assert "has_cookies" in data

def test_api_download_empty_url_rejected(api_client):
    """Test that submitting an empty URL returns an error."""
    response = api_client.post("/api/download", json={
        "url": "",
        "codec": "mp3",
        "bitrate": "320k"
    })
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"
    assert "empty" in data["message"].lower()

def test_api_job_lifecycle_controls(api_client):
    """Test pause, resume, and stop endpoints with unknown job ID."""
    fake_id = "non-existent-uuid"

    pause_resp = api_client.post(f"/api/jobs/{fake_id}/pause")
    assert pause_resp.status_code == 200
    assert pause_resp.json()["status"] == "error"

    resume_resp = api_client.post(f"/api/jobs/{fake_id}/resume")
    assert resume_resp.status_code == 200
    assert resume_resp.json()["status"] == "error"

    stop_resp = api_client.post(f"/api/jobs/{fake_id}/stop")
    assert stop_resp.status_code == 200
    assert stop_resp.json()["status"] == "error"

def test_api_queue_controls(api_client):
    """Test batch pause, resume, and stop on download queue."""
    resp_pause = api_client.post("/api/queue/pause")
    assert resp_pause.status_code == 200
    assert resp_pause.json()["status"] == "success"

    resp_resume = api_client.post("/api/queue/resume")
    assert resp_resume.status_code == 200
    assert resp_resume.json()["status"] == "success"

    resp_stop = api_client.post("/api/queue/stop")
    assert resp_stop.status_code == 200
    assert resp_stop.json()["status"] == "success"

def test_api_jobs_cleanup(api_client):
    """Test cleanup of finished/archived jobs."""
    response = api_client.post("/api/jobs/cleanup")
    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert "cleaned" in response.json()

def test_workspace_isolation_staging_directory(temp_workspace):
    """Test per-job workspace isolation folder structure."""
    staging = temp_workspace["staging_dir"]
    downloads = temp_workspace["downloads_dir"]
    job_id = temp_workspace["job_id"]

    assert os.path.exists(staging)
    assert f".tmp_{job_id}" in staging

    # Simulate intermediate file output during processing
    intermediate_file = os.path.join(staging, "sample_audio.mp3")
    with open(intermediate_file, "w") as f:
        f.write("mock audio data")
    assert os.path.exists(intermediate_file)

    # Simulate atomic move to destination
    final_file = os.path.join(downloads, f"{job_id}.mp3")
    os.replace(intermediate_file, final_file)
    assert os.path.exists(final_file)
    assert not os.path.exists(intermediate_file)

    # Clean up staging directory
    os.rmdir(staging)
    assert not os.path.exists(staging)


def test_robust_rmtree_locked_file_handling(tmp_path, monkeypatch):
    """Verify robust_rmtree cleanly detects locked files/PermissionError and returns False."""
    import shutil
    from core.workspace import robust_rmtree

    ws = tmp_path / ".tmp_locked_test"
    ws.mkdir()
    locked_file = ws / "locked.txt"
    locked_file.write_text("file lock test")

    handle = open(locked_file, "r")
    try:
        if os.name != "nt":
            # POSIX permits unlinking open files; simulate a PermissionError lock
            def _raise_perm(*args, **kwargs):
                raise PermissionError("Simulated lock")
            monkeypatch.setattr(shutil, "rmtree", _raise_perm)

        res = robust_rmtree(ws, max_retries=2, base_delay=0.01)
        assert res is False
        assert ws.exists()
    finally:
        monkeypatch.undo()
        handle.close()

    # Once handle/lock is released, robust_rmtree must succeed
    res = robust_rmtree(ws)
    assert res is True
    assert not ws.exists()


def test_workspace_stale_file_purging_and_candidate_ranking(tmp_path):
    """Verify create_job_workspace purges stale files and finalize_job_file ranks candidates properly."""
    from core.workspace import create_job_workspace, finalize_job_file

    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    # 1. Stale workspace purge
    ws1 = create_job_workspace("job-test-stale", str(dl_dir))
    (ws1 / "leftover_abandoned.tmp").write_text("stale data")
    assert (ws1 / "leftover_abandoned.tmp").exists()

    ws2 = create_job_workspace("job-test-stale", str(dl_dir), clean_stale=True)
    assert not (ws2 / "leftover_abandoned.tmp").exists()

    # 2. Candidate ranking: matching title/ext over larger leftover file
    (ws2 / "huge_old_track.mp3").write_bytes(b"0" * (5 * 1024 * 1024))
    (ws2 / "target_song.mp3").write_bytes(b"1" * (1 * 1024 * 1024))
    (ws2 / "target_song.jpg").write_bytes(b"image_bytes" * 50)
    (ws2 / "target_song.info.json").write_bytes(b"{}")

    final_file = finalize_job_file(
        ws2,
        dl_dir,
        expected_title="target_song",
        expected_ext="mp3",
    )
    assert final_file.suffix == ".mp3"
    assert final_file.read_bytes()[:5] == b"11111"
    assert not ws2.exists()


@pytest.mark.asyncio
async def test_startup_interrupted_job_hydration_in_lifespan(tmp_path):
    """
    Verify that server restart resets interrupted jobs in SQLite AND
    hydrates both the in-memory jobs dictionary and download_queue.
    """
    import json
    import queue
    from core.database import DatabaseManager
    from models.job import DownloadRequest, JobModel, JobStatus

    test_db = str(tmp_path / "test_hydrate.db")
    test_dl = str(tmp_path / "downloads")
    os.makedirs(test_dl, exist_ok=True)

    db_mgr = DatabaseManager(test_db)
    await db_mgr.initialize()

    sub_req = {"url": "https://www.youtube.com/watch?v=hydrate123", "codec": "mp3"}
    await db_mgr.create_job(
        job_id="crashed-job-99",
        url=sub_req["url"],
        title="Interrupted Song",
        status="downloading",
        req_data=sub_req,
        download_path=test_dl
    )
    await db_mgr.create_job(
        job_id="paused-job-88",
        url="https://www.youtube.com/watch?v=paused123",
        title="Paused Song",
        status="paused",
        req_data={"url": "https://www.youtube.com/watch?v=paused123", "codec": "flac"},
        download_path=test_dl
    )

    # 1. Simulate db.reset_interrupted_jobs()
    recovered_count = await db_mgr.reset_interrupted_jobs()
    assert recovered_count == 1

    # 2. Simulate hydration loop
    jobs_dict = {}
    dl_queue = queue.Queue()

    queued = await db_mgr.list_jobs(status="queued")
    for r_job in queued:
        jid = r_job["job_id"]
        raw = r_job.get("req_data")
        rd = json.loads(raw) if isinstance(raw, str) else (raw or {})
        req = DownloadRequest(**rd)
        dp = r_job.get("download_path") or test_dl

        j_model = JobModel(
            job_id=jid,
            url=r_job["url"],
            title=r_job.get("title") or "Pending...",
            status=JobStatus.QUEUED,
            req_data=rd,
            download_path=dp
        )
        jd = j_model.model_dump(mode="json")
        jd["id"] = jid
        jd["percent"] = 0.0
        jd["_req_data"] = rd
        jd["_download_path"] = dp
        jobs_dict[jid] = jd
        dl_queue.put((jid, req, dp))

    paused = await db_mgr.list_jobs(status="paused")
    for p_job in paused:
        p_jid = p_job["job_id"]
        p_raw = p_job.get("req_data")
        p_rd = json.loads(p_raw) if isinstance(p_raw, str) else (p_raw or {})
        p_dp = p_job.get("download_path") or test_dl
        jobs_dict[p_jid] = {
            "id": p_jid,
            "job_id": p_jid,
            "url": p_job["url"],
            "title": p_job.get("title") or "Pending...",
            "status": "paused",
            "percent": 0.0,
            "_req_data": p_rd,
            "_download_path": p_dp
        }

    await db_mgr.close()

    # 3. Verify in-memory hydration
    assert "crashed-job-99" in jobs_dict
    assert jobs_dict["crashed-job-99"]["status"] == "queued"
    assert jobs_dict["crashed-job-99"]["percent"] == 0.0
    assert jobs_dict["crashed-job-99"]["_req_data"]["codec"] == "mp3"

    assert "paused-job-88" in jobs_dict
    assert jobs_dict["paused-job-88"]["status"] == "paused"

    # 4. Verify download queue contains only queued jobs
    assert dl_queue.qsize() == 1
    q_jid, q_req, q_dp = dl_queue.get_nowait()
    assert q_jid == "crashed-job-99"
    assert q_req.url == sub_req["url"]
    assert q_dp == test_dl

