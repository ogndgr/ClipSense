from __future__ import annotations

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "ClipSense API"
    app_env: str = "development"
    app_port: int = 8000
    storage_dir: Path = Path(__file__).resolve().parents[1] / "data"
    max_upload_mb: int = 20480
    default_fps: int = 25

    google_api_key: str = ""
    gemini_model: str = "gemini-3-pro-preview"
    allow_cloud_ai: bool = True
    gemini_global_planner_enabled: bool = True
    gemini_max_segments: int = 12
    gemini_audio_excerpt_sec: int = 18
    gemini_transcript_chunk_sec: int = 480
    gemini_transcript_max_chunks: int = 24
    gemini_planner_max_beats: int = 360
    gemini_planner_max_signal_windows: int = 60
    gemini_planner_transcript_chars: int = 160000
    gemini_planner_timeout_ms: int = 180000
    gemini_planner_batch_enabled: bool = True
    gemini_planner_batch_poll_interval_sec: int = 8
    gemini_planner_batch_max_wait_sec: int = 0
    gemini_planner_batch_min_bytes: int = 8000000
    gemini_file_active_timeout_sec: int = 0
    gemini_chunk_fallback_enabled: bool = False
    gemini_local_fallback_enabled: bool = False
    gemini_planner_signal_windows_enabled: bool = False
    gemini_planner_chunk_enabled: bool = True
    gemini_planner_chunk_target_ms: int = 1_200_000
    gemini_planner_chunk_overlap_ms: int = 150_000
    gemini_planner_chunk_boundary_search_ms: int = 90_000
    analysis_segment_signal_enrichment_enabled: bool = False
    analysis_segment_probe_max_ms: int = 20000
    planner_boundary_padding_ms: int = 1400
    planner_keep_multiplier: float = 1.9
    gemini_timeout_ms: int = 25000
    fcpxml_path_map_from: str = "/app/data"
    fcpxml_path_map_to: str = ""
    fcpxml_path_map_from_2: str = ""
    fcpxml_path_map_to_2: str = ""
    fcpxml_path_map_from_3: str = ""
    fcpxml_path_map_to_3: str = ""
    host_media_map_from: str = ""
    host_media_map_to: str = ""
    host_media_map_from_2: str = ""
    host_media_map_to_2: str = ""

    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def upload_dir(self) -> Path:
        return self.storage_dir / "uploads"

    @property
    def export_dir(self) -> Path:
        return self.storage_dir / "exports"

    @property
    def tmp_dir(self) -> Path:
        return self.storage_dir / "tmp"

    @property
    def playback_dir(self) -> Path:
        return self.storage_dir / "playback"

    @property
    def db_path(self) -> Path:
        return self.storage_dir / "metadata.db"

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


settings = Settings()


def ensure_storage_paths() -> None:
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    settings.export_dir.mkdir(parents=True, exist_ok=True)
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    settings.playback_dir.mkdir(parents=True, exist_ok=True)
