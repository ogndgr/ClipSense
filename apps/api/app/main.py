from __future__ import annotations

import json
import logging
import mimetypes
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from .config import ensure_storage_paths, settings
from .db import db, init_db, mark_stale_jobs_as_failed, utc_now_iso
from .schemas import (
    AnalysisJobCreateRequest,
    AnalysisJobCreateResponse,
    AnalysisJobResponse,
    AssetPathRegisterRequest,
    AssetPlaybackStatusResponse,
    AssetResponse,
    CandidateListResponse,
    CandidateReviewRequest,
    CandidateResponse,
    ExportCreateRequest,
    ExportResponse,
    ProjectCreateRequest,
    ProjectResponse,
    TimelineOrderUpdateRequest,
    TimelineOrderUpdateResponse,
)
from .services.analysis import run_analysis_job
from .services.exporters import build_edl_export, build_fcpxml_export, build_json_export
from .services.media import (
    ensure_asset_playback_proxy,
    inspect_media_profile,
    is_valid_web_playback_file,
    probe_duration_seconds,
    probe_fps,
    remux_clean_video,
)

app = FastAPI(title=settings.app_name)
executor = ThreadPoolExecutor(max_workers=2)
playback_executor = ThreadPoolExecutor(max_workers=1)
logger = logging.getLogger(__name__)
playback_state_lock = threading.Lock()
playback_state: dict[str, dict[str, str | None]] = {}

DEFAULT_AUDIO_METRICS = {
    "rms_db": -90.0,
    "peak_db": -90.0,
    "clipping_ratio": 0.0,
    "silence_ratio": 1.0,
    "voice_activity": 0.0,
    "clarity": 0.0,
}

DEFAULT_SCORE_BREAKDOWN = {
    "content": 0.0,
    "audio": 0.0,
    "visual": 0.0,
    "editability": 0.0,
    "style_boost": 0.0,
    "total": 0.0,
}
@app.on_event("startup")
def on_startup() -> None:
    ensure_storage_paths()
    init_db()
    mark_stale_jobs_as_failed()


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_methods=["*"],
    allow_headers=["*"],
)


def problem(status_code: int, title: str, detail: str, instance: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        media_type="application/problem+json",
        content={
            "type": f"https://httpstatuses.com/{status_code}",
            "title": title,
            "status": status_code,
            "detail": detail,
            "instance": instance,
        },
    )


def _require_project(project_id: str) -> dict:
    with db() as conn:
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Project not found")
        return dict(row)


def _fetch_asset(asset_id: str) -> dict:
    with db() as conn:
        row = conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        return dict(row)


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _is_path_within(path: Path, base_dir: Path) -> bool:
    try:
        path.resolve().relative_to(base_dir.resolve())
        return True
    except ValueError:
        return False


def _map_host_path_for_runtime(path: Path) -> Path | None:
    if not path.is_absolute():
        return None

    mappings = [
        (settings.host_media_map_from.strip(), settings.host_media_map_to.strip()),
        (settings.host_media_map_from_2.strip(), settings.host_media_map_to_2.strip()),
    ]

    normalized_path = str(path)
    for source_prefix, target_prefix in mappings:
        if not source_prefix or not target_prefix:
            continue
        normalized_source = source_prefix.rstrip("/")
        if normalized_path == normalized_source:
            suffix = ""
        elif normalized_path.startswith(f"{normalized_source}/"):
            suffix = normalized_path[len(normalized_source):]
        else:
            continue
        return Path(f"{target_prefix.rstrip('/')}{suffix}")

    return None


def _candidate_media_paths(path_value: str | None) -> list[Path]:
    if not path_value:
        return []

    raw = Path(str(path_value))
    candidates: list[Path] = []

    if raw.is_absolute():
        candidates.append(raw)
        mapped_runtime = _map_host_path_for_runtime(raw)
        if mapped_runtime is not None:
            candidates.append(mapped_runtime)
    else:
        candidates.append((settings.storage_dir.parent / raw).resolve())

    if raw.name:
        candidates.append((settings.upload_dir / raw.name).resolve())

    if raw.is_absolute() and "uploads" in raw.parts:
        upload_index = raw.parts.index("uploads")
        tail_parts = raw.parts[upload_index + 1 :]
        if tail_parts:
            candidates.append((settings.upload_dir / Path(*tail_parts)).resolve())

    deduped: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        deduped.append(candidate)
        seen.add(key)
    return deduped


def _resolve_stored_media_path(path_value: str | None) -> Path | None:
    candidates = _candidate_media_paths(path_value)
    if not candidates:
        return None
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def _sanitize_upload_filename(filename: str) -> str:
    name = Path(filename).name
    safe = re.sub(r'[^\w\s\-_\.\(\)\[\]]', '_', name, flags=re.UNICODE).strip()
    if not safe or safe in (".", ".."):
        safe = "upload"
    if len(safe.encode("utf-8")) > 200:
        ext = Path(safe).suffix
        safe = Path(safe).stem.encode("utf-8")[:180].decode("utf-8", errors="ignore") + ext
    return safe


def _cleanup_managed_asset_media(path_value: str | None) -> None:
    if not path_value:
        return

    raw = Path(str(path_value)).expanduser().resolve(strict=False)
    is_managed_upload = _is_path_within(raw, settings.upload_dir)
    is_legacy_container_upload = _is_path_within(raw, Path("/app/data/uploads"))
    if not is_managed_upload and not is_legacy_container_upload:
        return

    resolved = _resolve_stored_media_path(path_value)
    if resolved is None or not _is_path_within(resolved, settings.upload_dir):
        return
    _safe_unlink(resolved)

    # UUID subdirectory cleanup: uploads/{uuid}/{filename} → remove dir when empty
    parent = resolved.parent
    if parent != settings.upload_dir and _is_path_within(parent, settings.upload_dir):
        try:
            parent.rmdir()  # only succeeds if empty
        except OSError:
            pass


def _cleanup_managed_export_file(path_value: str | None) -> None:
    if not path_value:
        return
    resolved = Path(str(path_value)).expanduser().resolve(strict=False)
    if not _is_path_within(resolved, settings.export_dir):
        return
    _safe_unlink(resolved)


def _cleanup_candidate_asset_previews(candidate_ids: list[str], asset_ids: list[str]) -> None:
    candidate_preview_dir = settings.tmp_dir / "candidate-previews"
    asset_preview_dir = settings.tmp_dir / "asset-previews"

    for candidate_id in candidate_ids:
        _safe_unlink(candidate_preview_dir / f"{candidate_id}.mp4")
        _safe_unlink(candidate_preview_dir / f"{candidate_id}.lock")
        for path in candidate_preview_dir.glob(f"{candidate_id}*.mp4"):
            _safe_unlink(path)
        for path in candidate_preview_dir.glob(f"{candidate_id}*.lock"):
            _safe_unlink(path)

    for asset_id in asset_ids:
        _safe_unlink(asset_preview_dir / f"{asset_id}.mp4")
        _safe_unlink(asset_preview_dir / f"{asset_id}.lock")


def _cleanup_planner_audio(job_ids: list[str], asset_ids: list[str]) -> None:
    planner_dir = settings.tmp_dir / "planner-audio"
    if not planner_dir.exists():
        return

    if job_ids:
        for job_id in job_ids:
            for asset_id in asset_ids:
                for path in planner_dir.glob(f"{job_id}.{asset_id}.mp3"):
                    _safe_unlink(path)
        return

    for asset_id in asset_ids:
        for path in planner_dir.glob(f"*.{asset_id}.mp3"):
            _safe_unlink(path)


def _playback_proxy_path(asset_id: str) -> Path:
    return settings.playback_dir / f"{asset_id}.mp4"


def _set_playback_state(asset_id: str, status: str, mode: str, error_message: str | None = None) -> None:
    with playback_state_lock:
        playback_state[asset_id] = {
            "status": status,
            "mode": mode,
            "error_message": error_message,
            "updated_at": utc_now_iso(),
        }


def _get_playback_state(asset_id: str) -> dict[str, str | None]:
    with playback_state_lock:
        return dict(playback_state.get(asset_id, {}))


def _clear_playback_state(asset_id: str) -> None:
    with playback_state_lock:
        playback_state.pop(asset_id, None)


def _prepare_playback_proxy(asset_id: str, source_path: Path) -> None:
    mode_hint = "transcode"
    try:
        profile = inspect_media_profile(source_path)
        mode_hint = str(profile.get("strategy", "transcode"))
    except Exception:
        pass

    _set_playback_state(asset_id, "running", mode_hint)
    try:
        _, mode = ensure_asset_playback_proxy(source_path, _playback_proxy_path(asset_id))
        _set_playback_state(asset_id, "ready", mode)
    except Exception as exc:
        _set_playback_state(asset_id, "failed", mode_hint, str(exc)[:260])
        logger.exception("Playback proxy generation failed for asset %s", asset_id)


def _ensure_playback_proxy_enqueued(asset: dict) -> None:
    asset_id = str(asset.get("id", "")).strip()
    if not asset_id:
        return

    source_path = _resolve_stored_media_path(asset.get("path"))
    if source_path is None or not source_path.exists():
        _set_playback_state(asset_id, "failed", "transcode", "Asset source media is missing")
        return

    try:
        profile = inspect_media_profile(source_path)
    except Exception as exc:
        _set_playback_state(asset_id, "failed", "transcode", str(exc)[:260])
        return

    mode = str(profile.get("strategy", "transcode"))
    if mode == "passthrough":
        _set_playback_state(asset_id, "ready", mode)
        return

    proxy_path = _playback_proxy_path(asset_id)
    if proxy_path.exists() and is_valid_web_playback_file(proxy_path):
        try:
            if proxy_path.stat().st_mtime >= source_path.stat().st_mtime:
                _set_playback_state(asset_id, "ready", mode)
                return
        except OSError:
            pass

    with playback_state_lock:
        current = playback_state.get(asset_id, {})
        if current.get("status") in {"queued", "running"}:
            return
        playback_state[asset_id] = {
            "status": "queued",
            "mode": mode,
            "error_message": None,
            "updated_at": utc_now_iso(),
        }

    playback_executor.submit(_prepare_playback_proxy, asset_id, source_path)


def _cleanup_playback_proxies(asset_ids: list[str]) -> None:
    for asset_id in asset_ids:
        proxy_path = _playback_proxy_path(asset_id)
        _safe_unlink(proxy_path)
        _safe_unlink(proxy_path.with_suffix(".lock"))
        _clear_playback_state(asset_id)


def _asset_playback_status_payload(asset: dict, base_url: str, trigger_prepare: bool = True) -> dict:
    asset_id = str(asset["id"])
    playback_url = f"{base_url}/v1/assets/{asset_id}/media"
    source_path = _resolve_stored_media_path(asset.get("path"))
    if source_path is None or not source_path.exists():
        return {
            "asset_id": asset_id,
            "status": "failed",
            "mode": "transcode",
            "source": "proxy",
            "playback_url": playback_url,
            "error_message": "Asset source media is missing",
        }

    try:
        profile = inspect_media_profile(source_path)
    except Exception as exc:
        return {
            "asset_id": asset_id,
            "status": "failed",
            "mode": "transcode",
            "source": "proxy",
            "playback_url": playback_url,
            "error_message": str(exc)[:260],
        }

    mode = str(profile.get("strategy", "transcode"))
    if mode == "passthrough":
        _set_playback_state(asset_id, "ready", mode)
        return {
            "asset_id": asset_id,
            "status": "ready",
            "mode": mode,
            "source": "master",
            "playback_url": playback_url,
            "error_message": None,
        }

    proxy_path = _playback_proxy_path(asset_id)
    if proxy_path.exists() and is_valid_web_playback_file(proxy_path):
        try:
            if proxy_path.stat().st_mtime >= source_path.stat().st_mtime:
                _set_playback_state(asset_id, "ready", mode)
                return {
                    "asset_id": asset_id,
                    "status": "ready",
                    "mode": mode,
                    "source": "proxy",
                    "playback_url": playback_url,
                    "error_message": None,
                }
        except OSError:
            pass

    state = _get_playback_state(asset_id)
    status = str(state.get("status") or "")
    error_message = state.get("error_message")

    if status not in {"queued", "running", "failed"} and trigger_prepare:
        _ensure_playback_proxy_enqueued(asset)
        state = _get_playback_state(asset_id)
        status = str(state.get("status") or "")
        error_message = state.get("error_message")

    if status == "failed":
        return {
            "asset_id": asset_id,
            "status": "failed",
            "mode": mode,
            "source": "proxy",
            "playback_url": playback_url,
            "error_message": error_message or "Playback proxy generation failed",
        }

    return {
        "asset_id": asset_id,
        "status": "processing",
        "mode": mode,
        "source": "proxy",
        "playback_url": playback_url,
        "error_message": None,
    }


def _cursor_to_offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        value = int(cursor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc
    return max(0, value)


def _decode_candidate_payload(payload: dict, base_url: str) -> dict:
    payload["reasons"] = json.loads(payload["reasons"])
    payload["quality_flags"] = json.loads(payload["quality_flags"])
    payload["audio_metrics"] = {**DEFAULT_AUDIO_METRICS, **json.loads(payload.get("audio_metrics", "{}"))}
    payload["score_breakdown"] = {
        **DEFAULT_SCORE_BREAKDOWN,
        **json.loads(payload.get("score_breakdown", "{}")),
    }
    payload["tags"] = json.loads(payload.get("tags", "[]"))
    asset_media_url = f"{base_url}/v1/assets/{payload['asset_id']}/media"
    payload["asset_media_url"] = asset_media_url
    # Viewer consumes asset media endpoint; endpoint decides master passthrough vs playback proxy.
    payload["media_url"] = asset_media_url
    return payload



def _map_fcpxml_asset_path(path_value: str | None) -> str | None:
    if not path_value:
        return path_value

    raw = Path(str(path_value)).expanduser()
    if raw.is_absolute():
        normalized_value = str(raw)
    else:
        normalized_value = str((settings.storage_dir.parent / raw).resolve())

    mappings = [
        (settings.fcpxml_path_map_from.strip(), settings.fcpxml_path_map_to.strip()),
        (settings.fcpxml_path_map_from_2.strip(), settings.fcpxml_path_map_to_2.strip()),
        (settings.fcpxml_path_map_from_3.strip(), settings.fcpxml_path_map_to_3.strip()),
    ]
    for source_prefix, target_prefix in mappings:
        if not source_prefix or not target_prefix:
            continue
        if normalized_value.startswith(source_prefix):
            suffix = normalized_value[len(source_prefix):]
            return f"{target_prefix.rstrip('/')}{suffix}"

    return normalized_value


def _normalize_export_fps(raw_fps: float | int | None) -> int | None:
    if raw_fps is None:
        return None
    try:
        value = float(raw_fps)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None

    canonical = [24, 25, 30, 50, 60, 120]
    if 23.7 <= value <= 24.3:
        return 24
    if 29.7 <= value <= 30.3:
        return 30
    if 59.7 <= value <= 60.3:
        return 60
    nearest = min(canonical, key=lambda item: abs(item - value))
    if abs(nearest - value) <= 1.0:
        return nearest
    return max(1, int(round(value)))


def _resolve_export_fps(candidates: list[dict], fallback_fps: int) -> int:
    weighted: dict[int, int] = {}
    for candidate in candidates:
        fps = _normalize_export_fps(candidate.get("asset_fps"))
        if fps is None:
            continue
        duration_ms = max(1, int(candidate.get("end_ms", 0)) - int(candidate.get("start_ms", 0)))
        weighted[fps] = weighted.get(fps, 0) + duration_ms

    if not weighted:
        return fallback_fps

    return max(weighted.items(), key=lambda item: (item[1], item[0]))[0]


def _hydrate_missing_asset_fps(candidates: list[dict]) -> None:
    updates: dict[str, float] = {}
    for candidate in candidates:
        normalized = _normalize_export_fps(candidate.get("asset_fps"))
        if normalized is not None:
            continue

        asset_path = candidate.get("asset_path_runtime") or candidate.get("asset_path")
        asset_id = str(candidate.get("asset_id") or "").strip()
        if not asset_path or not asset_id:
            continue

        resolved = _resolve_stored_media_path(str(asset_path))
        if resolved is None:
            continue
        path = resolved
        if not path.exists():
            continue

        try:
            probed = probe_fps(path)
        except Exception:
            continue
        normalized = _normalize_export_fps(probed)
        if normalized is None:
            continue

        candidate["asset_fps"] = float(normalized)
        updates[asset_id] = float(normalized)

    if not updates:
        return

    with db() as conn:
        for asset_id, fps in updates.items():
            conn.execute("UPDATE assets SET fps = ? WHERE id = ?", (fps, asset_id))


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/projects", response_model=ProjectResponse)
def create_project(payload: ProjectCreateRequest) -> dict:
    project_id = str(uuid.uuid4())
    now = utc_now_iso()
    with db() as conn:
        conn.execute(
            "INSERT INTO projects (id, name, purpose, created_at) VALUES (?, ?, ?, ?)",
            (project_id, payload.name.strip(), payload.purpose, now),
        )

    with db() as conn:
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    return dict(row)


@app.get("/v1/projects", response_model=list[ProjectResponse])
def list_projects() -> list[dict]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM projects ORDER BY created_at DESC").fetchall()
    return [dict(row) for row in rows]


@app.get("/v1/projects/{project_id}")
def project_detail(project_id: str) -> dict:
    project = _require_project(project_id)
    with db() as conn:
        asset_count = conn.execute("SELECT COUNT(*) AS c FROM assets WHERE project_id = ?", (project_id,)).fetchone()["c"]
        candidate_count = conn.execute(
            "SELECT COUNT(*) AS c FROM candidates WHERE project_id = ?", (project_id,)
        ).fetchone()["c"]
        accepted_count = conn.execute(
            "SELECT COUNT(*) AS c FROM candidates WHERE project_id = ? AND review_status = 'accepted'",
            (project_id,),
        ).fetchone()["c"]

    return {
        "project": project,
        "stats": {
            "assetCount": asset_count,
            "candidateCount": candidate_count,
            "acceptedCount": accepted_count,
        },
    }


@app.post("/v1/projects/{project_id}/assets", response_model=AssetResponse)
async def upload_asset(project_id: str, file: UploadFile = File(...)) -> dict | JSONResponse:
    try:
        _require_project(project_id)
    except HTTPException:
        return problem(404, "Project Not Found", "Project not found", f"/v1/projects/{project_id}/assets")

    content_type = file.content_type or ""
    if not content_type.startswith("video/"):
        return problem(400, "Invalid Upload", "Only video files are accepted", f"/v1/projects/{project_id}/assets")

    extension = Path(file.filename or "upload.mp4").suffix or mimetypes.guess_extension(content_type) or ".mp4"
    safe_filename = _sanitize_upload_filename(file.filename or f"upload{extension}")
    asset_id = str(uuid.uuid4())
    asset_dir = settings.upload_dir / asset_id
    asset_dir.mkdir(parents=True, exist_ok=True)
    target_path = asset_dir / safe_filename

    size = 0
    with target_path.open("wb") as output:
        while True:
            chunk = await file.read(2 * 1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > settings.max_upload_bytes:
                output.close()
                target_path.unlink(missing_ok=True)
                return problem(
                    413,
                    "Payload Too Large",
                    f"File exceeds max upload size of {settings.max_upload_mb} MB",
                    f"/v1/projects/{project_id}/assets",
                )
            output.write(chunk)

    remux_clean_video(target_path)

    try:
        duration = probe_duration_seconds(target_path)
        fps = probe_fps(target_path)
    except Exception:
        target_path.unlink(missing_ok=True)
        return problem(400, "Media Probe Failed", "Could not read video metadata", f"/v1/projects/{project_id}/assets")

    now = utc_now_iso()
    with db() as conn:
        conn.execute(
            """
            INSERT INTO assets (id, project_id, filename, mime_type, path, duration_sec, fps, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (asset_id, project_id, file.filename or f"asset{extension}", content_type, str(target_path), duration, fps, now),
        )
        row = conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()

    payload = dict(row)
    _ensure_playback_proxy_enqueued(payload)
    return payload


@app.post("/v1/projects/{project_id}/assets/path", response_model=AssetResponse)
def register_asset_path(project_id: str, payload: AssetPathRegisterRequest) -> dict | JSONResponse:
    try:
        _require_project(project_id)
    except HTTPException:
        return problem(404, "Project Not Found", "Project not found", f"/v1/projects/{project_id}/assets/path")

    raw_path = payload.path.strip()
    if not raw_path:
        return problem(400, "Invalid Path", "Asset path is required", f"/v1/projects/{project_id}/assets/path")

    source_path = Path(raw_path).expanduser()
    if not source_path.is_absolute():
        return problem(
            400,
            "Invalid Path",
            "Asset path must be absolute",
            f"/v1/projects/{project_id}/assets/path",
        )

    normalized_source_path = source_path.resolve(strict=False)
    runtime_path = _resolve_stored_media_path(str(normalized_source_path))
    if runtime_path is None or not runtime_path.exists():
        return problem(
            400,
            "Media Missing",
            "Source media path is not accessible from API runtime",
            f"/v1/projects/{project_id}/assets/path",
        )

    try:
        duration = probe_duration_seconds(runtime_path)
        fps = probe_fps(runtime_path)
    except Exception:
        return problem(
            400,
            "Media Probe Failed",
            "Could not read source media metadata",
            f"/v1/projects/{project_id}/assets/path",
        )

    filename = (payload.filename or "").strip() or normalized_source_path.name
    guessed_mime = mimetypes.guess_type(filename)[0] or mimetypes.guess_type(normalized_source_path.name)[0] or ""
    mime_type = guessed_mime if guessed_mime.startswith("video/") else "video/mp4"

    with db() as conn:
        existing = conn.execute(
            "SELECT * FROM assets WHERE project_id = ? AND path = ? ORDER BY created_at DESC LIMIT 1",
            (project_id, str(normalized_source_path)),
        ).fetchone()
        if existing is not None:
            payload_row = dict(existing)
            _ensure_playback_proxy_enqueued(payload_row)
            return payload_row

        asset_id = str(uuid.uuid4())
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO assets (id, project_id, filename, mime_type, path, duration_sec, fps, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asset_id,
                project_id,
                filename,
                mime_type,
                str(normalized_source_path),
                duration,
                fps,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()

    payload_row = dict(row)
    _ensure_playback_proxy_enqueued(payload_row)
    return payload_row


@app.get("/v1/projects/{project_id}/assets", response_model=list[AssetResponse])
def list_assets(project_id: str) -> list[dict] | JSONResponse:
    try:
        _require_project(project_id)
    except HTTPException:
        return problem(404, "Project Not Found", "Project not found", f"/v1/projects/{project_id}/assets")

    with db() as conn:
        rows = conn.execute("SELECT * FROM assets WHERE project_id = ? ORDER BY created_at ASC", (project_id,)).fetchall()
    return [dict(row) for row in rows]


@app.delete("/v1/assets/{asset_id}", response_model=None, status_code=204)
def delete_asset(asset_id: str) -> Response | JSONResponse:
    with db() as conn:
        asset = conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
        if asset is None:
            return problem(404, "Asset Not Found", "Asset not found", f"/v1/assets/{asset_id}")
        asset_row = dict(asset)

        active_job_count = conn.execute(
            "SELECT COUNT(*) AS c FROM analysis_jobs WHERE project_id = ? AND status IN ('queued', 'running')",
            (asset_row["project_id"],),
        ).fetchone()["c"]
        if active_job_count > 0:
            return problem(
                409,
                "Analysis In Progress",
                "Cancel active analysis jobs before deleting assets",
                f"/v1/assets/{asset_id}",
            )

        candidate_rows = conn.execute("SELECT id FROM candidates WHERE asset_id = ?", (asset_id,)).fetchall()
        candidate_ids = [str(row["id"]) for row in candidate_rows]
        job_rows = conn.execute(
            "SELECT DISTINCT job_id FROM candidates WHERE asset_id = ?",
            (asset_id,),
        ).fetchall()
        job_ids = [str(row["job_id"]) for row in job_rows if row["job_id"]]

        conn.execute("DELETE FROM assets WHERE id = ?", (asset_id,))

    _cleanup_managed_asset_media(str(asset_row.get("path", "")))
    _cleanup_candidate_asset_previews(candidate_ids=candidate_ids, asset_ids=[asset_id])
    _cleanup_planner_audio(job_ids=job_ids, asset_ids=[asset_id])
    _cleanup_playback_proxies(asset_ids=[asset_id])
    return Response(status_code=204)


@app.delete("/v1/projects/{project_id}", response_model=None, status_code=204)
def delete_project(project_id: str) -> Response | JSONResponse:
    with db() as conn:
        project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if project is None:
            return problem(404, "Project Not Found", "Project not found", f"/v1/projects/{project_id}")

        active_job_count = conn.execute(
            "SELECT COUNT(*) AS c FROM analysis_jobs WHERE project_id = ? AND status IN ('queued', 'running')",
            (project_id,),
        ).fetchone()["c"]
        if active_job_count > 0:
            return problem(
                409,
                "Analysis In Progress",
                "Cancel active analysis jobs before deleting project",
                f"/v1/projects/{project_id}",
            )

        asset_rows = conn.execute("SELECT id, path FROM assets WHERE project_id = ?", (project_id,)).fetchall()
        export_rows = conn.execute("SELECT path FROM exports WHERE project_id = ?", (project_id,)).fetchall()
        candidate_rows = conn.execute("SELECT id FROM candidates WHERE project_id = ?", (project_id,)).fetchall()
        job_rows = conn.execute("SELECT id FROM analysis_jobs WHERE project_id = ?", (project_id,)).fetchall()

        asset_ids = [str(row["id"]) for row in asset_rows]
        asset_paths = [str(row["path"]) for row in asset_rows]
        export_paths = [Path(str(row["path"])) for row in export_rows]
        candidate_ids = [str(row["id"]) for row in candidate_rows]
        job_ids = [str(row["id"]) for row in job_rows]

        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))

    for raw_path in asset_paths:
        _cleanup_managed_asset_media(raw_path)
    for path in export_paths:
        _cleanup_managed_export_file(str(path))

    _cleanup_candidate_asset_previews(candidate_ids=candidate_ids, asset_ids=asset_ids)
    _cleanup_planner_audio(job_ids=job_ids, asset_ids=asset_ids)
    _cleanup_playback_proxies(asset_ids=asset_ids)
    return Response(status_code=204)


@app.post("/v1/projects/{project_id}/analysis-jobs", response_model=AnalysisJobCreateResponse)
def create_analysis_job(project_id: str, payload: AnalysisJobCreateRequest | None = None) -> dict | JSONResponse:
    try:
        _require_project(project_id)
    except HTTPException:
        return problem(404, "Project Not Found", "Project not found", f"/v1/projects/{project_id}/analysis-jobs")

    requested_asset_ids: list[str] = []
    if payload and payload.asset_ids:
        requested_asset_ids = list(dict.fromkeys([str(asset_id).strip() for asset_id in payload.asset_ids if str(asset_id).strip()]))
    requested_profile = payload.profile if payload else "main_vlog"

    if requested_asset_ids:
        placeholders = ",".join("?" for _ in requested_asset_ids)
        with db() as conn:
            rows = conn.execute(
                f"SELECT id FROM assets WHERE project_id = ? AND id IN ({placeholders})",
                (project_id, *requested_asset_ids),
            ).fetchall()
        found_ids = {row["id"] for row in rows}
        if len(found_ids) != len(requested_asset_ids):
            return problem(
                400,
                "Invalid Asset Selection",
                "One or more selected assets are not part of this project",
                f"/v1/projects/{project_id}/analysis-jobs",
            )

    with db() as conn:
        active_job = conn.execute(
            """
            SELECT id
            FROM analysis_jobs
            WHERE project_id = ? AND status IN ('queued', 'running')
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        if active_job is not None:
            return problem(
                409,
                "Analysis Already Running",
                "There is already an active analysis job for this project. Cancel it before starting a new one.",
                f"/v1/projects/{project_id}/analysis-jobs",
            )

        if requested_asset_ids:
            asset_count = len(requested_asset_ids)
        else:
            asset_count = conn.execute("SELECT COUNT(*) AS c FROM assets WHERE project_id = ?", (project_id,)).fetchone()["c"]
    if asset_count == 0:
        return problem(
            400,
            "No Assets",
            "Upload at least one video before starting analysis",
            f"/v1/projects/{project_id}/analysis-jobs",
        )

    job_id = str(uuid.uuid4())
    now = utc_now_iso()
    with db() as conn:
        conn.execute(
            """
            INSERT INTO analysis_jobs (
                id, project_id, profile, status, progress, error_message,
                started_at, finished_at, created_at, updated_at, scope_asset_ids
            )
            VALUES (?, ?, ?, 'queued', 0.0, NULL, NULL, NULL, ?, ?, ?)
            """,
            (job_id, project_id, requested_profile, now, now, json.dumps(requested_asset_ids, ensure_ascii=False)),
        )
        row = conn.execute("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,)).fetchone()

    executor.submit(run_analysis_job, job_id)
    return dict(row)


@app.get("/v1/projects/{project_id}/analysis-jobs", response_model=list[AnalysisJobResponse])
def list_analysis_jobs(project_id: str) -> list[dict] | JSONResponse:
    try:
        _require_project(project_id)
    except HTTPException:
        return problem(404, "Project Not Found", "Project not found", f"/v1/projects/{project_id}/analysis-jobs")

    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM analysis_jobs WHERE project_id = ? ORDER BY created_at DESC", (project_id,)
        ).fetchall()
    return [dict(row) for row in rows]


@app.get("/v1/analysis-jobs/{job_id}", response_model=AnalysisJobResponse)
def get_analysis_job(job_id: str) -> dict | JSONResponse:
    with db() as conn:
        row = conn.execute("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return problem(404, "Job Not Found", "Analysis job not found", f"/v1/analysis-jobs/{job_id}")
    return dict(row)


@app.post("/v1/analysis-jobs/{job_id}/cancel", response_model=AnalysisJobResponse)
def cancel_analysis_job(job_id: str) -> dict | JSONResponse:
    with db() as conn:
        row = conn.execute("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return problem(404, "Job Not Found", "Analysis job not found", f"/v1/analysis-jobs/{job_id}/cancel")

        status = row["status"]
        if status in ("completed", "failed", "cancelled"):
            return dict(row)

        now = utc_now_iso()
        conn.execute(
            """
            UPDATE analysis_jobs
            SET status = 'cancelled',
                error_message = 'cancelled_by_user',
                finished_at = ?,
                updated_at = ?
            WHERE id = ? AND status IN ('queued', 'running')
            """,
            (now, now, job_id),
        )
        updated = conn.execute("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,)).fetchone()

    return dict(updated)


@app.delete("/v1/analysis-jobs/{job_id}", response_model=None, status_code=204)
def delete_analysis_job(job_id: str) -> Response | JSONResponse:
    with db() as conn:
        row = conn.execute("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return problem(404, "Job Not Found", "Analysis job not found", f"/v1/analysis-jobs/{job_id}")

        now = utc_now_iso()
        conn.execute(
            """
            UPDATE analysis_jobs
            SET status = 'cancelled',
                error_message = COALESCE(error_message, 'deleted_by_user'),
                finished_at = COALESCE(finished_at, ?),
                updated_at = ?
            WHERE id = ? AND status IN ('queued', 'running')
            """,
            (now, now, job_id),
        )
        conn.execute("DELETE FROM analysis_jobs WHERE id = ?", (job_id,))

    return Response(status_code=204)


@app.get("/v1/analysis-jobs/{job_id}/candidates", response_model=CandidateListResponse)
def list_candidates(request: Request, job_id: str, cursor: str | None = None, limit: int = 20) -> dict | JSONResponse:
    offset = _cursor_to_offset(cursor)
    safe_limit = max(1, min(100, limit))

    with db() as conn:
        job = conn.execute("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None:
            return problem(404, "Job Not Found", "Analysis job not found", f"/v1/analysis-jobs/{job_id}/candidates")

        rows = conn.execute(
            """
            SELECT c.*, a.filename AS asset_filename
            FROM candidates c
            JOIN assets a ON a.id = c.asset_id
            WHERE c.job_id = ?
            ORDER BY c.rank_index ASC
            LIMIT ? OFFSET ?
            """,
            (job_id, safe_limit + 1, offset),
        ).fetchall()

    has_more = len(rows) > safe_limit
    current = rows[:safe_limit]
    next_cursor = str(offset + safe_limit) if has_more else None

    base_url = str(request.base_url).rstrip("/")
    data: list[dict] = []
    for row in current:
        data.append(_decode_candidate_payload(dict(row), base_url))

    return {
        "data": data,
        "cursor": {"next": next_cursor},
        "has_more": has_more,
    }


@app.patch("/v1/candidates/{candidate_id}/review", response_model=CandidateResponse)
def review_candidate(request: Request, candidate_id: str, payload: CandidateReviewRequest) -> dict | JSONResponse:
    with db() as conn:
        row = conn.execute("SELECT * FROM candidates WHERE id = ?", (candidate_id,)).fetchone()
        if row is None:
            return problem(404, "Candidate Not Found", "Candidate not found", f"/v1/candidates/{candidate_id}")

        conn.execute(
            "UPDATE candidates SET review_status = ? WHERE id = ?",
            (payload.review_status, candidate_id),
        )
        updated = conn.execute(
            "SELECT c.*, a.filename AS asset_filename FROM candidates c JOIN assets a ON a.id = c.asset_id WHERE c.id = ?",
            (candidate_id,),
        ).fetchone()

    return _decode_candidate_payload(dict(updated), str(request.base_url).rstrip("/"))


@app.patch("/v1/projects/{project_id}/timeline-order", response_model=TimelineOrderUpdateResponse)
def update_timeline_order(project_id: str, payload: TimelineOrderUpdateRequest) -> dict | JSONResponse:
    try:
        _require_project(project_id)
    except HTTPException:
        return problem(404, "Project Not Found", "Project not found", f"/v1/projects/{project_id}/timeline-order")

    candidate_ids = [str(candidate_id).strip() for candidate_id in payload.candidate_ids if str(candidate_id).strip()]
    deduped_ids = list(dict.fromkeys(candidate_ids))
    if not deduped_ids:
        return problem(
            400,
            "Invalid Order Payload",
            "candidate_ids must include at least one accepted candidate id",
            f"/v1/projects/{project_id}/timeline-order",
        )
    if len(candidate_ids) != len(deduped_ids):
        return problem(
            400,
            "Duplicate Candidate IDs",
            "candidate_ids must not include duplicate ids",
            f"/v1/projects/{project_id}/timeline-order",
        )

    placeholders = ",".join("?" for _ in deduped_ids)
    with db() as conn:
        accepted_rows = conn.execute(
            """
            SELECT id, timeline_order, rank_index
            FROM candidates
            WHERE project_id = ? AND review_status = 'accepted'
            ORDER BY
                CASE WHEN timeline_order IS NULL THEN 1 ELSE 0 END ASC,
                timeline_order ASC,
                rank_index ASC
            """,
            (project_id,),
        ).fetchall()
        accepted_sequence = [row["id"] for row in accepted_rows]
        accepted_ids = set(accepted_sequence)
        if not accepted_sequence:
            return problem(
                400,
                "No Accepted Candidates",
                "There are no accepted candidates to reorder",
                f"/v1/projects/{project_id}/timeline-order",
            )

        rows = conn.execute(
            f"SELECT id, review_status FROM candidates WHERE project_id = ? AND id IN ({placeholders})",
            (project_id, *deduped_ids),
        ).fetchall()
        if len(rows) != len(deduped_ids):
            return problem(
                400,
                "Candidate Mismatch",
                "One or more candidates do not belong to this project",
                f"/v1/projects/{project_id}/timeline-order",
            )
        if any(row["review_status"] != "accepted" for row in rows):
            return problem(
                400,
                "Invalid Candidate Scope",
                "Only accepted candidates can be reordered in timeline",
                f"/v1/projects/{project_id}/timeline-order",
            )

        if not set(deduped_ids).issubset(accepted_ids):
            return problem(
                400,
                "Invalid Candidate Scope",
                "Only accepted candidates can be reordered in timeline",
                f"/v1/projects/{project_id}/timeline-order",
            )

        remaining_ids = [candidate_id for candidate_id in accepted_sequence if candidate_id not in set(deduped_ids)]
        final_order = [*deduped_ids, *remaining_ids]

        for order_index, candidate_id in enumerate(final_order, start=1):
            conn.execute(
                "UPDATE candidates SET timeline_order = ? WHERE id = ? AND project_id = ?",
                (order_index, candidate_id, project_id),
            )

    return {"project_id": project_id, "updated_count": len(final_order)}


@app.api_route("/v1/candidates/{candidate_id}/media", methods=["GET", "HEAD"], response_model=None)
def stream_candidate_media(candidate_id: str) -> Response:
    with db() as conn:
        row = conn.execute(
            """
            SELECT c.id, c.asset_id, c.start_ms, c.end_ms, a.path, a.filename, a.mime_type
            FROM candidates c
            JOIN assets a ON a.id = c.asset_id
            WHERE c.id = ?
            """,
            (candidate_id,),
        ).fetchone()
    if row is None:
        return problem(404, "Candidate Not Found", "Candidate not found", f"/v1/candidates/{candidate_id}/media")

    payload = dict(row)
    media_path = _resolve_stored_media_path(payload.get("path"))
    if media_path is None or not media_path.exists():
        return problem(404, "Media Missing", "Candidate source media is missing", f"/v1/candidates/{candidate_id}/media")

    return FileResponse(
        path=media_path,
        media_type=payload["mime_type"],
        filename=payload["filename"],
        content_disposition_type="inline",
        headers={
            "X-Preview-Source": "asset-master",
            "X-Preview-Validated": "true",
        },
    )


@app.post("/v1/candidates/{candidate_id}/media/regenerate", response_model=None)
def regenerate_candidate_media(candidate_id: str) -> dict | JSONResponse:
    return {
        "status": "skipped",
        "candidate_id": candidate_id,
        "reason": "candidate_preview_disabled_use_asset_master_source",
    }


@app.get("/v1/assets/{asset_id}/playback-status", response_model=AssetPlaybackStatusResponse)
def get_asset_playback_status(request: Request, asset_id: str) -> dict:
    asset = _fetch_asset(asset_id)
    base_url = str(request.base_url).rstrip("/")
    return _asset_playback_status_payload(asset, base_url, trigger_prepare=True)


@app.api_route("/v1/assets/{asset_id}/media", methods=["GET", "HEAD"])
def stream_media(request: Request, asset_id: str) -> Response:
    asset = _fetch_asset(asset_id)
    base_url = str(request.base_url).rstrip("/")
    playback = _asset_playback_status_payload(asset, base_url, trigger_prepare=True)
    source = playback.get("source")
    status = playback.get("status")
    mode = str(playback.get("mode", "transcode"))

    if status == "ready" and source == "proxy":
        proxy_path = _playback_proxy_path(asset_id)
        if proxy_path.exists():
            return FileResponse(
                path=proxy_path,
                media_type="video/mp4",
                filename=f"{asset['filename']}.proxy.mp4",
                content_disposition_type="inline",
                headers={
                    "X-Playback-Source": "proxy",
                    "X-Playback-Mode": mode,
                },
            )

    if status == "ready":
        media_path = _resolve_stored_media_path(asset.get("path"))
        if media_path is None or not media_path.exists():
            raise HTTPException(status_code=404, detail="Media file not found")
        return FileResponse(
            path=media_path,
            media_type=asset["mime_type"],
            filename=asset["filename"],
            content_disposition_type="inline",
            headers={
                "X-Playback-Source": "master",
                "X-Playback-Mode": mode,
            },
        )

    if status == "failed":
        return problem(
            500,
            "Playback Proxy Failed",
            str(playback.get("error_message") or "Playback proxy generation failed"),
            f"/v1/assets/{asset_id}/media",
        )

    response = problem(
        425,
        "Playback Preparing",
        "Playback proxy is being prepared. Retry after a few seconds.",
        f"/v1/assets/{asset_id}/media",
    )
    response.headers["Retry-After"] = "3"
    return response


@app.post("/v1/projects/{project_id}/exports", response_model=ExportResponse)
def create_export(project_id: str, payload: ExportCreateRequest) -> dict | JSONResponse:
    with db() as conn:
        project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if project is None:
            return problem(404, "Project Not Found", "Project not found", f"/v1/projects/{project_id}/exports")
        project_row = dict(project)

        if payload.only_accepted:
            rows = conn.execute(
                """
                SELECT c.*, a.filename, a.path AS asset_path, a.duration_sec AS asset_duration_sec, a.fps AS asset_fps
                FROM candidates c
                JOIN assets a ON a.id = c.asset_id
                WHERE c.project_id = ? AND c.review_status = 'accepted'
                ORDER BY
                    CASE WHEN c.timeline_order IS NULL THEN 1 ELSE 0 END ASC,
                    c.timeline_order ASC,
                    c.rank_index ASC
                """,
                (project_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT c.*, a.filename, a.path AS asset_path, a.duration_sec AS asset_duration_sec, a.fps AS asset_fps
                FROM candidates c
                JOIN assets a ON a.id = c.asset_id
                WHERE c.project_id = ? AND c.review_status != 'rejected'
                ORDER BY
                    CASE WHEN c.timeline_order IS NULL THEN 1 ELSE 0 END ASC,
                    c.timeline_order ASC,
                    c.rank_index ASC
                """,
                (project_id,),
            ).fetchall()

    if not rows:
        return problem(400, "No Candidates", "No candidates available for export", f"/v1/projects/{project_id}/exports")

    candidate_rows: list[dict] = []
    for row in rows:
        item = dict(row)
        item["reasons"] = json.loads(item["reasons"])
        item["quality_flags"] = json.loads(item["quality_flags"])
        item["audio_metrics"] = json.loads(item.get("audio_metrics", "{}"))
        item["score_breakdown"] = json.loads(item.get("score_breakdown", "{}"))
        item["tags"] = json.loads(item.get("tags", "[]"))
        raw_asset_path = str(item.get("asset_path") or "")
        resolved_asset_path = _resolve_stored_media_path(raw_asset_path)
        if resolved_asset_path is not None:
            item["asset_path_runtime"] = str(resolved_asset_path)
        # Keep export asset paths host-resolvable across all export formats.
        item["asset_path"] = _map_fcpxml_asset_path(raw_asset_path)
        candidate_rows.append(item)

    _hydrate_missing_asset_fps(candidate_rows)
    export_fps = _resolve_export_fps(candidate_rows, settings.default_fps)
    export_id = str(uuid.uuid4())
    now = utc_now_iso()

    if payload.format == "json":
        export_body = build_json_export(project_row, candidate_rows)
        content = json.dumps(export_body, ensure_ascii=False, indent=2)
        extension = "json"
    elif payload.format == "edl":
        content = build_edl_export(project_row, candidate_rows, fps=export_fps)
        extension = "edl"
    else:
        content = build_fcpxml_export(project_row, candidate_rows, fps=export_fps)
        extension = "fcpxml"

    export_path = settings.export_dir / f"{export_id}.{extension}"
    export_path.write_text(content, encoding="utf-8")

    with db() as conn:
        conn.execute(
            "INSERT INTO exports (id, project_id, format, path, created_at) VALUES (?, ?, ?, ?, ?)",
            (export_id, project_id, payload.format, str(export_path), now),
        )
        export_row = conn.execute("SELECT * FROM exports WHERE id = ?", (export_id,)).fetchone()

    return dict(export_row)


@app.get("/v1/exports/{export_id}/download", response_model=None)
def download_export(export_id: str):
    with db() as conn:
        row = conn.execute("SELECT * FROM exports WHERE id = ?", (export_id,)).fetchone()
    if row is None:
        return problem(404, "Export Not Found", "Export not found", f"/v1/exports/{export_id}/download")

    export_row = dict(row)
    path = Path(export_row["path"])
    if not path.exists():
        return problem(404, "File Missing", "Export file is missing on disk", f"/v1/exports/{export_id}/download")

    return FileResponse(path=path, filename=path.name)
