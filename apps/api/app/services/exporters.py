from __future__ import annotations

from datetime import UTC, datetime
import hashlib
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape


def ms_to_timecode(ms: int, fps: int = 25) -> str:
    total_frames = int(round((ms / 1000.0) * fps))
    frames = total_frames % fps
    seconds_total = total_frames // fps
    seconds = seconds_total % 60
    minutes_total = seconds_total // 60
    minutes = minutes_total % 60
    hours = minutes_total // 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}:{frames:02d}"


def build_json_export(project: dict[str, Any], candidates: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "project": {
            "id": project["id"],
            "name": project["name"],
            "createdAt": project["created_at"],
        },
        "createdAt": datetime.now(UTC).isoformat(),
        "segments": [
            {
                "id": c["id"],
                "assetId": c["asset_id"],
                "assetPath": c.get("asset_path"),
                "assetFileUri": _file_uri(c.get("asset_path")),
                "filename": c.get("filename"),
                "startMs": c["start_ms"],
                "endMs": c["end_ms"],
                "score": c["score"],
                "reasons": c["reasons"],
                "qualityFlags": c["quality_flags"],
                "audioMetrics": c.get("audio_metrics", {}),
                "scoreBreakdown": c.get("score_breakdown", {}),
                "tags": c.get("tags", []),
                "hardRejectReason": c.get("hard_reject_reason"),
                "reviewStatus": c["review_status"],
                "rankIndex": c["rank_index"],
                "transcriptSnippet": c["transcript_snippet"],
                "contentSummary": c.get("content_summary", ""),
            }
            for c in candidates
        ],
    }


def build_edl_export(project: dict[str, Any], candidates: list[dict[str, Any]], fps: int = 25) -> str:
    lines = [f"TITLE: {project['name']}", "FCM: NON-DROP FRAME", ""]
    timeline_cursor_ms = 0

    for idx, candidate in enumerate(candidates, start=1):
        source_in = ms_to_timecode(candidate["start_ms"], fps)
        source_out = ms_to_timecode(candidate["end_ms"], fps)
        segment_duration_ms = candidate["end_ms"] - candidate["start_ms"]
        record_in = ms_to_timecode(timeline_cursor_ms, fps)
        record_out = ms_to_timecode(timeline_cursor_ms + segment_duration_ms, fps)
        timeline_cursor_ms += segment_duration_ms

        lines.append(
            f"{idx:03d} AX       V     C        {source_in} {source_out} {record_in} {record_out}"
        )
        lines.append(f"* FROM CLIP NAME: {candidate['filename']}")
        if candidate.get("asset_path"):
            lines.append(f"* SOURCE FILE: {candidate['asset_path']}")

    return "\n".join(lines).strip() + "\n"


def _fcpx_time_from_ms(ms: int, fps: int = 25) -> str:
    total_frames = max(0, int(round((ms / 1000.0) * fps)))
    return f"{total_frames}/{fps}s"


def _file_uri(path_value: str | None) -> str:
    if not path_value:
        return "file:///missing-media"
    try:
        return Path(path_value).expanduser().resolve().as_uri()
    except Exception:
        return "file:///missing-media"


def _stable_media_sig(value: str) -> str:
    token = hashlib.md5(value.encode("utf-8")).hexdigest().upper()
    return token[:32]


def build_fcpxml_export(project: dict[str, Any], candidates: list[dict[str, Any]], fps: int = 25) -> str:
    safe_project_name = escape(str(project["name"]))

    asset_ref_by_key: dict[str, str] = {}
    asset_meta_by_ref: dict[str, dict[str, Any]] = {}

    for candidate in candidates:
        asset_id = str(candidate.get("asset_id") or "").strip()
        asset_path = str(candidate.get("asset_path") or "").strip()
        if asset_id:
            asset_key = f"id:{asset_id}"
        elif asset_path:
            asset_key = f"path:{asset_path}"
        else:
            asset_key = f"fallback:{candidate.get('filename', 'missing-media')}"

        ref = asset_ref_by_key.get(asset_key)
        if not ref:
            ref = f"r{len(asset_ref_by_key) + 1}"
            asset_ref_by_key[asset_key] = ref
            raw_sig_source = "|".join(
                [
                    str(candidate.get("asset_id") or ""),
                    asset_path,
                    str(candidate.get("filename") or ""),
                ]
            )
            asset_meta_by_ref[ref] = {
                "filename": str(candidate.get("filename") or "missing-media"),
                "asset_path": asset_path or None,
                "asset_duration_ms": 0,
                "media_sig": _stable_media_sig(raw_sig_source or ref),
            }

        computed_duration_ms = int(
            max(
                int(candidate.get("end_ms", 0)) + 1000,
                float(candidate.get("asset_duration_sec", 0.0)) * 1000.0,
            )
        )
        if computed_duration_ms > int(asset_meta_by_ref[ref]["asset_duration_ms"]):
            asset_meta_by_ref[ref]["asset_duration_ms"] = computed_duration_ms

    resources = []
    for ref, meta in asset_meta_by_ref.items():
        filename = escape(str(meta["filename"]))
        asset_duration_ms = max(1000, int(meta["asset_duration_ms"]))
        media_sig = escape(str(meta["media_sig"]))
        media_uri = escape(_file_uri(meta.get("asset_path")))
        resources.append(
            "<asset "
            f'id="{ref}" '
            f'name="{filename}" '
            f'uid="{media_sig}" '
            f'start="0s" '
            f'duration="{_fcpx_time_from_ms(asset_duration_ms, fps)}" '
            'hasVideo="1" hasAudio="1" format="r_fmt" '
            'videoSources="1" audioSources="1" audioChannels="2" audioRate="48000"'
            ">\n"
            f'      <media-rep kind="original-media" sig="{media_sig}" src="{media_uri}"/>\n'
            "    </asset>"
        )

    spine = []
    timeline_cursor_ms = 0
    for candidate in candidates:
        asset_id = str(candidate.get("asset_id") or "").strip()
        asset_path = str(candidate.get("asset_path") or "").strip()
        if asset_id:
            asset_key = f"id:{asset_id}"
        elif asset_path:
            asset_key = f"path:{asset_path}"
        else:
            asset_key = f"fallback:{candidate.get('filename', 'missing-media')}"
        ref = asset_ref_by_key.get(asset_key, "r1")

        duration_ms = candidate["end_ms"] - candidate["start_ms"]
        filename = escape(str(candidate["filename"]))
        spine.append(
            "<asset-clip "
            f'name="{filename}" '
            f'ref="{ref}" '
            f'offset="{_fcpx_time_from_ms(timeline_cursor_ms, fps)}" '
            f'start="{_fcpx_time_from_ms(candidate["start_ms"], fps)}" '
            f'duration="{_fcpx_time_from_ms(duration_ms, fps)}" '
            "/>"
        )
        timeline_cursor_ms += duration_ms

    xml = (
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
        "<fcpxml version=\"1.9\">\n"
        "  <resources>\n"
        f"    <format id=\"r_fmt\" name=\"FFVideoFormat1080p{fps}\" frameDuration=\"1/{fps}s\" width=\"1920\" height=\"1080\"/>\n"
        f"    {'\n    '.join(resources) if resources else ''}\n"
        "  </resources>\n"
        "  <library>\n"
        f"    <event name=\"{safe_project_name}\">\n"
        f"      <project name=\"{safe_project_name}\">\n"
        f"        <sequence duration=\"{_fcpx_time_from_ms(timeline_cursor_ms, fps)}\" format=\"r_fmt\" tcStart=\"0s\" tcFormat=\"NDF\">\n"
        "          <spine>\n"
        f"            {'\n            '.join(spine) if spine else ''}\n"
        "          </spine>\n"
        "        </sequence>\n"
        "      </project>\n"
        "    </event>\n"
        "  </library>\n"
        "</fcpxml>\n"
    )
    return xml
