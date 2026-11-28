"""
core/workspace.py - Workspace isolation, Windows NTFS file lock mitigation, and safe file operations.
"""

from __future__ import annotations

import os
import sys
import re
import gc
import stat
import time
import shutil
import random
import logging
from pathlib import Path
from typing import Optional, Union, List

logger = logging.getLogger("local_downloader.workspace")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DOWNLOAD_PATH = os.path.join(BASE_DIR, "downloads")

# Windows reserved file names and illegal NTFS characters
RESERVED_NTFS_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"
}
ILLEGAL_NTFS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Common non-media auxiliary extensions created during metadata/thumbnail downloads
NON_MEDIA_EXTENSIONS = {
    # Images / Thumbnails
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".ico", ".tiff",
    # Metadata / Info
    ".json", ".xml", ".txt", ".nfo", ".info", ".log",
    # Subtitles
    ".vtt", ".srt", ".ass", ".sub", ".lrc",
}

# Win32 API constants for MoveFileExW
MOVEFILE_REPLACE_EXISTING = 0x1
MOVEFILE_COPY_ALLOWED = 0x2
MOVEFILE_WRITE_THROUGH = 0x8


def sanitize_filename(name: str, max_length: int = 150) -> str:
    """
    Sanitize a filename for safe usage on Windows NTFS.
    Strips illegal characters, trailing dots/spaces, and handles reserved names.
    """
    if not name:
        return "download"

    # Replace illegal characters
    clean = ILLEGAL_NTFS_CHARS.sub("", name)

    # Normalize multiple whitespace characters
    clean = re.sub(r"\s+", " ", clean).strip()

    # Strip trailing periods and spaces (illegal in Windows NTFS)
    clean = clean.rstrip(". ")

    if not clean:
        clean = "download"

    # Split base and extension
    base, ext = os.path.splitext(clean)

    # Check for reserved DOS/Windows device names
    if base.upper() in RESERVED_NTFS_NAMES:
        base = f"_{base}"

    # Truncate base name if total length exceeds max_length
    if len(base) + len(ext) > max_length:
        base = base[: max_length - len(ext)].rstrip(". ")

    return f"{base}{ext}"


def get_job_workspace(
    job_id: str,
    download_path: str = DEFAULT_DOWNLOAD_PATH,
    create: bool = False,
    clean_stale: bool = True,
) -> Path:
    """
    Return the Path to the isolated temporary workspace for a job.
    If create is True, ensures the directory exists and wipes stale files if clean_stale is True.
    """
    workspace = Path(download_path) / f".tmp_{job_id}"
    if create:
        if clean_stale and workspace.exists():
            if not robust_rmtree(workspace):
                # Best-effort file-by-file purge if root directory has partial locks
                for item in workspace.iterdir():
                    try:
                        if item.is_file() or item.is_symlink():
                            item.unlink(missing_ok=True)
                        elif item.is_dir():
                            robust_rmtree(item)
                    except Exception as e:
                        logger.debug(f"Failed to clear stale item {item}: {e}")
        workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def get_job_temp_dir(job_id: str, download_path: str = DEFAULT_DOWNLOAD_PATH) -> Path:
    """Alias for get_job_workspace."""
    return get_job_workspace(job_id, download_path)


def create_job_workspace(
    job_id: str,
    download_path: str = DEFAULT_DOWNLOAD_PATH,
    clean_stale: bool = True,
) -> Path:
    """Create and return the isolated temporary workspace directory, cleaning stale files if present."""
    return get_job_workspace(job_id, download_path, create=True, clean_stale=clean_stale)


def _handle_remove_readonly(func, path, *args):
    """
    Clear the read-only attribute on Windows and retry removal.
    Does not swallow exceptions from func(path) so that callers and shutil.rmtree
    detect locked files accurately.
    Supports both Python < 3.12 (onerror: func, path, exc_info) and
    Python >= 3.12 (onexc: func, path, exc).
    """
    try:
        os.chmod(path, stat.S_IWRITE)
    except Exception as e:
        logger.debug(f"Failed to clear readonly on {path}: {e}")
    # Propagate exception if removal still fails (e.g. file lock WinError 32/5)
    func(path)


def robust_rmtree(target: Union[str, Path], max_retries: int = 5, base_delay: float = 0.1) -> bool:
    """
    Recursively remove a directory tree with retries for Windows file locks (WinError 32/5).
    Guarantees True is returned ONLY if target no longer exists on disk.
    """
    target_path = Path(target)
    if not target_path.exists():
        return True

    rmtree_kwargs = {}
    if sys.version_info >= (3, 12):
        rmtree_kwargs["onexc"] = _handle_remove_readonly
    else:
        rmtree_kwargs["onerror"] = _handle_remove_readonly

    for attempt in range(max_retries):
        try:
            shutil.rmtree(target_path, **rmtree_kwargs)
            if not target_path.exists():
                return True
        except OSError as e:
            if getattr(e, "winerror", None) in (5, 32) or isinstance(e, PermissionError):
                gc.collect()
                delay = base_delay * (1.5 ** attempt) + random.uniform(0.02, 0.08)
                time.sleep(delay)
            else:
                logger.warning(f"Error removing tree {target}: {e}")
                break
        except Exception as e:
            logger.warning(f"Unexpected error removing tree {target}: {e}")
            break

        # If rmtree exited without exception but target still exists, back off and retry
        if target_path.exists():
            gc.collect()
            delay = base_delay * (1.5 ** attempt) + random.uniform(0.02, 0.08)
            time.sleep(delay)

    # Final attempt with ignore_errors as last-ditch effort
    if target_path.exists():
        try:
            shutil.rmtree(target_path, ignore_errors=True)
        except Exception:
            pass

    return not target_path.exists()


def cleanup_workspace(job_id: str, download_path: str = DEFAULT_DOWNLOAD_PATH) -> bool:
    """Clean up the temporary workspace for a specific job."""
    workspace = get_job_workspace(job_id, download_path)
    return robust_rmtree(workspace)


def cleanup_orphan_workspaces(download_path: str = DEFAULT_DOWNLOAD_PATH, max_age_seconds: int = 0) -> int:
    """
    Scan download_path for orphaned .tmp_* directories and remove them.
    If max_age_seconds is 0, removes all orphan workspaces immediately (startup hook).
    If max_age_seconds > 0, removes only workspaces older than max_age_seconds.
    """
    download_dir = Path(download_path)
    if not download_dir.exists():
        return 0

    count = 0
    now = time.time()

    for item in download_dir.iterdir():
        if item.is_dir() and item.name.startswith(".tmp_"):
            try:
                if max_age_seconds > 0:
                    mtime = item.stat().st_mtime
                    if now - mtime < max_age_seconds:
                        continue
                logger.info(f"Purging orphan workspace: {item.name}")
                if robust_rmtree(item):
                    count += 1
            except Exception as e:
                logger.warning(f"Failed to purge orphan workspace {item.name}: {e}")

    return count


def _win32_move_file(src: str, dst: str) -> bool:
    """Attempt move using native Windows MoveFileExW via ctypes."""
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        flags = MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH | MOVEFILE_COPY_ALLOWED
        result = kernel32.MoveFileExW(
            wintypes.LPCWSTR(str(src)),
            wintypes.LPCWSTR(str(dst)),
            wintypes.DWORD(flags),
        )
        return bool(result)
    except Exception as e:
        logger.debug(f"Win32 MoveFileExW error: {e}")
        return False


def robust_move(
    src: Union[str, Path],
    dst: Union[str, Path],
    max_retries: int = 10,
    base_delay: float = 0.1,
    max_delay: float = 2.0,
) -> Path:
    """
    Atomically move or replace a file with exponential backoff and jitter for Windows.
    Handles WinError 32 (Sharing Violation) and WinError 5 (Access Denied).
    Falls back to Win32 MoveFileExW and copy+delete.
    """
    src_path = Path(src).resolve()
    dst_path = Path(dst).resolve()

    if not src_path.exists():
        raise FileNotFoundError(f"Source file not found: {src_path}")

    # Ensure parent destination directory exists
    dst_path.parent.mkdir(parents=True, exist_ok=True)

    for attempt in range(max_retries):
        try:
            os.replace(src_path, dst_path)
            return dst_path
        except OSError as e:
            winerror = getattr(e, "winerror", None)
            # EXDEV: Cross-filesystem move
            if getattr(e, "errno", None) == 18 or winerror == 17:
                shutil.move(src_path, dst_path)
                return dst_path

            if winerror in (5, 32) or isinstance(e, PermissionError):
                gc.collect()
                delay = min(max_delay, base_delay * (1.5 ** attempt) + random.uniform(0.01, 0.08))
                time.sleep(delay)
            else:
                raise

    # Fallback 1: Windows Kernel32 MoveFileExW
    if os.name == "nt" and _win32_move_file(str(src_path), str(dst_path)):
        return dst_path

    # Fallback 2: Copy + Delete with retry
    logger.warning(f"Direct atomic replace failed for {src_path.name}; using copy-replace fallback.")
    shutil.copy2(src_path, dst_path)
    try:
        os.remove(src_path)
    except Exception:
        pass

    return dst_path


def finalize_job_file(
    workspace_dir: Union[str, Path],
    final_download_path: Union[str, Path],
    expected_title: Optional[str] = None,
    expected_ext: Optional[str] = None,
    force: bool = False,
    expected_filename: Optional[str] = None,
) -> Path:
    """
    Locate the finished media file in the temporary workspace, sanitize its filename,
    atomically move it to the final download directory, and remove the workspace.

    Candidate selection algorithm:
    1. Filter out incomplete / lock files (.part, .ytdl, .crop.tmp, .aria2, .tmp, .temp).
    2. Filter out non-media files (.jpg, .png, .json, .vtt) unless explicitly requested via expected_ext.
    3. Multi-tier scoring ranking candidates by expected_filename, expected_title, expected_ext,
       recency (st_mtime to discard stale leftover files), and file size.
    """
    workspace = Path(workspace_dir)
    if not workspace.exists():
        raise FileNotFoundError(f"Workspace directory does not exist: {workspace}")

    # Exclude active download parts, temp fragments, and cache markers
    raw_files = [
        f for f in workspace.iterdir()
        if f.is_file() and not f.name.endswith((".part", ".ytdl", ".crop.tmp", ".aria2", ".tmp", ".temp"))
    ]

    if not raw_files:
        raise FileNotFoundError(f"No completed media file found in workspace: {workspace}")

    norm_expected_ext = expected_ext.lower().lstrip(".") if expected_ext else None

    # Filter out auxiliary non-media files unless that extension was explicitly requested
    media_candidates = [
        f for f in raw_files
        if (norm_expected_ext and f.suffix.lower().lstrip(".") == norm_expected_ext)
        or f.suffix.lower() not in NON_MEDIA_EXTENSIONS
    ]
    candidates = media_candidates if media_candidates else raw_files

    def _candidate_rank(f: Path) -> tuple:
        stat_info = f.stat()
        score = 0
        fname_lower = f.name.lower()
        fstem_lower = f.stem.lower()

        # Tier 1: Expected exact or base filename match
        if expected_filename:
            exp_fname_lower = expected_filename.lower()
            if fname_lower == exp_fname_lower:
                score += 1000
            elif Path(expected_filename).stem.lower() in fstem_lower:
                score += 500

        # Tier 2: Expected title match (full or substring match against video title)
        if expected_title:
            clean_exp_title = sanitize_filename(expected_title).lower()
            if fstem_lower == clean_exp_title:
                score += 500
            elif clean_exp_title in fstem_lower:
                score += 300
            elif any(part in fstem_lower for part in clean_exp_title.split() if len(part) > 2):
                score += 100

        # Tier 3: Expected extension match
        if norm_expected_ext:
            if f.suffix.lower().lstrip(".") == norm_expected_ext:
                score += 150
            else:
                score -= 50

        # Tier 4: Non-media auxiliary file penalty
        if f.suffix.lower() in NON_MEDIA_EXTENSIONS and (not norm_expected_ext or f.suffix.lower().lstrip(".") != norm_expected_ext):
            score -= 500

        # Rank key: (match_score, recency_mtime, file_size)
        return (score, stat_info.st_mtime, stat_info.st_size)

    media_file = max(candidates, key=_candidate_rank)

    # Determine sanitized target filename
    ext = media_file.suffix
    if expected_filename:
        target_name = sanitize_filename(expected_filename)
        if not Path(target_name).suffix and ext:
            target_name = f"{target_name}{ext}"
    elif expected_title:
        base_title = sanitize_filename(expected_title)
        target_name = f"{base_title}{ext}"
    else:
        target_name = sanitize_filename(media_file.name)

    dest_path = Path(final_download_path) / target_name

    # Handle file collisions if force is False
    if dest_path.exists() and not force:
        base = dest_path.stem
        dest_ext = dest_path.suffix
        counter = 1
        while dest_path.exists():
            dest_path = Path(final_download_path) / f"{base} ({counter}){dest_ext}"
            counter += 1

    # Atomic move
    final_file = robust_move(media_file, dest_path)

    # Clean up workspace
    robust_rmtree(workspace)

    return final_file
