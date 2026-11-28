"""
tests/test_proxy_api.py - Comprehensive Unit & Integration Tests for Milestone 3 Proxy REST APIs.
"""

import json
import os
import sqlite3
from unittest.mock import AsyncMock, patch
import pytest
from starlette.testclient import TestClient

from app import app, proxy_manager, BASE_DIR
from core.database import db
from core.proxy_manager import CanaryResult, CircuitState, parse_proxy_uri


@pytest.fixture(autouse=True)
def clean_proxy_state(api_client):
    """Save and restore proxy pool, database, and proxies.txt around each test, and mock background pinger."""
    original_pool = dict(proxy_manager.pool)
    original_fallback = proxy_manager.allow_direct_fallback
    original_strat = proxy_manager.rotation_strategy
    original_interval = proxy_manager.canary_interval

    proxy_file = os.path.join(BASE_DIR, "proxies.txt")
    original_file_content = None
    if os.path.exists(proxy_file):
        with open(proxy_file, "r", encoding="utf-8") as f:
            original_file_content = f.read()

    # Clear in-memory pool for isolated test runs
    proxy_manager.pool.clear()

    # Clear proxies table in DB
    try:
        with sqlite3.connect(db.db_path) as conn:
            conn.execute("DELETE FROM proxies")
            conn.commit()
    except Exception:
        pass

    async def default_mock_probe(node, **kwargs):
        return CanaryResult(
            proxy_id=node.proxy_id,
            success=True,
            tier1_ok=True,
            tier2_ok=True,
            latency_ms=100.0,
            status_code=204,
            egress_ip=node.host,
        )

    with patch.object(proxy_manager.pinger, "probe_proxy", side_effect=default_mock_probe):
        yield

    # Teardown
    proxy_manager.pool.clear()
    try:
        with sqlite3.connect(db.db_path) as conn:
            conn.execute("DELETE FROM proxies")
            conn.commit()
    except Exception:
        pass

    proxy_manager.pool = original_pool
    proxy_manager.allow_direct_fallback = original_fallback
    proxy_manager.rotation_strategy = original_strat
    proxy_manager.canary_interval = original_interval

    if original_file_content is not None:
        with open(proxy_file, "w", encoding="utf-8") as f:
            f.write(original_file_content)
    elif os.path.exists(proxy_file):
        try:
            os.remove(proxy_file)
        except Exception:
            pass


def test_api_get_proxies_initial(api_client):
    """Test GET /api/proxies returns structured metrics and proxy list."""
    response = api_client.get("/api/proxies")
    assert response.status_code == 200
    data = response.json()

    assert "total_count" in data
    assert "healthy_count" in data
    assert "degraded_count" in data
    assert "open_count" in data
    assert "active_leases_count" in data
    assert "allow_direct_fallback" in data
    assert "rotation_strategy" in data
    assert "proxies" in data
    assert "summary" in data
    assert isinstance(data["proxies"], list)


def test_api_post_proxies_batch_formats(api_client):
    """Test POST /api/proxies accepts various valid proxy formats."""
    payload = {
        "proxies": [
            "1.2.3.4:8080",
            "user:secret@5.6.7.8:3128",
            "9.10.11.12:8000:admin:pass123",
        ]
    }
    response = api_client.post("/api/proxies", json=payload)
    assert response.status_code == 200
    data = response.json()

    assert data["status"] == "success"
    assert data["added_count"] == 3
    assert data["invalid_count"] == 0
    assert len(data["added_proxies"]) == 3

    # Verify nodes in proxy_manager
    p1 = parse_proxy_uri("1.2.3.4:8080")
    p2 = parse_proxy_uri("user:secret@5.6.7.8:3128")
    p3 = parse_proxy_uri("9.10.11.12:8000:admin:pass123")

    assert p1.proxy_id in proxy_manager.pool
    assert p2.proxy_id in proxy_manager.pool
    assert p3.proxy_id in proxy_manager.pool

    # Verify proxies.txt file content
    proxy_file = os.path.join(BASE_DIR, "proxies.txt")
    assert os.path.exists(proxy_file)
    with open(proxy_file, "r", encoding="utf-8") as f:
        content = f.read()
    assert "1.2.3.4:8080" in content
    assert "5.6.7.8:3128" in content
    assert "9.10.11.12:8000" in content


def test_api_get_proxies_password_masking(api_client):
    """Test GET /api/proxies masks credentials and never leaks cleartext password."""
    # Add an authenticated proxy
    api_client.post("/api/proxies", json={"proxies": ["user_alice:super_secret_pwd@198.51.100.22:8080"]})

    response = api_client.get("/api/proxies")
    assert response.status_code == 200
    data = response.json()

    target = next((p for p in data["proxies"] if p["host"] == "198.51.100.22"), None)
    assert target is not None
    assert target["display_url"] == "http://user_alice:***@198.51.100.22:8080"

    # Entire response JSON must NOT contain the cleartext password
    assert "super_secret_pwd" not in response.text


def test_api_post_proxies_raw_text_and_comments(api_client):
    """Test POST /api/proxies parsing multiline raw_text with comments and whitespace."""
    raw_text = """
    # Comments should be ignored
    // Another comment style
    192.168.10.5:8080
    
    socks5://proxyuser:p4ss@10.0.0.50:1080
    """
    response = api_client.post("/api/proxies", json={"raw_text": raw_text})
    assert response.status_code == 200
    data = response.json()
    assert data["added_count"] == 2
    assert data["invalid_count"] == 0


def test_api_post_proxies_duplicate_and_invalid(api_client):
    """Test duplicate detection and invalid format reporting."""
    # First insert valid proxy
    api_client.post("/api/proxies", json={"proxies": ["203.0.113.10:8080"]})

    # Now attempt re-inserting duplicate plus an invalid proxy
    response = api_client.post("/api/proxies", json={
        "proxies": ["203.0.113.10:8080", "invalid_host_no_port", "not-a-proxy:xyz"]
    })
    assert response.status_code == 200
    data = response.json()

    assert data["added_count"] == 0
    assert data["duplicate_count"] == 1
    assert data["invalid_count"] == 2
    assert len(data["errors"]) >= 2


def test_api_post_proxies_empty_payload(api_client):
    """Test empty payload returns HTTP 400."""
    response = api_client.post("/api/proxies", json={})
    assert response.status_code == 400
    assert "No proxy entries provided" in response.json()["detail"]


def test_api_delete_proxy(api_client):
    """Test DELETE /api/proxies/{proxy_id} removes proxy from pool, DB, and proxies.txt."""
    # Add a proxy first
    add_resp = api_client.post("/api/proxies", json={"proxies": ["172.16.0.5:8888"]})
    proxy_id = add_resp.json()["added_proxies"][0]["proxy_id"]

    assert proxy_id in proxy_manager.pool

    # Delete it
    del_resp = api_client.delete(f"/api/proxies/{proxy_id}")
    assert del_resp.status_code == 200
    del_data = del_resp.json()
    assert del_data["status"] == "success"
    assert del_data["proxy_id"] == proxy_id

    # Verify removed from pool
    assert proxy_id not in proxy_manager.pool

    # Verify removed from proxies.txt
    proxy_file = os.path.join(BASE_DIR, "proxies.txt")
    if os.path.exists(proxy_file):
        with open(proxy_file, "r", encoding="utf-8") as f:
            content = f.read()
        assert "172.16.0.5:8888" not in content


def test_api_delete_proxy_not_found(api_client):
    """Test deleting non-existent proxy returns HTTP 404."""
    response = api_client.delete("/api/proxies/non_existent_proxy_999")
    assert response.status_code == 404


def test_api_proxies_test_single(api_client):
    """Test on-demand canary check for a single proxy."""
    # Add proxy
    add_resp = api_client.post("/api/proxies", json={"proxies": ["198.51.100.99:3128"]})
    proxy_id = add_resp.json()["added_proxies"][0]["proxy_id"]

    mock_result = CanaryResult(
        proxy_id=proxy_id,
        success=True,
        tier1_ok=True,
        tier2_ok=True,
        latency_ms=145.2,
        egress_ip="198.51.100.99",
        country_code="US",
        status_code=204,
    )

    with patch.object(proxy_manager.pinger, "probe_proxy", new=AsyncMock(return_value=mock_result)):
        response = api_client.post("/api/proxies/test", json={"proxy_id": proxy_id})
        assert response.status_code == 200
        data = response.json()

        assert data["status"] == "success"
        assert data["tested_count"] == 1
        assert data["healthy_count"] == 1
        assert data["failed_count"] == 0
        assert len(data["results"]) == 1

        res = data["results"][0]
        assert res["proxy_id"] == proxy_id
        assert res["success"] is True
        assert res["latency_ms"] == 145.2
        assert res["status_code"] == 204
        assert res["egress_ip"] == "198.51.100.99"


def test_api_proxies_test_single_not_found(api_client):
    """Test testing non-existent proxy returns HTTP 404."""
    response = api_client.post("/api/proxies/test", json={"proxy_id": "ghost_proxy_id"})
    assert response.status_code == 404


def test_api_proxies_test_all(api_client):
    """Test on-demand batch canary check across all proxies."""
    api_client.post("/api/proxies", json={"proxies": ["1.1.1.1:8080", "2.2.2.2:8080"]})

    p1 = parse_proxy_uri("1.1.1.1:8080")
    p2 = parse_proxy_uri("2.2.2.2:8080")

    mock_results = [
        CanaryResult(proxy_id=p1.proxy_id, success=True, tier1_ok=True, tier2_ok=True, latency_ms=88.0, status_code=204),
        CanaryResult(proxy_id=p2.proxy_id, success=False, tier1_ok=False, tier2_ok=False, latency_ms=0.0, status_code=504, error_message="ConnectTimeout"),
    ]

    with patch.object(proxy_manager, "run_canary_cycle", new=AsyncMock(return_value=mock_results)):
        response = api_client.post("/api/proxies/test", json={})
        assert response.status_code == 200
        data = response.json()

        assert data["status"] == "success"
        assert data["tested_count"] == 2
        assert data["healthy_count"] == 1
        assert data["failed_count"] == 1
        assert len(data["results"]) == 2


def test_api_proxies_config_get(api_client):
    """Test GET /api/proxies/config returns current configuration."""
    response = api_client.get("/api/proxies/config")
    assert response.status_code == 200
    data = response.json()

    assert "allow_direct_fallback" in data
    assert "rotation_strategy" in data
    assert "canary_interval_seconds" in data
    assert "max_retries_per_job" in data
    assert "cooldown_base_seconds" in data
    assert "max_cooldown_seconds" in data


def test_api_proxies_config_update_valid(api_client):
    """Test POST /api/proxies/config updates settings and persists."""
    payload = {
        "allow_direct_fallback": False,
        "rotation_strategy": "least_latency",
        "canary_interval_seconds": 45,
        "max_retries_per_job": 5,
        "cooldown_base_seconds": 60,
        "max_cooldown_seconds": 600,
    }
    response = api_client.post("/api/proxies/config", json=payload)
    assert response.status_code == 200
    data = response.json()

    assert data["status"] == "success"
    cfg = data["config"]
    assert cfg["allow_direct_fallback"] is False
    assert cfg["rotation_strategy"] == "least_latency"
    assert cfg["canary_interval_seconds"] == 45
    assert cfg["max_retries_per_job"] == 5

    # Check live proxy_manager
    assert proxy_manager.allow_direct_fallback is False
    assert proxy_manager.rotation_strategy == "least_latency"
    assert proxy_manager.canary_interval == 45
    assert proxy_manager.max_retries_per_job == 5


def test_api_proxies_config_update_invalid(api_client):
    """Test validation errors on invalid proxy configuration values."""
    # Invalid rotation strategy
    r1 = api_client.post("/api/proxies/config", json={"rotation_strategy": "invalid_magic"})
    assert r1.status_code == 400
    assert "Invalid rotation_strategy" in r1.json()["detail"]

    # Canary interval < 5s
    r2 = api_client.post("/api/proxies/config", json={"canary_interval_seconds": 2})
    assert r2.status_code == 400

    # Negative retries
    r3 = api_client.post("/api/proxies/config", json={"max_retries_per_job": -1})
    assert r3.status_code == 400

    # Cooldown base < 5s
    r4 = api_client.post("/api/proxies/config", json={"cooldown_base_seconds": 1})
    assert r4.status_code == 400

    # Max cooldown < 10s
    r5 = api_client.post("/api/proxies/config", json={"max_cooldown_seconds": 3})
    assert r5.status_code == 400
