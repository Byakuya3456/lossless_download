"""
core/proxy_manager.py - Resilient ProxyManager Subsystem for local-downloader.

Features:
- Protocol parsing & normalization for all 3 proxy sources:
    1. Free/datacenter lists (http, https, socks4, socks5, socks5h)
    2. Authenticated private proxies (user:pass@host:port, host:port:user:pass)
    3. Commercial rotating gateway APIs (Webshare, BrightData, Smartproxy, Oxylabs)
       with dynamic track session ID parameter injection.
- Dual-tier active canary health checker (Tier 1: Cloudflare trace; Tier 2: YouTube generate_204).
- 4-state circuit breaker finite state machine (CLOSED, DEGRADED, OPEN, HALF_OPEN)
  with exponential cooldown backoff and EWMA latency smoothing.
- Track-sticky proxy leasing guaranteeing session persistence for YouTube googlevideo.com tokens.
- Multi-tier fallback (Primary Pool -> Secondary Gateway -> Direct Host IP -> Safe Pause).
- SQLite persistence & file synchronization with thread-safe concurrency.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
import logging
import os
import re
import socket
import threading
import time
import urllib.parse
import uuid
from typing import Any, Dict, List, Optional, Tuple, Union

import httpx

try:
    from models.proxy import (
        CircuitState,
        ProxyNode as BaseProxyNode,
        ProxyLease as BaseProxyLease,
    )
except ImportError:
    # Standalone fallback if models package is not installed
    class CircuitState(str, Enum):
        CLOSED = "closed"
        DEGRADED = "degraded"
        OPEN = "open"
        HALF_OPEN = "half_open"

    class BaseProxyNode:
        pass

    class BaseProxyLease:
        def __init__(self, lease_id: str, proxy: Any, job_id: str):
            self.lease_id = lease_id
            self.proxy = proxy
            self.proxy_id = getattr(proxy, "proxy_id", "")
            self.job_id = job_id
            self.created_at = time.time()

logger = logging.getLogger("local_downloader.proxy_manager")


class ProxyType(str, Enum):
    DATACENTER = "datacenter"              # Source 1: Free / static datacenter list
    PRIVATE = "private"                    # Source 2: Dedicated authenticated private proxy
    ROTATING_GATEWAY = "rotating_gateway"  # Source 3: Commercial rotating gateway with session injection


class ProxyExhaustedError(Exception):
    """Raised when all proxies are quarantined and direct fallback is disabled."""
    pass


# =====================================================================
# Provider Regexes & Gateway Definitions
# =====================================================================

PROVIDER_EXPORT_REGEX = re.compile(
    r"^(?:(?P<protocol>https?|socks[45]h?)://)?"
    r"(?P<host>\[[0-9a-fA-F:]+\]|(?:\d{1,3}\.){3}\d{1,3}|[a-zA-Z0-9.-]+):"
    r"(?P<port>\d{1,5}):"
    r"(?P<username>[^:\s]+):"
    r"(?P<password>.+)$"
)

USER_PASS_HOST_PORT_REGEX = re.compile(
    r"^(?P<username>[^:@\s]+):(?P<password>[^@\s]+)@"
    r"(?P<host>\[[0-9a-fA-F:]+\]|(?:\d{1,3}\.){3}\d{1,3}|[a-zA-Z0-9.-]+):"
    r"(?P<port>\d{1,5})/?$"
)

PLAIN_HOST_PORT_REGEX = re.compile(
    r"^(?P<host>\[[0-9a-fA-F:]+\]|(?:\d{1,3}\.){3}\d{1,3}|[a-zA-Z0-9.-]+):"
    r"(?P<port>\d{1,5})/?$"
)

SESSION_PLACEHOLDER_REGEX = re.compile(
    r"(<uuid>|<session_id>|{session_id}|{uuid}|{job_id})",
    re.IGNORECASE,
)

SESSION_TAG_REGEX = re.compile(
    r"(-session[-_]|-sessid[-_]|_session_|_sess_)(?P<token>[a-zA-Z0-9<>{}_-]+)",
    re.IGNORECASE,
)

KNOWN_GATEWAY_DOMAINS = (
    "webshare.io",
    "lum-superproxy.io",
    "brightdata.com",
    "smartproxy.com",
    "oxylabs.io",
    "proxyrack.net",
    "netnut.io",
    "packetstream.io",
    "iproyal.com",
    "soax.com",
)

ALLOWED_PROTOCOLS = {"http", "https", "socks4", "socks5", "socks5h"}


def inject_gateway_session(base_username: str, session_id: str) -> str:
    """
    Substitutes or appends dynamic track/job session ID into gateway username.
    Supports Webshare, BrightData, Smartproxy, Oxylabs, and generic templates.
    """
    if not base_username:
        return f"session_{session_id}"

    # 1. Direct placeholder substitution: user-session_<uuid> -> user-session_job123
    if SESSION_PLACEHOLDER_REGEX.search(base_username):
        return SESSION_PLACEHOLDER_REGEX.sub(session_id, base_username)

    # 2. Existing session tag replacement: user-session_xyz -> user-session_job123
    if SESSION_TAG_REGEX.search(base_username):
        return SESSION_TAG_REGEX.sub(r"\g<1>" + session_id, base_username)

    # 3. Append session tag for known gateway
    return f"{base_username}-session_{session_id}"


# =====================================================================
# Data Models: ProxyNode, ProxyLease, CanaryResult
# =====================================================================

class ProxyNode(BaseProxyNode):
    """
    Represents a proxy endpoint in the rotation pool with 4-state circuit breaker
    telemetry, EWMA latency tracking, and session parameter support.
    """
    proxy_id: str
    raw_url: str
    protocol: str
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None
    status: CircuitState = CircuitState.CLOSED
    latency_ms: float = 0.0
    fail_streak: int = 0
    cooldown_until: float = 0.0
    last_checked_at: float = 0.0

    # Extended telemetry fields with safe defaults
    proxy_type: ProxyType = ProxyType.DATACENTER
    session_template: Optional[str] = None
    egress_ip: Optional[str] = None
    country_code: Optional[str] = None
    total_checks: int = 0
    successful_checks: int = 0
    last_error: Optional[str] = None

    @property
    def connection_url(self) -> str:
        """Returns standard connection URL without dynamic session injection."""
        return self.get_connection_url(session_id=None)

    def get_connection_url(self, session_id: Optional[str] = None) -> str:
        """
        Dynamically constructs connection URL, injecting session_id into username
        if this is a rotating gateway.
        """
        user = self.username
        if user and session_id and self.proxy_type == ProxyType.ROTATING_GATEWAY:
            user = inject_gateway_session(user, session_id)

        if user and self.password is not None:
            safe_user = urllib.parse.quote(user, safe="-_.!~*'()")
            safe_pass = urllib.parse.quote(self.password, safe="-_.!~*'()")
            return f"{self.protocol}://{safe_user}:{safe_pass}@{self.host}:{self.port}"
        elif user:
            safe_user = urllib.parse.quote(user, safe="-_.!~*'()")
            return f"{self.protocol}://{safe_user}@{self.host}:{self.port}"
        return f"{self.protocol}://{self.host}:{self.port}"

    @property
    def is_rotating_gateway(self) -> bool:
        return self.proxy_type == ProxyType.ROTATING_GATEWAY

    @property
    def success_rate(self) -> float:
        if self.total_checks == 0:
            return 100.0
        return round((self.successful_checks / self.total_checks) * 100.0, 1)

    def update_ewma_latency(self, new_measurement: float, alpha: float = 0.3) -> float:
        """Applies Exponentially Weighted Moving Average (EWMA) for latency smoothing."""
        if self.latency_ms <= 0.0:
            self.latency_ms = round(float(new_measurement), 1)
        else:
            self.latency_ms = round(float(alpha * new_measurement + (1.0 - alpha) * self.latency_ms), 1)
        return self.latency_ms


class ProxyLease(BaseProxyLease):
    """
    Track-sticky proxy lease binding a proxy to a specific job ID for its entire
    lifecycle, preventing googlevideo.com &ip= token mismatch drops across fragments.
    """
    def __init__(
        self,
        lease_id: str,
        proxy: ProxyNode,
        job_id: str,
        retry_count: int = 0,
        session_id: Optional[str] = None,
    ):
        super().__init__(lease_id=lease_id, proxy=proxy, job_id=job_id)
        self.retry_count = retry_count
        clean_job_id = re.sub(r"[^a-zA-Z0-9_-]", "", session_id or job_id)
        if retry_count > 0:
            session_token = f"{clean_job_id}_r{retry_count}"
        else:
            session_token = clean_job_id

        self.proxy_url = proxy.get_connection_url(session_id=session_token)
        self.protocol = proxy.protocol
        self.auth_headers: Dict[str, str] = {}

    @property
    def connection_url(self) -> str:
        return self.proxy_url


@dataclass
class CanaryResult:
    proxy_id: str
    success: bool
    tier1_ok: bool
    tier2_ok: bool
    latency_ms: float = 0.0
    egress_ip: Optional[str] = None
    country_code: Optional[str] = None
    status_code: Optional[int] = None
    error_type: Optional[str] = None
    error_message: Optional[str] = None
    is_bot_challenge: bool = False
    checked_at: float = field(default_factory=time.time)


# =====================================================================
# Parser & Normalization
# =====================================================================

def parse_proxy_uri(raw: str) -> Optional[ProxyNode]:
    """
    Normalizes any proxy format into a structured, validated ProxyNode.
    Supports all 3 sources:
      1. Free/datacenter (host:port, http://, socks4://, socks5://, socks5h://)
      2. Authenticated private (user:pass@ip:port, ip:port:user:pass)
      3. Commercial rotating gateways with dynamic session templates
    """
    if not raw:
        return None
    raw = raw.strip()
    if not raw or raw.startswith(("#", "//")):
        return None

    protocol: str = "http"
    host: str = ""
    port: int = 0
    username: Optional[str] = None
    password: Optional[str] = None
    raw_url_normalized: str = raw

    # --- Case A: Provider export format: host:port:user:pass (no '@' in raw) ---
    if "@" not in raw and PROVIDER_EXPORT_REGEX.match(raw):
        m_provider = PROVIDER_EXPORT_REGEX.match(raw)
        protocol = m_provider.group("protocol") or "http"
        host = m_provider.group("host").strip("[]")
        port = int(m_provider.group("port"))
        username = m_provider.group("username")
        password = m_provider.group("password")
        raw_url_normalized = f"{protocol}://{username}:{password}@{host}:{port}"

    # --- Case B: user:pass@host:port without scheme ---
    elif "://" not in raw and USER_PASS_HOST_PORT_REGEX.match(raw):
        m_up = USER_PASS_HOST_PORT_REGEX.match(raw)
        protocol = "http"
        host = m_up.group("host").strip("[]")
        port = int(m_up.group("port"))
        username = m_up.group("username")
        password = m_up.group("password")
        raw_url_normalized = f"http://{username}:{password}@{host}:{port}"

    # --- Case C: Plain host:port without scheme ---
    elif "://" not in raw and PLAIN_HOST_PORT_REGEX.match(raw):
        m_hp = PLAIN_HOST_PORT_REGEX.match(raw)
        protocol = "http"
        host = m_hp.group("host").strip("[]")
        port = int(m_hp.group("port"))
        raw_url_normalized = f"http://{host}:{port}"

    # --- Case D: Standard URI with scheme ---
    else:
        target = raw
        if "://" not in target:
            target = "http://" + target
        try:
            parsed = urllib.parse.urlsplit(target)
            if not parsed.hostname or not parsed.port:
                return None
            protocol = parsed.scheme.lower()
            host = parsed.hostname.strip("[]")
            port = parsed.port
            username = urllib.parse.unquote(parsed.username) if parsed.username else None
            password = urllib.parse.unquote(parsed.password) if parsed.password is not None else None
            raw_url_normalized = target
        except Exception:
            return None

    # Validate port bounds and protocol whitelist
    if not (1 <= port <= 65535):
        return None
    if protocol.lower() not in ALLOWED_PROTOCOLS:
        return None

    # Source & Gateway Classification
    proxy_type = ProxyType.DATACENTER
    is_known_gw = any(host.lower().endswith(dom) for dom in KNOWN_GATEWAY_DOMAINS)
    has_session_tag = bool(username and (SESSION_PLACEHOLDER_REGEX.search(username) or SESSION_TAG_REGEX.search(username)))

    if is_known_gw or has_session_tag:
        proxy_type = ProxyType.ROTATING_GATEWAY
    elif username is not None:
        proxy_type = ProxyType.PRIVATE

    proxy_id = f"proxy_{host}_{port}"

    return ProxyNode(
        proxy_id=proxy_id,
        raw_url=raw_url_normalized,
        protocol=protocol.lower(),
        host=host,
        port=port,
        username=username,
        password=password,
        proxy_type=proxy_type,
        session_template=username if proxy_type == ProxyType.ROTATING_GATEWAY else None,
        status=CircuitState.CLOSED,
        latency_ms=0.0,
        fail_streak=0,
        cooldown_until=0.0,
        last_checked_at=0.0,
    )


# =====================================================================
# Dual-Tier Active Canary Health Checker
# =====================================================================

class CanaryPinger:
    """
    Executes dual-tier active health probes against proxy nodes:
    - Tier 1: Cloudflare trace / httpbin IP reflection (socket, TLS, egress IP)
    - Tier 2: YouTube generate_204 (anti-bot, CAPTCHA, TTFB latency)
    - Socket fallback for SOCKS4 via PySocks.
    """
    TIER1_PRIMARY_URL = "https://cloudflare.com/cdn-cgi/trace"
    TIER1_FALLBACK_URL = "https://httpbin.org/ip"
    TIER2_TARGET_URL = "https://www.youtube.com/generate_204"

    BROWSER_HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Mode": "no-cors",
        "Sec-Fetch-Site": "cross-site",
    }

    def __init__(
        self,
        tier1_timeout: float = 4.0,
        tier2_timeout: float = 5.0,
        concurrency_limit: int = 15,
    ):
        self.tier1_timeout = tier1_timeout
        self.tier2_timeout = tier2_timeout
        self.concurrency_limit = concurrency_limit
        self._semaphore: Optional[asyncio.Semaphore] = None

    def _get_semaphore(self) -> asyncio.Semaphore:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._semaphore is None or (loop and getattr(self._semaphore, "_loop", None) not in (None, loop)):
            self._semaphore = asyncio.Semaphore(self.concurrency_limit)
        return self._semaphore

    async def probe_proxy(self, proxy: ProxyNode) -> CanaryResult:
        """Execute bounded dual-tier health probe."""
        async with self._get_semaphore():
            if proxy.protocol.lower() == "socks4":
                return await self._probe_socks4(proxy)
            return await self._probe_httpx(proxy)

    async def _probe_httpx(self, proxy: ProxyNode) -> CanaryResult:
        proxy_url = proxy.connection_url

        # Tier 1: Universal Connectivity Probe
        t1_ok, egress_ip, country, t1_err = await self._run_tier1(proxy_url)
        if not t1_ok:
            return CanaryResult(
                proxy_id=proxy.proxy_id,
                success=False,
                tier1_ok=False,
                tier2_ok=False,
                error_type="tier1_connectivity_failure",
                error_message=t1_err,
            )

        # Tier 2: Target YouTube Canary Probe
        t2_ok, ttfb_ms, status_code, is_challenge, t2_err = await self._run_tier2(proxy_url)
        return CanaryResult(
            proxy_id=proxy.proxy_id,
            success=t2_ok,
            tier1_ok=True,
            tier2_ok=t2_ok,
            latency_ms=ttfb_ms,
            egress_ip=egress_ip,
            country_code=country,
            status_code=status_code,
            is_bot_challenge=is_challenge,
            error_type="youtube_blocked" if (is_challenge or status_code in (429, 403)) else (t2_err if not t2_ok else None),
            error_message=t2_err,
        )

    async def _run_tier1(self, proxy_url: str) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
        timeout = httpx.Timeout(self.tier1_timeout, connect=3.0)
        try:
            async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout) as client:
                try:
                    resp = await client.get(self.TIER1_PRIMARY_URL)
                    if resp.status_code == 200:
                        lines = dict(line.split("=", 1) for line in resp.text.splitlines() if "=" in line)
                        return True, lines.get("ip"), lines.get("loc"), None
                except Exception:
                    # Fallback to httpbin.org
                    resp = await client.get(self.TIER1_FALLBACK_URL)
                    if resp.status_code == 200:
                        data = resp.json()
                        ip = data.get("origin", "").split(",")[0].strip()
                        return True, ip, None, None
            return False, None, None, "Tier 1 probe returned non-200 status"
        except httpx.ConnectTimeout:
            return False, None, None, "Connection timed out during Tier 1 handshake"
        except httpx.ProxyError as e:
            return False, None, None, f"Proxy handshake/auth error: {e}"
        except Exception as e:
            return False, None, None, f"Tier 1 error: {type(e).__name__}: {e}"

    async def _run_tier2(self, proxy_url: str) -> Tuple[bool, float, Optional[int], bool, Optional[str]]:
        timeout = httpx.Timeout(self.tier2_timeout, connect=3.0, read=4.0)
        try:
            async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout) as client:
                t0 = time.perf_counter()
                resp = await client.get(
                    self.TIER2_TARGET_URL,
                    headers=self.BROWSER_HEADERS,
                    follow_redirects=True,
                )
                ttfb_ms = round((time.perf_counter() - t0) * 1000.0, 1)

                status = resp.status_code
                parsed_final = urllib.parse.urlparse(str(resp.url))
                final_host = (parsed_final.hostname or "").lower()
                final_path = parsed_final.path.lower()
                body_sample = resp.text[:2000].lower()

                # Bot challenge / CAPTCHA detection
                is_challenge = (
                    ((final_host == "google.com" or final_host.endswith(".google.com")) and final_path.startswith("/sorry"))
                    or final_host == "consent.youtube.com"
                    or "unusual traffic" in body_sample
                    or "verify you are human" in body_sample
                    or "recaptcha" in body_sample
                )

                if is_challenge:
                    return False, ttfb_ms, status, True, "YouTube bot challenge / CAPTCHA triggered"

                if status in (429, 403):
                    return False, ttfb_ms, status, False, f"YouTube HTTP {status} block"

                if status == 204:
                    return True, ttfb_ms, 204, False, None

                return False, ttfb_ms, status, False, f"Unexpected YouTube HTTP status {status}"
        except httpx.TimeoutException:
            return False, 0.0, None, False, "YouTube canary timed out (>5.0s)"
        except Exception as e:
            return False, 0.0, None, False, f"YouTube canary error: {type(e).__name__}: {e}"

    async def _probe_socks4(self, proxy: ProxyNode) -> CanaryResult:
        """PySocks fallback for SOCKS4 proxies."""
        def sync_socks4_check():
            try:
                import socks
                s = socks.socksocket()
                s.set_proxy(socks.PROXY_TYPE_SOCKS4, proxy.host, proxy.port, username=proxy.username)
                s.settimeout(self.tier1_timeout)
                t0 = time.perf_counter()
                s.connect(("cloudflare.com", 80))
                latency = round((time.perf_counter() - t0) * 1000.0, 1)
                s.close()
                return True, latency, None
            except Exception as e:
                return False, 0.0, str(e)

        ok, lat, err = await asyncio.to_thread(sync_socks4_check)
        return CanaryResult(
            proxy_id=proxy.proxy_id,
            success=ok,
            tier1_ok=ok,
            tier2_ok=ok,
            latency_ms=lat,
            error_message=err,
        )


# =====================================================================
# ProxyManager: Circuit Breaker FSM, Track-Sticky Leasing & Multi-Tier Fallback
# =====================================================================

class ProxyManager:
    """
    Production-ready proxy rotation manager with dual-tier canary health checking,
    4-state circuit breaker, EWMA latency tracking, track-sticky leasing, and SQLite sync.
    """
    def __init__(
        self,
        cooldown_base_seconds: int = 120,
        max_cooldown_seconds: int = 1800,
        max_fail_streak: int = 3,
        degraded_latency_threshold_ms: float = 3000.0,
        allow_direct_fallback: bool = True,
        canary_interval_seconds: int = 60,
        ewma_alpha: float = 0.3,
        bounded_concurrency: int = 15,
        rotation_strategy: str = "track_sticky",
        secondary_gateway_url: Optional[str] = None,
        max_retries_per_job: int = 3,
        db: Optional[Any] = None,
    ):
        self.cooldown_base = cooldown_base_seconds
        self.max_cooldown = max_cooldown_seconds
        self.max_fail_streak = max_fail_streak
        self.degraded_threshold_ms = degraded_latency_threshold_ms
        self.allow_direct_fallback = allow_direct_fallback
        self.canary_interval = canary_interval_seconds
        self.ewma_alpha = ewma_alpha
        self.rotation_strategy = rotation_strategy
        self.secondary_gateway_url = secondary_gateway_url
        self.max_retries_per_job = max_retries_per_job
        self.db = db
        self.state_version: int = 0  # Monotonic version bumped on any pool/telemetry change

        self.pool: Dict[str, ProxyNode] = {}
        # Synchronized dual lease views for compatibility
        self.leases: Dict[str, ProxyNode] = {}            # job_id -> leased ProxyNode
        self._active_leases: Dict[str, ProxyLease] = {}   # job_id -> leased ProxyLease

        self._lock = threading.RLock()
        self._rr_index = 0
        self.pinger = CanaryPinger(
            tier1_timeout=4.0,
            tier2_timeout=5.0,
            concurrency_limit=bounded_concurrency,
        )

        self._canary_task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    # --- Versioning & Telemetry ---
    def bump_state_version(self) -> int:
        """Thread-safe state version increment for WebSocket broadcast signaling."""
        with self._lock:
            self.state_version += 1
            return self.state_version

    def get_summary(self) -> Dict[str, Any]:
        """
        Returns structured summary metrics for WebSocket broadcast and REST API.
        Includes dual naming (canonical M3-1 and short aliases) for 100% frontend interoperability.
        """
        with self._lock:
            total = len(self.pool)
            healthy = sum(1 for p in self.pool.values() if p.status == CircuitState.CLOSED)
            degraded = sum(1 for p in self.pool.values() if p.status == CircuitState.DEGRADED)
            quarantined = sum(1 for p in self.pool.values() if p.status == CircuitState.OPEN)
            probing = sum(1 for p in self.pool.values() if p.status == CircuitState.HALF_OPEN)
            active_leases = len(self._active_leases)

            return {
                # M3-1 Canonical Model fields
                "total_count": total,
                "healthy_count": healthy,
                "degraded_count": degraded,
                "open_count": quarantined,
                "active_leases_count": active_leases,
                "allow_direct_fallback": self.allow_direct_fallback,
                "rotation_strategy": self.rotation_strategy,
                # Short convenience aliases
                "total": total,
                "healthy": healthy,
                "degraded": degraded,
                "quarantined": quarantined,
                "probing": probing,
                "active_leases": active_leases,
            }

    def get_telemetry_list(self) -> List[Dict[str, Any]]:
        """
        Returns sanitized proxy telemetry list with masked passwords and live
        calculated cooldown countdowns.
        """
        now = time.time()
        result = []
        with self._lock:
            for p in self.pool.values():
                # Dynamic circuit state check: auto-evaluate half-open on cooldown expiration
                effective_status = p.status
                cooldown_remaining = 0
                if p.status == CircuitState.OPEN:
                    if p.cooldown_until > 0 and now >= p.cooldown_until:
                        effective_status = CircuitState.HALF_OPEN
                    else:
                        cooldown_remaining = max(0, int(p.cooldown_until - now))

                # Mask password for secure egress
                if p.username and p.password:
                    display = f"{p.protocol}://{p.username}:***@{p.host}:{p.port}"
                elif p.username:
                    display = f"{p.protocol}://{p.username}@{p.host}:{p.port}"
                else:
                    display = f"{p.protocol}://{p.host}:{p.port}"

                result.append({
                    "proxy_id": p.proxy_id,
                    "display_url": display,
                    "protocol": p.protocol,
                    "host": p.host,
                    "port": p.port,
                    "proxy_type": p.proxy_type.value if hasattr(p.proxy_type, "value") else str(p.proxy_type),
                    "circuit_state": effective_status.value if hasattr(effective_status, "value") else str(effective_status),
                    "latency_ms": round(float(p.latency_ms or 0.0), 1),
                    "success_rate": round(float(p.success_rate), 1),
                    "fail_streak": int(p.fail_streak or 0),
                    "cooldown_remaining_seconds": cooldown_remaining,
                    "egress_ip": p.egress_ip,
                    "country_code": p.country_code,
                    "last_checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(p.last_checked_at)) if p.last_checked_at > 0 else None,
                    "last_error": p.last_error,
                })
        return result

    # --- Property Aliases ---
    @property
    def _proxies(self) -> Dict[str, ProxyNode]:
        return self.pool

    # --- Pool Management ---

    def add_proxy(self, raw_proxy: str) -> Optional[ProxyNode]:
        """Parses and adds a proxy to the pool, returning the ProxyNode if valid."""
        node = parse_proxy_uri(raw_proxy)
        if node:
            with self._lock:
                self.pool[node.proxy_id] = node
                self.state_version += 1
        return node

    def remove_proxy(self, proxy_id: str) -> bool:
        """Removes a proxy by ID and releases any active leases bound to it."""
        with self._lock:
            if proxy_id in self.pool:
                del self.pool[proxy_id]
                # Clean up leases bound to removed proxy
                stale_jobs = [j for j, p in self.leases.items() if p.proxy_id == proxy_id]
                for j in stale_jobs:
                    self.leases.pop(j, None)
                    self._active_leases.pop(j, None)
                self.state_version += 1
                return True
        return False

    def get_proxy(self, proxy_id: str) -> Optional[ProxyNode]:
        with self._lock:
            return self.pool.get(proxy_id)

    def list_proxies(self) -> List[ProxyNode]:
        with self._lock:
            return list(self.pool.values())

    # --- Circuit Breaker State Transitions ---

    def handle_canary_result(self, result: CanaryResult):
        """Update circuit breaker state based on CanaryResult."""
        with self._lock:
            node = self.pool.get(result.proxy_id)
            if not node:
                return

            node.total_checks += 1
            node.last_checked_at = time.time()

            if result.egress_ip:
                node.egress_ip = result.egress_ip
            if result.country_code:
                node.country_code = result.country_code

            if result.success:
                node.successful_checks += 1
                node.fail_streak = 0
                node.update_ewma_latency(result.latency_ms, self.ewma_alpha)
                node.last_error = None
                node.cooldown_until = 0.0

                if result.latency_ms >= self.degraded_threshold_ms:
                    node.status = CircuitState.DEGRADED
                else:
                    node.status = CircuitState.CLOSED
            else:
                node.fail_streak += 1
                node.last_error = result.error_message or result.error_type

                is_immediate_trip = (
                    result.is_bot_challenge
                    or result.status_code in (429, 403)
                    or node.fail_streak >= self.max_fail_streak
                )

                if is_immediate_trip:
                    node.status = CircuitState.OPEN
                    cooldown = self._calculate_cooldown(node.fail_streak)
                    node.cooldown_until = time.time() + cooldown
                    logger.warning(
                        f"Circuit breaker TRIPPED for proxy {node.proxy_id}. Status -> OPEN for {cooldown}s"
                    )
                else:
                    node.status = CircuitState.DEGRADED

            self.state_version += 1

        self._persist_proxy_health(node)

    def report_success(self, proxy_id: str, latency_ms: float):
        """Report successful request completion from worker thread or extractor."""
        with self._lock:
            node = self.pool.get(proxy_id)
            if not node:
                return

            node.successful_checks += 1
            node.total_checks += 1
            node.fail_streak = 0
            node.update_ewma_latency(latency_ms, self.ewma_alpha)
            node.last_checked_at = time.time()
            node.last_error = None
            node.cooldown_until = 0.0

            if latency_ms >= self.degraded_threshold_ms:
                node.status = CircuitState.DEGRADED
            else:
                node.status = CircuitState.CLOSED

            self.state_version += 1

        self._persist_proxy_health(node)

    def report_failure(
        self,
        proxy_id: str,
        error_type: str = "generic",
        status_code: Optional[int] = None,
    ) -> bool:
        """
        Report failed request from worker thread or extractor.
        Trips circuit breaker to OPEN quarantine if HTTP 429/403 or streak threshold met.
        Returns True if alternative healthy proxies remain in the pool.
        """
        with self._lock:
            node = self.pool.get(proxy_id)
            if not node:
                return False

            node.total_checks += 1
            node.fail_streak += 1
            node.last_checked_at = time.time()
            node.last_error = f"{error_type} (HTTP {status_code})" if status_code else error_type

            is_hard_block = status_code in (429, 403) or error_type in ("ProxyFailure", "bot_challenge")
            if is_hard_block or node.fail_streak >= self.max_fail_streak:
                node.status = CircuitState.OPEN
                cooldown = self._calculate_cooldown(node.fail_streak)
                node.cooldown_until = time.time() + cooldown
                logger.warning(
                    f"Circuit breaker TRIPPED for proxy {proxy_id} ({node.host}). Status -> OPEN for {cooldown}s"
                )
            else:
                node.status = CircuitState.DEGRADED

            self.state_version += 1

            # Check if any other proxy is leasable
            has_alternative = any(
                p.status in (CircuitState.CLOSED, CircuitState.DEGRADED)
                for p in self.pool.values()
                if p.proxy_id != proxy_id
            )

        self._persist_proxy_health(node)
        return has_alternative

    def _calculate_cooldown(self, fail_streak: int) -> float:
        """Exponential cooldown backoff: T_base * 2^(streak - 1), capped at T_max."""
        exponent = max(0, fail_streak - 1)
        cooldown = self.cooldown_base * (2 ** exponent)
        return min(float(self.max_cooldown), float(cooldown))

    # --- Track-Sticky Proxy Leasing ---

    def acquire_proxy(
        self,
        job_id: str,
        domain: str = "youtube.com",
        requested_proxy_id: Optional[str] = None,
        session_id: Optional[str] = None,
        retry_count: int = 0,
    ) -> Optional[ProxyLease]:
        """
        Acquires a track-sticky proxy lease for a given job.
        
        1. If job_id already holds a valid lease, returns it (preserving stickiness).
        2. If requested_proxy_id is specified, attempts to lease that specific node.
        3. Selects healthy proxy from Tier 1 pool (CLOSED, DEGRADED, HALF_OPEN) using strategy.
        4. If Tier 1 empty, checks Tier 2 (Secondary Gateway).
        5. If Tier 2 empty, checks Tier 3 (Direct Fallback):
           - If allow_direct_fallback is True: returns None (caller uses direct IP).
           - If allow_direct_fallback is False: raises ProxyExhaustedError to guarantee zero IP leak.
        """
        with self._lock:
            # 1. Existing Track-Sticky Lease Check
            if job_id in self._active_leases:
                existing_lease = self._active_leases[job_id]
                if existing_lease.proxy.status != CircuitState.OPEN:
                    return existing_lease
                else:
                    # Previous proxy was tripped into OPEN quarantine; purge stale lease
                    self._active_leases.pop(job_id, None)
                    self.leases.pop(job_id, None)

            # 2. Explicit User Override Check
            if requested_proxy_id and requested_proxy_id in self.pool:
                node = self.pool[requested_proxy_id]
                if node.status != CircuitState.OPEN:
                    lease = ProxyLease(
                        lease_id=f"lease_{uuid.uuid4().hex[:8]}",
                        proxy=node,
                        job_id=job_id,
                        retry_count=retry_count,
                        session_id=session_id,
                    )
                    self._active_leases[job_id] = lease
                    self.leases[job_id] = node
                    return lease

            now = time.time()
            candidates: List[ProxyNode] = []

            # 3. Check for half-open cooldown transitions
            for node in self.pool.values():
                if node.status == CircuitState.OPEN and now >= node.cooldown_until:
                    node.status = CircuitState.HALF_OPEN

                if node.status in (CircuitState.CLOSED, CircuitState.DEGRADED, CircuitState.HALF_OPEN):
                    candidates.append(node)

            # 4. Primary Pool Candidate Selection
            if candidates:
                selected_node = self._select_candidate(candidates)
                lease = ProxyLease(
                    lease_id=f"lease_{uuid.uuid4().hex[:8]}",
                    proxy=selected_node,
                    job_id=job_id,
                    retry_count=retry_count,
                    session_id=session_id,
                )
                self._active_leases[job_id] = lease
                self.leases[job_id] = selected_node
                logger.info(
                    f"Leased proxy {selected_node.proxy_id} ({selected_node.host}) to job {job_id}"
                )
                return lease

            # 5. Tier 2: Secondary Gateway Fallback
            if self.secondary_gateway_url:
                gateway_node = self._build_gateway_node(self.secondary_gateway_url, session_id=session_id or job_id)
                lease = ProxyLease(
                    lease_id=f"lease_{uuid.uuid4().hex[:8]}",
                    proxy=gateway_node,
                    job_id=job_id,
                    retry_count=retry_count,
                    session_id=session_id,
                )
                self._active_leases[job_id] = lease
                self.leases[job_id] = gateway_node
                logger.info(f"Leased secondary gateway to job {job_id}")
                return lease

            # 6. Tier 3 & 4: Direct Fallback vs Safe Pause
            if self.allow_direct_fallback:
                return None  # Direct connection allowed

            raise ProxyExhaustedError("All proxies are quarantined and direct fallback is disabled")

    def _select_candidate(self, nodes: List[ProxyNode]) -> ProxyNode:
        """Selects candidate node using configured rotation strategy."""
        if self.rotation_strategy == "least_latency":
            return min(
                nodes,
                key=lambda n: (0 if n.status == CircuitState.CLOSED else 1, n.latency_ms if n.latency_ms > 0 else 99999.0),
            )
        elif self.rotation_strategy == "round_robin":
            self._rr_index = (self._rr_index + 1) % len(nodes)
            return nodes[self._rr_index]
        else:
            # Default "track_sticky" load balancing:
            # 1. Prefer CLOSED over DEGRADED/HALF_OPEN
            # 2. Prefer node with fewest active leases
            # 3. Prefer lowest EWMA latency
            lease_counts: Dict[str, int] = {}
            for lease in self._active_leases.values():
                lease_counts[lease.proxy_id] = lease_counts.get(lease.proxy_id, 0) + 1

            return min(
                nodes,
                key=lambda n: (
                    0 if n.status == CircuitState.CLOSED else 1,
                    lease_counts.get(n.proxy_id, 0),
                    n.latency_ms if n.latency_ms > 0 else 99999.0,
                ),
            )

    def _build_gateway_node(self, gateway_url: str, session_id: str) -> ProxyNode:
        """Constructs an ephemeral ProxyNode injecting a sticky session token."""
        parsed = urllib.parse.urlsplit(gateway_url)
        username = parsed.username or ""
        return ProxyNode(
            proxy_id=f"gw_{session_id[:8]}",
            raw_url=gateway_url,
            protocol=parsed.scheme or "http",
            host=parsed.hostname or "localhost",
            port=parsed.port or 8080,
            username=username,
            password=parsed.password,
            proxy_type=ProxyType.ROTATING_GATEWAY,
            status=CircuitState.CLOSED,
        )

    def release_proxy(self, lease_or_job_id: Union[ProxyLease, str]) -> None:
        """Releases the leased proxy back to the pool."""
        with self._lock:
            job_id = lease_or_job_id.job_id if hasattr(lease_or_job_id, "job_id") else str(lease_or_job_id)
            self.leases.pop(job_id, None)
            self._active_leases.pop(job_id, None)

    # --- Async Canary Scheduler & Lifecycle ---

    async def run_canary_cycle(self) -> List[CanaryResult]:
        """Dispatch concurrent canary probes across all proxies."""
        with self._lock:
            proxies = list(self.pool.values())

        if not proxies:
            return []

        tasks = [self.pinger.probe_proxy(p) for p in proxies]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        valid_results = []
        for r in results:
            if isinstance(r, CanaryResult):
                self.handle_canary_result(r)
                valid_results.append(r)
            else:
                logger.error(f"Canary probe task failed with unhandled exception: {r}")

        return valid_results

    def _get_stop_event(self) -> asyncio.Event:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._stop_event is None or (loop and getattr(self._stop_event, "_loop", None) not in (None, loop)):
            self._stop_event = asyncio.Event()
        return self._stop_event

    async def _canary_worker_loop(self):
        """Continuous background async task running every canary_interval."""
        stop_evt = self._get_stop_event()
        logger.info(f"Background canary health checker started (interval={self.canary_interval}s)")
        while not stop_evt.is_set():
            try:
                await self.run_canary_cycle()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in canary worker loop: {e}", exc_info=True)

            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=self.canary_interval)
            except (asyncio.TimeoutError, TimeoutError):
                pass
            except asyncio.CancelledError:
                break

    def start_canary_loop(self, loop: Optional[asyncio.AbstractEventLoop] = None):
        """Start non-blocking canary worker loop on running asyncio event loop."""
        if self._canary_task and not self._canary_task.done():
            return
        stop_evt = self._get_stop_event()
        stop_evt.clear()
        self._canary_task = asyncio.create_task(self._canary_worker_loop())

    def stop_canary_loop(self):
        """Gracefully stop canary loop."""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._canary_task and not self._canary_task.done():
            self._canary_task.cancel()

    # --- Persistence & File Sync ---

    def load_from_file(self, file_path: str) -> int:
        """Loads and parses proxies from proxies.txt."""
        if not os.path.exists(file_path):
            return 0
        loaded = 0
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith(("#", "//")):
                    node = self.add_proxy(line)
                    if node:
                        loaded += 1
        logger.info(f"Loaded {loaded} proxies from {file_path}")
        return loaded

    async def load_from_db(self, db_instance: Any = None) -> int:
        """Hydrates proxies from database into memory."""
        target_db = db_instance or self.db
        if not target_db:
            return 0
        try:
            records = await target_db.list_proxies()
            loaded = 0
            with self._lock:
                for rec in records:
                    proxy_id = rec.get("proxy_id")
                    if not proxy_id:
                        continue
                    node = ProxyNode(
                        proxy_id=proxy_id,
                        raw_url=rec["raw_url"],
                        protocol=rec["protocol"],
                        host=rec["host"],
                        port=rec["port"],
                        username=rec.get("username"),
                        password=rec.get("password"),
                        status=CircuitState(rec.get("status", "closed")),
                        latency_ms=float(rec.get("latency_ms") or 0.0),
                        fail_streak=int(rec.get("fail_count") or 0),
                    )
                    self.pool[proxy_id] = node
                    loaded += 1
                if loaded > 0:
                    self.state_version += 1
            return loaded
        except Exception as e:
            logger.error(f"Failed to load proxies from database: {e}")
            return 0

    async def sync_to_db(self, db_instance: Any = None) -> None:
        """Persists all pool proxies to SQLite."""
        target_db = db_instance or self.db
        if not target_db:
            return
        with self._lock:
            nodes = list(self.pool.values())
        for node in nodes:
            try:
                await target_db.upsert_proxy(
                    proxy_id=node.proxy_id,
                    raw_url=node.raw_url,
                    protocol=node.protocol,
                    host=node.host,
                    port=node.port,
                    username=node.username,
                    password=node.password,
                    status=node.status.value,
                    latency_ms=node.latency_ms,
                )
            except Exception as e:
                logger.error(f"Failed to sync proxy {node.proxy_id} to DB: {e}")

    def _persist_proxy_health(self, node: ProxyNode):
        """Asynchronously updates proxy health in DB if loop is running."""
        if not self.db:
            return
        try:
            loop = asyncio.get_running_loop()
            cooldown_iso = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(node.cooldown_until)) if node.cooldown_until > 0 else None
            asyncio.create_task(
                self.db.update_proxy_health(
                    proxy_id=node.proxy_id,
                    status=node.status.value,
                    latency_ms=node.latency_ms,
                    fail_count=node.fail_streak,
                    cooldown_until=cooldown_iso,
                )
            )
        except RuntimeError:
            pass  # No running event loop in calling thread (e.g. sync unit test)
