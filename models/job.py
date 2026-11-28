"""
models/job.py - Pydantic models for jobs and download requests.
"""

from enum import Enum
from typing import Optional, Dict, Any, List
from pydantic import BaseModel, Field


class JobStatus(str, Enum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    CONVERTING = "converting"
    PAUSED = "paused"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    ARCHIVED = "archived"


class MediaType(str, Enum):
    AUDIO = "audio"
    VIDEO = "video"


class JobModel(BaseModel):
    job_id: str
    url: str
    title: str = "Pending..."
    media_type: MediaType = MediaType.AUDIO
    format: str = "mp3"
    status: JobStatus = JobStatus.QUEUED
    progress: float = 0.0
    speed: str = "0.0 MB/s"
    eta: str = "00:00"
    error: Optional[str] = None
    proxy_id: Optional[str] = None
    retry_count: int = 0
    req_data: Optional[Dict[str, Any]] = None
    download_path: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

    def dict(self, *args, **kwargs) -> Dict[str, Any]:
        """Backward compatibility for Pydantic v1 dict() call."""
        return self.model_dump(*args, **kwargs)


class DownloadRequest(BaseModel):
    url: str
    media_type: str = "audio"
    codec: str = "mp3"
    bitrate: str = "320k"
    sample_rate: str = "44100"
    sample_format: str = "s16"
    embed_thumbnail: bool = True
    embed_metadata: bool = True
    force: bool = False
    proxy_id: Optional[str] = None
    video_quality: Optional[str] = "1080p"
    video_format: Optional[str] = "mp4"
    selected_ids: Optional[List[str]] = None

    def dict(self, *args, **kwargs) -> Dict[str, Any]:
        """Backward compatibility for Pydantic v1 dict() call."""
        return self.model_dump(*args, **kwargs)
