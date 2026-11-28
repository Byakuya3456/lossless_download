"""
tests/test_websocket_telemetry.py - Verification for WebSocket Telemetry & Proxy State Synchronization.
"""

import json
import time
import pytest
from starlette.testclient import TestClient
from app import app, proxy_manager, serialize_job_for_broadcast


def test_serialize_job_for_broadcast_direct():
    """Verify that serialize_job_for_broadcast enriches direct connection job and removes private keys."""
    raw_job = {
        "id": "job-123",
        "url": "https://example.com/test",
        "title": "Test Title",
        "status": "downloading",
        "percent": 50.0,
        "speed": "1.0 MB/s",
        "eta": "00:10",
        "proxy_id": "direct",
        "retry_count": 0,
        "_req_data": {"secret": "private"},
        "_download_path": "/internal/path"
    }
    serialized = serialize_job_for_broadcast(raw_job)

    # 1. Private fields stripped
    assert "_req_data" not in serialized
    assert "_download_path" not in serialized

    # 2. Telemetry enriched
    assert serialized["proxy_display"] == "Direct (Host IP)"
    assert serialized["proxy_status"] == "direct"
    assert serialized["retry_count"] == 0
    assert serialized["is_retrying"] is False


def test_serialize_job_for_broadcast_proxy_retry():
    """Verify that serialize_job_for_broadcast indicates active retry swap."""
    raw_job = {
        "id": "job-456",
        "url": "https://example.com/test",
        "title": "Test Retry",
        "status": "downloading",
        "percent": 15.0,
        "speed": "2.0 MB/s",
        "eta": "00:20",
        "proxy_id": "px_nonexistent",
        "retry_count": 2,
    }
    serialized = serialize_job_for_broadcast(raw_job)
    assert serialized["retry_count"] == 2
    assert serialized["is_retrying"] is True
    assert "px_nonex" in serialized["proxy_display"]


def test_websocket_initial_snapshot():
    """Verify that connecting to /ws/jobs immediately receives jobs_update and proxy_update."""
    client = TestClient(app)
    with client.websocket_connect("/ws/jobs") as ws:
        # Message 1: Initial jobs snapshot with proxy_summary
        msg1_raw = ws.receive_text()
        msg1 = json.loads(msg1_raw)
        assert msg1["type"] == "jobs_update"
        assert "jobs" in msg1
        assert "proxy_summary" in msg1
        assert "total_count" in msg1["proxy_summary"]

        # Message 2: Initial proxy telemetry snapshot
        msg2_raw = ws.receive_text()
        msg2 = json.loads(msg2_raw)
        assert msg2["type"] == "proxy_update"
        assert "summary" in msg2
        assert "proxies" in msg2
        assert isinstance(msg2["proxies"], list)


def test_websocket_control_ping():
    """Verify client ping control command returns pong."""
    client = TestClient(app)
    with client.websocket_connect("/ws/jobs") as ws:
        # Drain initial snapshots
        ws.receive_text()
        ws.receive_text()

        # Send ping
        ws.send_text(json.dumps({"action": "ping"}))
        resp_raw = ws.receive_text()
        resp = json.loads(resp_raw)
        assert resp["type"] == "pong"
        assert "time" in resp


def test_websocket_control_refresh_proxies():
    """Verify client refresh_proxies control command returns fresh proxy_update."""
    client = TestClient(app)
    with client.websocket_connect("/ws/jobs") as ws:
        # Drain initial snapshots
        ws.receive_text()
        ws.receive_text()

        # Request proxy telemetry refresh
        ws.send_text(json.dumps({"action": "refresh_proxies"}))
        resp_raw = ws.receive_text()
        resp = json.loads(resp_raw)
        assert resp["type"] == "proxy_update"
        assert "summary" in resp
        assert "proxies" in resp
