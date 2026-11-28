"""
core package initialization.
"""

from core.database import DatabaseManager, Database, db
from core.extractor import AsyncExtractor, classify_ytdlp_error, classify_error
from core.workspace import (
    sanitize_filename,
    get_job_workspace,
    get_job_temp_dir,
    create_job_workspace,
    robust_move,
    robust_rmtree,
    cleanup_workspace,
    cleanup_orphan_workspaces,
    finalize_job_file,
)

__all__ = [
    "DatabaseManager",
    "Database",
    "db",
    "AsyncExtractor",
    "classify_ytdlp_error",
    "classify_error",
    "sanitize_filename",
    "get_job_workspace",
    "get_job_temp_dir",
    "create_job_workspace",
    "robust_move",
    "robust_rmtree",
    "cleanup_workspace",
    "cleanup_orphan_workspaces",
    "finalize_job_file",
]
