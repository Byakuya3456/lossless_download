"""
models/history.py - Data models for history items and media metadata.
"""

from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field


class HistoryItem(BaseModel):
    video_id: str
    title: str
    url: str
    channel: Optional[str] = None
    duration: int = 0
    format: str = "mp3"
    file_path: Optional[str] = None
    file_size: int = 0
    downloaded_at: Optional[str] = None


class MediaMetadata(BaseModel):
    id: str
    url: str
    title: str
    description: Optional[str] = None
    duration: Optional[int] = None
    thumbnail: Optional[str] = None
    uploader: Optional[str] = None
    upload_date: Optional[str] = None
    view_count: Optional[int] = None
    is_live: bool = False
    formats: List[Dict[str, Any]] = Field(default_factory=list)
