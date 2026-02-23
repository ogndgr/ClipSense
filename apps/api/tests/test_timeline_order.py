from __future__ import annotations

import json
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import settings
from app.db import db, init_db, utc_now_iso
from app.main import app


def _seed_project_with_candidates(tmp_path: Path, asset_fps: float = 60.0) -> tuple[str, list[str]]:
    settings.storage_dir = tmp_path / "data"
    init_db()

    project_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    asset_id = str(uuid.uuid4())
    now = utc_now_iso()

    with db() as conn:
        conn.execute(
            "INSERT INTO projects (id, name, purpose, created_at) VALUES (?, ?, ?, ?)",
            (project_id, "Timeline Test", "vlog_editing", now),
        )
        conn.execute(
            """
            INSERT INTO assets (id, project_id, filename, mime_type, path, duration_sec, fps, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (asset_id, project_id, "source.mp4", "video/mp4", str(tmp_path / "source.mp4"), 120.0, asset_fps, now),
        )
        conn.execute(
            """
            INSERT INTO analysis_jobs (
              id, project_id, profile, status, progress, error_message,
              started_at, finished_at, created_at, updated_at, scope_asset_ids
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (job_id, project_id, "main_vlog", "completed", 1.0, None, now, now, now, now, "[]"),
        )

    accepted_ids: list[str] = []
    for rank in range(1, 4):
        candidate_id = str(uuid.uuid4())
        accepted_ids.append(candidate_id)
        with db() as conn:
            conn.execute(
                """
                INSERT INTO candidates (
                    id, job_id, project_id, asset_id, start_ms, end_ms, score,
                    reasons, quality_flags, audio_metrics, score_breakdown, tags,
                    hard_reject_reason, transcript_snippet, content_summary,
                    review_status, rank_index, timeline_order, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate_id,
                    job_id,
                    project_id,
                    asset_id,
                    rank * 1000,
                    rank * 1000 + 8000,
                    0.8 - (rank * 0.05),
                    json.dumps(["test_reason"]),
                    json.dumps({"blur": 0.1, "shake": 0.1, "noise": 0.1}),
                    json.dumps(
                        {
                            "rms_db": -20.0,
                            "peak_db": -3.0,
                            "clipping_ratio": 0.0,
                            "silence_ratio": 0.1,
                            "voice_activity": 0.8,
                            "clarity": 0.8,
                        }
                    ),
                    json.dumps(
                        {
                            "content": 0.8,
                            "audio": 0.8,
                            "visual": 0.8,
                            "editability": 0.8,
                            "style_boost": 0.0,
                            "total": 0.8,
                        }
                    ),
                    json.dumps(["candidate"]),
                    None,
                    "test transcript",
                    "test summary",
                    "accepted",
                    rank,
                    rank,
                    now,
                ),
            )

    return project_id, accepted_ids


def test_update_timeline_order_and_export_sequence(tmp_path: Path) -> None:
    project_id, accepted_ids = _seed_project_with_candidates(tmp_path)
    requested_order = [accepted_ids[2], accepted_ids[0], accepted_ids[1]]

    with TestClient(app) as client:
        update_response = client.patch(
            f"/v1/projects/{project_id}/timeline-order",
            json={"candidate_ids": requested_order},
        )
        assert update_response.status_code == 200
        assert update_response.json()["updated_count"] == 3

        export_response = client.post(
            f"/v1/projects/{project_id}/exports",
            json={"format": "json", "only_accepted": True},
        )
        assert export_response.status_code == 200
        export_path = Path(export_response.json()["path"])
        export_payload = json.loads(export_path.read_text(encoding="utf-8"))
        segment_ids = [segment["id"] for segment in export_payload["segments"]]
        assert segment_ids == requested_order


def test_update_timeline_order_allows_partial_reorder(tmp_path: Path) -> None:
    project_id, accepted_ids = _seed_project_with_candidates(tmp_path)
    requested_order = [accepted_ids[1], accepted_ids[0]]

    with TestClient(app) as client:
        response = client.patch(
            f"/v1/projects/{project_id}/timeline-order",
            json={"candidate_ids": requested_order},
        )
        assert response.status_code == 200
        assert response.json()["updated_count"] == 3

        export_response = client.post(
            f"/v1/projects/{project_id}/exports",
            json={"format": "json", "only_accepted": True},
        )
        assert export_response.status_code == 200
        export_path = Path(export_response.json()["path"])
        export_payload = json.loads(export_path.read_text(encoding="utf-8"))
        segment_ids = [segment["id"] for segment in export_payload["segments"]]
        assert segment_ids == [accepted_ids[1], accepted_ids[0], accepted_ids[2]]


def test_fcpxml_export_uses_asset_fps(tmp_path: Path) -> None:
    project_id, _ = _seed_project_with_candidates(tmp_path, asset_fps=60.0)

    with TestClient(app) as client:
        export_response = client.post(
            f"/v1/projects/{project_id}/exports",
            json={"format": "fcpxml", "only_accepted": True},
        )
        assert export_response.status_code == 200
        export_path = Path(export_response.json()["path"])
        xml = export_path.read_text(encoding="utf-8")
        assert 'frameDuration="1/60s"' in xml
