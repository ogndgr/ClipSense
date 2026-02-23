from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class SegmentFeatures:
    segment_id: str
    start_ms: int
    end_ms: int
    energy: float
    speech_hook: float
    visual_stability: float
    novelty: float
    narrative_continuity: float


@dataclass(slots=True)
class ScoreBreakdown:
    content: float
    audio: float
    visual: float
    editability: float
    style_boost: float
    total: float


def clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def weighted_score(features: SegmentFeatures) -> float:
    score = (
        0.35 * clamp01(features.energy)
        + 0.25 * clamp01(features.speech_hook)
        + 0.20 * clamp01(features.visual_stability)
        + 0.10 * clamp01(features.novelty)
        + 0.10 * clamp01(features.narrative_continuity)
    )
    return round(clamp01(score), 4)


def overlap_ratio(a_start: int, a_end: int, b_start: int, b_end: int) -> float:
    left = max(a_start, b_start)
    right = min(a_end, b_end)
    if right <= left:
        return 0.0
    intersection = right - left
    union = max(a_end, b_end) - min(a_start, b_start)
    if union <= 0:
        return 0.0
    return intersection / union


def combine_intelligent_score(
    content_score: float,
    audio_score: float,
    visual_score: float,
    editability_score: float,
    style_boost: float = 0.0,
) -> ScoreBreakdown:
    weighted = (
        0.40 * clamp01(content_score)
        + 0.30 * clamp01(audio_score)
        + 0.20 * clamp01(visual_score)
        + 0.10 * clamp01(editability_score)
    )
    total = clamp01(weighted + style_boost)
    return ScoreBreakdown(
        content=round(clamp01(content_score), 4),
        audio=round(clamp01(audio_score), 4),
        visual=round(clamp01(visual_score), 4),
        editability=round(clamp01(editability_score), 4),
        style_boost=round(style_boost, 4),
        total=round(total, 4),
    )


def resolve_hard_reject_reason(
    quality_flags: dict[str, float],
    audio_metrics: dict[str, float],
    content_score: float,
    audio_score: float,
) -> str | None:
    if quality_flags["blur"] > 0.9 and quality_flags["shake"] > 0.88:
        return "extreme_blur_shake"
    if audio_metrics["clipping_ratio"] > 0.08:
        return "severe_audio_clipping"
    if audio_metrics["silence_ratio"] > 0.92 and content_score < 0.45:
        return "mostly_silence"
    if audio_score < 0.18 and content_score < 0.35:
        return "low_content_audio"
    return None
