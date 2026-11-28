import time
import pytest
from typing import Optional, Dict, List, Any
from urllib.parse import urlparse

# Try importing core.proxy_manager and models.proxy if already implemented
try:
    from models.proxy import ProxyNode, ProxyLease, CircuitState
    from core.proxy_manager import (
        ProxyManager,
        parse_proxy_uri,
        ProxyExhaustedError,
        ProxyType,
        CanaryResult,
        CanaryPinger,
        inject_gateway_session,
    )
    CORE_PROXY_AVAILABLE = True
except ImportError:
    from enum import Enum

    class CircuitState(str, Enum):
        CLOSED = "closed"
        DEGRADED = "degraded"
        OPEN = "open"
        HALF_OPEN = "half_open"

    class ProxyExhaustedError(Exception):
        """Raised when all proxies are quarantined and direct fallback is disabled."""
        pass

    class ProxyNode:
        def __init__(
            self,
            proxy_id: str,
            raw_url: str,
            protocol: str,
            host: str,
            port: int,
            username: Optional[str] = None,
            password: Optional[str] = None,
            status: CircuitState = CircuitState.CLOSED,
            latency_ms: float = 0.0,
            fail_streak: int = 0,
            cooldown_until: float = 0.0,
            last_checked_at: float = 0.0
        ):
            self.proxy_id = proxy_id
            self.raw_url = raw_url
            self.protocol = protocol
            self.host = host
            self.port = port
            self.username = username
            self.password = password
            self.status = status
            self.latency_ms = latency_ms
            self.fail_streak = fail_streak
            self.cooldown_until = cooldown_until
            self.last_checked_at = last_checked_at

        @property
        def connection_url(self) -> str:
            if self.username and self.password:
                return f"{self.protocol}://{self.username}:{self.password}@{self.host}:{self.port}"
            return f"{self.protocol}://{self.host}:{self.port}"

    class ProxyLease:
        def __init__(self, lease_id: str, proxy: ProxyNode, job_id: str):
            self.lease_id = lease_id
            self.proxy = proxy
            self.proxy_id = proxy.proxy_id
            self.job_id = job_id
            self.created_at = time.time()

    def parse_proxy_uri(raw: str) -> Optional[ProxyNode]:
        """Normalizes various proxy formats (HTTP, SOCKS, ip:port:user:pass) into ProxyNode."""
        raw = raw.strip()
        if not raw:
            return None

        # Format 1: Provider export format: ip:port:user:pass
        parts = raw.split(":")
        if len(parts) == 4 and not raw.startswith(("http://", "https://", "socks")):
            host, port_str, user, password = parts
            try:
                port = int(port_str)
                if not (1 <= port <= 65535):
                    return None
                proxy_id = f"proxy_{host}_{port}"
                return ProxyNode(
                    proxy_id=proxy_id,
                    raw_url=f"http://{user}:{password}@{host}:{port}",
                    protocol="http",
                    host=host,
                    port=port,
                    username=user,
                    password=password
                )
            except ValueError:
                return None

        # Format 2: Standard URI format or plain host:port
        target = raw
        if "://" not in target:
            target = "http://" + target

        try:
            parsed = urlparse(target)
            if not parsed.hostname or not parsed.port:
                return None
            if not (1 <= parsed.port <= 65535):
                return None
            proto = parsed.scheme.lower()
            if proto not in ["http", "https", "socks4", "socks5", "socks5h"]:
                return None

            proxy_id = f"proxy_{parsed.hostname}_{parsed.port}"
            return ProxyNode(
                proxy_id=proxy_id,
                raw_url=target,
                protocol=proto,
                host=parsed.hostname,
                port=parsed.port,
                username=parsed.username,
                password=parsed.password
            )
        except Exception:
            return None

    class ProxyManager:
        def __init__(
            self,
            cooldown_base_seconds: int = 120,
            max_fail_streak: int = 3,
            allow_direct_fallback: bool = True
        ):
            self.cooldown_base = cooldown_base_seconds
            self.max_fail_streak = max_fail_streak
            self.allow_direct_fallback = allow_direct_fallback
            self.pool: Dict[str, ProxyNode] = {}
            self.leases: Dict[str, ProxyNode] = {}  # job_id -> leased ProxyNode

        def add_proxy(self, raw_proxy: str) -> Optional[ProxyNode]:
            node = parse_proxy_uri(raw_proxy)
            if node:
                self.pool[node.proxy_id] = node
            return node

        def acquire_proxy(self, job_id: str) -> Optional[ProxyLease]:
            # Track-sticky: check if already leased to this job
            if job_id in self.leases:
                node = self.leases[job_id]
                # If still viable, reuse same proxy
                if node.status in [CircuitState.CLOSED, CircuitState.DEGRADED, CircuitState.HALF_OPEN]:
                    return ProxyLease(lease_id=f"lease_{job_id}", proxy=node, job_id=job_id)

            now = time.time()
            candidates = []
            for node in self.pool.values():
                if node.status == CircuitState.OPEN and now >= node.cooldown_until:
                    node.status = CircuitState.HALF_OPEN

                if node.status in [CircuitState.CLOSED, CircuitState.DEGRADED, CircuitState.HALF_OPEN]:
                    candidates.append(node)

            if not candidates:
                if self.allow_direct_fallback:
                    return None  # Direct connection allowed
                raise ProxyExhaustedError("All proxies are quarantined and direct fallback is disabled")

            # Selection: prefer CLOSED, then lowest latency
            selected = min(
                candidates,
                key=lambda p: (0 if p.status == CircuitState.CLOSED else 1, p.latency_ms)
            )
            self.leases[job_id] = selected
            return ProxyLease(lease_id=f"lease_{job_id}", proxy=selected, job_id=job_id)

        def report_success(self, proxy_id: str, latency_ms: float):
            node = self.pool.get(proxy_id)
            if node:
                node.status = CircuitState.CLOSED
                node.fail_streak = 0
                node.latency_ms = latency_ms
                node.last_checked_at = time.time()

        def report_failure(self, proxy_id: str, error_type: str = "generic", status_code: Optional[int] = None) -> bool:
            node = self.pool.get(proxy_id)
            if not node:
                return False

            node.fail_streak += 1
            node.last_checked_at = time.time()

            # Immediate trip on 429/403 or exceeding threshold
            if status_code in [429, 403] or node.fail_streak >= self.max_fail_streak:
                node.status = CircuitState.OPEN
                cooldown = self.cooldown_base * (2 ** max(0, node.fail_streak - 1))
                node.cooldown_until = time.time() + cooldown
            else:
                node.status = CircuitState.DEGRADED

            # Check if alternative healthy proxy exists
            has_alternative = any(
                p.status in [CircuitState.CLOSED, CircuitState.DEGRADED]
                for p in self.pool.values() if p.proxy_id != proxy_id
            )
            return has_alternative

        def release_proxy(self, lease: ProxyLease):
            if lease.job_id in self.leases:
                del self.leases[lease.job_id]

    CORE_PROXY_AVAILABLE = False


# =====================================================================
# URI Parsing & Normalization Tests
# =====================================================================

def test_parse_plain_host_port():
    """Test parsing standard host:port with default HTTP protocol."""
    node = parse_proxy_uri("192.168.1.100:8080")
    assert node is not None
    assert node.host == "192.168.1.100"
    assert node.port == 8080
    assert node.protocol == "http"
    assert node.username is None
    assert node.connection_url == "http://192.168.1.100:8080"

def test_parse_protocols():
    """Test parsing HTTP, HTTPS, SOCKS4, SOCKS5, and SOCKS5h protocols."""
    cases = [
        ("http://proxy.example.com:3128", "http", "proxy.example.com", 3128),
        ("https://secure.example.com:8443", "https", "secure.example.com", 8443),
        ("socks4://127.0.0.1:1080", "socks4", "127.0.0.1", 1080),
        ("socks5://10.0.0.5:1080", "socks5", "10.0.0.5", 1080),
        ("socks5h://socks.internal:1080", "socks5h", "socks.internal", 1080),
    ]
    for raw, proto, host, port in cases:
        node = parse_proxy_uri(raw)
        assert node is not None
        assert node.protocol == proto
        assert node.host == host
        assert node.port == port

def test_parse_provider_export_format():
    """Test parsing provider format ip:port:user:pass."""
    node = parse_proxy_uri("198.51.100.10:8000:admin:secretpass")
    assert node is not None
    assert node.host == "198.51.100.10"
    assert node.port == 8000
    assert node.username == "admin"
    assert node.password == "secretpass"
    assert node.connection_url == "http://admin:secretpass@198.51.100.10:8000"

def test_parse_rotating_gateway_with_session():
    """Test commercial rotating gateway with session UUID in username."""
    raw = "http://user-session_xyz123:mypassword@gateway.webshare.io:9999"
    node = parse_proxy_uri(raw)
    assert node is not None
    assert node.host == "gateway.webshare.io"
    assert node.port == 9999
    assert node.username == "user-session_xyz123"
    assert node.password == "mypassword"

@pytest.mark.parametrize("invalid_raw", [
    "",
    "   ",
    "not-a-proxy",
    "http://",
    "ftp://192.168.1.1:8080",
    "192.168.1.1:notaport",
    "192.168.1.1:70000",  # Out of range port
    "192.168.1.1:-5",
])
def test_parse_invalid_proxy_formats(invalid_raw):
    """Test rejection of malformed or unsupported proxy strings."""
    assert parse_proxy_uri(invalid_raw) is None


# =====================================================================
# Circuit Breaker FSM & Cooldown Tests
# =====================================================================

def test_circuit_breaker_transitions_to_degraded():
    """Test transient single failure transitions CLOSED -> DEGRADED."""
    pm = ProxyManager(max_fail_streak=3)
    node = pm.add_proxy("http://192.168.1.10:8080")
    assert node.status == CircuitState.CLOSED

    # 1 failure (< max_fail_streak)
    pm.report_failure(node.proxy_id, error_type="timeout", status_code=None)
    assert node.status == CircuitState.DEGRADED
    assert node.fail_streak == 1

def test_circuit_breaker_trips_to_open_on_threshold():
    """Test consecutive failures trip DEGRADED -> OPEN with cooldown."""
    pm = ProxyManager(cooldown_base_seconds=60, max_fail_streak=3)
    node = pm.add_proxy("http://192.168.1.10:8080")

    pm.report_failure(node.proxy_id)
    pm.report_failure(node.proxy_id)
    assert node.status == CircuitState.DEGRADED

    # 3rd failure trips circuit breaker
    pm.report_failure(node.proxy_id)
    assert node.status == CircuitState.OPEN
    assert node.fail_streak == 3
    assert node.cooldown_until > time.time()

def test_circuit_breaker_immediate_trip_on_429_or_403():
    """Test that HTTP 429 / 403 immediately trips proxy to OPEN regardless of streak."""
    pm = ProxyManager(cooldown_base_seconds=120)
    node = pm.add_proxy("http://192.168.1.10:8080")

    pm.report_failure(node.proxy_id, error_type="rate_limited", status_code=429)
    assert node.status == CircuitState.OPEN
    assert node.fail_streak == 1

def test_circuit_breaker_half_open_probe_recovery():
    """Test expired cooldown allows HALF-OPEN probe and reset to CLOSED on success."""
    pm = ProxyManager(cooldown_base_seconds=1)
    node = pm.add_proxy("http://192.168.1.10:8080")

    # Trip to OPEN
    pm.report_failure(node.proxy_id, status_code=403)
    assert node.status == CircuitState.OPEN

    # Manually expire cooldown
    node.cooldown_until = time.time() - 1

    # Lease attempt should transition to HALF-OPEN
    lease = pm.acquire_proxy("test-job-recovery")
    assert lease is not None
    assert node.status == CircuitState.HALF_OPEN

    # Reporting canary success resets to CLOSED and clears streak
    pm.report_success(node.proxy_id, latency_ms=180.5)
    assert node.status == CircuitState.CLOSED
    assert node.fail_streak == 0
    assert node.latency_ms == 180.5


# =====================================================================
# Track-Sticky Leasing Tests
# =====================================================================

def test_track_sticky_leasing_consistency():
    """Test that the same job_id always receives the identical proxy lease."""
    pm = ProxyManager()
    p1 = pm.add_proxy("http://10.0.0.1:8080")
    p2 = pm.add_proxy("http://10.0.0.2:8080")

    # First lease for job-42
    lease1 = pm.acquire_proxy("job-42")
    assert lease1 is not None

    # Second lease call for job-42 must return the EXACT same proxy
    lease2 = pm.acquire_proxy("job-42")
    assert lease2 is not None
    assert lease1.proxy_id == lease2.proxy_id
    assert lease1.proxy.host == lease2.proxy.host

def test_release_proxy_cleans_job_binding():
    """Test releasing a proxy frees the job lease."""
    pm = ProxyManager()
    p1 = pm.add_proxy("http://10.0.0.1:8080")

    lease = pm.acquire_proxy("job-temp")
    assert "job-temp" in pm.leases

    pm.release_proxy(lease)
    assert "job-temp" not in pm.leases


# =====================================================================
# Fallback Hierarchy & Safe Pause Tests
# =====================================================================

def test_direct_fallback_allowed_returns_none_when_exhausted():
    """Test when all proxies are OPEN, allow_direct_fallback=True returns None (direct connection)."""
    pm = ProxyManager(allow_direct_fallback=True)
    p1 = pm.add_proxy("http://10.0.0.1:8080")
    pm.report_failure(p1.proxy_id, status_code=429)

    # All proxies OPEN -> returns None
    lease = pm.acquire_proxy("job-fallback")
    assert lease is None

def test_direct_fallback_disabled_raises_error_to_pause_queue():
    """Test when all proxies are OPEN, allow_direct_fallback=False raises ProxyExhaustedError."""
    pm = ProxyManager(allow_direct_fallback=False)
    p1 = pm.add_proxy("http://10.0.0.1:8080")
    pm.report_failure(p1.proxy_id, status_code=429)

    with pytest.raises(ProxyExhaustedError):
        pm.acquire_proxy("job-pause")


# =====================================================================
# Commercial Rotating Gateway Session ID Formatting Tests
# =====================================================================

def test_gateway_session_injection_placeholders():
    """Test dynamic session injection into username placeholders (<uuid>, {session_id})."""
    # 1. <uuid> placeholder
    raw1 = "http://user-session_<uuid>:secretpass@gateway.webshare.io:9999"
    node1 = parse_proxy_uri(raw1)
    assert node1 is not None
    assert node1.proxy_type == ProxyType.ROTATING_GATEWAY
    assert node1.is_rotating_gateway is True
    assert "user-session_track42" in node1.get_connection_url(session_id="track42")

    # 2. {session_id} placeholder
    raw2 = "http://customer-xyz-session_{session_id}:mypass@lum-superproxy.io:22225"
    node2 = parse_proxy_uri(raw2)
    assert node2 is not None
    assert node2.proxy_type == ProxyType.ROTATING_GATEWAY
    assert "customer-xyz-session_job99" in node2.get_connection_url(session_id="job99")


def test_gateway_session_injection_existing_session_tag():
    """Test dynamic substitution of existing session tag values."""
    raw = "http://user-session_oldtoken123:pass@smartproxy.com:7000"
    node = parse_proxy_uri(raw)
    assert node is not None
    assert node.proxy_type == ProxyType.ROTATING_GATEWAY
    # Should replace oldtoken123 with new track session
    assert "user-session_newtrack88" in node.get_connection_url(session_id="newtrack88")


def test_gateway_session_injection_append_for_known_domain():
    """Test auto-appending session tag for known commercial gateways without session markers."""
    raw = "http://myuser:mypass@proxy.oxylabs.io:8001"
    node = parse_proxy_uri(raw)
    assert node is not None
    assert node.proxy_type == ProxyType.ROTATING_GATEWAY
    assert "myuser-session_dl_job_1" in node.get_connection_url(session_id="dl_job_1")


def test_gateway_session_retry_token_increment():
    """Test that retry count appends _r1, _r2 to force clean residential IP on retry."""
    pm = ProxyManager()
    node = pm.add_proxy("http://user-session_<uuid>:pass@gateway.webshare.io:9999")
    
    # Attempt 0: initial lease (clean job token with no _r tag)
    lease0 = pm.acquire_proxy(job_id="jobtest", retry_count=0)
    assert "user-session_jobtest" in lease0.proxy_url
    assert "_r" not in lease0.proxy_url

    # Release and acquire with retry_count=1
    pm.release_proxy("jobtest")
    lease1 = pm.acquire_proxy(job_id="jobtest", retry_count=1)
    assert "user-session_jobtest_r1" in lease1.proxy_url

    pm.release_proxy("jobtest")
    lease2 = pm.acquire_proxy(job_id="jobtest", retry_count=2)
    assert "user-session_jobtest_r2" in lease2.proxy_url


# =====================================================================
# Dual-Tier Active Canary Health Checker Tests
# =====================================================================

@pytest.mark.asyncio
async def test_canary_tier1_success_and_tier2_204(monkeypatch):
    """Test dual-tier canary when Tier 1 and Tier 2 both succeed."""
    pm = ProxyManager()
    node = pm.add_proxy("http://192.168.1.1:8080")
    pinger = pm.pinger

    class DummyResponse:
        def __init__(self, status_code, text, url="https://www.youtube.com/generate_204"):
            self.status_code = status_code
            self.text = text
            self.url = url

        def json(self):
            return {"origin": "198.51.100.25"}

    class DummyAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, *args, **kwargs):
            from urllib.parse import urlparse
            host = (urlparse(url).hostname or "").lower()
            if host == "cloudflare.com" or host.endswith(".cloudflare.com"):
                return DummyResponse(200, "ip=198.51.100.25\nloc=US\n")
            elif host == "youtube.com" or host.endswith(".youtube.com"):
                return DummyResponse(204, "")
            return DummyResponse(404, "")

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", DummyAsyncClient)

    result = await pinger.probe_proxy(node)
    assert result.success is True
    assert result.tier1_ok is True
    assert result.tier2_ok is True
    assert result.egress_ip == "198.51.100.25"
    assert result.country_code == "US"
    assert result.status_code == 204

    pm.handle_canary_result(result)
    assert node.status == CircuitState.CLOSED
    assert node.egress_ip == "198.51.100.25"
    assert node.fail_streak == 0
    assert node.successful_checks == 1


@pytest.mark.asyncio
async def test_canary_tier1_failure_skips_tier2(monkeypatch):
    """Test that Tier 1 failure prevents unneeded probes to YouTube."""
    pm = ProxyManager()
    node = pm.add_proxy("http://192.168.1.1:8080")
    pinger = pm.pinger

    class FailingAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, *args, **kwargs):
            import httpx
            raise httpx.ConnectTimeout("Connection timed out")

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", FailingAsyncClient)

    result = await pinger.probe_proxy(node)
    assert result.success is False
    assert result.tier1_ok is False
    assert result.tier2_ok is False
    assert result.error_type == "tier1_connectivity_failure"

    pm.handle_canary_result(result)
    assert node.fail_streak == 1


@pytest.mark.asyncio
async def test_canary_tier2_429_trips_circuit_breaker(monkeypatch):
    """Test that YouTube HTTP 429 immediately trips proxy to OPEN quarantine."""
    pm = ProxyManager(cooldown_base_seconds=100)
    node = pm.add_proxy("http://192.168.1.1:8080")
    pinger = pm.pinger

    class DummyResponse:
        def __init__(self, status_code, text, url):
            self.status_code = status_code
            self.text = text
            self.url = url

    class RateLimitedClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, *args, **kwargs):
            from urllib.parse import urlparse
            host = (urlparse(url).hostname or "").lower()
            if host == "cloudflare.com" or host.endswith(".cloudflare.com"):
                return DummyResponse(200, "ip=198.51.100.25\nloc=DE\n", url)
            elif host == "youtube.com" or host.endswith(".youtube.com"):
                return DummyResponse(429, "Too Many Requests", url)
            return DummyResponse(404, "", url)

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", RateLimitedClient)

    result = await pinger.probe_proxy(node)
    assert result.success is False
    assert result.tier1_ok is True
    assert result.tier2_ok is False
    assert result.status_code == 429

    pm.handle_canary_result(result)
    assert node.status == CircuitState.OPEN
    assert node.fail_streak == 1
    assert node.cooldown_until > time.time()


@pytest.mark.asyncio
async def test_canary_tier2_bot_challenge_detection(monkeypatch):
    """Test detection of Google sorry / CAPTCHA challenge pages."""
    pm = ProxyManager()
    node = pm.add_proxy("http://192.168.1.1:8080")
    pinger = pm.pinger

    class DummyResponse:
        def __init__(self, status_code, text, url):
            self.status_code = status_code
            self.text = text
            self.url = url

    class BotChallengeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, *args, **kwargs):
            from urllib.parse import urlparse
            host = (urlparse(url).hostname or "").lower()
            if host == "cloudflare.com" or host.endswith(".cloudflare.com"):
                return DummyResponse(200, "ip=198.51.100.25\nloc=NL\n", url)
            elif host == "youtube.com" or host.endswith(".youtube.com"):
                return DummyResponse(
                    200,
                    "Our systems have detected unusual traffic from your computer network. Please verify you are human.",
                    "https://www.google.com/sorry/index"
                )
            return DummyResponse(404, "", url)

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", BotChallengeClient)

    result = await pinger.probe_proxy(node)
    assert result.success is False
    assert result.is_bot_challenge is True
    assert result.error_type == "youtube_blocked"

    pm.handle_canary_result(result)
    assert node.status == CircuitState.OPEN


# =====================================================================
# Circuit Breaker FSM Full Lifecycle Tests
# =====================================================================

def test_circuit_breaker_full_fsm_lifecycle():
    """
    Test complete lifecycle:
    CLOSED -> DEGRADED -> OPEN (exponential cooldown) -> HALF_OPEN -> CLOSED
    """
    pm = ProxyManager(cooldown_base_seconds=60, max_fail_streak=3)
    node = pm.add_proxy("http://192.168.10.1:8080")
    assert node.status == CircuitState.CLOSED

    # 1. First transient failure -> DEGRADED
    has_alt = pm.report_failure(node.proxy_id, error_type="timeout")
    assert node.status == CircuitState.DEGRADED
    assert node.fail_streak == 1

    # 2. Second transient failure -> DEGRADED
    pm.report_failure(node.proxy_id, error_type="socket_drop")
    assert node.status == CircuitState.DEGRADED
    assert node.fail_streak == 2

    # 3. Third failure hits streak threshold -> OPEN with exponential cooldown
    pm.report_failure(node.proxy_id, error_type="timeout")
    assert node.status == CircuitState.OPEN
    assert node.fail_streak == 3
    # Cooldown for streak 3: 60 * 2^(3-1) = 240 seconds
    assert 235 <= (node.cooldown_until - time.time()) <= 245

    # 4. Expire cooldown to enter HALF_OPEN
    node.cooldown_until = time.time() - 5
    lease = pm.acquire_proxy("probe_job")
    assert lease is not None
    assert node.status == CircuitState.HALF_OPEN

    # 5. Success resets to CLOSED
    pm.report_success(node.proxy_id, latency_ms=120.0)
    assert node.status == CircuitState.CLOSED
    assert node.fail_streak == 0
    assert node.cooldown_until == 0.0


# =====================================================================
# Track-Sticky Multi-Job Balancing Tests
# =====================================================================

def test_track_sticky_multiple_concurrent_tracks_and_balancing():
    """
    Test track-stickiness and lease distribution across multiple jobs:
    - Multiple concurrent jobs receive balanced leases
    - Re-querying lease for an existing job returns identical proxy
    - Releasing frees capacity
    """
    pm = ProxyManager()
    p1 = pm.add_proxy("http://10.0.0.1:8080")
    p2 = pm.add_proxy("http://10.0.0.2:8080")
    p3 = pm.add_proxy("http://10.0.0.3:8080")

    # Acquire leases for 3 distinct jobs
    l1 = pm.acquire_proxy("job-1")
    l2 = pm.acquire_proxy("job-2")
    l3 = pm.acquire_proxy("job-3")

    # Ensure leases are distributed across distinct proxies
    leased_proxy_ids = {l1.proxy_id, l2.proxy_id, l3.proxy_id}
    assert len(leased_proxy_ids) == 3

    # Re-querying for job-1 and job-2 must return the exact same proxies
    l1_again = pm.acquire_proxy("job-1")
    l2_again = pm.acquire_proxy("job-2")
    assert l1_again.proxy_id == l1.proxy_id
    assert l2_again.proxy_id == l2.proxy_id

    # Release job-1
    pm.release_proxy("job-1")
    assert "job-1" not in pm.leases

    # Job-4 should pick p1 because p1 now has 0 active leases while p2 & p3 have 1
    l4 = pm.acquire_proxy("job-4")
    assert l4.proxy_id == l1.proxy_id


# =====================================================================
# Auto-Switching Retry Engine Integration Tests (run_download)
# =====================================================================

def test_clean_workspace_residuals_purges_partial_files(tmp_path):
    """Test clean_workspace_residuals removes .part, .ytdl, and .temp fragments."""
    from pathlib import Path
    from app import clean_workspace_residuals

    part_file = tmp_path / "track [123].mp3.part"
    ytdl_file = tmp_path / "track [123].ytdl"
    temp_file = tmp_path / "audio.temp"
    final_file = tmp_path / "cover.jpg"

    part_file.write_text("partial")
    ytdl_file.write_text("manifest")
    temp_file.write_text("temp")
    final_file.write_text("image")

    clean_workspace_residuals(tmp_path)

    assert not part_file.exists()
    assert not ytdl_file.exists()
    assert not temp_file.exists()
    assert final_file.exists()


def test_run_download_auto_switching_retry_on_429(tmp_path, monkeypatch):
    """
    Test auto-switching retry loop in run_download:
    - Attempt 0 on Proxy A fails with HTTP 429
    - Circuit breaker trips Proxy A to OPEN
    - Residual workspace files are cleaned
    - Attempt 1 switches to Proxy B and succeeds
    - Job finishes with status='done' and retry_count=1
    """
    from unittest.mock import MagicMock
    from models.job import DownloadRequest
    from app import run_download, jobs, proxy_manager
    import yt_dlp

    # Setup 2 proxies in proxy_manager
    proxy_manager.pool.clear()
    proxy_manager.leases.clear()
    proxy_manager._active_leases.clear()
    proxy_manager.allow_direct_fallback = True
    monkeypatch.setattr("app.get_cookies_with_selenium", lambda: True)
    monkeypatch.setattr("app.LAST_COOKIE_REFRESH", time.time())
    monkeypatch.setattr("app.get_cookies_with_selenium", lambda: True)
    monkeypatch.setattr("app.LAST_COOKIE_REFRESH", time.time())

    pA = proxy_manager.add_proxy("http://192.168.10.1:8080")
    pB = proxy_manager.add_proxy("http://192.168.10.2:8080")

    call_count = {"count": 0}

    class MockYoutubeDL:
        def __init__(self, opts):
            self.opts = opts
            self.params = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def add_post_processor(self, *args, **kwargs):
            pass

        def extract_info(self, url, download=True):
            call_count["count"] += 1
            current_proxy = self.opts.get("proxy")
            if current_proxy == pA.connection_url:
                raise yt_dlp.utils.DownloadError("ERROR: [youtube] dQw4w9WgXcQ: HTTP Error 429: Too Many Requests")
            elif current_proxy == pB.connection_url:
                return {
                    "title": "Never Gonna Give You Up",
                    "id": "dQw4w9WgXcQ",
                    "ext": "mp3",
                }
            raise RuntimeError(f"Unexpected proxy: {current_proxy}")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", MockYoutubeDL)

    # Mock finalize_job_file to avoid FFmpeg/file move dependencies
    dummy_target = tmp_path / "Never Gonna Give You Up.mp3"
    dummy_target.write_text("audio content")
    monkeypatch.setattr("app.finalize_job_file", lambda **kw: dummy_target)

    job_id = "test_retry_job_001"
    jobs[job_id] = {"status": "queued", "retry_count": 0}
    req = DownloadRequest(
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        codec="mp3",
        embed_thumbnail=False,
        embed_metadata=False,
    )

    run_download(job_id=job_id, req=req, download_path=str(tmp_path))

    # Assertions
    assert call_count["count"] == 2
    assert jobs[job_id]["status"] == "done"
    assert jobs[job_id]["retry_count"] == 1
    assert pA.status == CircuitState.OPEN
    assert pB.status == CircuitState.CLOSED


def test_run_download_non_proxy_error_fail_fast(tmp_path, monkeypatch):
    """
    Test that non-proxy errors (e.g. Video Private / ContentUnavailable)
    fail immediately without consuming retries or tripping proxy circuit breaker.
    """
    from models.job import DownloadRequest
    from app import run_download, jobs, proxy_manager
    import yt_dlp

    proxy_manager.pool.clear()
    proxy_manager.leases.clear()
    proxy_manager._active_leases.clear()
    proxy_manager.allow_direct_fallback = True
    monkeypatch.setattr("app.get_cookies_with_selenium", lambda: True)
    monkeypatch.setattr("app.LAST_COOKIE_REFRESH", time.time())

    pA = proxy_manager.add_proxy("http://192.168.10.1:8080")

    call_count = {"count": 0}

    class MockYoutubeDL:
        def __init__(self, opts):
            self.opts = opts
            self.params = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def add_post_processor(self, *args, **kwargs):
            pass

        def extract_info(self, url, download=True):
            call_count["count"] += 1
            raise yt_dlp.utils.DownloadError("ERROR: Private video. Sign in if you've been granted access")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", MockYoutubeDL)

    job_id = "test_fail_fast_job"
    jobs[job_id] = {"status": "queued", "retry_count": 0}
    req = DownloadRequest(
        url="https://www.youtube.com/watch?v=private123",
        codec="mp3",
        embed_thumbnail=False,
        embed_metadata=False,
    )

    run_download(job_id=job_id, req=req, download_path=str(tmp_path))

    # Should only attempt once and fail fast
    assert call_count["count"] == 1
    assert jobs[job_id]["status"] == "failed"
    assert jobs[job_id]["retry_count"] == 0
    # Proxy should NOT be tripped into OPEN
    assert pA.status != CircuitState.OPEN


def test_run_download_safe_pause_when_direct_fallback_disabled(tmp_path, monkeypatch):
    """
    Test zero-IP-leak guarantee:
    When all proxies are quarantined and allow_direct_fallback=False,
    job transitions to 'paused' without ever calling YoutubeDL on direct host IP.
    """
    from models.job import DownloadRequest
    from app import run_download, jobs, proxy_manager
    import yt_dlp

    proxy_manager.pool.clear()
    proxy_manager.leases.clear()
    proxy_manager._active_leases.clear()
    proxy_manager.allow_direct_fallback = False
    monkeypatch.setattr("app.get_cookies_with_selenium", lambda: True)
    monkeypatch.setattr("app.LAST_COOKIE_REFRESH", time.time())

    pA = proxy_manager.add_proxy("http://192.168.10.1:8080")
    proxy_manager.report_failure(pA.proxy_id, status_code=429)
    assert pA.status == CircuitState.OPEN

    ydl_called = {"called": False}

    class MockYoutubeDL:
        def __init__(self, opts):
            self.opts = opts
            self.params = opts
            ydl_called["called"] = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(yt_dlp, "YoutubeDL", MockYoutubeDL)

    job_id = "test_safe_pause_leak_free"
    jobs[job_id] = {"status": "queued"}
    req = DownloadRequest(
        url="https://www.youtube.com/watch?v=leaktest",
        codec="mp3",
        embed_thumbnail=False,
        embed_metadata=False,
    )

    run_download(job_id=job_id, req=req, download_path=str(tmp_path))

    assert ydl_called["called"] is False
    assert jobs[job_id]["status"] == "paused"
    assert "All proxies quarantined" in jobs[job_id]["error"]

