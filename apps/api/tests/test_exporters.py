from app.services.exporters import build_edl_export, build_fcpxml_export, ms_to_timecode


PROJECT = {"id": "p1", "name": "Demo", "created_at": "2026-02-15T00:00:00+00:00"}
CANDIDATES = [
    {
        "id": "c1",
        "asset_id": "a1",
        "start_ms": 1000,
        "end_ms": 9000,
        "score": 0.8,
        "reasons": ["high_energy"],
        "quality_flags": {"blur": 0.1, "shake": 0.1, "noise": 0.1},
        "review_status": "accepted",
        "rank_index": 1,
        "transcript_snippet": "",
        "filename": "clip1.mp4",
        "asset_path": "/tmp/clip1.mp4",
        "asset_duration_sec": 20.0,
    }
]


def test_ms_to_timecode() -> None:
    assert ms_to_timecode(1000, fps=25) == "00:00:01:00"


def test_edl_contains_clip_name() -> None:
    edl = build_edl_export(PROJECT, CANDIDATES)
    assert "FROM CLIP NAME: clip1.mp4" in edl


def test_fcpxml_contains_asset_clip() -> None:
    xml = build_fcpxml_export(PROJECT, CANDIDATES)
    assert "<asset-clip" in xml
    assert "clip1.mp4" in xml
    assert "src=\"file:///tmp/clip1.mp4\"" in xml
