from app.services.scoring import (
    SegmentFeatures,
    combine_intelligent_score,
    overlap_ratio,
    resolve_hard_reject_reason,
    weighted_score,
)


def test_weighted_score_stays_in_range() -> None:
    features = SegmentFeatures(
        segment_id="s1",
        start_ms=0,
        end_ms=10000,
        energy=0.9,
        speech_hook=0.6,
        visual_stability=0.8,
        novelty=0.4,
        narrative_continuity=0.7,
    )
    score = weighted_score(features)
    assert 0.0 <= score <= 1.0


def test_overlap_ratio_detects_partial_overlap() -> None:
    ratio = overlap_ratio(0, 10000, 5000, 15000)
    assert round(ratio, 3) == 0.333


def test_combine_intelligent_score_applies_weights() -> None:
    result = combine_intelligent_score(
        content_score=0.8,
        audio_score=0.6,
        visual_score=0.5,
        editability_score=0.7,
        style_boost=0.04,
    )
    assert result.total > 0.0
    assert result.total <= 1.0
    assert result.content == 0.8


def test_hard_reject_detects_extreme_blur_and_shake() -> None:
    reason = resolve_hard_reject_reason(
        quality_flags={"blur": 0.95, "shake": 0.9, "noise": 0.4},
        audio_metrics={"clipping_ratio": 0.0, "silence_ratio": 0.3},
        content_score=0.7,
        audio_score=0.7,
    )
    assert reason == "extreme_blur_shake"
