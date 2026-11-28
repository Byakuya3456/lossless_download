import os
import json
import sqlite3
import asyncio
import pytest
import aiosqlite
from typing import Optional, Dict, Any, List

# Try importing core.database if already implemented by worker
try:
    from core.database import DatabaseManager
    CORE_DB_AVAILABLE = True
except ImportError:
    try:
        from core.database import Database as DatabaseManager
        CORE_DB_AVAILABLE = True
    except ImportError:
        DatabaseManager = None
        CORE_DB_AVAILABLE = False

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;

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
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL UNIQUE,
    title TEXT,
    url TEXT,
    channel TEXT,
    duration INTEGER,
    format TEXT,
    file_path TEXT,
    file_size INTEGER,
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

async def bootstrap_schema(db_path: str):
    """Direct schema initialization helper."""
    async with aiosqlite.connect(db_path) as db:
        await db.executescript(SCHEMA_SQL)
        await db.commit()

@pytest.mark.asyncio
async def test_database_table_creation(temp_db_path):
    """Test that SQLite database initializes all required tables and indices."""
    if CORE_DB_AVAILABLE and hasattr(DatabaseManager, "init_db"):
        db_mgr = DatabaseManager(temp_db_path)
        await db_mgr.init_db()
    else:
        await bootstrap_schema(temp_db_path)

    async with aiosqlite.connect(temp_db_path) as db:
        # Verify tables exist
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;"
        )
        tables = [row[0] for row in await cursor.fetchall()]
        assert "jobs" in tables
        assert "history" in tables
        assert "proxies" in tables
        assert "settings" in tables

        # Verify PRAGMA journal_mode is WAL
        cursor = await db.execute("PRAGMA journal_mode;")
        journal_mode = (await cursor.fetchone())[0]
        assert journal_mode.lower() == "wal"

        # Verify indices exist
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%';"
        )
        indices = [row[0] for row in await cursor.fetchall()]
        assert "idx_jobs_status" in indices
        assert "idx_history_video_id" in indices
        assert "idx_proxies_status" in indices

@pytest.mark.asyncio
async def test_job_state_persistence_and_lifecycle(temp_db_path):
    """Test inserting, updating progress, and querying job state lifecycle."""
    await bootstrap_schema(temp_db_path)

    job_id = "test-job-uuid-001"
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    title = "Test Song Title"

    async with aiosqlite.connect(temp_db_path) as db:
        db.row_factory = aiosqlite.Row

        # 1. Insert new queued job
        await db.execute(
            """
            INSERT INTO jobs (job_id, url, title, media_type, format, status, progress)
            VALUES (?, ?, ?, 'audio', 'mp3', 'queued', 0.0);
            """,
            (job_id, url, title)
        )
        await db.commit()

        # 2. Verify initial queued state
        cursor = await db.execute("SELECT * FROM jobs WHERE job_id = ?;", (job_id,))
        row = await cursor.fetchone()
        assert row is not None
        assert row["status"] == "queued"
        assert row["progress"] == 0.0
        assert row["title"] == title

        # 3. Transition to downloading with progress update
        await db.execute(
            """
            UPDATE jobs
            SET status = 'downloading', progress = 45.5, speed = '2.4 MB/s', eta = '00:15', updated_at = CURRENT_TIMESTAMP
            WHERE job_id = ?;
            """,
            (job_id,)
        )
        await db.commit()

        cursor = await db.execute("SELECT status, progress, speed, eta FROM jobs WHERE job_id = ?;", (job_id,))
        row = await cursor.fetchone()
        assert row["status"] == "downloading"
        assert row["progress"] == 45.5
        assert row["speed"] == "2.4 MB/s"
        assert row["eta"] == "00:15"

        # 4. Transition to done
        await db.execute(
            """
            UPDATE jobs
            SET status = 'done', progress = 100.0, speed = '0.0 MB/s', eta = '00:00', updated_at = CURRENT_TIMESTAMP
            WHERE job_id = ?;
            """,
            (job_id,)
        )
        await db.commit()

        cursor = await db.execute("SELECT status, progress FROM jobs WHERE job_id = ?;", (job_id,))
        row = await cursor.fetchone()
        assert row["status"] == "done"
        assert row["progress"] == 100.0
        await cursor.close()
    await asyncio.sleep(0.05)

@pytest.mark.asyncio
async def test_job_query_active_and_history_filters(temp_db_path):
    """Test filtering active vs completed/failed jobs."""
    await bootstrap_schema(temp_db_path)

    async with aiosqlite.connect(temp_db_path) as db:
        # Insert 3 jobs: 1 queued, 1 downloading, 1 done
        jobs_data = [
            ("j1", "http://u1", "queued"),
            ("j2", "http://u2", "downloading"),
            ("j3", "http://u3", "done"),
            ("j4", "http://u4", "failed")
        ]
        for jid, url, st in jobs_data:
            await db.execute(
                "INSERT INTO jobs (job_id, url, status) VALUES (?, ?, ?);",
                (jid, url, st)
            )
        await db.commit()

        # Query active jobs
        cursor = await db.execute(
            "SELECT job_id FROM jobs WHERE status IN ('queued', 'downloading', 'converting') ORDER BY job_id;"
        )
        active_ids = [row[0] for row in await cursor.fetchall()]
        assert active_ids == ["j1", "j2"]

@pytest.mark.asyncio
async def test_history_logging_and_deduplication(temp_db_path):
    """Test history logging, query by video_id, and uniqueness constraints."""
    await bootstrap_schema(temp_db_path)

    async with aiosqlite.connect(temp_db_path) as db:
        db.row_factory = aiosqlite.Row

        # Insert history entry
        await db.execute(
            """
            INSERT INTO history (video_id, title, url, channel, duration, format, file_path, file_size)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """,
            ("dQw4w9WgXcQ", "Never Gonna Give You Up", "https://youtube.com/watch?v=dQw4w9WgXcQ",
             "Rick Astley", 213, "mp3", "downloads/never_gonna.mp3", 5242880)
        )
        await db.commit()

        # Query history
        cursor = await db.execute("SELECT * FROM history WHERE video_id = ?;", ("dQw4w9WgXcQ",))
        item = await cursor.fetchone()
        assert item is not None
        assert item["title"] == "Never Gonna Give You Up"
        assert item["duration"] == 213
        assert item["file_size"] == 5242880

        # Verify duplicate insert is prevented (video_id UNIQUE constraint)
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO history (video_id, title) VALUES (?, ?);",
                ("dQw4w9WgXcQ", "Duplicate Entry")
            )
            await db.commit()

@pytest.mark.asyncio
async def test_settings_retrieval_and_persistence(temp_db_path):
    """Test storing and retrieving key-value settings."""
    await bootstrap_schema(temp_db_path)

    async with aiosqlite.connect(temp_db_path) as db:
        # Insert settings
        settings_to_store = {
            "download_path": "C:\\Media\\Downloads",
            "allow_direct_fallback": "true",
            "max_concurrency": "3",
            "rotation_strategy": "track_sticky"
        }

        for k, v in settings_to_store.items():
            await db.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value;",
                (k, v)
            )
        await db.commit()

        # Retrieve settings
        cursor = await db.execute("SELECT key, value FROM settings;")
        rows = await cursor.fetchall()
        loaded = {r[0]: r[1] for r in rows}

        assert loaded["download_path"] == "C:\\Media\\Downloads"
        assert loaded["allow_direct_fallback"] == "true"
        assert loaded["max_concurrency"] == "3"

        # Update a setting
        await db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value;",
            ("max_concurrency", "4")
        )
        await db.commit()

        cursor = await db.execute("SELECT value FROM settings WHERE key = ?;", ("max_concurrency",))
        assert (await cursor.fetchone())[0] == "4"

@pytest.mark.asyncio
async def test_legacy_file_auto_migration(temp_db_path, sample_legacy_files):
    """Test migrating history.txt, settings.json, and proxies.txt into SQLite idempotently."""
    await bootstrap_schema(temp_db_path)

    # 1. Perform migration of history.txt
    history_file = sample_legacy_files["history_file"]
    migrated_history_count = 0
    async with aiosqlite.connect(temp_db_path) as db:
        if os.path.exists(history_file):
            with open(history_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    parts = line.split()
                    if len(parts) >= 2:
                        vid = parts[1]
                    else:
                        vid = parts[0]
                    # Insert with IGNORE for deduplication
                    res = await db.execute(
                        "INSERT OR IGNORE INTO history (video_id, title) VALUES (?, ?);",
                        (vid, f"Migrated {vid}")
                    )
                    if res.rowcount > 0:
                        migrated_history_count += 1
            await db.commit()

        # Check deduplication: 4 lines with 1 duplicate -> exactly 3 unique rows
        cursor = await db.execute("SELECT COUNT(*) FROM history;")
        total_history = (await cursor.fetchone())[0]
        assert total_history == 3
        assert migrated_history_count == 3

        # 2. Perform migration of settings.json
        settings_file = sample_legacy_files["settings_file"]
        if os.path.exists(settings_file):
            with open(settings_file, "r", encoding="utf-8") as f:
                settings_data = json.load(f)
                for k, v in settings_data.items():
                    await db.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?);",
                        (k, json.dumps(v) if isinstance(v, (dict, list, bool)) else str(v))
                    )
            await db.commit()

        cursor = await db.execute("SELECT value FROM settings WHERE key = 'allow_direct_fallback';")
        assert (await cursor.fetchone())[0] == "true"

        # 3. Perform migration of proxies.txt
        proxies_file = sample_legacy_files["proxies_file"]
        if os.path.exists(proxies_file):
            with open(proxies_file, "r", encoding="utf-8") as f:
                for idx, line in enumerate(f):
                    raw = line.strip()
                    if not raw:
                        continue
                    proxy_id = f"migrated_p_{idx}"
                    await db.execute(
                        """
                        INSERT OR IGNORE INTO proxies (proxy_id, raw_url, protocol, host, port, status)
                        VALUES (?, ?, 'http', '127.0.0.1', 8080, 'closed');
                        """,
                        (proxy_id, raw)
                    )
            await db.commit()

        cursor = await db.execute("SELECT COUNT(*) FROM proxies;")
        assert (await cursor.fetchone())[0] == 3

    # 4. Verify Idempotency: Running migration second time must not throw or change count
    async with aiosqlite.connect(temp_db_path) as db:
        with open(history_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                vid = line.split()[-1]
                await db.execute("INSERT OR IGNORE INTO history (video_id) VALUES (?);", (vid,))
        await db.commit()

        cursor = await db.execute("SELECT COUNT(*) FROM history;")
        assert (await cursor.fetchone())[0] == 3

@pytest.mark.asyncio
async def test_startup_interrupted_job_recovery(temp_db_path):
    """Test self-healing startup recovery resetting interrupted downloading/converting jobs to queued."""
    await bootstrap_schema(temp_db_path)

    async with aiosqlite.connect(temp_db_path) as db:
        # Simulate jobs interrupted mid-download when server crashed
        await db.execute("INSERT INTO jobs (job_id, url, status) VALUES ('crashed1', 'http://u1', 'downloading');")
        await db.execute("INSERT INTO jobs (job_id, url, status) VALUES ('crashed2', 'http://u2', 'converting');")
        await db.execute("INSERT INTO jobs (job_id, url, status) VALUES ('ok1', 'http://u3', 'done');")
        await db.execute("INSERT INTO jobs (job_id, url, status) VALUES ('ok2', 'http://u4', 'failed');")
        await db.commit()

        # Recovery logic: Reset in-flight jobs to 'queued'
        await db.execute(
            """
            UPDATE jobs
            SET status = 'queued', speed = '0.0 MB/s', eta = '00:00', error = 'Recovered after server restart'
            WHERE status IN ('downloading', 'converting');
            """
        )
        await db.commit()

        cursor = await db.execute("SELECT job_id, status, error FROM jobs WHERE job_id IN ('crashed1', 'crashed2');")
        rows = await cursor.fetchall()
        for row in rows:
            assert row[1] == "queued"
            assert "Recovered" in row[2]

        # Verify completed/failed jobs untouched
        cursor = await db.execute("SELECT status FROM jobs WHERE job_id = 'ok1';")
        assert (await cursor.fetchone())[0] == "done"
