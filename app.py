import os
import gc
import json
import uuid
import signal
import threading
import asyncio
import ipaddress
import tempfile
from urllib.parse import urlparse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple, Union
import time
import random
import re
import queue
import sys
import subprocess

from mutagen.easyid3 import EasyID3
from mutagen.id3 import ID3, APIC
from PIL import Image
import aiofiles
from fastapi import FastAPI, Request, BackgroundTasks, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from webdriver_manager.chrome import ChromeDriverManager
import undetected_chromedriver as uc
import shutil
import yt_dlp

from models.job import DownloadRequest, JobModel, JobStatus
from models.history import HistoryItem, MediaMetadata

from core.proxy_manager import (
    ProxyManager,
    ProxyNode,
    CircuitState,
    ProxyLease,
    ProxyExhaustedError,
    parse_proxy_uri,
    CanaryResult,
)

from models.proxy import (
    ProxyItemResponse,
    ProxySummaryMetrics,
    ProxyListResponse,
    ProxyBatchAddRequest,
    ProxyBatchAddResponse,
    ProxyDeleteResponse,
    ProxyTestRequest,
    ProxyTestItemResult,
    ProxyTestResponse,
    ProxyConfigResponse,
    ProxyConfigUpdate,
    ProxyConfigUpdateResponse,
)

from core.database import db
from core.extractor import (
    AsyncExtractor,
    DownloaderError,
    ProxyFailure,
    ContentUnavailable,
    NetworkFailure,
    ExtractionCancelledError,
    SystemFailure,
    classify_ytdlp_error,
)
from core.workspace import (
    create_job_workspace,
    cleanup_workspace,
    cleanup_orphan_workspaces,
    finalize_job_file,
    robust_move,
)

# Base configuration
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(BASE_DIR, "settings.json")
DEFAULT_DOWNLOAD_PATH = os.path.join(BASE_DIR, "downloads")
YT_PROFILE_DIR = os.path.join(BASE_DIR, ".yt_profile")
COOKIES_FILE = os.path.join(BASE_DIR, "cookies.txt")
BIN_DIR = os.path.join(BASE_DIR, "bin")
_local_ffmpeg = os.path.join(BIN_DIR, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
_local_ffprobe = os.path.join(BIN_DIR, "ffprobe.exe" if os.name == "nt" else "ffprobe")
FFMPEG_EXE = _local_ffmpeg if os.path.exists(_local_ffmpeg) else (shutil.which("ffmpeg") or "ffmpeg")
FFPROBE_EXE = _local_ffprobe if os.path.exists(_local_ffprobe) else (shutil.which("ffprobe") or "ffprobe")
HISTORY_FILE = os.path.join(BASE_DIR, "history.txt")

if not os.path.exists(HISTORY_FILE):
    open(HISTORY_FILE, 'a').close()


class SquareThumbnailPP(yt_dlp.postprocessor.PostProcessor):
    """
    Crops thumbnails to 1:1 square ratio with in-memory loading to prevent
    Windows file lock conflicts (WinError 32).
    """
    def run(self, info):
        filepath = None
        for t in reversed(info.get('thumbnails', [])):
            fp = t.get('filepath')
            if fp and os.path.exists(fp):
                filepath = fp
                break
        if not filepath and 'filepath' in info:
            base = os.path.splitext(info['filepath'])[0]
            if os.path.exists(base + '.jpg'):
                filepath = base + '.jpg'

        if filepath and os.path.exists(filepath):
            try:
                self.to_screen(f'Cropping {filepath} to square')
                with Image.open(filepath) as img:
                    img.load()
                    w, h = img.size
                    if w != h:
                        s = min(w, h)
                        left = (w - s) // 2
                        top = (h - s) // 2
                        cropped = img.crop((left, top, left + s, top + s)).copy()
                    else:
                        cropped = None

                if cropped:
                    temp_crop = filepath + ".crop.tmp"
                    cropped.save(temp_crop, format="JPEG", quality=95)
                    robust_move(temp_crop, filepath)
            except Exception as e:
                self.to_screen(f'Crop failed: {e}')
        return [], info


def check_history(video_id):
    if not video_id:
        return False
    if not os.path.exists(HISTORY_FILE):
        return False
    with open(HISTORY_FILE, "r") as f:
        for line in f:
            if video_id in line:
                return True
    return False


def add_to_history(video_id):
    if not video_id:
        return
    with open(HISTORY_FILE, "a") as f:
        f.write(f"youtube {video_id}\n")


class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: str):
        for connection in self.active_connections.copy():
            try:
                await connection.send_text(message)
            except Exception:
                self.disconnect(connection)

    async def disconnect_all(self):
        for connection in self.active_connections.copy():
            try:
                await connection.close(code=1001, reason="Server shutting down")
            except Exception:
                pass
        self.active_connections.clear()


manager = ConnectionManager()

# Ensure default directories exist
if not os.path.exists(DEFAULT_DOWNLOAD_PATH):
    os.makedirs(DEFAULT_DOWNLOAD_PATH, exist_ok=True)

# Add bin to PATH for subprocesses and yt-dlp
if os.path.exists(BIN_DIR) and BIN_DIR not in os.environ.get('PATH', ''):
    os.environ['PATH'] = BIN_DIR + os.pathsep + os.environ['PATH']


def load_settings():
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            dl_path = (data.get("download_path") or "").strip()
            # Guard against cross-OS paths (e.g., Windows C:\ path inside Linux/Docker)
            if dl_path and not (os.name != "nt" and re.match(r"^[A-Za-z]:[\\/]", dl_path)):
                try:
                    os.makedirs(dl_path, exist_ok=True)
                    data["download_path"] = dl_path
                    return data
                except Exception:
                    pass
        except Exception:
            pass
    return {"download_path": DEFAULT_DOWNLOAD_PATH}


def save_settings(settings):
    with open(SETTINGS_FILE, "w") as f:
        json.dump(settings, f, indent=4)


# Global state
jobs: Dict[str, Dict[str, Any]] = {}
download_queue = queue.Queue()
LAST_COOKIE_REFRESH = 0
PROXIES = []
proxy_manager = ProxyManager(db=db)


def load_proxies():
    """Load proxies from proxies.txt if it exists into proxy_manager and PROXIES list"""
    global PROXIES
    proxy_file = os.path.join(BASE_DIR, "proxies.txt")
    if os.path.exists(proxy_file):
        proxy_manager.load_from_file(proxy_file)
        PROXIES = [node.connection_url for node in proxy_manager.pool.values()]
    print(f"Loaded {len(proxy_manager.pool)} proxies.")


load_proxies()

# Asynchronous non-blocking extractor instance
extractor = AsyncExtractor(
    cache_ttl=300,
    max_workers=4,
    cookies_path=COOKIES_FILE,
    ffmpeg_location=BIN_DIR,
)

main_event_loop = None


def format_display_url(node: ProxyNode) -> str:
    """Masks proxy password credentials: protocol://user:***@host:port or protocol://host:port"""
    if node.username and node.password:
        return f"{node.protocol}://{node.username}:***@{node.host}:{node.port}"
    elif node.username:
        return f"{node.protocol}://{node.username}@{node.host}:{node.port}"
    return f"{node.protocol}://{node.host}:{node.port}"


def get_node_effective_state_and_cooldown(node: ProxyNode) -> Tuple[str, int]:
    """Computes effective circuit state (evaluating half-open transition) and remaining cooldown seconds."""
    now = time.time()
    state = node.status
    cooldown_rem = 0

    if state == CircuitState.OPEN:
        if node.cooldown_until > 0:
            if now >= node.cooldown_until:
                state = CircuitState.HALF_OPEN
                cooldown_rem = 0
            else:
                cooldown_rem = max(0, int(node.cooldown_until - now))
        else:
            cooldown_rem = 0

    return state.value if isinstance(state, CircuitState) else str(state), cooldown_rem


def format_iso_timestamp(ts: float) -> Optional[str]:
    """Formats epoch float timestamp to ISO 8601 string in UTC."""
    if not ts or ts <= 0.0:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def node_to_item_response(node: ProxyNode) -> ProxyItemResponse:
    """Maps an internal ProxyNode to a secure ProxyItemResponse."""
    eff_state, cooldown_rem = get_node_effective_state_and_cooldown(node)
    proxy_type_val = getattr(node, "proxy_type", "datacenter")
    if hasattr(proxy_type_val, "value"):
        proxy_type_val = proxy_type_val.value

    success_rate_val = 100.0
    if hasattr(node, "success_rate"):
        try:
            success_rate_val = float(node.success_rate)
        except Exception:
            success_rate_val = 100.0

    return ProxyItemResponse(
        proxy_id=node.proxy_id,
        display_url=format_display_url(node),
        protocol=node.protocol,
        host=node.host,
        port=node.port,
        circuit_state=eff_state,
        latency_ms=round(float(node.latency_ms or 0.0), 1),
        success_rate=round(success_rate_val, 1),
        fail_streak=int(node.fail_streak or 0),
        last_checked_at=format_iso_timestamp(node.last_checked_at),
        cooldown_remaining_seconds=cooldown_rem,
        egress_ip=node.egress_ip,
        country_code=node.country_code,
        proxy_type=str(proxy_type_val),
        last_error=node.last_error,
    )


def rewrite_proxies_file(pool: Dict[str, ProxyNode], file_path: str):
    """Safely rewrites proxies.txt using atomic write."""
    tmp_path = file_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        for node in pool.values():
            f.write(f"{node.raw_url}\n")
    robust_move(tmp_path, file_path)


def serialize_job_for_broadcast(job: dict) -> dict:
    """
    Sanitizes internal server metadata and enriches job dictionary with live
    proxy attribution, latency, protocol, and retry indicators.
    """
    # Exclude internal filesystem / private arguments
    clean = {k: v for k, v in job.items() if not k.startswith("_")}

    proxy_id = clean.get("proxy_id")
    retry_count = clean.get("retry_count", 0)
    status = clean.get("status", "queued")

    proxy_display = "Direct Connection"
    proxy_status = "direct"
    proxy_latency_ms = 0.0
    proxy_protocol = "direct"
    proxy_egress_ip = None

    if proxy_id == "direct":
        proxy_display = "Direct (Host IP)"
        proxy_status = "direct"
    elif proxy_id:
        node = proxy_manager.get_proxy(proxy_id)
        if node:
            proxy_display = node.egress_ip or f"{node.host}:{node.port}"
            proxy_status = node.status.value if hasattr(node.status, "value") else str(node.status)
            proxy_latency_ms = round(float(node.latency_ms or 0.0), 1)
            proxy_protocol = node.protocol
            proxy_egress_ip = node.egress_ip
        else:
            proxy_display = f"Proxy ({proxy_id[:8]})"
            proxy_status = "unknown"
    else:
        # Pre-execution / pending queue assignment
        if status in ("queued", "paused"):
            proxy_display = "Auto (Pending Lease)"
            proxy_status = "pending"
        elif status in ("done", "archived"):
            proxy_display = "Completed"
            proxy_status = "closed"
        else:
            proxy_display = "Direct Connection"
            proxy_status = "direct"

    clean["proxy_display"] = proxy_display
    clean["proxy_status"] = proxy_status
    clean["proxy_latency_ms"] = proxy_latency_ms
    clean["proxy_protocol"] = proxy_protocol
    clean["proxy_egress_ip"] = proxy_egress_ip
    clean["retry_count"] = retry_count
    clean["is_retrying"] = retry_count > 0 and status in ("downloading", "queued")

    return clean


async def broadcast_proxy_state():
    """
    Broadcasts complete proxy telemetry list and summary metrics to all active
    WebSocket clients. Can be invoked on canary completion, on-demand test, or CRUD.
    """
    if not manager.active_connections:
        return
    try:
        summary = proxy_manager.get_summary()
        proxies = proxy_manager.get_telemetry_list()
        payload = json.dumps({
            "type": "proxy_update",
            "summary": summary,
            "proxies": proxies
        })
        await manager.broadcast(payload)
    except Exception as e:
        print(f"[WebSocket] Error broadcasting proxy state: {e}")


async def broadcast_jobs_state():
    """
    Periodic 1-second state synchronizer.
    Broadcasts enriched jobs state along with bundled proxy_summary.
    Detects ProxyManager state_version changes and triggers full proxy_update broadcast.
    """
    last_proxy_version = -1
    while True:
        try:
            await asyncio.sleep(1)
            if manager.active_connections:
                # 1. Enriched Jobs Broadcast + Compact Proxy Summary (Heartbeat)
                serialized_jobs = [serialize_job_for_broadcast(j) for j in jobs.values()]
                proxy_summary = proxy_manager.get_summary()

                jobs_payload = json.dumps({
                    "type": "jobs_update",
                    "jobs": serialized_jobs,
                    "proxy_summary": proxy_summary
                })
                await manager.broadcast(jobs_payload)

                # 2. Proxy Telemetry Change Detection
                current_proxy_version = getattr(proxy_manager, "state_version", 0)
                if current_proxy_version != last_proxy_version:
                    last_proxy_version = current_proxy_version
                    await broadcast_proxy_state()

        except asyncio.CancelledError:
            break
        except Exception:
            pass


def download_worker_loop(stop_event: Optional[threading.Event] = None):
    """Serial background worker that pulls tasks from the download queue."""
    print("Background download worker started.")
    while stop_event is None or not stop_event.is_set():
        try:
            try:
                job_id, req, download_path = download_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            print(f"Worker picked up job: {job_id} ({req.url})")
            run_download(job_id, req, download_path)
            download_queue.task_done()
        except Exception as e:
            print(f"Worker error: {str(e)}")
            time.sleep(1)


download_worker = lambda: download_worker_loop(None)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Modern FastAPI lifespan context manager managing startup, background services,
    and graceful shutdown.
    """
    global main_event_loop
    main_event_loop = asyncio.get_running_loop()
    print("=== Starting local-downloader service ===")

    # 1. Verify core directories & binaries
    current_settings = load_settings()
    configured_download_path = current_settings.get("download_path", DEFAULT_DOWNLOAD_PATH)
    os.makedirs(configured_download_path, exist_ok=True)
    if os.path.exists(BIN_DIR) and BIN_DIR not in os.environ.get('PATH', ''):
        os.environ['PATH'] = BIN_DIR + os.pathsep + os.environ['PATH']

    # 2. Initialize Database & Run Migrations
    print("Initializing SQLite database persistence...")
    await db.initialize()

    # 2.5 Initialize ProxyManager, sync proxies, and start background canary task
    proxy_file = os.path.join(BASE_DIR, "proxies.txt")
    loaded_file = proxy_manager.load_from_file(proxy_file)
    loaded_db = await proxy_manager.load_from_db(db)
    if loaded_file > 0:
        await proxy_manager.sync_to_db(db)

    # Hydrate proxy configuration from DB settings table
    fallback_val = await db.get_setting("allow_direct_fallback", True)
    proxy_manager.allow_direct_fallback = bool(fallback_val)
    strat_val = await db.get_setting("rotation_strategy", "track_sticky")
    proxy_manager.rotation_strategy = str(strat_val)
    interval_val = await db.get_setting("canary_interval_seconds", 60)
    proxy_manager.canary_interval = int(interval_val)
    retries_val = await db.get_setting("max_retries_per_job", 3)
    proxy_manager.max_retries_per_job = int(retries_val)

    proxy_manager.start_canary_loop()
    print(f"ProxyManager active with {len(proxy_manager.pool)} proxies (strategy={proxy_manager.rotation_strategy}, direct_fallback={proxy_manager.allow_direct_fallback}).")

    # 3. Interrupted Job Recovery
    recovered = await db.reset_interrupted_jobs()
    if recovered > 0:
        print(f"Reset {recovered} interrupted jobs from previous session to 'queued'.")

    # 4. Purge Orphaned Temporary Workspaces from Previous Crashes
    purged_count = cleanup_orphan_workspaces(configured_download_path, max_age_seconds=0)
    if purged_count > 0:
        print(f"Purged {purged_count} orphaned temporary workspaces (.tmp_*).")

    # 5. Hydrate In-Memory Jobs Dictionary & Re-Enqueue Recovered Jobs
    queued_jobs = await db.list_jobs(status="queued")
    hydrated_queued_count = 0
    for r_job in queued_jobs:
        job_id = r_job["job_id"]
        req_raw = r_job.get("req_data")
        req_dict = {}
        if req_raw:
            if isinstance(req_raw, str):
                try:
                    req_dict = json.loads(req_raw)
                except Exception as e:
                    print(f"Warning: Corrupted req_data JSON for job {job_id}: {e}")
                    req_dict = {}
            elif isinstance(req_raw, dict):
                req_dict = req_raw

        # Guarantee critical parameters for DownloadRequest
        if not req_dict.get("url"):
            req_dict["url"] = r_job["url"]
        if not req_dict.get("codec") and r_job.get("format"):
            req_dict["codec"] = r_job["format"]

        try:
            req = DownloadRequest(**req_dict)
        except Exception as e:
            print(f"Warning: Failed to instantiate DownloadRequest for job {job_id}: {e}")
            req = DownloadRequest(url=r_job["url"], codec=r_job.get("format") or "mp3")

        job_download_path = r_job.get("download_path") or configured_download_path

        try:
            job_model = JobModel(
                job_id=job_id,
                url=r_job["url"],
                title=r_job.get("title") or "Pending...",
                media_type=r_job.get("media_type") or "audio",
                format=r_job.get("format") or "mp3",
                status=JobStatus.QUEUED,
                progress=0.0,
                speed="0.0 MB/s",
                eta="00:00",
                error=r_job.get("error"),
                proxy_id=r_job.get("proxy_id"),
                retry_count=int(r_job.get("retry_count") or 0),
                req_data=req_dict,
                download_path=job_download_path,
                created_at=r_job.get("created_at"),
                updated_at=r_job.get("updated_at"),
            )
            job_dict = job_model.model_dump(mode="json")
        except Exception:
            job_dict = {
                "job_id": job_id,
                "url": r_job["url"],
                "title": r_job.get("title") or "Pending...",
                "media_type": r_job.get("media_type") or "audio",
                "format": r_job.get("format") or "mp3",
                "status": "queued",
                "progress": 0.0,
                "speed": "0.0 MB/s",
                "eta": "00:00",
                "error": r_job.get("error"),
                "proxy_id": r_job.get("proxy_id"),
                "retry_count": int(r_job.get("retry_count") or 0),
                "req_data": req_dict,
                "download_path": job_download_path,
            }

        # Compatibility aliases for UI rendering and lifecycle endpoints
        job_dict["id"] = job_id
        job_dict["percent"] = 0.0
        job_dict["_req_data"] = req_dict
        job_dict["_download_path"] = job_download_path

        jobs[job_id] = job_dict
        download_queue.put((job_id, req, job_download_path))
        hydrated_queued_count += 1

    # Also hydrate paused jobs into in-memory dictionary (without queueing)
    paused_jobs = await db.list_jobs(status="paused")
    for p_job in paused_jobs:
        p_job_id = p_job["job_id"]
        p_raw = p_job.get("req_data")
        p_dict = {}
        if p_raw:
            if isinstance(p_raw, str):
                try:
                    p_dict = json.loads(p_raw)
                except Exception:
                    p_dict = {}
            elif isinstance(p_raw, dict):
                p_dict = p_raw
        if not p_dict.get("url"):
            p_dict["url"] = p_job["url"]
        if not p_dict.get("codec") and p_job.get("format"):
            p_dict["codec"] = p_job["format"]

        p_download_path = p_job.get("download_path") or configured_download_path
        jobs[p_job_id] = {
            "id": p_job_id,
            "job_id": p_job_id,
            "url": p_job["url"],
            "title": p_job.get("title") or "Pending...",
            "media_type": p_job.get("media_type") or "audio",
            "format": p_job.get("format") or "mp3",
            "status": "paused",
            "progress": float(p_job.get("progress") or 0.0),
            "percent": float(p_job.get("progress") or 0.0),
            "speed": "0.0 MB/s",
            "eta": "00:00",
            "error": p_job.get("error"),
            "proxy_id": p_job.get("proxy_id"),
            "retry_count": int(p_job.get("retry_count") or 0),
            "req_data": p_dict,
            "_req_data": p_dict,
            "download_path": p_download_path,
            "_download_path": p_download_path,
        }

    if hydrated_queued_count > 0 or len(paused_jobs) > 0:
        print(f"Hydrated {hydrated_queued_count} queued job(s) and {len(paused_jobs)} paused job(s) from persistent database.")

    # 6. Start Background Workers & WebSocket Broadcaster
    worker_stop_event = threading.Event()
    worker_thread = threading.Thread(
        target=download_worker_loop,
        args=(worker_stop_event,),
        daemon=True,
        name="DownloadWorkerThread"
    )
    worker_thread.start()

    broadcaster_task = asyncio.create_task(broadcast_jobs_state())

    app.state.worker_stop_event = worker_stop_event
    app.state.worker_thread = worker_thread
    app.state.broadcaster_task = broadcaster_task

    print("=== local-downloader initialized and ready ===")

    yield

    # Graceful Shutdown
    print("=== Initiating graceful shutdown ===")
    worker_stop_event.set()
    broadcaster_task.cancel()
    try:
        await broadcaster_task
    except asyncio.CancelledError:
        pass

    proxy_manager.stop_canary_loop()
    if proxy_manager._canary_task:
        try:
            await proxy_manager._canary_task
        except asyncio.CancelledError:
            pass
    await manager.disconnect_all()
    await extractor.close()
    await db.close()

    try:
        cleanup_orphan_workspaces(configured_download_path, max_age_seconds=0)
    except Exception:
        pass

    print("=== local-downloader shutdown complete ===")


app = FastAPI(title="Local Audio Downloader", lifespan=lifespan)
app.mount("/downloads", StaticFiles(directory=DEFAULT_DOWNLOAD_PATH), name="downloads")


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://unpkg.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https:; "
        "media-src 'self' blob:; "
        "connect-src 'self' ws: wss:; "
        "frame-ancestors 'none';"
    )
    return response


def validate_media_url(raw_url: str) -> str:
    """Validate that a user-supplied media URL uses http(s) and does not target internal/metadata hosts."""
    url = (raw_url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL cannot be empty")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Only valid http:// and https:// URLs are supported")

    host = parsed.hostname.lower().strip(".")
    blocked_hosts = {"localhost", "localhost.localdomain", "metadata.google.internal"}
    if host in blocked_hosts or host.endswith(".local"):
        raise HTTPException(status_code=400, detail="Localhost and internal hostnames are not permitted")

    try:
        ip_obj = ipaddress.ip_address(host)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise HTTPException(status_code=400, detail="Private or loopback IP addresses are not permitted")
    except ValueError:
        pass  # Hostname is a domain name, not an IP literal

    return url


def is_playable_playlist_entry(entry: Any) -> bool:
    """Filter out yt-dlp flat-playlist ghost/header/unavailable stubs that are not real tracks."""
    if not entry or not isinstance(entry, dict):
        return False
    if entry.get("_type") in ("playlist", "multi_video"):
        return False
    title = (entry.get("title") or "").strip()
    if not title and entry.get("duration") is None:
        return False
    if title.lower() in ("[private video]", "[deleted video]", "[unavailable video]"):
        return False
    if not entry.get("id") and not (entry.get("url") or entry.get("webpage_url")):
        return False
    return True


def is_safe_managed_file(file_path: str) -> bool:
    """Ensure a file path slated for deletion resides inside a managed download or temp directory."""
    if not file_path:
        return False
    try:
        target = Path(file_path).resolve()
        current_settings = load_settings()
        allowed_roots = [
            Path(DEFAULT_DOWNLOAD_PATH).resolve(),
            Path(current_settings.get("download_path", DEFAULT_DOWNLOAD_PATH)).resolve(),
            Path(tempfile.gettempdir()).resolve(),
        ]
        return any(target == root or root in target.parents for root in allowed_roots)
    except Exception:
        return False

# Try to create templates directory if it doesn't exist
templates_dir = os.path.join(BASE_DIR, "templates")
if not os.path.exists(templates_dir):
    os.makedirs(templates_dir, exist_ok=True)

templates = Jinja2Templates(directory=templates_dir)


class SettingsUpdate(BaseModel):
    download_path: str


# Custom Exceptions for job control
class DownloadCancelled(Exception):
    pass


class DownloadPaused(Exception):
    pass


def strip_ansi(text):
    """Remove ANSI escape sequences from strings"""
    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    return ansi_escape.sub('', text)


def progress_hook(d, job_id):
    # Check for cancellation or pause requests from the UI
    status = jobs.get(job_id, {}).get('status')
    if status == 'cancelled':
        raise DownloadCancelled("Download stopped by user")
    if status == 'paused':
        raise DownloadPaused("Download paused by user")

    if d['status'] == 'downloading':
        percent_str = d.get('_percent_str', '0.0%')
        speed_str = d.get('_speed_str', '0.0 MB/s')
        eta_str = d.get('_eta_str', '00:00')

        # Clean ANSI codes
        percent_str = strip_ansi(percent_str).strip().replace('%', '')

        try:
            percent_val = float(percent_str)
        except (ValueError, TypeError):
            downloaded = d.get('downloaded_bytes', 0)
            total = d.get('total_bytes') or d.get('total_bytes_estimate', 1)
            percent_val = (downloaded / total) * 100

        if job_id in jobs:
            jobs[job_id]['percent'] = percent_val
            jobs[job_id]['speed'] = strip_ansi(speed_str)
            jobs[job_id]['eta'] = strip_ansi(eta_str)

    elif d['status'] == 'finished':
        if job_id in jobs:
            jobs[job_id]['status'] = 'processing'
            jobs[job_id]['percent'] = 100.0


def clean_title(title):
    """Remove common YouTube noise from titles for cleaner metadata"""
    patterns = [
        r'\[.*?\]',
        r'\(.*?\)',
        r'Official (Music )?Video',
        r'HQ',
        r'Lyrics',
        r'HD',
        r'Audio Only',
        r'Explicit'
    ]
    for pattern in patterns:
        title = re.sub(pattern, '', title, flags=re.IGNORECASE)
    title = re.sub(r'\s+', ' ', title).strip()
    return title


def clean_workspace_residuals(workspace_dir: Path) -> None:
    """
    Purges temporary and partial fragment download files (.part, .ytdl, .temp)
    left behind after an aborted download attempt, preventing signature &ip= mismatches
    when retrying with a new proxy.
    """
    if not workspace_dir or not workspace_dir.exists():
        return
    for item in workspace_dir.iterdir():
        if item.is_file() and (any(item.name.endswith(ext) for ext in [".part", ".ytdl", ".temp"]) or ".part" in item.name):
            try:
                item.unlink(missing_ok=True)
            except Exception as e:
                print(f"Warning: Could not remove residual file {item.name}: {e}")


def run_download(job_id: str, req: DownloadRequest, download_path: str):
    """
    Executes download inside an isolated temporary workspace with track-sticky
    proxy leasing, auto-switching failover (up to 3 retries), and multi-tier fallback.
    """
    current_settings = load_settings()
    max_retries = int(current_settings.get("max_retries_per_job", 3))
    allow_direct_fallback = bool(proxy_manager.allow_direct_fallback)

    codec_map = {
        "mp3": "mp3",
        "m4a": "m4a",
        "aac": "aac",
        "flac": "flac",
        "ogg": "vorbis",
        "opus": "opus",
        "wav": "wav",
        "alac": "alac",
        "truehd": "truehd",
        "dts": "dts",
        "aiff": "aiff"
    }

    acodec = codec_map.get(req.codec.lower(), "mp3")

    pp_args = []
    if req.sample_rate and req.sample_rate != "auto":
        pp_args.extend(["-ar", req.sample_rate])

    if req.sample_format and req.sample_format != "auto":
        if req.codec.lower() in ["flac", "alac", "wav", "aiff"]:
            target_fmt = req.sample_format
            if req.codec.lower() == "flac":
                if target_fmt in ["s24", "flt"]:
                    target_fmt = "s32"
            elif req.codec.lower() == "alac":
                if target_fmt == "s16":
                    target_fmt = "s16p"
                elif target_fmt in ["s24", "s32", "flt"]:
                    target_fmt = "s32p"
            pp_args.extend(["-sample_fmt", target_fmt])

    if req.bitrate and req.bitrate != "best":
        if req.codec.lower() not in ["flac", "wav", "aiff", "alac", "truehd", "dts"]:
            pp_args.extend(["-b:a", req.bitrate])

    cookie_file = os.path.join(BASE_DIR, "cookies.txt")

    # Auto-refresh cookies every 15 minutes
    global LAST_COOKIE_REFRESH
    current_time = time.time()
    if current_time - LAST_COOKIE_REFRESH > 900:
        print("Session expired or 15 mins passed. Auto-refreshing cookies headlessly...")
        if get_cookies_with_selenium():
            LAST_COOKIE_REFRESH = current_time
            print("Cookies refreshed successfully.")

    # 1. Create Isolated Temporary Workspace
    workspace = create_job_workspace(job_id, download_path)

    # 2. Acquire Initial Track-Sticky Proxy Lease
    try:
        current_lease: Optional[ProxyLease] = proxy_manager.acquire_proxy(
            job_id=job_id,
            domain="youtube.com",
            requested_proxy_id=req.proxy_id,
            retry_count=0
        )
    except ProxyExhaustedError:
        current_lease = None

    # Check Tier 4 Safe Pause
    if current_lease is None and not allow_direct_fallback:
        safe_pause_msg = "All proxies quarantined and direct fallback is disabled. Pausing job to prevent IP leak."
        print(f"[Job {job_id}] {safe_pause_msg}")
        if job_id in jobs:
            jobs[job_id]["status"] = "paused"
            jobs[job_id]["error"] = safe_pause_msg
        if main_event_loop and main_event_loop.is_running():
            asyncio.run_coroutine_threadsafe(
                db.update_job_status(job_id, status="paused", error=safe_pause_msg),
                main_event_loop
            )
        cleanup_workspace(job_id, download_path)
        return

    # 3. Dynamic Auto-Switching Retry Loop
    attempt = 0
    download_succeeded = False
    last_error_message: Optional[str] = None

    try:
        while attempt <= max_retries:
            proxy_url = current_lease.proxy.connection_url if current_lease else None
            active_proxy_id = current_lease.proxy_id if current_lease else "direct"

            # Update in-memory job status & DB metadata
            if job_id in jobs:
                jobs[job_id]["proxy_id"] = active_proxy_id
                jobs[job_id]["retry_count"] = attempt
                if attempt > 0:
                    jobs[job_id]["status"] = "downloading"
                    jobs[job_id]["error"] = f"Retrying with alternate proxy ({active_proxy_id})... (attempt {attempt}/{max_retries})"

            if main_event_loop and main_event_loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    db.update_job_proxy(job_id, proxy_id=active_proxy_id, increment_retry=(attempt > 0)),
                    main_event_loop
                )

            media_type = (req.media_type or "audio").lower()
            video_format = (req.video_format or "mp4").lower()
            video_quality = (req.video_quality or "1080p").lower()

            quality_map = {
                "2160p": "bestvideo[height<=2160]+bestaudio/best[height<=2160]/best",
                "4k": "bestvideo[height<=2160]+bestaudio/best[height<=2160]/best",
                "1440p": "bestvideo[height<=1440]+bestaudio/best[height<=1440]/best",
                "2k": "bestvideo[height<=1440]+bestaudio/best[height<=1440]/best",
                "1080p": "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
                "720p": "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
                "480p": "bestvideo[height<=480]+bestaudio/best[height<=480]/best",
                "360p": "bestvideo[height<=360]+bestaudio/best[height<=360]/best",
                "best": "bestvideo+bestaudio/best"
            }
            v_format_str = quality_map.get(video_quality, "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best")

            js_runtimes: Dict[str, Dict[str, Any]] = {}
            if shutil.which("deno"):
                js_runtimes["deno"] = {}
            if shutil.which("node"):
                js_runtimes["node"] = {}

            if media_type == "video":
                ydl_opts = {
                    'format': v_format_str,
                    'merge_output_format': video_format,
                    'ffmpeg_location': FFMPEG_EXE,
                    'outtmpl': os.path.join(str(workspace), '%(title).100s [%(id)s].%(ext)s'),
                    'restrictfilenames': True,
                    'nooverwrites': True,
                    'continuedl': True,
                    'concurrent_fragment_downloads': 4,
                    'sleep_interval': random.randint(1, 3),
                    'max_sleep_interval': 5,
                    'writethumbnail': req.embed_thumbnail,
                    'progress_hooks': [lambda d: progress_hook(d, job_id)],
                    'quiet': False,
                    'nocolor': True,
                    'no_warnings': False,
                    'nocheckcertificate': True,
                    'ignoreerrors': False,
                }
            else:
                ydl_opts = {
                    'format': 'bestaudio[ext!=mhtml]/bestaudio/best',
                    'ffmpeg_location': FFMPEG_EXE,
                    'outtmpl': os.path.join(str(workspace), '%(title).100s [%(id)s].%(ext)s'),
                    'restrictfilenames': True,
                    'nooverwrites': True,
                    'continuedl': True,
                    'concurrent_fragment_downloads': 4,
                    'sleep_interval': random.randint(1, 3),
                    'max_sleep_interval': 5,
                    'postprocessors': [{
                        'key': 'FFmpegExtractAudio',
                        'preferredcodec': acodec,
                    }],
                    'postprocessor_args': pp_args,
                    'writethumbnail': req.embed_thumbnail,
                    'progress_hooks': [lambda d: progress_hook(d, job_id)],
                    'quiet': False,
                    'nocolor': True,
                    'no_warnings': False,
                    'nocheckcertificate': True,
                    'ignoreerrors': False,
                }
            if js_runtimes:
                ydl_opts['js_runtimes'] = js_runtimes

            if proxy_url:
                ydl_opts['proxy'] = proxy_url
            if os.path.exists(cookie_file):
                ydl_opts['cookiefile'] = cookie_file

            attempt_start_time = time.time()
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    if req.embed_thumbnail:
                        ydl.add_post_processor(yt_dlp.postprocessor.FFmpegThumbnailsConvertorPP(ydl, format='jpg'))
                        if media_type == "audio":
                            ydl.add_post_processor(SquareThumbnailPP())
                        ydl.add_post_processor(yt_dlp.postprocessor.EmbedThumbnailPP(ydl, already_have_thumbnail=False))

                    if req.embed_metadata:
                        ydl.add_post_processor(yt_dlp.postprocessor.FFmpegMetadataPP(ydl, add_metadata=True))

                    print(f"[Job {job_id}] Initiating download (attempt {attempt}/{max_retries}) using proxy: {active_proxy_id}")
                    info = ydl.extract_info(req.url, download=True)
                    if info:
                        # Release child handles & force GC
                        elapsed_ms = (time.time() - attempt_start_time) * 1000
                        if current_lease:
                            proxy_manager.report_success(current_lease.proxy_id, latency_ms=elapsed_ms)
                            proxy_manager.release_proxy(current_lease)
                            current_lease = None

                        gc.collect()

                        # Atomic Final Move to download_path
                        title = clean_title(info.get('title', 'Unknown'))
                        video_id = info.get('id')
                        expected_ext = video_format if media_type == "video" else req.codec
                        final_file = finalize_job_file(
                            workspace_dir=workspace,
                            final_download_path=Path(download_path),
                            expected_title=title,
                            expected_ext=expected_ext,
                            force=req.force
                        )

                        # Update in-memory state
                        if job_id in jobs:
                            jobs[job_id]['status'] = 'done'
                            jobs[job_id]['title'] = title
                            jobs[job_id]['percent'] = 100.0
                            jobs[job_id]['error'] = None

                        # Update history & DB
                        if video_id:
                            add_to_history(video_id)
                            file_size = os.path.getsize(final_file) if final_file and final_file.exists() else 0
                            if main_event_loop and main_event_loop.is_running():
                                asyncio.run_coroutine_threadsafe(
                                    db.add_history(
                                        video_id=video_id,
                                        title=title,
                                        url=req.url,
                                        channel=info.get('uploader') or info.get('channel'),
                                        duration=int(info.get('duration') or 0),
                                        format=expected_ext,
                                        file_path=str(final_file) if final_file else None,
                                        file_size=file_size
                                    ),
                                    main_event_loop
                                )
                        if main_event_loop and main_event_loop.is_running():
                            asyncio.run_coroutine_threadsafe(
                                db.update_job_status(job_id, status='done', title=title),
                                main_event_loop
                            )
                        download_succeeded = True
                        print(f"[Job {job_id}] Download finished for: {title}")
                        break
                    else:
                        raise DownloaderError("yt-dlp returned no stream information.")

            except DownloadCancelled:
                print(f"[Job {job_id}] Download was cancelled.")
                if current_lease:
                    proxy_manager.release_proxy(current_lease)
                    current_lease = None
                if job_id in jobs:
                    jobs[job_id]['status'] = 'cancelled'
                if main_event_loop and main_event_loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        db.update_job_status(job_id, status='cancelled'),
                        main_event_loop
                    )
                cleanup_workspace(job_id, download_path)
                return

            except DownloadPaused:
                print(f"[Job {job_id}] Download was paused.")
                if current_lease:
                    proxy_manager.release_proxy(current_lease)
                    current_lease = None
                if job_id in jobs:
                    jobs[job_id]['status'] = 'paused'
                if main_event_loop and main_event_loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        db.update_job_status(job_id, status='paused'),
                        main_event_loop
                    )
                return

            except Exception as exc:
                classified = classify_ytdlp_error(exc, proxy_url=proxy_url, url=req.url)
                last_error_message = str(classified)
                print(f"[Job {job_id}] Exception classified as {type(classified).__name__}: {last_error_message}")

                if isinstance(classified, ProxyFailure):
                    if current_lease:
                        proxy_manager.report_failure(
                            proxy_id=current_lease.proxy_id,
                            error_type="ProxyFailure",
                            status_code=getattr(classified, "status_code", 403)
                        )
                        proxy_manager.release_proxy(current_lease)
                        current_lease = None

                    clean_workspace_residuals(workspace)
                    attempt += 1
                    if attempt <= max_retries:
                        print(f"[Job {job_id}] Acquiring alternate proxy for attempt {attempt}/{max_retries}...")
                        try:
                            current_lease = proxy_manager.acquire_proxy(
                                job_id=job_id,
                                domain="youtube.com",
                                retry_count=attempt
                            )
                        except ProxyExhaustedError:
                            current_lease = None

                        if current_lease is None:
                            if allow_direct_fallback:
                                print(f"[Job {job_id}] All proxies quarantined. Falling back to direct connection.")
                            else:
                                safe_pause_msg = f"Proxy failed ({type(classified).__name__}). All proxies quarantined and direct fallback is disabled. Pausing job to prevent IP leak."
                                print(f"[Job {job_id}] {safe_pause_msg}")
                                if job_id in jobs:
                                    jobs[job_id]["status"] = "paused"
                                    jobs[job_id]["error"] = safe_pause_msg
                                if main_event_loop and main_event_loop.is_running():
                                    asyncio.run_coroutine_threadsafe(
                                        db.update_job_status(job_id, status='paused', error=safe_pause_msg),
                                        main_event_loop
                                    )
                                cleanup_workspace(job_id, download_path)
                                return
                        continue
                    else:
                        break
                else:
                    # Non-proxy failure (ContentUnavailable, SystemFailure, etc.)
                    if current_lease:
                        proxy_manager.release_proxy(current_lease)
                        current_lease = None
                    break

        if not download_succeeded:
            if current_lease:
                proxy_manager.release_proxy(current_lease)
                current_lease = None

            final_err = strip_ansi(last_error_message or "Download failed after proxy retries.")
            if attempt > max_retries:
                final_err = f"Failed after {max_retries} proxy retries. Last error: {final_err}"

            print(f"[Job {job_id}] Job permanently failed: {final_err}")
            if job_id in jobs:
                jobs[job_id]['status'] = 'failed'
                jobs[job_id]['error'] = final_err
            if main_event_loop and main_event_loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    db.update_job_status(job_id, status='failed', error=final_err),
                    main_event_loop
                )
            cleanup_workspace(job_id, download_path)
    finally:
        if current_lease:
            try:
                proxy_manager.release_proxy(current_lease)
            except Exception:
                pass
        if workspace.exists():
            cleanup_workspace(job_id, download_path)


def link_account_with_browser():
    """Launch a headed (visible) browser with a persistent profile for manual login"""
    print("Launching visible browser for manual YouTube login...")
    try:
        if not os.path.exists(YT_PROFILE_DIR):
            os.makedirs(YT_PROFILE_DIR)

        options = uc.ChromeOptions()
        options.add_argument(f"--user-data-dir={YT_PROFILE_DIR}")
        options.add_argument("--profile-directory=Default")

        driver = uc.Chrome(options=options)
        driver.get("https://music.youtube.com")

        print("Waiting for user to log in and close the browser...")
        while True:
            try:
                _ = driver.window_handles
                time.sleep(1)
            except Exception:
                break

        print("Login browser closed.")
        return True
    except Exception as e:
        print(f"Account linking failed: {str(e)}")
        return False


def get_cookies_with_selenium(url=None):
    """Establish a browser session to get cookies using the persistent profile"""
    print("Refreshing session cookies from persistent profile...")

    if not os.path.exists(YT_PROFILE_DIR):
        print("No persistent profile found. Please link your account first.")
        return False

    chrome_options = Options()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument(f"--user-data-dir={YT_PROFILE_DIR}")
    chrome_options.add_argument("--profile-directory=Default")
    chrome_options.add_argument("user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36")

    try:
        driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
        if url:
            driver.get(url)
            time.sleep(5)
        else:
            driver.get("https://www.youtube.com")
            time.sleep(3)
            driver.get("https://music.youtube.com")
            time.sleep(4)

        cookies = driver.get_cookies()

        with open(COOKIES_FILE, 'w') as f:
            f.write("# Netscape HTTP Cookie File\n")
            for cookie in cookies:
                domain = cookie.get('domain', '')
                domain_specified = 'TRUE' if domain.startswith('.') else 'FALSE'
                path = cookie.get('path', '/')
                secure = 'TRUE' if cookie.get('secure') else 'FALSE'
                expiry = int(cookie.get('expiry', time.time() + 3600 * 24))
                name = cookie.get('name', '')
                value = cookie.get('value', '')
                line = f"{domain}\t{domain_specified}\t{path}\t{secure}\t{expiry}\t{name}\t{value}\n"
                f.write(line)

        global LAST_COOKIE_REFRESH
        LAST_COOKIE_REFRESH = time.time()
        driver.quit()
        return True
    except Exception as e:
        print(f"Cookie refresh failed: {str(e)}")
        return False


# API Routes
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    settings = load_settings()
    return templates.TemplateResponse(
        request=request, name="index.html", context={"settings": settings}
    )


@app.post("/api/download")
async def start_download(req: DownloadRequest):
    if not req.url or not req.url.strip():
        return {"status": "error", "message": "URL is empty"}
    try:
        req.url = validate_media_url(req.url)
    except HTTPException as exc:
        return {"status": "error", "message": exc.detail}

    current_settings = load_settings()
    download_path = current_settings.get("download_path", DEFAULT_DOWNLOAD_PATH)

    def is_already_queued(url):
        for job in jobs.values():
            if job['url'] == url and job['status'] in ['queued', 'downloading', 'processing']:
                return True
        return False

    # Route Pre-Download Extraction Through Healthy Proxy Lease
    extract_job_id = f"extract_{uuid.uuid4().hex[:8]}"
    extract_lease: Optional[ProxyLease] = None
    try:
        extract_lease = proxy_manager.acquire_proxy(
            job_id=extract_job_id,
            domain="youtube.com",
            requested_proxy_id=req.proxy_id,
        )
    except ProxyExhaustedError:
        extract_lease = None

    allow_direct_fallback = getattr(proxy_manager, "allow_direct_fallback", True)
    if extract_lease is None and not allow_direct_fallback:
        raise HTTPException(
            status_code=503,
            detail="All proxies are currently quarantined and direct fallback is disabled to prevent IP leaks."
        )

    proxy_url = extract_lease.proxy.connection_url if extract_lease else None

    try:
        extract_start = time.time()
        try:
            info = await extractor.extract_info(req.url, flat=True, proxy=proxy_url)
            if not info:
                raise ContentUnavailable(f"No info returned for {req.url}")
            if extract_lease:
                proxy_manager.report_success(
                    extract_lease.proxy_id,
                    latency_ms=(time.time() - extract_start) * 1000
                )
        except ProxyFailure as pe:
            if extract_lease:
                proxy_manager.report_failure(
                    extract_lease.proxy_id,
                    error_type="ProxyFailure",
                    status_code=getattr(pe, "status_code", 403)
                )
            if allow_direct_fallback:
                print(f"Extraction proxy failed: {pe}. Falling back to direct extraction...")
                info = await extractor.extract_info(req.url, flat=True, proxy=None)
                if not info:
                    raise ContentUnavailable(f"No info returned for {req.url}")
            else:
                raise HTTPException(
                    status_code=503,
                    detail=f"Extraction proxy failed ({pe.message}) and direct fallback is disabled."
                )
        finally:
            if extract_job_id:
                proxy_manager.release_proxy(extract_job_id)

        if 'entries' in info and info['entries']:
            entries = info['entries']
            print(f"Exploding playlist '{info.get('title')}' with {len(entries)} tracks")
            for entry in entries:
                if not is_playable_playlist_entry(entry):
                    continue
                sub_url = entry.get('url') or entry.get('webpage_url')
                if not sub_url:
                    if entry.get('id'):
                        sub_url = f"https://www.youtube.com/watch?v={entry['id']}"
                    else:
                        continue

                if is_already_queued(sub_url):
                    print(f"Skipping duplicate URL in playlist: {sub_url}")
                    continue

                video_id = entry.get('id')
                if req.selected_ids and video_id not in req.selected_ids and sub_url not in req.selected_ids:
                    continue

                job_id = str(uuid.uuid4())
                is_archived = False
                if video_id and not req.force:
                    is_archived = check_history(video_id) or await db.check_history(video_id)

                sub_req = DownloadRequest(
                    url=sub_url,
                    media_type=req.media_type,
                    codec=req.codec,
                    bitrate=req.bitrate,
                    sample_rate=req.sample_rate,
                    sample_format=req.sample_format,
                    embed_thumbnail=req.embed_thumbnail,
                    embed_metadata=req.embed_metadata,
                    force=req.force,
                    proxy_id=req.proxy_id,
                    video_quality=req.video_quality,
                    video_format=req.video_format
                )

                job_data = {
                    "id": job_id,
                    "url": sub_url,
                    "title": entry.get('title', 'Pending...'),
                    "status": "archived" if is_archived else "queued",
                    "percent": 100.0 if is_archived else 0.0,
                    "speed": "0.0 MB/s",
                    "eta": "00:00",
                    "_req_data": sub_req.dict(),
                    "_download_path": download_path
                }
                jobs[job_id] = job_data
                sub_media_type = req.media_type or "audio"
                sub_format = req.video_format if sub_media_type == "video" else req.codec
                await db.create_job(
                    job_id=job_id,
                    url=sub_url,
                    title=job_data["title"],
                    media_type=sub_media_type,
                    format=sub_format,
                    status=job_data["status"],
                    req_data=sub_req.dict(),
                    download_path=download_path,
                )
                if not is_archived:
                    download_queue.put((job_id, sub_req, download_path))
        else:
            if is_already_queued(req.url):
                return {"status": "error", "message": "Track is already in the queue or downloading."}

            video_id = info.get('id')
            is_archived = False
            if video_id and not req.force:
                is_archived = check_history(video_id) or await db.check_history(video_id)

            job_id = str(uuid.uuid4())
            job_data = {
                "id": job_id,
                "url": req.url,
                "title": info.get('title', 'Pending...'),
                "status": "archived" if is_archived else "queued",
                "percent": 100.0 if is_archived else 0.0,
                "speed": "0.0 MB/s",
                "eta": "00:00",
                "_req_data": req.dict(),
                "_download_path": download_path
            }
            jobs[job_id] = job_data
            job_media_type = req.media_type or "audio"
            job_format = req.video_format if job_media_type == "video" else req.codec
            await db.create_job(
                job_id=job_id,
                url=req.url,
                title=job_data["title"],
                media_type=job_media_type,
                format=job_format,
                status=job_data["status"],
                req_data=req.dict(),
                download_path=download_path,
            )
            if not is_archived:
                download_queue.put((job_id, req, download_path))

    except HTTPException:
        raise
    except ContentUnavailable as e:
        return {"status": "error", "message": f"Media unavailable: {e.message}"}
    except Exception as e:
        print(f"Extraction failed: {str(e)}. Attempting direct download fallback...")
        job_id = str(uuid.uuid4())
        job_data = {
            "id": job_id,
            "url": req.url,
            "title": "Downloading...",
            "status": "queued",
            "percent": 0.0,
            "speed": "0.0 MB/s",
            "eta": "00:00",
            "_req_data": req.dict(),
            "_download_path": download_path
        }
        jobs[job_id] = job_data
        job_media_type = req.media_type or "audio"
        job_format = req.video_format if job_media_type == "video" else req.codec
        try:
            await db.create_job(
                job_id=job_id,
                url=req.url,
                title="Downloading...",
                media_type=job_media_type,
                format=job_format,
                status="queued",
                req_data=req.dict(),
                download_path=download_path,
            )
        except Exception:
            pass
        download_queue.put((job_id, req, download_path))

    return {"status": "success", "message": "Download task(s) created"}


@app.post("/api/jobs/{job_id}/pause")
async def pause_job(job_id: str):
    if job_id in jobs:
        if jobs[job_id]['status'] in ['queued', 'downloading']:
            jobs[job_id]['status'] = 'paused'
            await db.update_job_status(job_id, 'paused')
            return {"status": "success"}
    return {"status": "error", "message": "Job not found or cannot be paused"}


@app.post("/api/jobs/{job_id}/resume")
async def resume_job(job_id: str):
    if job_id in jobs:
        if jobs[job_id]['status'] == 'paused':
            jobs[job_id]['status'] = 'queued'
            await db.update_job_status(job_id, 'queued')
            req_data = jobs[job_id].get('_req_data')
            if req_data:
                req = DownloadRequest(**req_data)
                download_path = jobs[job_id].get('_download_path', DEFAULT_DOWNLOAD_PATH)
                download_queue.put((job_id, req, download_path))
                return {"status": "success"}
    return {"status": "error", "message": "Job not found or cannot be resumed"}


@app.post("/api/jobs/{job_id}/stop")
async def stop_job(job_id: str):
    if job_id in jobs:
        jobs[job_id]['status'] = 'cancelled'
        await db.update_job_status(job_id, 'cancelled')
        return {"status": "success"}
    return {"status": "error", "message": "Job not found"}


@app.post("/api/shutdown")
async def shutdown_server():
    def kill():
        time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGINT)
    threading.Thread(target=kill, daemon=True).start()
    return {"status": "success", "message": "Server shutting down..."}


@app.post("/api/queue/pause")
async def pause_all():
    count = 0
    for job_id, job in jobs.items():
        if job['status'] in ['queued', 'downloading']:
            job['status'] = 'paused'
            await db.update_job_status(job_id, 'paused')
            count += 1
    return {"status": "success", "message": f"Paused {count} jobs"}


@app.post("/api/queue/resume")
async def resume_all():
    count = 0
    for job_id, job in jobs.items():
        if job['status'] == 'paused':
            job['status'] = 'queued'
            await db.update_job_status(job_id, 'queued')
            req_data = job.get('_req_data')
            if req_data:
                req = DownloadRequest(**req_data)
                download_path = job.get('_download_path', DEFAULT_DOWNLOAD_PATH)
                download_queue.put((job_id, req, download_path))
                count += 1
    return {"status": "success", "message": f"Resumed {count} jobs"}


@app.post("/api/queue/stop")
async def stop_all():
    count = 0
    for job_id, job in jobs.items():
        if job['status'] in ['queued', 'downloading', 'paused']:
            job['status'] = 'cancelled'
            await db.update_job_status(job_id, 'cancelled')
            count += 1
    return {"status": "success", "message": f"Stopped {count} jobs"}


@app.post("/api/refresh-cookies")
async def refresh_cookies():
    success = get_cookies_with_selenium()
    if success:
        return {"status": "success", "message": "Cookies refreshed successfully from persistent profile"}
    else:
        return {"status": "error", "message": "Failed to refresh cookies. Is your account linked?"}


@app.post("/api/link-account")
async def link_account(background_tasks: BackgroundTasks):
    threading.Thread(target=link_account_with_browser).start()
    return {"status": "success", "message": "Login browser window opened. Please log in and then close it."}


@app.get("/api/account-status")
async def account_status():
    linked = os.path.exists(YT_PROFILE_DIR)
    has_cookies = os.path.exists(COOKIES_FILE)
    return {
        "linked": linked,
        "last_refresh": LAST_COOKIE_REFRESH,
        "proxy_count": len(proxy_manager.pool),
        "has_cookies": has_cookies,
        "cookies_modified": time.ctime(os.path.getmtime(COOKIES_FILE)) if has_cookies else "Never"
    }


@app.websocket("/ws/jobs")
async def websocket_jobs(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        # 1. Push immediate initial snapshot to the new client
        init_jobs = [serialize_job_for_broadcast(j) for j in jobs.values()]
        proxy_summary = proxy_manager.get_summary()
        proxy_telemetry = proxy_manager.get_telemetry_list()

        await websocket.send_text(json.dumps({
            "type": "jobs_update",
            "jobs": init_jobs,
            "proxy_summary": proxy_summary
        }))

        await websocket.send_text(json.dumps({
            "type": "proxy_update",
            "summary": proxy_summary,
            "proxies": proxy_telemetry
        }))

        # 2. Client incoming control message handler
        while True:
            text = await websocket.receive_text()
            try:
                cmd = json.loads(text)
                action = cmd.get("action")
                if action == "ping":
                    await websocket.send_text(json.dumps({"type": "pong", "time": time.time()}))
                elif action == "refresh_proxies":
                    await websocket.send_text(json.dumps({
                        "type": "proxy_update",
                        "summary": proxy_manager.get_summary(),
                        "proxies": proxy_manager.get_telemetry_list()
                    }))
            except Exception:
                pass

    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception:
        manager.disconnect(websocket)


@app.post("/api/jobs/{job_id}/redownload")
async def redownload_job(job_id: str):
    if job_id in jobs:
        if jobs[job_id]['status'] == 'archived':
            jobs[job_id]['status'] = 'queued'
            jobs[job_id]['percent'] = 0.0
            await db.update_job_status(job_id, 'queued')
            req_data = jobs[job_id].get('_req_data')
            if req_data:
                req_data['force'] = True
                req = DownloadRequest(**req_data)
                download_path = jobs[job_id].get('_download_path', DEFAULT_DOWNLOAD_PATH)
                download_queue.put((job_id, req, download_path))
                return {"status": "success"}
    return {"status": "error", "message": "Job not found or not archived"}


@app.post("/api/jobs/cleanup")
async def cleanup_jobs():
    keys_to_delete = []
    for job_id, job in jobs.items():
        if job['status'] in ['done', 'failed', 'archived', 'cancelled']:
            keys_to_delete.append(job_id)
    for k in keys_to_delete:
        del jobs[k]
    try:
        await db.cleanup_finished_jobs()
    except Exception:
        pass
    return {"status": "success", "cleaned": len(keys_to_delete)}


@app.get("/api/jobs")
async def get_jobs():
    return [serialize_job_for_broadcast(j) for j in jobs.values()]


# =====================================================================
# Milestone 3 Proxy Management REST API Endpoints
# =====================================================================

@app.get("/api/proxies", response_model=ProxyListResponse)
async def get_proxies():
    """
    Returns structured list of all managed proxies with masked credentials,
    circuit breaker status, latency, egress IP, and global telemetry metrics.
    """
    nodes = proxy_manager.list_proxies()
    proxy_items = [node_to_item_response(node) for node in nodes]

    healthy_count = sum(1 for item in proxy_items if item.circuit_state in ("closed", "half_open"))
    degraded_count = sum(1 for item in proxy_items if item.circuit_state == "degraded")
    open_count = sum(1 for item in proxy_items if item.circuit_state == "open")
    active_leases_count = len(proxy_manager._active_leases)

    summary = ProxySummaryMetrics(
        total_count=len(proxy_items),
        healthy_count=healthy_count,
        degraded_count=degraded_count,
        open_count=open_count,
        active_leases_count=active_leases_count,
        allow_direct_fallback=proxy_manager.allow_direct_fallback,
        rotation_strategy=proxy_manager.rotation_strategy,
        total=len(proxy_items),
        healthy=healthy_count,
        degraded=degraded_count,
        quarantined=open_count,
        probing=sum(1 for item in proxy_items if item.circuit_state == "half_open"),
        active_leases=active_leases_count,
    )

    return ProxyListResponse(
        total_count=len(proxy_items),
        healthy_count=healthy_count,
        degraded_count=degraded_count,
        open_count=open_count,
        active_leases_count=active_leases_count,
        allow_direct_fallback=proxy_manager.allow_direct_fallback,
        rotation_strategy=proxy_manager.rotation_strategy,
        proxies=proxy_items,
        summary=summary,
    )


@app.post("/api/proxies", response_model=ProxyBatchAddResponse)
async def add_proxies(req: ProxyBatchAddRequest):
    """
    Accepts batch raw text or list of proxy strings. Normalizes formats,
    persists to SQLite, updates in-memory pool, appends to proxies.txt,
    and triggers background canary verification.
    """
    raw_lines: List[str] = []
    if req.proxies:
        if isinstance(req.proxies, list):
            for item in req.proxies:
                raw_lines.extend(item.splitlines())
        elif isinstance(req.proxies, str):
            raw_lines.extend(req.proxies.splitlines())

    if req.raw_text:
        raw_lines.extend(req.raw_text.splitlines())

    if not raw_lines:
        raise HTTPException(status_code=400, detail="No proxy entries provided in request body.")

    added_nodes: List[ProxyNode] = []
    errors: List[str] = []
    duplicate_count = 0
    invalid_count = 0

    proxy_file = os.path.join(BASE_DIR, "proxies.txt")

    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line or line.startswith(("#", "//")):
            continue

        node = parse_proxy_uri(line)
        if not node:
            invalid_count += 1
            errors.append(f"Invalid proxy format: '{line}'")
            continue

        with proxy_manager._lock:
            if node.proxy_id in proxy_manager.pool:
                duplicate_count += 1
                continue

            proxy_manager.pool[node.proxy_id] = node
            proxy_manager.state_version += 1

        # Persist to SQLite
        try:
            await db.upsert_proxy(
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
            errors.append(f"DB error persisting {node.proxy_id}: {str(e)}")

        added_nodes.append(node)

    # Sync legacy PROXIES list in app.py
    global PROXIES
    PROXIES = [n.connection_url for n in proxy_manager.pool.values()]

    # Append new proxies to proxies.txt
    if added_nodes:
        try:
            with open(proxy_file, "a", encoding="utf-8") as f:
                for n in added_nodes:
                    f.write(f"{n.raw_url}\n")
        except Exception as e:
            errors.append(f"Failed to append to proxies.txt: {str(e)}")

        # Trigger background canary verification for newly added nodes
        async def verify_new(nodes: List[ProxyNode]):
            for n in nodes:
                try:
                    res = await proxy_manager.pinger.probe_proxy(n)
                    proxy_manager.handle_canary_result(res)
                except Exception as ex:
                    print(f"Background canary verification error for {n.proxy_id}: {ex}")
            await broadcast_proxy_state()

        asyncio.create_task(verify_new(added_nodes))

    await broadcast_proxy_state()

    return ProxyBatchAddResponse(
        status="success",
        added_count=len(added_nodes),
        duplicate_count=duplicate_count,
        invalid_count=invalid_count,
        total_count=len(proxy_manager.pool),
        added_proxies=[node_to_item_response(n) for n in added_nodes],
        errors=errors,
    )


@app.delete("/api/proxies/{proxy_id}", response_model=ProxyDeleteResponse)
async def delete_proxy(proxy_id: str):
    """
    Removes proxy from ProxyManager pool, deletes from SQLite DB,
    and safely rewrites proxies.txt.
    """
    in_pool = proxy_manager.get_proxy(proxy_id) is not None
    in_db = (await db.get_proxy(proxy_id)) is not None

    if not in_pool and not in_db:
        raise HTTPException(status_code=404, detail=f"Proxy '{proxy_id}' not found.")

    proxy_manager.remove_proxy(proxy_id)
    await db.delete_proxy(proxy_id)

    # Sync legacy PROXIES list
    global PROXIES
    PROXIES = [n.connection_url for n in proxy_manager.pool.values()]

    # Safely rewrite proxies.txt
    proxy_file = os.path.join(BASE_DIR, "proxies.txt")
    rewrite_proxies_file(proxy_manager.pool, proxy_file)

    await broadcast_proxy_state()

    return ProxyDeleteResponse(
        status="success",
        message=f"Proxy '{proxy_id}' successfully removed.",
        proxy_id=proxy_id,
        remaining_count=len(proxy_manager.pool),
    )


@app.post("/api/proxies/test", response_model=ProxyTestResponse)
async def test_proxies(req: Optional[ProxyTestRequest] = None):
    """
    Triggers on-demand canary check for either all proxies or a specific proxy_id,
    updating circuit breaker states and returning immediate live results.
    """
    target_proxy_id = req.proxy_id if req else None

    if target_proxy_id:
        node = proxy_manager.get_proxy(target_proxy_id)
        if not node:
            raise HTTPException(
                status_code=404,
                detail=f"Proxy '{target_proxy_id}' not found in active pool."
            )

        res = await proxy_manager.pinger.probe_proxy(node)
        proxy_manager.handle_canary_result(res)

        checked_time = format_iso_timestamp(time.time()) or ""
        item = ProxyTestItemResult(
            proxy_id=node.proxy_id,
            display_url=format_display_url(node),
            success=res.success,
            tier1_ok=res.tier1_ok,
            tier2_ok=res.tier2_ok,
            latency_ms=round(float(res.latency_ms or 0.0), 1),
            egress_ip=res.egress_ip,
            country_code=res.country_code,
            status_code=res.status_code,
            circuit_state=node.status.value,
            error=res.error_message or res.error_type,
            checked_at=checked_time,
        )

        await broadcast_proxy_state()

        return ProxyTestResponse(
            status="success",
            tested_count=1,
            healthy_count=1 if res.success else 0,
            failed_count=0 if res.success else 1,
            results=[item],
        )

    # Batch test all proxies in pool
    nodes = proxy_manager.list_proxies()
    if not nodes:
        return ProxyTestResponse(
            status="success",
            tested_count=0,
            healthy_count=0,
            failed_count=0,
            results=[],
        )

    canary_results = await proxy_manager.run_canary_cycle()
    checked_time = format_iso_timestamp(time.time()) or ""
    result_items: List[ProxyTestItemResult] = []

    for res in canary_results:
        node = proxy_manager.get_proxy(res.proxy_id)
        disp_url = format_display_url(node) if node else res.proxy_id
        circuit_st = node.status.value if node else "unknown"

        result_items.append(
            ProxyTestItemResult(
                proxy_id=res.proxy_id,
                display_url=disp_url,
                success=res.success,
                tier1_ok=res.tier1_ok,
                tier2_ok=res.tier2_ok,
                latency_ms=round(float(res.latency_ms or 0.0), 1),
                egress_ip=res.egress_ip,
                country_code=res.country_code,
                status_code=res.status_code,
                circuit_state=circuit_st,
                error=res.error_message or res.error_type,
                checked_at=checked_time,
            )
        )

    healthy_count = sum(1 for r in result_items if r.success)
    failed_count = sum(1 for r in result_items if not r.success)

    await broadcast_proxy_state()

    return ProxyTestResponse(
        status="success",
        tested_count=len(result_items),
        healthy_count=healthy_count,
        failed_count=failed_count,
        results=result_items,
    )


@app.get("/api/proxies/config", response_model=ProxyConfigResponse)
async def get_proxy_config():
    """Retrieves current proxy subsystem settings."""
    return ProxyConfigResponse(
        allow_direct_fallback=proxy_manager.allow_direct_fallback,
        rotation_strategy=proxy_manager.rotation_strategy,
        canary_interval_seconds=proxy_manager.canary_interval,
        max_retries_per_job=proxy_manager.max_retries_per_job,
        cooldown_base_seconds=proxy_manager.cooldown_base,
        max_cooldown_seconds=proxy_manager.max_cooldown,
    )


@app.post("/api/proxies/config", response_model=ProxyConfigUpdateResponse)
async def update_proxy_config(req: ProxyConfigUpdate):
    """
    Updates proxy settings (allow_direct_fallback, rotation_strategy, canary_interval_seconds).
    Validates input parameters, updates in-memory ProxyManager, persists to SQLite and settings.json,
    and dynamically reconfigures the canary interval loop if modified.
    """
    VALID_STRATEGIES = {"track_sticky", "least_latency", "round_robin"}

    if req.rotation_strategy is not None:
        if req.rotation_strategy not in VALID_STRATEGIES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid rotation_strategy '{req.rotation_strategy}'. Allowed: {', '.join(sorted(VALID_STRATEGIES))}"
            )
        proxy_manager.rotation_strategy = req.rotation_strategy
        await db.set_setting("rotation_strategy", req.rotation_strategy)

    if req.allow_direct_fallback is not None:
        proxy_manager.allow_direct_fallback = req.allow_direct_fallback
        await db.set_setting("allow_direct_fallback", req.allow_direct_fallback)

    if req.canary_interval_seconds is not None:
        if req.canary_interval_seconds < 5:
            raise HTTPException(status_code=400, detail="canary_interval_seconds must be at least 5 seconds.")
        interval_changed = (proxy_manager.canary_interval != req.canary_interval_seconds)
        proxy_manager.canary_interval = req.canary_interval_seconds
        await db.set_setting("canary_interval_seconds", req.canary_interval_seconds)

        if interval_changed and proxy_manager._canary_task and not proxy_manager._canary_task.done():
            proxy_manager.stop_canary_loop()
            proxy_manager.start_canary_loop()

    if req.max_retries_per_job is not None:
        if req.max_retries_per_job < 0:
            raise HTTPException(status_code=400, detail="max_retries_per_job cannot be negative.")
        proxy_manager.max_retries_per_job = req.max_retries_per_job
        await db.set_setting("max_retries_per_job", req.max_retries_per_job)

    if req.cooldown_base_seconds is not None:
        if req.cooldown_base_seconds < 5:
            raise HTTPException(status_code=400, detail="cooldown_base_seconds must be at least 5.")
        proxy_manager.cooldown_base = req.cooldown_base_seconds
        await db.set_setting("quarantine_cooldown_base", req.cooldown_base_seconds)

    if req.max_cooldown_seconds is not None:
        if req.max_cooldown_seconds < 10:
            raise HTTPException(status_code=400, detail="max_cooldown_seconds must be at least 10.")
        proxy_manager.max_cooldown = req.max_cooldown_seconds
        await db.set_setting("max_cooldown_seconds", req.max_cooldown_seconds)

    # Persist updated configuration to settings.json
    current_settings = load_settings()
    current_settings["allow_direct_fallback"] = proxy_manager.allow_direct_fallback
    current_settings["rotation_strategy"] = proxy_manager.rotation_strategy
    current_settings["canary_interval_seconds"] = proxy_manager.canary_interval
    current_settings["max_retries_per_job"] = proxy_manager.max_retries_per_job
    save_settings(current_settings)

    proxy_manager.bump_state_version()
    await broadcast_proxy_state()

    updated_config = ProxyConfigResponse(
        allow_direct_fallback=proxy_manager.allow_direct_fallback,
        rotation_strategy=proxy_manager.rotation_strategy,
        canary_interval_seconds=proxy_manager.canary_interval,
        max_retries_per_job=proxy_manager.max_retries_per_job,
        cooldown_base_seconds=proxy_manager.cooldown_base,
        max_cooldown_seconds=proxy_manager.max_cooldown,
    )

    return ProxyConfigUpdateResponse(
        status="success",
        message="Proxy configuration updated successfully.",
        config=updated_config,
    )


@app.get("/api/settings")
async def get_settings():
    return load_settings()


@app.post("/api/settings")
async def update_settings(settings: SettingsUpdate):
    raw_path = (settings.download_path or "").strip()
    if not raw_path or "\x00" in raw_path:
        raise HTTPException(status_code=400, detail="Invalid download path")

    norm_path = os.path.realpath(os.path.abspath(raw_path))
    allowed_roots = [
        os.path.realpath(BASE_DIR),
        os.path.realpath(str(Path.home())),
        os.path.realpath(tempfile.gettempdir()),
    ]
    is_allowed = False
    for root in allowed_roots:
        try:
            if os.path.commonpath([root, norm_path]) == root:
                is_allowed = True
                break
        except ValueError:
            continue

    if not is_allowed:
        raise HTTPException(status_code=400, detail="Download path must be within your home, app, or temp directory")

    if not os.path.exists(norm_path):
        try:
            os.makedirs(norm_path, exist_ok=True)
        except Exception as e:
            print(f"Failed to create download path {norm_path}: {e}")
            raise HTTPException(status_code=400, detail="Invalid or inaccessible download path")

    save_settings({"download_path": norm_path})
    try:
        await db.set_setting("download_path", norm_path)
    except Exception:
        pass
    return {"status": "success"}


# =====================================================================
# Media Inspection & Track Picker Endpoints
# =====================================================================

class InspectRequest(BaseModel):
    url: str


@app.post("/api/inspect")
async def inspect_media(req: InspectRequest):
    """
    Asynchronously inspects a media URL or playlist without blocking,
    returning detailed metadata and track listings for pre-download inspection.
    """
    url = validate_media_url(req.url)

    extract_lease = None
    proxy_url = None
    try:
        try:
            extract_lease = proxy_manager.acquire_proxy(f"inspect_{uuid.uuid4().hex[:8]}", domain="youtube.com")
            proxy_url = extract_lease.proxy.connection_url if extract_lease else None
        except Exception:
            pass

        info = await extractor.extract_info(url, flat=True, proxy=proxy_url)
        if not info:
            raise ContentUnavailable(f"No media information could be extracted for {url}")

        is_playlist = ('entries' in info and info.get('_type') == 'playlist') or ('entries' in info and info['entries'] is not None)

        if is_playlist:
            raw_entries = info.get('entries') or []
            tracks = []
            for idx, entry in enumerate(raw_entries):
                if not is_playable_playlist_entry(entry):
                    continue
                v_id = entry.get('id')
                v_title = entry.get('title') or f"Track {idx + 1}"
                v_url = entry.get('url') or entry.get('webpage_url')
                if not v_url and v_id:
                    v_url = f"https://www.youtube.com/watch?v={v_id}"

                is_archived = False
                if v_id:
                    is_archived = check_history(v_id) or await db.check_history(v_id)

                tracks.append({
                    "id": v_id or str(idx),
                    "title": v_title,
                    "url": v_url,
                    "duration": entry.get('duration'),
                    "channel": entry.get('channel') or entry.get('uploader'),
                    "thumbnail": entry.get('thumbnail') or (f"https://i.ytimg.com/vi/{v_id}/hqdefault.jpg" if v_id else None),
                    "is_archived": is_archived,
                })
            return {
                "status": "success",
                "is_playlist": True,
                "title": info.get('title') or "Playlist",
                "channel": info.get('channel') or info.get('uploader'),
                "track_count": len(tracks),
                "thumbnail": info.get('thumbnail') or (tracks[0]["thumbnail"] if tracks else None),
                "entries": tracks,
            }
        else:
            v_id = info.get('id')
            is_archived = False
            if v_id:
                is_archived = check_history(v_id) or await db.check_history(v_id)
            return {
                "status": "success",
                "is_playlist": False,
                "id": v_id,
                "title": info.get('title') or "Media Track",
                "channel": info.get('channel') or info.get('uploader'),
                "duration": info.get('duration'),
                "thumbnail": info.get('thumbnail') or (f"https://i.ytimg.com/vi/{v_id}/hqdefault.jpg" if v_id else None),
                "is_archived": is_archived,
                "entries": [],
            }
    except DownloaderError as de:
        return {"status": "error", "message": str(de.message)}
    except Exception as e:
        print(f"Inspection error: {e}")
        return {"status": "error", "message": "Inspection failed. Please verify the URL and try again."}
    finally:
        if extract_lease:
            proxy_manager.release_proxy(extract_lease)


# =====================================================================
# In-Browser Media Library & Streaming Endpoints
# =====================================================================

@app.get("/api/library")
async def get_library(search: Optional[str] = None, limit: int = 200, offset: int = 0):
    """
    Returns downloaded media files from history with local file existence validation.
    """
    items = await db.list_history(limit=limit, offset=offset, search=search)
    current_settings = load_settings()
    default_dir = Path(current_settings.get("download_path", DEFAULT_DOWNLOAD_PATH))

    enriched = []
    for item in items:
        file_path = item.get("file_path")
        exists = False
        size = item.get("file_size") or 0
        if file_path and os.path.exists(file_path):
            exists = True
            try:
                size = os.path.getsize(file_path)
            except OSError:
                pass
        else:
            candidate = default_dir / f"{clean_title(item.get('title', ''))}.{item.get('format', 'mp3')}"
            if candidate.exists():
                exists = True
                file_path = str(candidate)
                size = candidate.stat().st_size

        ext = (item.get("format") or "mp3").lower()
        media_type = "video" if ext in ["mp4", "mkv", "webm", "avi", "mov"] else "audio"

        enriched.append({
            "id": item["id"],
            "video_id": item["video_id"],
            "title": item["title"],
            "url": item["url"],
            "channel": item["channel"],
            "duration": item["duration"],
            "format": ext,
            "media_type": media_type,
            "file_size": size,
            "file_exists": exists,
            "downloaded_at": str(item["downloaded_at"]),
            "stream_url": f"/api/stream/{item['video_id']}" if exists else None,
        })
    return {"status": "success", "items": enriched, "total": len(enriched)}


@app.get("/api/stream/{video_id}")
async def stream_media(video_id: str, request: Request):
    """
    Streams media files with HTTP 206 Partial Content Range support
    for in-browser audio and video playback and seeking.
    """
    row = await db.fetch_one("SELECT * FROM history WHERE video_id = ? LIMIT 1;", (video_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Media not found in history")

    file_path = row.get("file_path")
    if not file_path or not os.path.exists(file_path):
        current_settings = load_settings()
        default_dir = Path(current_settings.get("download_path", DEFAULT_DOWNLOAD_PATH))
        candidate = default_dir / f"{clean_title(row.get('title', ''))}.{row.get('format', 'mp3')}"
        if candidate.exists():
            file_path = str(candidate)
        else:
            raise HTTPException(status_code=404, detail="Media file not found on disk")

    file_size = os.path.getsize(file_path)
    ext = os.path.splitext(file_path)[1].lower().lstrip(".")
    mime_types = {
        "mp3": "audio/mpeg",
        "m4a": "audio/mp4",
        "aac": "audio/aac",
        "flac": "audio/flac",
        "wav": "audio/wav",
        "ogg": "audio/ogg",
        "opus": "audio/opus",
        "mp4": "video/mp4",
        "mkv": "video/x-matroska",
        "webm": "video/webm",
    }
    content_type = mime_types.get(ext, "application/octet-stream")

    range_header = request.headers.get("range")
    if not range_header:
        return FileResponse(file_path, media_type=content_type, filename=os.path.basename(file_path))

    range_match = re.match(r"bytes=(\d+)-(\d*)", range_header)
    if not range_match:
        return FileResponse(file_path, media_type=content_type, filename=os.path.basename(file_path))

    start = int(range_match.group(1))
    end = int(range_match.group(2)) if range_match.group(2) else file_size - 1
    if start >= file_size or end >= file_size or start > end:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})

    content_length = end - start + 1

    def iter_file(path: str, offset: int, length: int, chunk_size: int = 64 * 1024):
        with open(path, "rb") as f:
            f.seek(offset)
            remaining = length
            while remaining > 0:
                read_bytes = min(remaining, chunk_size)
                data = f.read(read_bytes)
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Content-Type": content_type,
    }
    return StreamingResponse(
        iter_file(file_path, start, content_length),
        status_code=206,
        headers=headers
    )


@app.delete("/api/library")
async def clear_library(delete_files: bool = False):
    """Clears all items from download history and optionally deletes their files from disk."""
    items = await db.fetch_all("SELECT file_path FROM history;")
    deleted_files = 0
    if delete_files:
        for row in items:
            fp = row.get("file_path")
            if fp and is_safe_managed_file(fp) and os.path.exists(fp):
                try:
                    os.remove(fp)
                    deleted_files += 1
                except Exception as e:
                    print(f"Failed to delete file {fp}: {e}")

    cleared_count = await db.clear_history()
    return {
        "status": "success",
        "cleared_count": cleared_count,
        "deleted_files": deleted_files,
        "message": f"Cleared {cleared_count} item(s) from library",
    }


@app.delete("/api/library/{video_id}")
async def delete_library_item(video_id: str, delete_file: bool = False):
    """Removes an item from download history and optionally deletes file from disk."""
    row = await db.fetch_one("SELECT * FROM history WHERE video_id = ? LIMIT 1;", (video_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Item not found in library")

    if delete_file and row.get("file_path") and is_safe_managed_file(row["file_path"]) and os.path.exists(row["file_path"]):
        try:
            os.remove(row["file_path"])
        except Exception as e:
            print(f"Failed to delete file {row['file_path']}: {e}")

    await db.delete_history(video_id)
    return {"status": "success", "message": f"Removed {video_id} from library"}


# =====================================================================
# Native Browser Cookies & Engine Auto-Updater Endpoints
# =====================================================================

class CookieExtractRequest(BaseModel):
    browser: str = "chrome"


class CookieUploadRequest(BaseModel):
    content: str


@app.get("/api/cookies/browsers")
async def list_supported_browsers():
    """Lists browsers supported for native --cookies-from-browser extraction."""
    return {
        "status": "success",
        "browsers": ["chrome", "edge", "firefox", "brave", "opera", "chromium", "vivaldi"]
    }


@app.post("/api/cookies/upload")
async def upload_cookies_file(req: CookieUploadRequest):
    """Accepts Netscape-format cookies.txt content (for Docker / headless environments)."""
    content = (req.content or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="Cookie file content is empty")
    if len(content) > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Cookie file exceeds 2 MB limit")

    valid_lines = [
        ln for ln in content.splitlines()
        if ln.strip() and not ln.strip().startswith("#") and "\t" in ln
    ]
    if not valid_lines:
        raise HTTPException(status_code=400, detail="Invalid Netscape cookies.txt format (no tab-delimited cookie rows found)")

    try:
        with open(COOKIES_FILE, "w", encoding="utf-8", newline="\n") as f:
            if not content.startswith("# Netscape HTTP Cookie File"):
                f.write("# Netscape HTTP Cookie File\n")
            f.write(content + "\n")
        global LAST_COOKIE_REFRESH
        LAST_COOKIE_REFRESH = time.time()
        return {"status": "success", "message": f"Imported {len(valid_lines)} session cookie(s)"}
    except Exception as e:
        print(f"Cookie upload failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to save cookies file")


@app.post("/api/cookies/extract")
async def extract_browser_cookies(req: CookieExtractRequest):
    """
    Extracts session cookies directly from an installed local browser
    using yt-dlp native extraction, bypassing heavy Selenium Chrome automation.
    """
    browser = req.browser.lower().strip()
    valid_browsers = ["chrome", "edge", "firefox", "brave", "opera", "chromium", "vivaldi"]
    if browser not in valid_browsers:
        raise HTTPException(status_code=400, detail=f"Unsupported browser '{browser}'")

    if os.path.exists("/.dockerenv"):
        return {
            "status": "error",
            "message": "Browser auto-extraction is unavailable inside Docker because host browsers are isolated. Export cookies.txt on your host and use 'Import cookies.txt'."
        }

    def _do_extract():
        cmd = [
            sys.executable,
            "-m", "yt_dlp",
            "--cookies-from-browser", browser,
            "--cookies", COOKIES_FILE,
            "--skip-download",
            "https://www.youtube.com"
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return res.returncode == 0, res.stderr or res.stdout

    try:
        success, output = await asyncio.to_thread(_do_extract)
        if success and os.path.exists(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 50:
            global LAST_COOKIE_REFRESH
            LAST_COOKIE_REFRESH = time.time()
            return {"status": "success", "message": f"Successfully extracted cookies from {browser.capitalize()}"}
        else:
            return {"status": "error", "message": f"Could not extract cookies from {browser.capitalize()}: {output[:200]}"}
    except Exception as e:
        print(f"Cookie extraction failed: {e}")
        return {"status": "error", "message": "Cookie extraction failed. Please ensure the browser is closed and try again."}


@app.post("/api/engine/update")
async def update_engine():
    """Checks and updates yt-dlp to the latest release."""
    current_version = getattr(yt_dlp.version, "__version__", "unknown")

    def _pip_update():
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        return res.returncode == 0, res.stdout

    try:
        success, out = await asyncio.to_thread(_pip_update)
        import importlib
        importlib.reload(yt_dlp)
        new_version = getattr(yt_dlp.version, "__version__", current_version)
        return {
            "status": "success" if success else "error",
            "previous_version": current_version,
            "current_version": new_version,
            "message": f"Updated yt-dlp to {new_version}" if new_version != current_version else f"yt-dlp is already at latest version ({current_version})"
        }
    except Exception as e:
        print(f"Engine update failed: {e}")
        return {"status": "error", "message": "Engine update failed. Check server logs for details."}


if __name__ == "__main__":
    import uvicorn
    bind_host = os.getenv("HOST", "127.0.0.1")
    bind_port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=bind_host, port=bind_port)
