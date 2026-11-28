"""
core/database.py - Asynchronous SQLite persistence layer using aiosqlite.
Manages jobs, history, proxies, settings, and schema migrations with WAL mode
and thread-safe concurrency.
"""

from __future__ import annotations

import os
import json
import asyncio
import sqlite3
import urllib.parse
from contextlib import asynccontextmanager
from typing import Optional, Dict, Any, List, Union

import aiosqlite

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, "local_downloader.db")
HISTORY_FILE = os.path.join(BASE_DIR, "history.txt")

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT,
    media_type TEXT DEFAULT 'audio',
    format TEXT DEFAULT 'mp3',
    status TEXT NOT NULL DEFAULT 'queued',
    progress REAL DEFAULT 0.0,
    speed TEXT DEFAULT '0.0 MB/s',
    eta TEXT DEFAULT '00:00',
    error TEXT,
    proxy_id TEXT,
    retry_count INTEGER DEFAULT 0,
    req_data TEXT,
    download_path TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL UNIQUE,
    title TEXT,
    url TEXT,
    channel TEXT,
    duration INTEGER DEFAULT 0,
    format TEXT DEFAULT 'mp3',
    file_path TEXT,
    file_size INTEGER DEFAULT 0,
    downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS proxies (
    proxy_id TEXT PRIMARY KEY,
    raw_url TEXT NOT NULL,
    protocol TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    username TEXT,
    password TEXT,
    status TEXT NOT NULL DEFAULT 'closed',
    latency_ms REAL DEFAULT 0.0,
    fail_count INTEGER DEFAULT 0,
    last_checked_at TIMESTAMP,
    cooldown_until TIMESTAMP
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_history_video_id ON history(video_id);
CREATE INDEX IF NOT EXISTS idx_proxies_status ON proxies(status);
"""


def parse_proxy_line(raw: str) -> Optional[Dict[str, Any]]:
    """Parse various proxy formats into structured dictionary."""
    raw = raw.strip()
    if not raw or raw.startswith("#"):
        return None

    # Format 1: ip:port:user:pass
    parts = raw.split(":")
    if len(parts) == 4 and not raw.startswith(("http://", "https://", "socks")):
        host, port_str, user, password = parts
        try:
            port = int(port_str)
            if not (1 <= port <= 65535):
                return None
            return {
                "proxy_id": f"proxy_{host}_{port}",
                "raw_url": f"http://{user}:{password}@{host}:{port}",
                "protocol": "http",
                "host": host,
                "port": port,
                "username": user,
                "password": password,
            }
        except ValueError:
            return None

    # Format 2: URL or host:port
    target = raw
    if "://" not in target:
        target = "http://" + target

    try:
        parsed = urllib.parse.urlparse(target)
        if not parsed.hostname or not parsed.port:
            return None
        if not (1 <= parsed.port <= 65535):
            return None
        proto = parsed.scheme.lower()
        if proto not in ["http", "https", "socks4", "socks5", "socks5h"]:
            return None

        return {
            "proxy_id": f"proxy_{parsed.hostname}_{parsed.port}",
            "raw_url": target,
            "protocol": proto,
            "host": parsed.hostname,
            "port": parsed.port,
            "username": parsed.username,
            "password": parsed.password,
        }
    except Exception:
        return None


class DatabaseManager:
    """Async SQLite database manager with WAL mode, transactions, and migration support."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        self._connection: Optional[aiosqlite.Connection] = None
        self.__write_lock: Optional[asyncio.Lock] = None
        self._initialized = False

    @property
    def _write_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self.__write_lock is None or (loop and getattr(self.__write_lock, "_loop", None) not in (None, loop)):
            self.__write_lock = asyncio.Lock()
        return self.__write_lock

    async def init_db(self) -> None:
        """Initialize database connection, PRAGMAs, tables, and migrations."""
        if self._initialized and self._connection:
            return

        self._connection = await aiosqlite.connect(self.db_path)
        self._connection.row_factory = aiosqlite.Row

        # Essential PRAGMAs for concurrency & resilience
        await self._connection.execute("PRAGMA journal_mode = WAL;")
        await self._connection.execute("PRAGMA busy_timeout = 5000;")
        await self._connection.execute("PRAGMA foreign_keys = ON;")
        await self._connection.execute("PRAGMA synchronous = NORMAL;")
        await self._connection.commit()

        await self._create_tables()
        await self._run_migrations()
        self._initialized = True

    async def initialize(self) -> None:
        """Alias for init_db."""
        await self.init_db()

    async def close(self) -> None:
        """Cleanly close database connection."""
        if self._connection:
            await self._connection.close()
            self._connection = None
            self._initialized = False

    @asynccontextmanager
    async def transaction(self):
        """Async context manager for serialized write transactions."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call initialize() first.")
        async with self._write_lock:
            await self._connection.execute("BEGIN IMMEDIATE;")
            try:
                yield self._connection
                await self._connection.commit()
            except Exception:
                await self._connection.rollback()
                raise

    async def execute(self, query: str, params: tuple = ()) -> aiosqlite.Cursor:
        """Execute a write statement protected by the write lock."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call initialize() first.")
        async with self._write_lock:
            cursor = await self._connection.execute(query, params)
            await self._connection.commit()
            return cursor

    async def execute_many(self, query: str, param_list: List[tuple]) -> None:
        """Batch write operations."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call initialize() first.")
        async with self._write_lock:
            await self._connection.executemany(query, param_list)
            await self._connection.commit()

    async def fetch_one(self, query: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
        """Execute a read query and return one row as dictionary."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call initialize() first.")
        async with self._connection.execute(query, params) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def fetch_all(self, query: str, params: tuple = ()) -> List[Dict[str, Any]]:
        """Execute a read query and return all rows as dictionaries."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call initialize() first.")
        async with self._connection.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def _create_tables(self) -> None:
        """Create tables and indices."""
        await self._connection.executescript(SCHEMA_SQL)
        await self._connection.commit()

    async def _run_migrations(self) -> None:
        """Execute initial zero-data-loss migration from flat legacy files."""
        cursor = await self._connection.execute(
            "SELECT version FROM schema_migrations WHERE version = 1;"
        )
        row = await cursor.fetchone()
        if row:
            return  # Migration already applied

        base_folder = os.path.dirname(os.path.abspath(self.db_path))

        # 1. Migrate settings.json
        settings_file = os.path.join(base_folder, "settings.json")
        default_settings = {
            "download_path": os.path.join(base_folder, "downloads"),
            "allow_direct_fallback": True,
            "rotation_strategy": "track_sticky",
            "max_concurrency": 2,
            "canary_interval_seconds": 60,
            "max_retries_per_job": 3,
            "quarantine_cooldown_base": 120,
        }
        if os.path.exists(settings_file):
            try:
                with open(settings_file, "r", encoding="utf-8") as f:
                    legacy_data = json.load(f)
                    default_settings.update(legacy_data)
            except Exception:
                pass

        for k, v in default_settings.items():
            val_str = json.dumps(v) if isinstance(v, (dict, list, bool)) else str(v)
            await self._connection.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?);",
                (k, val_str),
            )

        # 2. Migrate history.txt
        history_file = os.path.join(base_folder, "history.txt")
        if os.path.exists(history_file):
            with open(history_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    parts = line.split()
                    video_id = parts[1] if len(parts) >= 2 and parts[0] == "youtube" else parts[-1]
                    title = f"Archived Track [{video_id}]"
                    url = f"https://www.youtube.com/watch?v={video_id}"
                    await self._connection.execute(
                        """
                        INSERT OR IGNORE INTO history (video_id, title, url, format, downloaded_at)
                        VALUES (?, ?, ?, 'mp3', CURRENT_TIMESTAMP);
                        """,
                        (video_id, title, url),
                    )

        # 3. Migrate proxies.txt
        proxies_file = os.path.join(base_folder, "proxies.txt")
        if os.path.exists(proxies_file):
            with open(proxies_file, "r", encoding="utf-8") as f:
                for line in f:
                    parsed = parse_proxy_line(line)
                    if parsed:
                        await self._connection.execute(
                            """
                            INSERT OR IGNORE INTO proxies (proxy_id, raw_url, protocol, host, port, username, password, status)
                            VALUES (?, ?, ?, ?, ?, ?, ?, 'closed');
                            """,
                            (
                                parsed["proxy_id"],
                                parsed["raw_url"],
                                parsed["protocol"],
                                parsed["host"],
                                parsed["port"],
                                parsed.get("username"),
                                parsed.get("password"),
                            ),
                        )

        # Record migration version 1
        await self._connection.execute(
            "INSERT INTO schema_migrations (version) VALUES (1);"
        )
        await self._connection.commit()

    # --- Jobs CRUD ---

    async def create_job(
        self,
        job_id: str,
        url: str,
        title: str = "Pending...",
        media_type: str = "audio",
        format: str = "mp3",
        status: str = "queued",
        req_data: Optional[Dict[str, Any]] = None,
        download_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Insert a new job into the database."""
        query = """
            INSERT INTO jobs (job_id, url, title, media_type, format, status, req_data, download_path, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP);
        """
        req_str = json.dumps(req_data) if req_data else None
        await self.execute(
            query,
            (job_id, url, title, media_type, format, status, req_str, download_path),
        )
        return await self.get_job(job_id)

    async def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve a single job by ID."""
        return await self.fetch_one("SELECT * FROM jobs WHERE job_id = ?;", (job_id,))

    async def list_jobs(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """List jobs, optionally filtered by status."""
        if status:
            return await self.fetch_all(
                "SELECT * FROM jobs WHERE status = ? ORDER BY created_at ASC;",
                (status,),
            )
        return await self.fetch_all("SELECT * FROM jobs ORDER BY created_at ASC;")

    async def update_job(self, job_id: str, **fields) -> None:
        """Dynamically update job fields."""
        if not fields:
            return
        set_clauses = [f"{k} = ?" for k in fields.keys()]
        set_clauses.append("updated_at = CURRENT_TIMESTAMP")
        query = f"UPDATE jobs SET {', '.join(set_clauses)} WHERE job_id = ?;"
        params = tuple(fields.values()) + (job_id,)
        await self.execute(query, params)

    async def update_job_progress(
        self,
        job_id: str,
        progress: float,
        speed: str = "0.0 MB/s",
        eta: str = "00:00",
        status: Optional[str] = None,
    ) -> None:
        """Update job download progress metrics."""
        if status:
            query = """
                UPDATE jobs
                SET progress = ?, speed = ?, eta = ?, status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE job_id = ?;
            """
            await self.execute(query, (progress, speed, eta, status, job_id))
        else:
            query = """
                UPDATE jobs
                SET progress = ?, speed = ?, eta = ?, updated_at = CURRENT_TIMESTAMP
                WHERE job_id = ?;
            """
            await self.execute(query, (progress, speed, eta, job_id))

    async def update_job_status(
        self,
        job_id: str,
        status: str,
        error: Optional[str] = None,
        title: Optional[str] = None,
    ) -> None:
        """Update job execution status and error message."""
        if title:
            query = """
                UPDATE jobs
                SET status = ?, error = ?, title = ?, updated_at = CURRENT_TIMESTAMP
                WHERE job_id = ?;
            """
            await self.execute(query, (status, error, title, job_id))
        else:
            query = """
                UPDATE jobs
                SET status = ?, error = ?, updated_at = CURRENT_TIMESTAMP
                WHERE job_id = ?;
            """
            await self.execute(query, (status, error, job_id))

    async def update_job_proxy(
        self,
        job_id: str,
        proxy_id: Optional[str],
        increment_retry: bool = False,
    ) -> None:
        """Assign or update leased proxy for a job."""
        if increment_retry:
            query = """
                UPDATE jobs
                SET proxy_id = ?, retry_count = retry_count + 1, updated_at = CURRENT_TIMESTAMP
                WHERE job_id = ?;
            """
        else:
            query = """
                UPDATE jobs
                SET proxy_id = ?, updated_at = CURRENT_TIMESTAMP
                WHERE job_id = ?;
            """
        await self.execute(query, (proxy_id, job_id))

    async def cleanup_finished_jobs(self) -> int:
        """Delete finished, failed, cancelled, or archived jobs."""
        query = "DELETE FROM jobs WHERE status IN ('done', 'failed', 'cancelled', 'archived');"
        cursor = await self.execute(query)
        return cursor.rowcount

    async def reset_interrupted_jobs(self) -> int:
        """Reset downloading/converting jobs back to queued on server startup."""
        query = """
            UPDATE jobs
            SET status = 'queued', speed = '0.0 MB/s', eta = '00:00',
                error = 'Recovered after server restart', updated_at = CURRENT_TIMESTAMP
            WHERE status IN ('downloading', 'converting');
        """
        cursor = await self.execute(query)
        return cursor.rowcount

    # --- History CRUD ---

    async def add_history(
        self,
        video_id: str,
        title: str,
        url: str,
        channel: Optional[str] = None,
        duration: int = 0,
        format: str = "mp3",
        file_path: Optional[str] = None,
        file_size: int = 0,
    ) -> None:
        """Insert or update a completed download history record with dual-write to history.txt."""
        if not video_id:
            return

        query = """
            INSERT INTO history (video_id, title, url, channel, duration, format, file_path, file_size, downloaded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(video_id) DO UPDATE SET
                title = excluded.title,
                url = excluded.url,
                channel = excluded.channel,
                duration = excluded.duration,
                format = excluded.format,
                file_path = excluded.file_path,
                file_size = excluded.file_size,
                downloaded_at = CURRENT_TIMESTAMP;
        """
        await self.execute(
            query,
            (video_id, title, url, channel, duration, format, file_path, file_size),
        )

        # Dual-write to history.txt for backward compatibility
        try:
            if os.path.exists(HISTORY_FILE):
                with open(HISTORY_FILE, "a", encoding="utf-8") as f:
                    f.write(f"youtube {video_id}\n")
        except Exception:
            pass

    async def check_history(self, video_id: str) -> bool:
        """Check if a video ID already exists in download history."""
        if not video_id:
            return False
        row = await self.fetch_one("SELECT 1 FROM history WHERE video_id = ? LIMIT 1;", (video_id,))
        return row is not None

    async def list_history(
        self,
        limit: int = 100,
        offset: int = 0,
        search: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieve paginated download history entries."""
        if search:
            query = """
                SELECT * FROM history
                WHERE title LIKE ? OR channel LIKE ?
                ORDER BY downloaded_at DESC LIMIT ? OFFSET ?;
            """
            pattern = f"%{search}%"
            return await self.fetch_all(query, (pattern, pattern, limit, offset))
        return await self.fetch_all(
            "SELECT * FROM history ORDER BY downloaded_at DESC LIMIT ? OFFSET ?;",
            (limit, offset),
        )

    async def delete_history(self, video_id: str) -> bool:
        """Delete a history entry by video ID."""
        cursor = await self.execute("DELETE FROM history WHERE video_id = ?;", (video_id,))
        return cursor.rowcount > 0

    async def clear_history(self) -> int:
        """Delete all history entries and return the number of deleted rows."""
        cursor = await self.execute("DELETE FROM history;")
        return cursor.rowcount

    # --- Proxies CRUD ---

    async def upsert_proxy(
        self,
        proxy_id: str,
        raw_url: str,
        protocol: str,
        host: str,
        port: int,
        username: Optional[str] = None,
        password: Optional[str] = None,
        status: str = "closed",
        latency_ms: float = 0.0,
    ) -> None:
        """Insert or update a proxy node in the database."""
        query = """
            INSERT INTO proxies (proxy_id, raw_url, protocol, host, port, username, password, status, latency_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(proxy_id) DO UPDATE SET
                raw_url = excluded.raw_url,
                password = excluded.password,
                status = excluded.status,
                latency_ms = excluded.latency_ms;
        """
        await self.execute(
            query,
            (proxy_id, raw_url, protocol, host, port, username, password, status, latency_ms),
        )

    async def get_proxy(self, proxy_id: str) -> Optional[Dict[str, Any]]:
        """Get a proxy by ID."""
        return await self.fetch_one("SELECT * FROM proxies WHERE proxy_id = ?;", (proxy_id,))

    async def list_proxies(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """List proxies, optionally filtered by status."""
        if status:
            return await self.fetch_all(
                "SELECT * FROM proxies WHERE status = ? ORDER BY latency_ms ASC;",
                (status,),
            )
        return await self.fetch_all("SELECT * FROM proxies ORDER BY latency_ms ASC;")

    async def update_proxy_health(
        self,
        proxy_id: str,
        status: str,
        latency_ms: float,
        fail_count: int,
        cooldown_until: Optional[str] = None,
    ) -> None:
        """Update proxy health metrics and circuit status."""
        query = """
            UPDATE proxies
            SET status = ?, latency_ms = ?, fail_count = ?, cooldown_until = ?, last_checked_at = CURRENT_TIMESTAMP
            WHERE proxy_id = ?;
        """
        await self.execute(query, (status, latency_ms, fail_count, cooldown_until, proxy_id))

    async def delete_proxy(self, proxy_id: str) -> bool:
        """Remove a proxy from the database."""
        cursor = await self.execute("DELETE FROM proxies WHERE proxy_id = ?;", (proxy_id,))
        return cursor.rowcount > 0

    # --- Settings CRUD ---

    async def get_setting(self, key: str, default: Any = None) -> Any:
        """Get a setting by key, decoding JSON if applicable."""
        row = await self.fetch_one("SELECT value FROM settings WHERE key = ?;", (key,))
        if row:
            raw = row["value"]
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                if raw == "true":
                    return True
                elif raw == "false":
                    return False
                return raw
        return default

    async def set_setting(self, key: str, value: Any) -> None:
        """Store a setting by key."""
        val_str = json.dumps(value) if isinstance(value, (dict, list, bool)) else str(value)
        query = """
            INSERT INTO settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value;
        """
        await self.execute(query, (key, val_str))

    async def get_all_settings(self) -> Dict[str, Any]:
        """Return all settings as a dictionary."""
        rows = await self.fetch_all("SELECT key, value FROM settings;")
        result = {}
        for row in rows:
            raw = row["value"]
            try:
                result[row["key"]] = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                if raw == "true":
                    result[row["key"]] = True
                elif raw == "false":
                    result[row["key"]] = False
                else:
                    result[row["key"]] = raw
        return result


Database = DatabaseManager
db = DatabaseManager()
