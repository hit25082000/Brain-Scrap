from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from uuid import uuid4
from pydantic import BaseModel, Field

class SourceType(str, Enum):
    x_post = "x_post"
    x_thread = "x_thread"
    x_article = "x_article"
    youtube = "youtube"
    instagram = "instagram"
    web = "web"
    file = "file"

class JobStatus(str, Enum):
    queued = "queued"
    capturing = "capturing"
    scraping = "scraping"
    transcribing = "transcribing"
    formatting = "formatting"
    saving = "saving"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"

class DuplicatePolicy(str, Enum):
    rename = "rename"
    overwrite = "overwrite"
    skip = "skip"

class CaptureRequest(BaseModel):
    url: str
    trigger: str = "manual"
    note: str | None = None
    submission_id: str | None = None

class JobNoteRequest(BaseModel):
    note: str
    submission_id: str | None = None

PageMode = Literal['both', 'markdown', 'design', 'x_archive']

class PageRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4096)
    mode: PageMode = 'both'

class ScrapedSource(BaseModel):
    url: str
    canonical_url: str
    source_type: SourceType
    title: str
    author: str | None = None
    published_at: str | None = None
    text: str = ""
    raw_transcript: str | None = None
    media_urls: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    scraper_used: str = ""

class TranscriptResult(BaseModel):
    text: str
    language: str | None = None
    source: str = ""
    segments: list[dict[str, Any]] = Field(default_factory=list)
    provider_used: str = ""

class NoteDraft(BaseModel):
    category: str = ""
    title: str
    summary: str = ""
    key_insights: list[str] = Field(default_factory=list)
    detailed_notes_markdown: str = ""
    topics: list[tuple[str, list[str]]] = Field(default_factory=list)
    actionable_takeaways: list[str] = Field(default_factory=list)
    notable_quotes: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    related_concepts: list[str] = Field(default_factory=list)
    source_metadata: dict[str, Any] = Field(default_factory=dict)
    raw_content: str = ""
    formatted_by: str = ""
    decision_used: str = ""
    excerpted: bool = False
    user_note: str | None = None

class StorageReceipt(BaseModel):
    storage_id: str
    note_id: str
    path_or_uri: str
    deep_link: str | None = None
    duplicate_action: str
    saved_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class CaptureJob(BaseModel):
    confidence_label: str = ""
    signal_label: str = ""
    page_mode: PageMode | None = None
    page_warnings: list[str] = Field(default_factory=list)
    category: str = ""
    id: str = Field(default_factory=lambda: str(uuid4()))
    url: str
    canonical_url: str | None = None
    source_fingerprint: str | None = None
    trigger: str = "manual"
    trigger_key: str | None = None
    status: JobStatus = JobStatus.queued
    stage_message: str = ""
    source_type: SourceType | None = None
    scraper_used: str | None = None
    transcription_used: str | None = None
    formatted_by: str | None = None
    decision_used: str | None = None
    excerpted: bool = False
    user_note: str | None = None
    title: str | None = None
    storage_id: str | None = None
    saved_path: str | None = None
    deep_link: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    duration_ms: int | None = None
