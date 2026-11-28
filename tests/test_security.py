import os
import pytest
from starlette.testclient import TestClient
from app import app, is_safe_managed_file


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_security_headers_present(client):
    res = client.get("/")
    assert res.status_code == 200
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert res.headers.get("x-frame-options") == "DENY"
    assert res.headers.get("referrer-policy") == "same-origin"
    assert "geolocation=()" in res.headers.get("permissions-policy", "")
    assert "default-src 'self'" in res.headers.get("content-security-policy", "")


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file.mp3",
        "http://127.0.0.1:8000/api/settings",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost:8080/admin",
        "http://192.168.1.1/router",
    ],
)
def test_ssrf_and_scheme_blocked_on_inspect_and_download(client, bad_url):
    inspect_res = client.post("/api/inspect", json={"url": bad_url})
    assert inspect_res.status_code == 400

    dl_res = client.post("/api/download", json={"url": bad_url})
    assert dl_res.status_code == 200
    assert dl_res.json()["status"] == "error"


def test_settings_rejects_system_and_empty_paths(client):
    empty_res = client.post("/api/settings", json={"download_path": "   "})
    assert empty_res.status_code == 400

    bad_path = r"C:\Windows\System32\test_dl" if os.name == "nt" else "/etc/test_dl"
    sys_res = client.post("/api/settings", json={"download_path": bad_path})
    assert sys_res.status_code == 400


def test_is_safe_managed_file_boundary():
    outside = r"C:\Windows\System32\drivers\etc\hosts" if os.name == "nt" else "/etc/passwd"
    assert is_safe_managed_file(outside) is False
