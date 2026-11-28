"""
models/proxy.py - Proxy models, circuit breaker state enums, request/response schemas, and leasing contracts.
"""

from enum import Enum
import time
from typing import Optional, List, Union, Dict, Any
from pydantic import BaseModel, Field


class CircuitState(str, Enum):
    CLOSED = "closed"
    DEGRADED = "degraded"
    OPEN = "open"
    HALF_OPEN = "half_open"


class ProxyNode(BaseModel):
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

    @property
    def connection_url(self) -> str:
        if self.username and self.password:
            return f"{self.protocol}://{self.username}:{self.password}@{self.host}:{self.port}"
        return f"{self.protocol}://{self.host}:{self.port}"


class ProxyLease:
    def __init__(self, lease_id: str, proxy: Any, job_id: str):
        self.lease_id = lease_id
        self.proxy = proxy
        self.proxy_id = getattr(proxy, "proxy_id", "")
        self.job_id = job_id
        self.created_at = time.time()


class ProxyModel(BaseModel):
    proxy_id: str
    raw_url: str
    protocol: str
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None
    status: CircuitState = CircuitState.CLOSED
    latency_ms: float = 0.0
    fail_count: int = 0
    last_checked_at: Optional[str] = None
    cooldown_until: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


# =====================================================================
# Milestone 3 REST API & Telemetry Pydantic Schemas
# =====================================================================

class ProxyItemResponse(BaseModel):
    proxy_id: str
    display_url: str
    protocol: str
    host: str
    port: int
    circuit_state: str  # "closed", "degraded", "open", "half_open"
    latency_ms: float = 0.0
    success_rate: float = 100.0
    fail_streak: int = 0
    last_checked_at: Optional[str] = None
    cooldown_remaining_seconds: int = 0
    egress_ip: Optional[str] = None
    country_code: Optional[str] = None
    proxy_type: str = "datacenter"
    last_error: Optional[str] = None


class ProxySummaryMetrics(BaseModel):
    total_count: int = 0
    healthy_count: int = 0
    degraded_count: int = 0
    open_count: int = 0
    active_leases_count: int = 0
    allow_direct_fallback: bool = True
    rotation_strategy: str = "track_sticky"

    # Aliases for flexible frontend consumption
    total: Optional[int] = None
    healthy: Optional[int] = None
    degraded: Optional[int] = None
    quarantined: Optional[int] = None
    probing: Optional[int] = None
    active_leases: Optional[int] = None


class ProxyListResponse(BaseModel):
    total_count: int
    healthy_count: int
    degraded_count: int
    open_count: int
    active_leases_count: int
    allow_direct_fallback: bool
    rotation_strategy: str
    proxies: List[ProxyItemResponse] = Field(default_factory=list)
    summary: Optional[ProxySummaryMetrics] = None


class ProxyBatchAddRequest(BaseModel):
    proxies: Optional[Union[List[str], str]] = None
    raw_text: Optional[str] = None


class ProxyBatchAddResponse(BaseModel):
    status: str = "success"
    added_count: int
    duplicate_count: int
    invalid_count: int
    total_count: int
    added_proxies: List[ProxyItemResponse] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)


class ProxyDeleteResponse(BaseModel):
    status: str = "success"
    message: str
    proxy_id: str
    remaining_count: int


class ProxyTestRequest(BaseModel):
    proxy_id: Optional[str] = None


class ProxyTestItemResult(BaseModel):
    proxy_id: str
    display_url: str
    success: bool
    tier1_ok: bool
    tier2_ok: bool
    latency_ms: float = 0.0
    egress_ip: Optional[str] = None
    country_code: Optional[str] = None
    status_code: Optional[int] = None
    circuit_state: str
    error: Optional[str] = None
    checked_at: str


class ProxyTestResponse(BaseModel):
    status: str = "success"
    tested_count: int
    healthy_count: int
    failed_count: int
    results: List[ProxyTestItemResult] = Field(default_factory=list)


class ProxyConfigResponse(BaseModel):
    allow_direct_fallback: bool
    rotation_strategy: str
    canary_interval_seconds: int
    max_retries_per_job: int
    cooldown_base_seconds: int
    max_cooldown_seconds: int


class ProxyConfigUpdate(BaseModel):
    allow_direct_fallback: Optional[bool] = None
    rotation_strategy: Optional[str] = None
    canary_interval_seconds: Optional[int] = None
    max_retries_per_job: Optional[int] = None
    cooldown_base_seconds: Optional[int] = None
    max_cooldown_seconds: Optional[int] = None


class ProxyConfigUpdateResponse(BaseModel):
    status: str = "success"
    message: str
    config: ProxyConfigResponse
