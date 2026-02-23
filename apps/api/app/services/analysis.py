from __future__ import annotations

import json
import logging
import math
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from ..config import settings
from ..db import db, utc_now_iso
from .gemini import (
    analyze_segment_content_with_gemini,
    plan_video_clips_from_audio_file_with_gemini,
    plan_video_clips_from_timeline_with_gemini,
    rerank_candidates_with_gemini,
    transcribe_video_timeline_with_gemini,
)
from .media import (
    detect_silence_intervals,
    estimate_audio_quality,
    estimate_expressive_audio_signals,
    estimate_structured_visual_signals,
    estimate_visual_quality,
    extract_full_audio_mp3,
    invert_intervals,
    merge_adjacent_intervals,
    split_interval_adaptive_by_audio,
    split_intervals,
)
from .scoring import combine_intelligent_score, overlap_ratio, resolve_hard_reject_reason

MAIN_PROFILE = "main_vlog"
STREAM_SHORTS_PROFILE = "viral_stream_shorts"
VLOG_SHORTS_PROFILE = "viral_vlog_shorts"
TRAILER_CINEMATIC_PROFILE = "trailer_cinematic"
TRAILER_DIALOGUE_PROFILE = "trailer_dialogue"
VALID_ANALYSIS_PROFILES = {
    MAIN_PROFILE,
    STREAM_SHORTS_PROFILE,
    VLOG_SHORTS_PROFILE,
    TRAILER_CINEMATIC_PROFILE,
    TRAILER_DIALOGUE_PROFILE,
}
logger = logging.getLogger(__name__)


def _resolve_analysis_profile(raw_profile: str | None) -> str:
    normalized = str(raw_profile or "").strip().lower()
    if normalized in VALID_ANALYSIS_PROFILES:
        return normalized
    return MAIN_PROFILE


def _profile_tag_allowlist(profile: str) -> list[str]:
    if profile == STREAM_SHORTS_PROFILE:
        return ["rage_quit", "loud_reaction", "laugh_attack", "chat_interaction", "filler", "discard"]
    if profile == VLOG_SHORTS_PROFILE:
        return ["hook", "reaction", "payoff", "transition", "filler", "discard"]
    if profile == TRAILER_CINEMATIC_PROFILE:
        return ["action_peak", "tension", "jump_scare", "visual_spectacle", "discard"]
    if profile == TRAILER_DIALOGUE_PROFILE:
        return ["emotional_beat", "one_liner", "plot_reveal", "whisper", "discard"]
    return ["hook", "story-core", "reaction", "transition", "b-roll", "filler", "discard"]


def _profile_config(profile: str) -> dict[str, float]:
    if profile == STREAM_SHORTS_PROFILE:
        return {
            "target_final_rate_sec": 180.0,
            "target_final_min": 6.0,
            "target_final_max": 24.0,
            "prefilter_min": 18.0,
            "prefilter_max": 96.0,
            "prefilter_multiplier": 4.0,
            "gemini_rate_sec": 220.0,
            "gemini_min": 4.0,
            "min_segment_ms": 12000.0,
            "max_segment_ms": 140000.0,
            "fallback_segment_sec": 180.0,
            "silence_noise_db": -30.0,
            "silence_min_duration_sec": 0.45,
            "merge_max_gap_sec": 0.85,
            "merge_min_duration_sec": 2.8,
            "split_min_sec": 12.0,
            "split_max_sec": 125.0,
            "split_target_sec": 38.0,
            "planner_padding_ms": 3200.0,
        }
    if profile == VLOG_SHORTS_PROFILE:
        return {
            "target_final_rate_sec": 105.0,
            "target_final_min": 10.0,
            "target_final_max": 80.0,
            "prefilter_min": 28.0,
            "prefilter_max": 180.0,
            "prefilter_multiplier": 4.0,
            "gemini_rate_sec": 200.0,
            "gemini_min": 4.0,
            "min_segment_ms": 9000.0,
            "max_segment_ms": 135000.0,
            "fallback_segment_sec": 150.0,
            "silence_noise_db": -31.0,
            "silence_min_duration_sec": 0.4,
            "merge_max_gap_sec": 0.7,
            "merge_min_duration_sec": 2.2,
            "split_min_sec": 9.0,
            "split_max_sec": 110.0,
            "split_target_sec": 24.0,
            "planner_padding_ms": 2800.0,
        }
    if profile == TRAILER_CINEMATIC_PROFILE:
        return {
            "target_final_rate_sec": 95.0,
            "target_final_min": 10.0,
            "target_final_max": 72.0,
            "prefilter_min": 24.0,
            "prefilter_max": 190.0,
            "prefilter_multiplier": 4.0,
            "gemini_rate_sec": 170.0,
            "gemini_min": 4.0,
            "min_segment_ms": 7000.0,
            "max_segment_ms": 98000.0,
            "fallback_segment_sec": 120.0,
            "silence_noise_db": -30.0,
            "silence_min_duration_sec": 0.35,
            "merge_max_gap_sec": 0.6,
            "merge_min_duration_sec": 1.9,
            "split_min_sec": 7.0,
            "split_max_sec": 90.0,
            "split_target_sec": 20.0,
            "planner_padding_ms": 1900.0,
        }
    if profile == TRAILER_DIALOGUE_PROFILE:
        return {
            "target_final_rate_sec": 90.0,
            "target_final_min": 9.0,
            "target_final_max": 60.0,
            "prefilter_min": 22.0,
            "prefilter_max": 170.0,
            "prefilter_multiplier": 4.0,
            "gemini_rate_sec": 160.0,
            "gemini_min": 4.0,
            "min_segment_ms": 6000.0,
            "max_segment_ms": 90000.0,
            "fallback_segment_sec": 115.0,
            "silence_noise_db": -31.0,
            "silence_min_duration_sec": 0.35,
            "merge_max_gap_sec": 0.58,
            "merge_min_duration_sec": 1.8,
            "split_min_sec": 6.0,
            "split_max_sec": 85.0,
            "split_target_sec": 18.0,
            "planner_padding_ms": 1800.0,
        }
    return {
        "target_final_rate_sec": 38.0,
        "target_final_min": 24.0,
        "target_final_max": 180.0,
        "prefilter_min": 42.0,
        "prefilter_max": 360.0,
        "prefilter_multiplier": 3.0,
        "gemini_rate_sec": 180.0,
        "gemini_min": 3.0,
        "min_segment_ms": 4000.0,
        "max_segment_ms": 150000.0,
        "fallback_segment_sec": 130.0,
        "silence_noise_db": -32.0,
        "silence_min_duration_sec": 0.35,
        "merge_max_gap_sec": 0.55,
        "merge_min_duration_sec": 1.8,
        "split_min_sec": 4.0,
        "split_max_sec": 95.0,
        "split_target_sec": 14.0,
        "planner_padding_ms": 2400.0,
    }


def _mark_job_running(job_id: str) -> bool:
    with db() as conn:
        now = utc_now_iso()
        cursor = conn.execute(
            """
            UPDATE analysis_jobs
            SET status = 'running', started_at = ?, updated_at = ?, progress = 0.01
            WHERE id = ? AND status = 'queued'
            """,
            (now, now, job_id),
        )
        return (cursor.rowcount or 0) > 0


def _mark_job_failed(job_id: str, message: str) -> None:
    with db() as conn:
        now = utc_now_iso()
        conn.execute(
            """
            UPDATE analysis_jobs
            SET status = 'failed', error_message = ?, finished_at = ?, updated_at = ?, progress = 1.0
            WHERE id = ? AND status IN ('queued', 'running')
            """,
            (message[:500], now, now, job_id),
        )


def _mark_job_completed(job_id: str) -> None:
    with db() as conn:
        now = utc_now_iso()
        conn.execute(
            """
            UPDATE analysis_jobs
            SET status = 'completed', finished_at = ?, updated_at = ?, progress = 1.0
            WHERE id = ? AND status = 'running'
            """,
            (now, now, job_id),
        )


def _set_progress(job_id: str, progress: float) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE analysis_jobs SET progress = ?, updated_at = ? WHERE id = ? AND status = 'running'",
            (max(0.0, min(0.99, progress)), utc_now_iso(), job_id),
        )


def _fetch_job(job_id: str) -> dict[str, str] | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM analysis_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        return dict(row)


def _fetch_assets(project_id: str) -> list[dict[str, str]]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM assets WHERE project_id = ? ORDER BY created_at ASC", (project_id,)).fetchall()
        return [dict(row) for row in rows]


def _fetch_assets_by_ids(project_id: str, asset_ids: list[str]) -> list[dict[str, str]]:
    if not asset_ids:
        return []
    placeholders = ",".join("?" for _ in asset_ids)
    with db() as conn:
        rows = conn.execute(
            f"SELECT * FROM assets WHERE project_id = ? AND id IN ({placeholders}) ORDER BY created_at ASC",
            (project_id, *asset_ids),
        ).fetchall()
        table_rows = [dict(row) for row in rows]

    by_id = {row["id"]: row for row in table_rows}
    ordered: list[dict[str, str]] = []
    for asset_id in asset_ids:
        row = by_id.get(asset_id)
        if row is not None:
            ordered.append(row)
    return ordered


def _resolve_asset_file_path(path_value: str) -> Path:
    raw = Path(str(path_value)).expanduser()
    candidates: list[Path] = []

    def map_host_path_for_runtime(path: Path) -> Path | None:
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

    if raw.is_absolute():
        candidates.append(raw)
        mapped_runtime = map_host_path_for_runtime(raw)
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

    for candidate in deduped:
        if candidate.exists():
            return candidate
    return deduped[0] if deduped else raw


def _is_job_cancelled(job_id: str) -> bool:
    job = _fetch_job(job_id)
    if job is None:
        return True
    return job["status"] == "cancelled"


def _compute_visual_score(quality_flags: dict[str, float]) -> float:
    # Shake is softened for amateur footage: stabilizable clips stay usable.
    weighted_noise = (
        quality_flags["blur"] * 0.5
        + quality_flags["shake"] * 0.3
        + quality_flags["noise"] * 0.2
    )
    return max(0.0, min(1.0, 1.0 - weighted_noise))


def _compute_audio_score(audio_metrics: dict[str, float], profile: str) -> float:
    if profile == STREAM_SHORTS_PROFILE:
        clarity_weight = 0.62
        voice_weight = 0.38
    elif profile == VLOG_SHORTS_PROFILE:
        clarity_weight = 0.68
        voice_weight = 0.32
    elif profile == TRAILER_CINEMATIC_PROFILE:
        clarity_weight = 0.66
        voice_weight = 0.34
    elif profile == TRAILER_DIALOGUE_PROFILE:
        clarity_weight = 0.78
        voice_weight = 0.22
    else:
        clarity_weight = 0.75
        voice_weight = 0.25
    return max(
        0.0,
        min(
            1.0,
            clarity_weight * audio_metrics["clarity"] + voice_weight * audio_metrics["voice_activity"],
        ),
    )


def _compute_editability_score(duration_sec: float, near_silence_cut: float, voice_activity: float, profile: str) -> float:
    if profile == STREAM_SHORTS_PROFILE:
        duration_center = 45.0
        duration_spread = 35.0
        duration_weight = 0.60
        near_cut_weight = 0.10
        voice_weight = 0.30
    elif profile == VLOG_SHORTS_PROFILE:
        duration_center = 32.0
        duration_spread = 24.0
        duration_weight = 0.60
        near_cut_weight = 0.20
        voice_weight = 0.20
    elif profile == TRAILER_CINEMATIC_PROFILE:
        duration_center = 13.0
        duration_spread = 10.0
        duration_weight = 0.58
        near_cut_weight = 0.22
        voice_weight = 0.20
    elif profile == TRAILER_DIALOGUE_PROFILE:
        duration_center = 18.0
        duration_spread = 14.0
        duration_weight = 0.55
        near_cut_weight = 0.20
        voice_weight = 0.25
    else:
        duration_center = 11.0
        duration_spread = 12.0
        duration_weight = 0.55
        near_cut_weight = 0.30
        voice_weight = 0.15
    duration_score = max(0.0, 1.0 - abs(duration_sec - duration_center) / duration_spread)
    return max(
        0.0,
        min(
            1.0,
            duration_weight * duration_score + near_cut_weight * near_silence_cut + voice_weight * voice_activity,
        ),
    )


def _fallback_content_score(duration_sec: float, near_silence_cut: float, voice_activity: float, profile: str) -> tuple[float, float, float]:
    if profile == STREAM_SHORTS_PROFILE:
        hook_score = max(0.0, min(1.0, 0.45 * near_silence_cut + 0.55 * voice_activity))
        story_score = max(0.0, min(1.0, 0.7 * (duration_sec / 60.0) + 0.3 * voice_activity))
        content_score = max(0.0, min(1.0, 0.5 * hook_score + 0.5 * story_score))
        return content_score, hook_score, story_score

    if profile == VLOG_SHORTS_PROFILE:
        hook_score = max(0.0, min(1.0, 0.60 * near_silence_cut + 0.40 * voice_activity))
        story_score = max(0.0, min(1.0, 0.65 * (duration_sec / 40.0) + 0.35 * voice_activity))
        content_score = max(0.0, min(1.0, 0.60 * hook_score + 0.40 * story_score))
        return content_score, hook_score, story_score

    if profile == TRAILER_CINEMATIC_PROFILE:
        hook_score = max(0.0, min(1.0, 0.55 * near_silence_cut + 0.45 * voice_activity))
        story_score = max(0.0, min(1.0, 0.58 * (duration_sec / 24.0) + 0.42 * voice_activity))
        content_score = max(0.0, min(1.0, 0.60 * hook_score + 0.40 * story_score))
        return content_score, hook_score, story_score

    if profile == TRAILER_DIALOGUE_PROFILE:
        hook_score = max(0.0, min(1.0, 0.48 * near_silence_cut + 0.52 * voice_activity))
        story_score = max(0.0, min(1.0, 0.62 * (duration_sec / 28.0) + 0.38 * voice_activity))
        content_score = max(0.0, min(1.0, 0.52 * hook_score + 0.48 * story_score))
        return content_score, hook_score, story_score

    hook_score = max(0.0, min(1.0, 0.65 * near_silence_cut + 0.35 * voice_activity))
    story_score = max(0.0, min(1.0, 0.6 * (duration_sec / 16.0) + 0.4 * voice_activity))
    content_score = max(0.0, min(1.0, 0.55 * hook_score + 0.45 * story_score))
    return content_score, hook_score, story_score


def _build_reasons(
    content_score: float,
    hook_score: float,
    audio_score: float,
    visual_score: float,
    editability_score: float,
    audio_metrics: dict[str, float],
    quality_flags: dict[str, float],
    profile: str,
) -> list[str]:
    reasons: list[str] = []
    if content_score >= 0.72:
        reasons.append("story_value")
    if hook_score >= 0.68:
        reasons.append("speech_hook")
    if audio_score >= 0.62:
        reasons.append("clear_audio")
    if visual_score >= 0.58:
        reasons.append("stable_enough")
    if editability_score >= 0.66:
        reasons.append("clean_cut")

    if quality_flags["shake"] >= 0.60 and quality_flags["blur"] <= 0.72:
        reasons.append("stabilizable")
    if audio_metrics["clipping_ratio"] < 0.02 and audio_metrics["silence_ratio"] < 0.45:
        reasons.append("usable_dialogue")
    if profile == STREAM_SHORTS_PROFILE and hook_score >= 0.70:
        reasons.append("live_reaction_peak")
    if profile == VLOG_SHORTS_PROFILE and hook_score >= 0.72:
        reasons.append("viral_moment")
    if profile == TRAILER_CINEMATIC_PROFILE and hook_score >= 0.70:
        reasons.append("cinematic_peak")
    if profile == TRAILER_DIALOGUE_PROFILE and content_score >= 0.68:
        reasons.append("dialogue_beat")

    if not reasons:
        reasons.append("balanced_segment")
    return reasons[:5]


def _derive_tags(
    content_score: float,
    hook_score: float,
    story_score: float,
    audio_metrics: dict[str, float],
    quality_flags: dict[str, float],
    editability_score: float,
    duration_sec: float,
    ai_tags: list[str],
    hard_reject_reason: str | None,
    profile: str,
) -> list[str]:
    tags: list[str] = []
    allowlist = set(_profile_tag_allowlist(profile))

    if hard_reject_reason:
        return ["discard"]

    if profile == STREAM_SHORTS_PROFILE:
        if hook_score >= 0.72:
            tags.append("loud_reaction")
        if story_score >= 0.70:
            tags.append("chat_interaction")
        if content_score >= 0.78:
            tags.append("rage_quit")
        if audio_metrics["voice_activity"] >= 0.66 and quality_flags["shake"] <= 0.78:
            tags.append("laugh_attack")
        if content_score < 0.44:
            tags.append("filler")
    elif profile == VLOG_SHORTS_PROFILE:
        if hook_score >= 0.72:
            tags.append("hook")
        if hook_score >= 0.72:
            tags.append("reaction")
        if story_score >= 0.68:
            tags.append("payoff")
        if editability_score >= 0.70 and duration_sec <= 8.5:
            tags.append("transition")
        if content_score < 0.44:
            tags.append("filler")
    elif profile == TRAILER_CINEMATIC_PROFILE:
        if content_score >= 0.72:
            tags.append("action_peak")
        if hook_score >= 0.68:
            tags.append("tension")
        if hook_score >= 0.74 and duration_sec <= 8.0:
            tags.append("jump_scare")
        if quality_flags["blur"] <= 0.52 and quality_flags["noise"] <= 0.60:
            tags.append("visual_spectacle")
    elif profile == TRAILER_DIALOGUE_PROFILE:
        if story_score >= 0.68:
            tags.append("emotional_beat")
        if hook_score >= 0.73:
            tags.append("one_liner")
        if content_score >= 0.74:
            tags.append("plot_reveal")
        if audio_metrics["clarity"] >= 0.74 and audio_metrics["voice_activity"] <= 0.46:
            tags.append("whisper")
    else:
        if content_score >= 0.75:
            tags.append("story-core")
        if hook_score >= 0.70:
            tags.append("hook")
        if story_score >= 0.67:
            tags.append("reaction")
        if audio_metrics["silence_ratio"] >= 0.65 and quality_flags["blur"] <= 0.55:
            tags.append("b-roll")
        if editability_score >= 0.70 and duration_sec <= 8.5:
            tags.append("transition")
        if content_score < 0.42:
            tags.append("filler")

    for tag in ai_tags:
        normalized = str(tag).strip().lower()
        if normalized and normalized in allowlist and normalized not in tags:
            tags.append(normalized)

    if profile == STREAM_SHORTS_PROFILE and not tags:
        tags.append("filler")
    if profile == VLOG_SHORTS_PROFILE and not tags:
        tags.append("filler")
    if profile == TRAILER_CINEMATIC_PROFILE and not tags:
        tags.append("tension")
    if profile == TRAILER_DIALOGUE_PROFILE and not tags:
        tags.append("emotional_beat")

    if profile != MAIN_PROFILE:
        filtered = [tag for tag in tags if tag in allowlist]
        return filtered[:7] if filtered else ["discard"]
    return tags[:7] if tags else ["candidate"]


def _load_style_profile(project_id: str) -> dict[str, Any] | None:
    with db() as conn:
        rows = conn.execute(
            """
            SELECT review_status, score_breakdown
            FROM candidates
            WHERE project_id = ?
              AND review_status IN ('accepted', 'rejected')
              AND score_breakdown != '{}'
            """,
            (project_id,),
        ).fetchall()

    accepted: list[dict[str, float]] = []
    rejected: list[dict[str, float]] = []
    for row in rows:
        try:
            breakdown = json.loads(row["score_breakdown"])
        except json.JSONDecodeError:
            continue
        payload = {
            "content": float(breakdown.get("content", 0.0)),
            "audio": float(breakdown.get("audio", 0.0)),
            "visual": float(breakdown.get("visual", 0.0)),
            "editability": float(breakdown.get("editability", 0.0)),
        }
        if row["review_status"] == "accepted":
            accepted.append(payload)
        else:
            rejected.append(payload)

    if len(accepted) + len(rejected) < 8 or not accepted or not rejected:
        return None

    def mean_of(items: list[dict[str, float]], key: str) -> float:
        return sum(item[key] for item in items) / max(1, len(items))

    return {
        "labels": len(accepted) + len(rejected),
        "accepted": {k: mean_of(accepted, k) for k in accepted[0].keys()},
        "rejected": {k: mean_of(rejected, k) for k in rejected[0].keys()},
    }


def _compute_style_boost(
    style_profile: dict[str, Any] | None,
    content_score: float,
    audio_score: float,
    visual_score: float,
    editability_score: float,
) -> float:
    if not style_profile:
        return 0.0

    accepted = style_profile["accepted"]
    rejected = style_profile["rejected"]
    current = {
        "content": content_score,
        "audio": audio_score,
        "visual": visual_score,
        "editability": editability_score,
    }

    alignment_sum = 0.0
    active_dims = 0
    for key, value in current.items():
        delta = accepted[key] - rejected[key]
        if abs(delta) < 0.02:
            continue
        direction = 1.0 if delta > 0 else -1.0
        margin = min(1.0, abs(delta) / 0.45)
        candidate_position = (value - 0.5) * 2.0
        alignment_sum += direction * candidate_position * margin
        active_dims += 1

    if active_dims == 0:
        return 0.0

    normalized = alignment_sum / active_dims
    return max(-0.08, min(0.08, normalized * 0.08))


def _dedupe_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []

    for candidate in sorted(candidates, key=lambda item: item["score"], reverse=True):
        is_duplicate = False
        for existing in kept:
            if existing["asset_id"] != candidate["asset_id"]:
                continue
            overlap = overlap_ratio(
                existing["start_ms"],
                existing["end_ms"],
                candidate["start_ms"],
                candidate["end_ms"],
            )
            if overlap > 0.72:
                is_duplicate = True
                break
        if not is_duplicate:
            kept.append(candidate)

    return kept


def _semantic_content_score(profile: str, semantic: dict[str, Any]) -> float:
    semantic_content = float(semantic.get("content_score", 0.5))
    semantic_hook = float(semantic.get("hook_score", 0.45))
    semantic_story = float(semantic.get("story_score", 0.45))
    duplicate_score = float(semantic.get("duplicate_score", 0.1))

    if profile == STREAM_SHORTS_PROFILE:
        mixed = 0.55 * semantic_content + 0.30 * semantic_hook + 0.15 * semantic_story
        mixed -= 0.12 * duplicate_score
    elif profile == VLOG_SHORTS_PROFILE:
        mixed = 0.58 * semantic_content + 0.27 * semantic_hook + 0.15 * semantic_story
        mixed -= 0.10 * duplicate_score
    elif profile == TRAILER_CINEMATIC_PROFILE:
        mixed = 0.50 * semantic_content + 0.35 * semantic_hook + 0.15 * semantic_story
        mixed -= 0.10 * duplicate_score
    elif profile == TRAILER_DIALOGUE_PROFILE:
        mixed = 0.53 * semantic_content + 0.20 * semantic_hook + 0.27 * semantic_story
        mixed -= 0.08 * duplicate_score
    else:
        mixed = 0.65 * semantic_content + 0.20 * semantic_hook + 0.15 * semantic_story

    return max(0.0, min(1.0, mixed))


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


DEFAULT_VISUAL_SIGNALS = {
    "motion_mean": 0.4,
    "motion_peak": 0.4,
    "scene_change_rate": 0.4,
    "face_presence_ratio": 0.4,
}

DEFAULT_EXPRESSIVE_AUDIO_SIGNALS = {
    "laugh_likelihood": 0.4,
    "shout_likelihood": 0.4,
    "burst_density": 0.4,
    "dynamic_range": 0.4,
    "voice_expressivity": 0.4,
}


def _segment_probe_bounds(start_ms: int, end_ms: int) -> tuple[int, int]:
    if end_ms <= start_ms:
        return start_ms, max(start_ms + 1000, end_ms)
    max_probe_ms = max(1000, int(settings.analysis_segment_probe_max_ms))
    return start_ms, min(end_ms, start_ms + max_probe_ms)


def _collect_segment_signals(video_path: Path, start_ms: int, end_ms: int) -> tuple[dict[str, float], dict[str, float]]:
    if not settings.analysis_segment_signal_enrichment_enabled:
        return dict(DEFAULT_VISUAL_SIGNALS), dict(DEFAULT_EXPRESSIVE_AUDIO_SIGNALS)

    probe_start_ms, probe_end_ms = _segment_probe_bounds(start_ms, end_ms)
    try:
        visual = estimate_structured_visual_signals(
            video_path=video_path,
            start_ms=probe_start_ms,
            end_ms=probe_end_ms,
            sample_frames=8,
        )
    except Exception:
        visual = dict(DEFAULT_VISUAL_SIGNALS)

    try:
        expressive = estimate_expressive_audio_signals(
            video_path=video_path,
            start_ms=probe_start_ms,
            end_ms=probe_end_ms,
        )
    except Exception:
        expressive = dict(DEFAULT_EXPRESSIVE_AUDIO_SIGNALS)

    return visual, expressive


def _signal_strength(visual_signals: dict[str, float], expressive_audio_signals: dict[str, float]) -> float:
    motion_peak = float(visual_signals.get("motion_peak", 0.0))
    scene_change_rate = float(visual_signals.get("scene_change_rate", 0.0))
    face_presence_ratio = float(visual_signals.get("face_presence_ratio", 0.0))
    laugh_likelihood = float(expressive_audio_signals.get("laugh_likelihood", 0.0))
    shout_likelihood = float(expressive_audio_signals.get("shout_likelihood", 0.0))
    voice_expressivity = float(expressive_audio_signals.get("voice_expressivity", 0.0))

    visual_energy = _clamp01(0.42 * motion_peak + 0.33 * scene_change_rate + 0.25 * face_presence_ratio)
    audio_energy = _clamp01(0.40 * laugh_likelihood + 0.35 * shout_likelihood + 0.25 * voice_expressivity)
    return _clamp01(0.45 * visual_energy + 0.55 * audio_energy)


def _relax_hard_reject_reason(
    profile: str,
    hard_reject_reason: str | None,
    content_score: float,
    audio_metrics: dict[str, float],
    semantic_locked: bool = False,
) -> str | None:
    if not hard_reject_reason:
        return None

    if profile not in {MAIN_PROFILE, VLOG_SHORTS_PROFILE}:
        return hard_reject_reason

    if hard_reject_reason == "extreme_blur_shake":
        # Lifestyle/vlog footage often has shaky handheld moments; do not hide them.
        return None
    if hard_reject_reason == "low_content_audio" and content_score >= 0.32:
        return None
    if hard_reject_reason == "severe_audio_clipping" and float(audio_metrics.get("voice_activity", 0.0)) >= 0.62:
        return None
    if semantic_locked and hard_reject_reason == "low_content_audio":
        return None
    return hard_reject_reason


def _build_planner_signal_windows(
    video_path: Path,
    duration_sec: float,
    progress_callback: Callable[[float], None] | None = None,
) -> list[dict[str, Any]]:
    if not settings.gemini_planner_signal_windows_enabled:
        return []

    duration_ms = max(0, int(duration_sec * 1000.0))
    if duration_ms <= 0:
        return []

    window_ms = 30_000
    max_windows = max(24, int(settings.gemini_planner_max_signal_windows))
    total_windows = max(1, (duration_ms + window_ms - 1) // window_ms)
    stride = max(1, total_windows // max_windows)

    windows: list[dict[str, Any]] = []
    index = 0
    sampled = 0
    estimated_samples = max(1, math.ceil(total_windows / stride))
    start_ms = 0
    while start_ms < duration_ms:
        end_ms = min(duration_ms, start_ms + window_ms)
        if index % stride == 0:
            try:
                visual = estimate_structured_visual_signals(
                    video_path=video_path,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    sample_frames=10,
                )
                expressive = estimate_expressive_audio_signals(
                    video_path=video_path,
                    start_ms=start_ms,
                    end_ms=end_ms,
                )
                signal_score = _signal_strength(visual, expressive)
                windows.append(
                    {
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                        "motion_peak": float(visual.get("motion_peak", 0.0)),
                        "scene_change_rate": float(visual.get("scene_change_rate", 0.0)),
                        "face_presence_ratio": float(visual.get("face_presence_ratio", 0.0)),
                        "laugh_likelihood": float(expressive.get("laugh_likelihood", 0.0)),
                        "shout_likelihood": float(expressive.get("shout_likelihood", 0.0)),
                        "voice_expressivity": float(expressive.get("voice_expressivity", 0.0)),
                        "signal_score": round(signal_score, 4),
                    }
                )
            except Exception:
                pass
            sampled += 1
            if progress_callback is not None and (sampled % 4 == 0 or sampled == estimated_samples):
                try:
                    progress_callback(max(0.0, min(1.0, sampled / estimated_samples)))
                except Exception:
                    pass
        index += 1
        start_ms = end_ms

    if not windows:
        return []

    if len(windows) > max_windows:
        windows = sorted(windows, key=lambda item: item["signal_score"], reverse=True)[:max_windows]
        windows = sorted(windows, key=lambda item: item["start_ms"])
    return windows


def run_analysis_job(job_id: str) -> None:
    job = _fetch_job(job_id)
    if job is None:
        return
    if job["status"] == "cancelled":
        return

    project_id = job["project_id"]
    profile = _resolve_analysis_profile(job.get("profile"))
    profile_cfg = _profile_config(profile)
    scoped_asset_ids: list[str] = []
    try:
        decoded = json.loads(job.get("scope_asset_ids", "[]"))
        if isinstance(decoded, list):
            scoped_asset_ids = [str(item) for item in decoded if str(item).strip()]
    except json.JSONDecodeError:
        scoped_asset_ids = []

    assets = _fetch_assets_by_ids(project_id, scoped_asset_ids) if scoped_asset_ids else _fetch_assets(project_id)
    if not assets:
        _mark_job_failed(job_id, "No assets found in project")
        return
    total_duration_sec = sum(float(asset.get("duration_sec", 0.0)) for asset in assets)
    target_final_count = max(
        int(profile_cfg["target_final_min"]),
        min(int(profile_cfg["target_final_max"]), int(total_duration_sec / profile_cfg["target_final_rate_sec"])),
    )
    prefilter_count = max(
        int(profile_cfg["prefilter_min"]),
        min(
            int(profile_cfg["prefilter_max"]),
            int(target_final_count * profile_cfg["prefilter_multiplier"]),
        ),
    )
    gemini_target = max(
        int(profile_cfg["gemini_min"]),
        min(settings.gemini_max_segments, int(total_duration_sec / profile_cfg["gemini_rate_sec"])),
    )

    if not _mark_job_running(job_id):
        return

    planner_enabled = bool(
        settings.gemini_global_planner_enabled and settings.allow_cloud_ai and settings.google_api_key
    )

    try:
        style_profile = _load_style_profile(project_id)
        candidates: list[dict[str, Any]] = []

        for asset_index, asset in enumerate(assets):
            if _is_job_cancelled(job_id):
                return
            asset_path = _resolve_asset_file_path(str(asset.get("path", "")))
            if not asset_path.exists():
                phase_progress = ((asset_index + 1) / max(1, len(assets))) * 0.70
                _set_progress(job_id, phase_progress)
                continue
            silence_intervals = detect_silence_intervals(
                video_path=asset_path,
                noise_db=float(profile_cfg["silence_noise_db"]),
                min_duration=float(profile_cfg["silence_min_duration_sec"]),
            )
            speech_intervals = invert_intervals(silence_intervals, float(asset["duration_sec"]))
            speech_intervals = merge_adjacent_intervals(
                speech_intervals,
                max_gap_sec=float(profile_cfg["merge_max_gap_sec"]),
                min_merged_sec=float(profile_cfg["merge_min_duration_sec"]),
            )

            planned_added = 0
            planner_attempted = False
            planner_failed = False
            if planner_enabled:
                planner_attempted = True
                try:
                    asset_duration_sec = float(asset["duration_sec"])
                    asset_count = max(1, len(assets))
                    asset_base = asset_index / asset_count
                    _set_progress(job_id, (asset_base + 0.03 / asset_count) * 0.70)

                    def on_signal_progress(ratio: float) -> None:
                        # keep progress moving while heavy signal windows are sampled
                        local = max(0.0, min(1.0, ratio))
                        _set_progress(job_id, (asset_base + (0.03 + 0.26 * local) / asset_count) * 0.70)

                    if settings.gemini_planner_signal_windows_enabled:
                        signal_windows = _build_planner_signal_windows(
                            video_path=asset_path,
                            duration_sec=asset_duration_sec,
                            progress_callback=on_signal_progress,
                        )
                    else:
                        signal_windows = []
                        _set_progress(job_id, (asset_base + 0.29 / asset_count) * 0.70)

                    weighted_target_count = int(
                        round(
                            max(1.0, gemini_target)
                            * (asset_duration_sec / max(1.0, total_duration_sec))
                        )
                    )
                    asset_target_count = max(1, min(int(gemini_target), weighted_target_count))
                    _set_progress(job_id, (asset_base + 0.34 / asset_count) * 0.70)
                    planner_audio_path = settings.tmp_dir / "planner-audio" / f"{job_id}.{asset['id']}.mp3"
                    try:
                        extract_full_audio_mp3(
                            video_path=asset_path,
                            output_path=planner_audio_path,
                            sample_rate=16000,
                            bitrate_kbps=32,
                        )
                        _set_progress(job_id, (asset_base + 0.46 / asset_count) * 0.70)
                        def on_planner_poll(_: str, poll_count: int) -> None:
                            poll_ratio = max(0.0, min(1.0, poll_count / 120.0))
                            _set_progress(job_id, (asset_base + (0.46 + 0.11 * poll_ratio) / asset_count) * 0.70)

                        planned = plan_video_clips_from_audio_file_with_gemini(
                            audio_path=planner_audio_path,
                            profile=profile,
                            signal_windows=signal_windows,
                            duration_sec=asset_duration_sec,
                            target_count=asset_target_count,
                            min_segment_ms=int(profile_cfg["min_segment_ms"]),
                            max_segment_ms=int(profile_cfg["max_segment_ms"]),
                            is_cancelled=lambda: _is_job_cancelled(job_id),
                            on_poll=on_planner_poll,
                        )
                    finally:
                        planner_audio_path.unlink(missing_ok=True)
                    _set_progress(job_id, (asset_base + 0.58 / asset_count) * 0.70)

                    if not list(planned.get("clips", [])) and settings.gemini_chunk_fallback_enabled:
                        _set_progress(job_id, (asset_base + 0.62 / asset_count) * 0.70)
                        transcript_timeline = transcribe_video_timeline_with_gemini(
                            video_path=asset_path,
                            duration_sec=asset_duration_sec,
                            profile=profile,
                        )
                        planned = plan_video_clips_from_timeline_with_gemini(
                            profile=profile,
                            transcript=str(transcript_timeline.get("transcript", "")),
                            beats=list(transcript_timeline.get("beats", [])),
                            signal_windows=signal_windows,
                            duration_sec=asset_duration_sec,
                            target_count=asset_target_count,
                            min_segment_ms=int(profile_cfg["min_segment_ms"]),
                            max_segment_ms=int(profile_cfg["max_segment_ms"]),
                        )
                        _set_progress(job_id, (asset_base + 0.72 / asset_count) * 0.70)
                    planned_status = str(planned.get("planner_status", "")).strip().lower()
                    planner_failed = planned_status in {"error", "empty", "invalid_json"}
                    if planner_failed:
                        logger.warning(
                            "gemini.planner.asset_failed_soft job_id=%s asset_id=%s profile=%s status=%s error=%s",
                            job_id,
                            asset.get("id"),
                            profile,
                            planned_status,
                            str(planned.get("planner_error", ""))[:260],
                        )
                    planned_clips = list(planned.get("clips", []))
                    plan_summary = str(planned.get("summary", "")).strip()
                except Exception:
                    if _is_job_cancelled(job_id):
                        return
                    logger.exception(
                        "gemini.planner.asset_failed job_id=%s asset_id=%s profile=%s",
                        job_id,
                        asset.get("id"),
                        profile,
                    )
                    planner_failed = True
                    planned_clips = []
                    plan_summary = ""

                clip_count = max(1, len(planned_clips))
                for clip_index, clip in enumerate(planned_clips, start=1):
                    if _is_job_cancelled(job_id):
                        return
                    try:
                        start_ms = int(clip.get("start_ms", 0))
                        end_ms = int(clip.get("end_ms", start_ms + int(profile_cfg["min_segment_ms"])))
                    except (TypeError, ValueError):
                        continue

                    duration_limit_ms = int(asset_duration_sec * 1000.0)
                    boundary_padding_ms = max(
                        0,
                        int(profile_cfg.get("planner_padding_ms", settings.planner_boundary_padding_ms)),
                    )
                    start_ms = max(0, start_ms - boundary_padding_ms)
                    end_ms = min(duration_limit_ms, end_ms + boundary_padding_ms)
                    start_ms = max(0, min(start_ms, max(0, duration_limit_ms - int(profile_cfg["min_segment_ms"]))))
                    end_ms = max(start_ms + int(profile_cfg["min_segment_ms"]), min(end_ms, duration_limit_ms))
                    if end_ms - start_ms > int(profile_cfg["max_segment_ms"]):
                        end_ms = start_ms + int(profile_cfg["max_segment_ms"])
                    if end_ms - start_ms < int(profile_cfg["min_segment_ms"]):
                        continue

                    duration_sec = max(0.1, (end_ms - start_ms) / 1000.0)
                    segment_start_sec = start_ms / 1000.0
                    near_silence_cut = 0.0
                    for _, silence_end in silence_intervals:
                        if 0 <= segment_start_sec - silence_end <= 1.4:
                            near_silence_cut = 1.0
                            break

                    probe_start_ms, probe_end_ms = _segment_probe_bounds(start_ms, end_ms)
                    quality_flags = estimate_visual_quality(
                        video_path=asset_path,
                        start_ms=probe_start_ms,
                        end_ms=probe_end_ms,
                    )
                    audio_metrics = estimate_audio_quality(
                        video_path=asset_path,
                        start_ms=probe_start_ms,
                        end_ms=probe_end_ms,
                    )
                    visual_signals, expressive_audio_signals = _collect_segment_signals(
                        video_path=asset_path,
                        start_ms=start_ms,
                        end_ms=end_ms,
                    )

                    visual_score = _compute_visual_score(quality_flags)
                    audio_score = _compute_audio_score(audio_metrics, profile)
                    editability_score = _compute_editability_score(
                        duration_sec,
                        near_silence_cut,
                        audio_metrics["voice_activity"],
                        profile,
                    )

                    fallback_content_score, fallback_hook_score, fallback_story_score = _fallback_content_score(
                        duration_sec,
                        near_silence_cut,
                        audio_metrics["voice_activity"],
                        profile,
                    )
                    def clip_score(key: str, default: float) -> float:
                        try:
                            return _clamp01(float(clip.get(key, default)))
                        except (TypeError, ValueError):
                            return _clamp01(default)

                    content_score = clip_score("content_score", fallback_content_score)
                    hook_score = clip_score("hook_score", fallback_hook_score)
                    story_score = clip_score("story_score", fallback_story_score)
                    signal_boost = _signal_strength(visual_signals, expressive_audio_signals)
                    if profile == STREAM_SHORTS_PROFILE:
                        content_score = _clamp01(content_score + 0.14 * (signal_boost - 0.40))
                    elif profile == VLOG_SHORTS_PROFILE:
                        content_score = _clamp01(content_score + 0.12 * (signal_boost - 0.40))
                    elif profile == TRAILER_CINEMATIC_PROFILE:
                        content_score = _clamp01(content_score + 0.11 * (signal_boost - 0.40))
                    elif profile == TRAILER_DIALOGUE_PROFILE:
                        content_score = _clamp01(content_score + 0.10 * (signal_boost - 0.40))
                    else:
                        content_score = _clamp01(content_score + 0.08 * (signal_boost - 0.40))

                    style_boost = _compute_style_boost(
                        style_profile,
                        content_score,
                        audio_score,
                        visual_score,
                        editability_score,
                    )
                    score_breakdown = combine_intelligent_score(
                        content_score=content_score,
                        audio_score=audio_score,
                        visual_score=visual_score,
                        editability_score=editability_score,
                        style_boost=style_boost,
                    )
                    hard_reject_reason = resolve_hard_reject_reason(
                        quality_flags=quality_flags,
                        audio_metrics=audio_metrics,
                        content_score=content_score,
                        audio_score=audio_score,
                    )
                    hard_reject_reason = _relax_hard_reject_reason(
                        profile=profile,
                        hard_reject_reason=hard_reject_reason,
                        content_score=content_score,
                        audio_metrics=audio_metrics,
                        semantic_locked=True,
                    )
                    ai_tags = list(clip.get("tags", [])) if isinstance(clip.get("tags", []), list) else []
                    tags = _derive_tags(
                        content_score=content_score,
                        hook_score=hook_score,
                        story_score=story_score,
                        audio_metrics=audio_metrics,
                        quality_flags=quality_flags,
                        editability_score=editability_score,
                        duration_sec=duration_sec,
                        ai_tags=ai_tags,
                        hard_reject_reason=hard_reject_reason,
                        profile=profile,
                    )
                    reasons = _build_reasons(
                        content_score=content_score,
                        hook_score=hook_score,
                        audio_score=audio_score,
                        visual_score=visual_score,
                        editability_score=editability_score,
                        audio_metrics=audio_metrics,
                        quality_flags=quality_flags,
                        profile=profile,
                    )
                    plan_reason = str(clip.get("reason", "")).strip()
                    if plan_reason and plan_reason not in reasons:
                        reasons = [plan_reason, *reasons][:5]

                    candidate = {
                        "id": str(uuid.uuid4()),
                        "job_id": job_id,
                        "project_id": project_id,
                        "asset_id": asset["id"],
                        "filename": asset["filename"],
                        "asset_path": str(asset_path),
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                        "score": score_breakdown.total,
                        "reasons": reasons,
                        "quality_flags": quality_flags,
                        "audio_metrics": audio_metrics,
                        "score_breakdown": {
                            "content": score_breakdown.content,
                            "audio": score_breakdown.audio,
                            "visual": score_breakdown.visual,
                            "editability": score_breakdown.editability,
                            "style_boost": score_breakdown.style_boost,
                            "total": score_breakdown.total,
                        },
                        "hook_score": hook_score,
                        "story_score": story_score,
                        "tags": tags,
                        "hard_reject_reason": hard_reject_reason,
                        "transcript_snippet": str(clip.get("transcript", ""))[:320],
                        "content_summary": plan_summary[:220],
                        "created_at": datetime.now(UTC).isoformat(),
                        "visual_signals": visual_signals,
                        "expressive_audio_signals": expressive_audio_signals,
                        "semantic_locked": True,
                    }
                    if candidate["hard_reject_reason"]:
                        continue
                    candidates.append(candidate)
                    planned_added += 1
                    phase_progress = ((asset_index + (clip_index / clip_count)) / max(1, len(assets))) * 0.70
                    _set_progress(job_id, phase_progress)

            if planned_added > 0:
                continue

            if planner_attempted and not settings.gemini_local_fallback_enabled and not planner_failed:
                phase_progress = ((asset_index + 1) / max(1, len(assets))) * 0.70
                _set_progress(job_id, phase_progress)
                continue

            segments: list[tuple[float, float]] = []
            for interval_start_sec, interval_end_sec in speech_intervals:
                adaptive_segments = split_interval_adaptive_by_audio(
                    video_path=asset_path,
                    start_sec=interval_start_sec,
                    end_sec=interval_end_sec,
                    min_segment_sec=float(profile_cfg["split_min_sec"]),
                    max_segment_sec=float(profile_cfg["split_max_sec"]),
                    target_segment_sec=float(profile_cfg["split_target_sec"]),
                )
                segments.extend(adaptive_segments)

            if not segments:
                segments = split_intervals(
                    speech_intervals,
                    min_segment_sec=float(profile_cfg["split_min_sec"]),
                    max_segment_sec=float(profile_cfg["split_max_sec"]),
                    target_segment_sec=float(profile_cfg["split_target_sec"]),
                )

            if not segments:
                segments = [(0.0, min(float(asset["duration_sec"]), profile_cfg["fallback_segment_sec"]))]
            segment_count = max(1, len(segments))

            for segment_index, (start_sec, end_sec) in enumerate(segments, start=1):
                if _is_job_cancelled(job_id):
                    return
                phase_progress = (
                    (asset_index + (segment_index / segment_count))
                    / max(1, len(assets))
                ) * 0.70
                start_ms = int(start_sec * 1000)
                end_ms = int(end_sec * 1000)

                if end_ms - start_ms < int(profile_cfg["min_segment_ms"]):
                    _set_progress(job_id, phase_progress)
                    continue
                if end_ms - start_ms > int(profile_cfg["max_segment_ms"]):
                    end_ms = start_ms + int(profile_cfg["max_segment_ms"])

                duration_sec = max(0.1, (end_ms - start_ms) / 1000.0)
                segment_start_sec = start_ms / 1000.0
                near_silence_cut = 0.0
                for _, silence_end in silence_intervals:
                    if 0 <= segment_start_sec - silence_end <= 1.4:
                        near_silence_cut = 1.0
                        break

                probe_start_ms, probe_end_ms = _segment_probe_bounds(start_ms, end_ms)
                quality_flags = estimate_visual_quality(
                    video_path=asset_path,
                    start_ms=probe_start_ms,
                    end_ms=probe_end_ms,
                )
                audio_metrics = estimate_audio_quality(
                    video_path=asset_path,
                    start_ms=probe_start_ms,
                    end_ms=probe_end_ms,
                )

                visual_score = _compute_visual_score(quality_flags)
                audio_score = _compute_audio_score(audio_metrics, profile)
                editability_score = _compute_editability_score(
                    duration_sec,
                    near_silence_cut,
                    audio_metrics["voice_activity"],
                    profile,
                )
                fallback_content_score, fallback_hook_score, fallback_story_score = _fallback_content_score(
                    duration_sec,
                    near_silence_cut,
                    audio_metrics["voice_activity"],
                    profile,
                )

                style_boost = _compute_style_boost(
                    style_profile,
                    fallback_content_score,
                    audio_score,
                    visual_score,
                    editability_score,
                )
                score_breakdown = combine_intelligent_score(
                    content_score=fallback_content_score,
                    audio_score=audio_score,
                    visual_score=visual_score,
                    editability_score=editability_score,
                    style_boost=style_boost,
                )

                hard_reject_reason = resolve_hard_reject_reason(
                    quality_flags=quality_flags,
                    audio_metrics=audio_metrics,
                    content_score=fallback_content_score,
                    audio_score=audio_score,
                )
                hard_reject_reason = _relax_hard_reject_reason(
                    profile=profile,
                    hard_reject_reason=hard_reject_reason,
                    content_score=fallback_content_score,
                    audio_metrics=audio_metrics,
                    semantic_locked=False,
                )

                tags = _derive_tags(
                    content_score=fallback_content_score,
                    hook_score=fallback_hook_score,
                    story_score=fallback_story_score,
                    audio_metrics=audio_metrics,
                    quality_flags=quality_flags,
                    editability_score=editability_score,
                    duration_sec=duration_sec,
                    ai_tags=[],
                    hard_reject_reason=hard_reject_reason,
                    profile=profile,
                )
                reasons = _build_reasons(
                    content_score=fallback_content_score,
                    hook_score=fallback_hook_score,
                    audio_score=audio_score,
                    visual_score=visual_score,
                    editability_score=editability_score,
                    audio_metrics=audio_metrics,
                    quality_flags=quality_flags,
                    profile=profile,
                )

                candidate = {
                    "id": str(uuid.uuid4()),
                    "job_id": job_id,
                    "project_id": project_id,
                    "asset_id": asset["id"],
                    "filename": asset["filename"],
                    "asset_path": str(asset_path),
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "score": score_breakdown.total,
                    "reasons": reasons,
                    "quality_flags": quality_flags,
                    "audio_metrics": audio_metrics,
                    "score_breakdown": {
                        "content": score_breakdown.content,
                        "audio": score_breakdown.audio,
                        "visual": score_breakdown.visual,
                        "editability": score_breakdown.editability,
                        "style_boost": score_breakdown.style_boost,
                        "total": score_breakdown.total,
                    },
                    "hook_score": fallback_hook_score,
                    "story_score": fallback_story_score,
                    "tags": tags,
                    "hard_reject_reason": hard_reject_reason,
                    "transcript_snippet": "",
                    "content_summary": "",
                    "created_at": datetime.now(UTC).isoformat(),
                }

                if candidate["hard_reject_reason"]:
                    _set_progress(job_id, phase_progress)
                    continue
                candidates.append(candidate)
                _set_progress(job_id, phase_progress)

        if _is_job_cancelled(job_id):
            return

        if not candidates:
            if planner_enabled and not settings.gemini_local_fallback_enabled:
                _mark_job_failed(
                    job_id,
                    "Gemini planner did not return usable clips. Local fallback is disabled.",
                )
            else:
                _mark_job_failed(job_id, "No usable candidates generated from uploaded assets")
            return

        candidates = _dedupe_candidates(candidates)
        candidates = sorted(candidates, key=lambda item: item["score"], reverse=True)[:prefilter_count]

        # Single-request mode: planner output is final. Skip extra Gemini semantic/rerank passes.
        top_n = 0
        top_candidates: list[dict[str, Any]] = []

        for idx, candidate in enumerate(top_candidates):
            if _is_job_cancelled(job_id):
                return
            visual_signals, expressive_audio_signals = _collect_segment_signals(
                video_path=Path(candidate["asset_path"]),
                start_ms=int(candidate["start_ms"]),
                end_ms=int(candidate["end_ms"]),
            )
            candidate["visual_signals"] = visual_signals
            candidate["expressive_audio_signals"] = expressive_audio_signals

            try:
                semantic = analyze_segment_content_with_gemini(
                    video_path=Path(candidate["asset_path"]),
                    start_ms=candidate["start_ms"],
                    end_ms=candidate["end_ms"],
                    quality_flags=candidate["quality_flags"],
                    audio_metrics=candidate["audio_metrics"],
                    visual_signals=visual_signals,
                    expressive_audio_signals=expressive_audio_signals,
                    profile=profile,
                )
            except Exception:
                semantic = {
                    "transcript": "",
                    "summary": "",
                    "content_score": candidate["score_breakdown"]["content"],
                    "hook_score": candidate["hook_score"],
                    "story_score": candidate["story_score"],
                    "duplicate_score": 0.1,
                    "tags": [],
                }

            content_score = _semantic_content_score(profile, semantic)
            local_signal_score = _signal_strength(visual_signals, expressive_audio_signals)
            if profile == STREAM_SHORTS_PROFILE:
                content_score = _clamp01(content_score + 0.14 * (local_signal_score - 0.40))
            elif profile == VLOG_SHORTS_PROFILE:
                content_score = _clamp01(content_score + 0.12 * (local_signal_score - 0.40))
            elif profile == TRAILER_CINEMATIC_PROFILE:
                content_score = _clamp01(content_score + 0.11 * (local_signal_score - 0.40))
            elif profile == TRAILER_DIALOGUE_PROFILE:
                content_score = _clamp01(content_score + 0.10 * (local_signal_score - 0.40))
            else:
                content_score = _clamp01(content_score + 0.08 * (local_signal_score - 0.40))
            style_boost = _compute_style_boost(
                style_profile,
                content_score,
                candidate["score_breakdown"]["audio"],
                candidate["score_breakdown"]["visual"],
                candidate["score_breakdown"]["editability"],
            )
            updated_breakdown = combine_intelligent_score(
                content_score=content_score,
                audio_score=candidate["score_breakdown"]["audio"],
                visual_score=candidate["score_breakdown"]["visual"],
                editability_score=candidate["score_breakdown"]["editability"],
                style_boost=style_boost,
            )

            hard_reject_reason = resolve_hard_reject_reason(
                quality_flags=candidate["quality_flags"],
                audio_metrics=candidate["audio_metrics"],
                content_score=content_score,
                audio_score=candidate["score_breakdown"]["audio"],
            )
            hard_reject_reason = _relax_hard_reject_reason(
                profile=profile,
                hard_reject_reason=hard_reject_reason,
                content_score=content_score,
                audio_metrics=candidate["audio_metrics"],
                semantic_locked=bool(candidate.get("semantic_locked")),
            )

            candidate["transcript_snippet"] = str(semantic.get("transcript", ""))
            candidate["content_summary"] = str(semantic.get("summary", ""))
            candidate["hook_score"] = float(semantic.get("hook_score", candidate["hook_score"]))
            candidate["story_score"] = float(semantic.get("story_score", candidate["story_score"]))
            candidate["score_breakdown"] = {
                "content": updated_breakdown.content,
                "audio": updated_breakdown.audio,
                "visual": updated_breakdown.visual,
                "editability": updated_breakdown.editability,
                "style_boost": updated_breakdown.style_boost,
                "total": updated_breakdown.total,
            }
            candidate["score"] = updated_breakdown.total
            candidate["hard_reject_reason"] = hard_reject_reason
            candidate["tags"] = _derive_tags(
                content_score=updated_breakdown.content,
                hook_score=candidate["hook_score"],
                story_score=candidate["story_score"],
                audio_metrics=candidate["audio_metrics"],
                quality_flags=candidate["quality_flags"],
                editability_score=updated_breakdown.editability,
                duration_sec=max(0.1, (candidate["end_ms"] - candidate["start_ms"]) / 1000.0),
                ai_tags=list(semantic.get("tags", [])),
                hard_reject_reason=hard_reject_reason,
                profile=profile,
            )
            candidate["reasons"] = _build_reasons(
                content_score=updated_breakdown.content,
                hook_score=candidate["hook_score"],
                audio_score=updated_breakdown.audio,
                visual_score=updated_breakdown.visual,
                editability_score=updated_breakdown.editability,
                audio_metrics=candidate["audio_metrics"],
                quality_flags=candidate["quality_flags"],
                profile=profile,
            )

            progress = 0.70 + ((idx + 1) / max(1, top_n)) * 0.25
            _set_progress(job_id, progress)

        if top_candidates:
            rerank_input = [
                {
                    **candidate,
                    "transcript": candidate.get("transcript_snippet", ""),
                    "summary": candidate.get("content_summary", ""),
                }
                for candidate in top_candidates
            ]
            try:
                rerank_rows = rerank_candidates_with_gemini(rerank_input, profile=profile)
            except Exception:
                rerank_rows = {}

            for candidate in top_candidates:
                rerank_payload = rerank_rows.get(candidate["id"])
                if not rerank_payload:
                    continue

                rerank_reason = str(rerank_payload.get("reason", "")).strip()
                if rerank_reason and rerank_reason not in candidate["reasons"]:
                    candidate["reasons"] = [rerank_reason, *candidate["reasons"]][:5]

                allowed_tags = set(_profile_tag_allowlist(profile))
                rerank_tags = [
                    str(tag).strip().lower()
                    for tag in rerank_payload.get("tags", [])
                    if str(tag).strip() and (profile == MAIN_PROFILE or str(tag).strip().lower() in allowed_tags)
                ]
                merged_tags = [
                    str(tag).strip().lower()
                    for tag in candidate["tags"]
                    if str(tag).strip() and (profile == MAIN_PROFILE or str(tag).strip().lower() in allowed_tags)
                ]
                for tag in rerank_tags:
                    if tag not in merged_tags:
                        merged_tags.append(tag)
                if profile != MAIN_PROFILE and not merged_tags:
                    merged_tags = ["discard"]
                candidate["tags"] = merged_tags[:7]

                if not bool(rerank_payload.get("keep", True)):
                    if profile in {MAIN_PROFILE, VLOG_SHORTS_PROFILE}:
                        # For vlog workflows keep more options visible; apply soft penalty instead of hard discard.
                        penalized_total = max(0.0, min(1.0, float(candidate["score"]) * 0.84))
                        candidate["score"] = round(penalized_total, 4)
                        candidate["score_breakdown"]["total"] = round(penalized_total, 4)
                        if "semantic_low_priority" not in candidate["reasons"]:
                            candidate["reasons"] = ["semantic_low_priority", *candidate["reasons"]][:5]
                    else:
                        candidate["hard_reject_reason"] = candidate["hard_reject_reason"] or "semantic_discard"
                    continue

                current_breakdown = candidate["score_breakdown"]
                def safe_score(raw: Any, default: float) -> float:
                    try:
                        value = float(raw)
                    except (TypeError, ValueError):
                        return max(0.0, min(1.0, default))
                    return max(0.0, min(1.0, value))

                rerank_content = safe_score(rerank_payload.get("content_score"), current_breakdown["content"])
                rerank_hook = safe_score(rerank_payload.get("hook_score"), candidate["hook_score"])
                rerank_story = safe_score(rerank_payload.get("story_score"), candidate["story_score"])
                rerank_energy = safe_score(rerank_payload.get("energy_score"), 0.5)
                rerank_style_fit = safe_score(rerank_payload.get("style_fit"), 0.5)
                rerank_duplicate = safe_score(rerank_payload.get("duplicate_score"), 0.1)
                local_signal_score = _signal_strength(
                    candidate.get("visual_signals", {}),
                    candidate.get("expressive_audio_signals", {}),
                )

                blended_content = max(
                    0.0,
                    min(
                        1.0,
                        0.48 * current_breakdown["content"]
                        + 0.40 * rerank_content
                        + 0.10 * rerank_energy
                        + (
                            0.10
                            if profile == STREAM_SHORTS_PROFILE
                            else 0.09
                            if profile == VLOG_SHORTS_PROFILE
                            else 0.08
                            if profile == TRAILER_CINEMATIC_PROFILE
                            else 0.075
                            if profile == TRAILER_DIALOGUE_PROFILE
                            else 0.06
                        )
                        * local_signal_score
                        - 0.14 * rerank_duplicate,
                    ),
                )
                style_signal_boost = (rerank_style_fit - 0.5) * 0.06
                learned_style_boost = _compute_style_boost(
                    style_profile,
                    blended_content,
                    current_breakdown["audio"],
                    current_breakdown["visual"],
                    current_breakdown["editability"],
                )
                final_style_boost = max(-0.12, min(0.12, learned_style_boost + style_signal_boost))

                reranked_breakdown = combine_intelligent_score(
                    content_score=blended_content,
                    audio_score=current_breakdown["audio"],
                    visual_score=current_breakdown["visual"],
                    editability_score=current_breakdown["editability"],
                    style_boost=final_style_boost,
                )

                candidate["hook_score"] = rerank_hook
                candidate["story_score"] = rerank_story
                candidate["score_breakdown"] = {
                    "content": reranked_breakdown.content,
                    "audio": reranked_breakdown.audio,
                    "visual": reranked_breakdown.visual,
                    "editability": reranked_breakdown.editability,
                    "style_boost": reranked_breakdown.style_boost,
                    "total": reranked_breakdown.total,
                }
                candidate["score"] = reranked_breakdown.total

        filtered = [candidate for candidate in candidates if not candidate["hard_reject_reason"]]
        if not filtered:
            _mark_job_failed(job_id, "All candidates were rejected by quality rules")
            return

        keep_multiplier = max(1.0, float(settings.planner_keep_multiplier))
        keep_limit = target_final_count
        if settings.gemini_global_planner_enabled and profile in {MAIN_PROFILE, VLOG_SHORTS_PROFILE}:
            keep_limit = max(
                target_final_count,
                int(round(target_final_count * keep_multiplier)),
                int(profile_cfg["target_final_min"]),
            )

        ordered = sorted(filtered, key=lambda item: item["score"], reverse=True)[: max(1, keep_limit)]
        for rank, candidate in enumerate(ordered, start=1):
            candidate["rank_index"] = rank

        if _is_job_cancelled(job_id):
            return
        with db() as conn:
            conn.execute("DELETE FROM candidates WHERE job_id = ?", (job_id,))
            for candidate in ordered:
                conn.execute(
                    """
                    INSERT INTO candidates (
                        id, job_id, project_id, asset_id, start_ms, end_ms, score,
                        reasons, quality_flags, audio_metrics, score_breakdown, tags,
                        hard_reject_reason, transcript_snippet, content_summary,
                        review_status, rank_index, timeline_order, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (
                        candidate["id"],
                        job_id,
                        project_id,
                        candidate["asset_id"],
                        candidate["start_ms"],
                        candidate["end_ms"],
                        candidate["score"],
                        json.dumps(candidate["reasons"], ensure_ascii=False),
                        json.dumps(candidate["quality_flags"], ensure_ascii=False),
                        json.dumps(candidate["audio_metrics"], ensure_ascii=False),
                        json.dumps(candidate["score_breakdown"], ensure_ascii=False),
                        json.dumps(candidate["tags"], ensure_ascii=False),
                        candidate["hard_reject_reason"],
                        candidate["transcript_snippet"],
                        candidate["content_summary"],
                        candidate["rank_index"],
                        candidate["rank_index"],
                        candidate["created_at"],
                    ),
                )

        _mark_job_completed(job_id)
    except Exception as exc:  # pragma: no cover
        _mark_job_failed(job_id, str(exc))
