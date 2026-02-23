from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


ReviewStatus = Literal["pending", "accepted", "rejected"]
JobStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
ExportFormat = Literal["json", "edl", "fcpxml"]
ProjectPurpose = Literal["vlog_editing", "live_stream_highlights", "movie_trailer_cut"]
AnalysisProfile = Literal[
    "main_vlog",
    "viral_vlog_shorts",
    "viral_stream_shorts",
    "trailer_cinematic",
    "trailer_dialogue",
]


class ProjectCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    purpose: ProjectPurpose


class ProjectResponse(BaseModel):
    id: str
    name: str
    purpose: ProjectPurpose
    created_at: datetime


class AssetResponse(BaseModel):
    id: str
    project_id: str
    filename: str
    mime_type: str
    duration_sec: float
    fps: float
    created_at: datetime


class AssetPathRegisterRequest(BaseModel):
    path: str = Field(min_length=1, max_length=2048)
    filename: str | None = Field(default=None, max_length=255)


class AssetPlaybackStatusResponse(BaseModel):
    asset_id: str
    status: Literal["ready", "processing", "failed"]
    mode: Literal["passthrough", "remux", "transcode"]
    source: Literal["master", "proxy"]
    playback_url: str
    error_message: str | None = None


class AnalysisJobCreateResponse(BaseModel):
    id: str
    project_id: str
    profile: AnalysisProfile
    status: JobStatus
    progress: float
    created_at: datetime


class AnalysisJobCreateRequest(BaseModel):
    asset_ids: list[str] | None = None
    profile: AnalysisProfile = "main_vlog"


class AnalysisJobResponse(BaseModel):
    id: str
    project_id: str
    profile: AnalysisProfile
    status: JobStatus
    progress: float
    error_message: str | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime
    updated_at: datetime


class CandidateQualityFlags(BaseModel):
    blur: float
    shake: float
    noise: float


class CandidateAudioMetrics(BaseModel):
    rms_db: float
    peak_db: float
    clipping_ratio: float
    silence_ratio: float
    voice_activity: float
    clarity: float


class CandidateScoreBreakdown(BaseModel):
    content: float
    audio: float
    visual: float
    editability: float
    style_boost: float
    total: float


class CandidateResponse(BaseModel):
    id: str
    job_id: str
    project_id: str
    asset_id: str
    start_ms: int
    end_ms: int
    score: float
    reasons: list[str]
    quality_flags: CandidateQualityFlags
    audio_metrics: CandidateAudioMetrics
    score_breakdown: CandidateScoreBreakdown
    tags: list[str]
    hard_reject_reason: str | None
    transcript_snippet: str
    content_summary: str
    review_status: ReviewStatus
    rank_index: int
    timeline_order: int | None
    created_at: datetime
    media_url: str
    asset_media_url: str


class CandidateListResponse(BaseModel):
    data: list[CandidateResponse]
    cursor: dict[str, str | None]
    has_more: bool


class CandidateReviewRequest(BaseModel):
    review_status: Literal["accepted", "rejected"]


class TimelineOrderUpdateRequest(BaseModel):
    candidate_ids: list[str]


class TimelineOrderUpdateResponse(BaseModel):
    project_id: str
    updated_count: int


class ExportCreateRequest(BaseModel):
    format: ExportFormat
    only_accepted: bool = True


class ExportResponse(BaseModel):
    id: str
    project_id: str
    format: ExportFormat
    path: str
    created_at: datetime


class ProblemDetails(BaseModel):
    type: str
    title: str
    status: int
    detail: str
    instance: str
