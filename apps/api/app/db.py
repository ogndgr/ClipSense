from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Iterator

from .config import settings


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _connect() -> sqlite3.Connection:
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column in existing:
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                purpose TEXT NOT NULL DEFAULT 'vlog_editing',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS assets (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                path TEXT NOT NULL,
                duration_sec REAL NOT NULL,
                fps REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS analysis_jobs (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                profile TEXT NOT NULL DEFAULT 'main_vlog',
                status TEXT NOT NULL,
                progress REAL NOT NULL,
                error_message TEXT,
                started_at TEXT,
                finished_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS candidates (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                start_ms INTEGER NOT NULL,
                end_ms INTEGER NOT NULL,
                score REAL NOT NULL,
                reasons TEXT NOT NULL,
                quality_flags TEXT NOT NULL,
                audio_metrics TEXT NOT NULL DEFAULT '{}',
                score_breakdown TEXT NOT NULL DEFAULT '{}',
                tags TEXT NOT NULL DEFAULT '[]',
                hard_reject_reason TEXT,
                transcript_snippet TEXT NOT NULL,
                content_summary TEXT NOT NULL DEFAULT '',
                review_status TEXT NOT NULL DEFAULT 'pending',
                rank_index INTEGER NOT NULL,
                timeline_order INTEGER,
                created_at TEXT NOT NULL,
                FOREIGN KEY(job_id) REFERENCES analysis_jobs(id) ON DELETE CASCADE,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
                FOREIGN KEY(asset_id) REFERENCES assets(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS exports (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                format TEXT NOT NULL,
                path TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_assets_project ON assets(project_id);
            CREATE INDEX IF NOT EXISTS idx_jobs_project ON analysis_jobs(project_id);
            CREATE INDEX IF NOT EXISTS idx_candidates_job ON candidates(job_id);
            CREATE INDEX IF NOT EXISTS idx_candidates_project ON candidates(project_id);
            CREATE INDEX IF NOT EXISTS idx_candidates_review ON candidates(review_status);
            """
        )

        _ensure_column(conn, "candidates", "audio_metrics", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(conn, "candidates", "score_breakdown", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(conn, "candidates", "tags", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "candidates", "hard_reject_reason", "TEXT")
        _ensure_column(conn, "candidates", "content_summary", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "projects", "purpose", "TEXT NOT NULL DEFAULT 'vlog_editing'")
        _ensure_column(conn, "analysis_jobs", "scope_asset_ids", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "analysis_jobs", "profile", "TEXT NOT NULL DEFAULT 'main_vlog'")
        _ensure_column(conn, "candidates", "timeline_order", "INTEGER")
        _ensure_column(conn, "assets", "fps", "REAL NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_candidates_timeline_order ON candidates(project_id, timeline_order)")


def mark_stale_jobs_as_failed() -> int:
    with db() as conn:
        now = utc_now_iso()
        cur = conn.execute(
            """
            UPDATE analysis_jobs
            SET status = 'failed',
                error_message = 'worker_restarted',
                finished_at = ?,
                updated_at = ?,
                progress = CASE WHEN progress < 1.0 THEN progress ELSE 0.99 END
            WHERE status IN ('queued', 'running')
            """,
            (now, now),
        )
        return cur.rowcount or 0


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def decode_json_field(row: dict[str, Any], field_name: str) -> dict[str, Any] | list[Any]:
    return json.loads(row[field_name])
