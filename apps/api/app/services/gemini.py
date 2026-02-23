from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from typing import Any, Callable

from ..config import settings
from .media import extract_audio_chunk_bytes, extract_audio_excerpt_mp3, find_silence_boundary_ms

try:
    from google import genai
    from google.genai import types
except Exception:  # pragma: no cover
    genai = None
    types = None

MAIN_PROFILE = "main_vlog"
STREAM_SHORTS_PROFILE = "viral_stream_shorts"
VLOG_SHORTS_PROFILE = "viral_vlog_shorts"
TRAILER_CINEMATIC_PROFILE = "trailer_cinematic"
TRAILER_DIALOGUE_PROFILE = "trailer_dialogue"
logger = logging.getLogger(__name__)


def _extract_json_value(text: str) -> Any:
    start_object = text.find("{")
    end_object = text.rfind("}")
    if start_object != -1 and end_object != -1 and end_object > start_object:
        raw = text[start_object : end_object + 1]
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass

    start_list = text.find("[")
    end_list = text.rfind("]")
    if start_list == -1 or end_list == -1 or end_list <= start_list:
        return None
    try:
        return json.loads(text[start_list : end_list + 1])
    except json.JSONDecodeError:
        return None


def _extract_json_list(text: str) -> list[dict[str, Any]]:
    parsed = _extract_json_value(text)
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def _extract_json_object(text: str) -> dict[str, Any]:
    parsed = _extract_json_value(text)
    if isinstance(parsed, dict):
        return parsed
    return {}


def _clamp(value: float, min_value: float = 0.0, max_value: float = 1.0) -> float:
    return max(min_value, min(max_value, value))


def _create_client(timeout_ms: int | None = None):
    resolved_timeout = int(timeout_ms if timeout_ms is not None else settings.gemini_timeout_ms)
    return genai.Client(
        api_key=settings.google_api_key,
        http_options=types.HttpOptions(timeout=resolved_timeout),
    )


def _job_state_name(raw_state: Any) -> str:
    if raw_state is None:
        return ""
    if isinstance(raw_state, str):
        state = raw_state
    else:
        state = getattr(raw_state, "name", "") or str(raw_state)
    normalized = str(state).strip().upper()
    if "." in normalized:
        normalized = normalized.split(".")[-1]
    return normalized


def _extract_text_from_generate_response(response: Any) -> str:
    if isinstance(response, dict):
        direct = str(response.get("text", "") or "").strip()
        if direct:
            return direct
        candidates = response.get("candidates") or []
    else:
        direct = str(getattr(response, "text", "") or "").strip()
        if direct:
            return direct
        candidates = getattr(response, "candidates", None) or []

    if not candidates:
        return ""

    first_candidate = candidates[0]
    if isinstance(first_candidate, dict):
        content = first_candidate.get("content")
        parts = content.get("parts", []) if isinstance(content, dict) else []
    else:
        content = getattr(first_candidate, "content", None)
        parts = getattr(content, "parts", None) or []

    texts: list[str] = []
    for part in parts:
        if isinstance(part, dict):
            part_text = str(part.get("text", "") or "").strip()
        else:
            part_text = str(getattr(part, "text", "") or "").strip()
        if part_text:
            texts.append(part_text)
    return "\n".join(texts).strip()


def _stream_text(
    client: Any,
    model: str,
    contents: list,
    config: Any,
) -> str:
    """
    generate_content_stream kullanarak chunk'ları toplar ve tam metni döndürür.
    Büyük yanıtlarda HTTP bağlantısının canlı kalmasını sağlar, 503 riskini azaltır.
    """
    chunks: list[str] = []
    for chunk in client.models.generate_content_stream(
        model=model,
        contents=contents,
        config=config,
    ):
        if chunk.text:
            chunks.append(chunk.text)
    return "".join(chunks)


def _extract_text_from_batch_file_bytes(raw_bytes: bytes) -> str:
    if not raw_bytes:
        return ""
    decoded = raw_bytes.decode("utf-8", errors="ignore")
    if not decoded.strip():
        return ""

    try:
        payload = json.loads(decoded)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        response_payload = payload.get("response")
        if isinstance(response_payload, dict):
            text = _extract_text_from_generate_response(response_payload)
            if text:
                return text
    elif isinstance(payload, list):
        for row in payload:
            if not isinstance(row, dict):
                continue
            response_payload = row.get("response")
            if not isinstance(response_payload, dict):
                continue
            text = _extract_text_from_generate_response(response_payload)
            if text:
                return text

    for line in decoded.splitlines():
        row = line.strip()
        if not row:
            continue
        try:
            payload = json.loads(row)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        response_payload = payload.get("response")
        if not isinstance(response_payload, dict):
            continue
        text = _extract_text_from_generate_response(response_payload)
        if text:
            return text
    return ""


def _segment_prompt(
    profile: str,
    duration_sec: float,
    quality_flags: dict[str, float],
    audio_metrics: dict[str, float],
    visual_signals: dict[str, float],
    expressive_audio_signals: dict[str, float],
) -> str:
    local_signal_guide = (
        "Local signal hints (heuristic, not absolute):\n"
        "- visualSignals.motion_peak: sudden camera/body movement intensity.\n"
        "- visualSignals.scene_change_rate: pace of scene/frame-content changes.\n"
        "- visualSignals.face_presence_ratio: speaking face visibility ratio.\n"
        "- expressiveAudioSignals.laugh_likelihood: laughter/joy burst proxy.\n"
        "- expressiveAudioSignals.shout_likelihood: emphasis/raised-voice proxy.\n"
        "- expressiveAudioSignals.voice_expressivity: energetic speech variability.\n"
    )
    context_payload = (
        f"Context: segmentDurationSec={duration_sec:.2f}, "
        f"visual={json.dumps(quality_flags)}, audio={json.dumps(audio_metrics)}, "
        f"visualSignals={json.dumps(visual_signals)}, expressiveAudioSignals={json.dumps(expressive_audio_signals)}."
    )
    if profile == STREAM_SHORTS_PROFILE:
        return (
            "You are a senior Turkish live stream shorts editor.\n"
            "Evaluate this audio excerpt for viral shorts selection from live streams.\n"
            "Return STRICT JSON object only. No markdown, no extra text.\n"
            "Required schema: {"
            "\\\"transcript\\\": string,"
            "\\\"summary\\\": string,"
            "\\\"hookScore\\\": number(0-1),"
            "\\\"storyScore\\\": number(0-1),"
            "\\\"duplicateScore\\\": number(0-1),"
            "\\\"contentScore\\\": number(0-1),"
            "\\\"tags\\\": string[]"
            "}.\n"
            "Scoring rubric:\n"
            "- hookScore: sudden reaction, rage quit, laugh attack, emotionally charged start.\n"
            "- storyScore: carries a full arc with context.\n"
            "- duplicateScore: repeated takes/filler, no new point.\n"
            "- contentScore: short-form publishability and rewatch value.\n"
            "Tag rules:\n"
            f"- Use only from {json.dumps(_profile_tag_allowlist(STREAM_SHORTS_PROFILE), ensure_ascii=False)}.\n"
            "- Maximum 3 tags.\n"
            "Style rules:\n"
            "- Do NOT penalize profanity, slang, shouting, loud laughter, or emotional outbursts by default.\n"
            "- Treat those as authenticity/energy signals unless meaning is lost.\n"
            "Reliability rules:\n"
            "- Do NOT invent words; if unclear speech, keep transcript short or empty.\n"
            "- If mostly noise/silence, set low scores and include \\\"discard\\\".\n"
            + local_signal_guide
            + context_payload
        )
    if profile == VLOG_SHORTS_PROFILE:
        return (
            "You are a senior Turkish vlog shorts editor.\n"
            "Evaluate this audio excerpt for viral short-form extraction from vlog recordings.\n"
            "Return STRICT JSON object only. No markdown, no extra text.\n"
            "Required schema: {"
            "\\\"transcript\\\": string,"
            "\\\"summary\\\": string,"
            "\\\"hookScore\\\": number(0-1),"
            "\\\"storyScore\\\": number(0-1),"
            "\\\"duplicateScore\\\": number(0-1),"
            "\\\"contentScore\\\": number(0-1),"
            "\\\"tags\\\": string[]"
            "}.\n"
            "Scoring rubric:\n"
            "- hookScore: first seconds create curiosity/novelty.\n"
            "- storyScore: clip has mini setup-payoff continuity.\n"
            "- duplicateScore: repetitive narration or low-information filler.\n"
            "- contentScore: standalone short potential (emotion + clarity + pace).\n"
            "Tag rules:\n"
            f"- Use only from {json.dumps(_profile_tag_allowlist(VLOG_SHORTS_PROFILE), ensure_ascii=False)}.\n"
            "- Maximum 3 tags.\n"
            "Style rules:\n"
            "- Do NOT penalize profanity, slang, shouting, loud laughter, or emotional outbursts by default.\n"
            "- Treat those as authenticity/energy signals unless meaning is lost.\n"
            "Reliability rules:\n"
            "- Do NOT invent words; if unclear speech, keep transcript short or empty.\n"
            "- If mostly noise/silence, set low scores and include \\\"discard\\\".\n"
            + local_signal_guide
            + context_payload
        )
    if profile == TRAILER_CINEMATIC_PROFILE:
        return (
            "You are a senior Turkish movie trailer editor.\n"
            "Evaluate this excerpt for cinematic trailer moments focused on action, tension, and visual impact.\n"
            "Return STRICT JSON object only. No markdown, no extra text.\n"
            "Required schema: {"
            "\\\"transcript\\\": string,"
            "\\\"summary\\\": string,"
            "\\\"hookScore\\\": number(0-1),"
            "\\\"storyScore\\\": number(0-1),"
            "\\\"duplicateScore\\\": number(0-1),"
            "\\\"contentScore\\\": number(0-1),"
            "\\\"tags\\\": string[]"
            "}.\n"
            "Scoring rubric:\n"
            "- hookScore: immediate cinematic pull, shock, tension spike.\n"
            "- storyScore: contributes to trailer progression and stakes.\n"
            "- duplicateScore: repetitive beat with no new visual/dramatic value.\n"
            "- contentScore: high-impact trailer suitability.\n"
            "Tag rules:\n"
            f"- Use only from {json.dumps(_profile_tag_allowlist(TRAILER_CINEMATIC_PROFILE), ensure_ascii=False)}.\n"
            "- Maximum 3 tags.\n"
            "Reliability rules:\n"
            "- Do NOT invent words; if unclear speech, keep transcript short or empty.\n"
            "- If mostly noise/silence, set low scores and include \\\"discard\\\".\n"
            + local_signal_guide
            + context_payload
        )
    if profile == TRAILER_DIALOGUE_PROFILE:
        return (
            "You are a senior Turkish movie trailer dialogue editor.\n"
            "Evaluate this excerpt for emotional dialogue beats, one-liners, and plot-reveal moments.\n"
            "Return STRICT JSON object only. No markdown, no extra text.\n"
            "Required schema: {"
            "\\\"transcript\\\": string,"
            "\\\"summary\\\": string,"
            "\\\"hookScore\\\": number(0-1),"
            "\\\"storyScore\\\": number(0-1),"
            "\\\"duplicateScore\\\": number(0-1),"
            "\\\"contentScore\\\": number(0-1),"
            "\\\"tags\\\": string[]"
            "}.\n"
            "Scoring rubric:\n"
            "- hookScore: quotable line strength and immediate emotional pull.\n"
            "- storyScore: advances emotional stakes or reveals plot direction.\n"
            "- duplicateScore: repeated lines/beats with little added value.\n"
            "- contentScore: trailer dialogue impact and memorability.\n"
            "Tag rules:\n"
            f"- Use only from {json.dumps(_profile_tag_allowlist(TRAILER_DIALOGUE_PROFILE), ensure_ascii=False)}.\n"
            "- Maximum 3 tags.\n"
            "Reliability rules:\n"
            "- Do NOT invent words; if unclear speech, keep transcript short or empty.\n"
            "- If mostly noise/silence, set low scores and include \\\"discard\\\".\n"
            + local_signal_guide
            + context_payload
        )

    return (
        "You are a senior Turkish vlog story editor.\n"
        "Evaluate this audio excerpt for timeline selection in a fast-paced vlog.\n"
        "Return STRICT JSON object only. No markdown, no extra text.\n"
        "Required schema: {"
        "\\\"transcript\\\": string,"
        "\\\"summary\\\": string,"
        "\\\"hookScore\\\": number(0-1),"
        "\\\"storyScore\\\": number(0-1),"
        "\\\"duplicateScore\\\": number(0-1),"
        "\\\"contentScore\\\": number(0-1),"
        "\\\"tags\\\": string[]"
        "}.\n"
        "Scoring rubric:\n"
        "- hookScore: first seconds create curiosity/emotional pull.\n"
        "- storyScore: contributes to narrative continuity (setup/conflict/payoff/reaction).\n"
        "- duplicateScore: high only if repetitive or filler-like.\n"
        "- contentScore: overall editorial value (meaning + momentum), penalize rambling.\n"
        "Tag rules:\n"
        "- Use only from [\\\"hook\\\",\\\"story-core\\\",\\\"reaction\\\",\\\"transition\\\",\\\"b-roll\\\",\\\"filler\\\",\\\"discard\\\"].\n"
        "- Maximum 3 tags.\n"
        "Style rules:\n"
        "- Do NOT penalize profanity, slang, shouting, loud laughter, or emotional outbursts by default.\n"
        "- Treat those as authenticity/energy signals unless meaning is lost.\n"
        "Reliability rules:\n"
        "- Do NOT invent words; if unclear speech, keep transcript short or empty.\n"
        "- If mostly noise/silence, set low hook/story/content and include \\\"discard\\\".\n"
        + local_signal_guide
        + context_payload
    )


def analyze_segment_content_with_gemini(
    video_path: Path,
    start_ms: int,
    end_ms: int,
    quality_flags: dict[str, float],
    audio_metrics: dict[str, float],
    visual_signals: dict[str, float] | None = None,
    expressive_audio_signals: dict[str, float] | None = None,
    profile: str = MAIN_PROFILE,
) -> dict[str, Any]:
    """Returns transcript and semantic scores for a segment."""
    fallback = {
        "transcript": "",
        "summary": "",
        "content_score": 0.5,
        "hook_score": 0.45,
        "story_score": 0.45,
        "duplicate_score": 0.1,
        "tags": [],
    }

    if not settings.allow_cloud_ai:
        return fallback
    if not settings.google_api_key or genai is None or types is None:
        return fallback

    audio_bytes = extract_audio_excerpt_mp3(
        video_path=video_path,
        start_ms=start_ms,
        end_ms=end_ms,
        max_duration_sec=settings.gemini_audio_excerpt_sec,
    )
    if not audio_bytes:
        return fallback
    logger.info(
        "gemini.semantic.segment profile=%s audio_bytes=%d segment_ms=%d",
        profile,
        len(audio_bytes),
        max(0, end_ms - start_ms),
    )

    duration_sec = max(0.0, (end_ms - start_ms) / 1000.0)
    prompt = _segment_prompt(
        profile=profile,
        duration_sec=duration_sec,
        quality_flags=quality_flags,
        audio_metrics=audio_metrics,
        visual_signals=visual_signals or {},
        expressive_audio_signals=expressive_audio_signals or {},
    )

    client = _create_client()
    text = _stream_text(
        client,
        settings.gemini_model,
        contents=[
            types.Part.from_text(text=prompt),
            types.Part.from_bytes(data=audio_bytes, mime_type="audio/mpeg"),
        ],
        config=types.GenerateContentConfig(temperature=0.2),
    )

    payload = _extract_json_object(text)
    if not payload:
        return fallback

    def parse_score(key: str, default: float) -> float:
        try:
            value = float(payload.get(key, default))
        except (TypeError, ValueError):
            return _clamp(default)
        return _clamp(value)

    transcript = str(payload.get("transcript", ""))[:280]
    summary = str(payload.get("summary", ""))[:220]
    hook_score = parse_score("hookScore", 0.45)
    story_score = parse_score("storyScore", 0.45)
    duplicate_score = parse_score("duplicateScore", 0.1)
    content_score = parse_score("contentScore", (hook_score + story_score) / 2.0)

    tags_raw = payload.get("tags", [])
    tags = [str(tag).strip().lower()[:24] for tag in tags_raw if str(tag).strip()] if isinstance(tags_raw, list) else []

    return {
        "transcript": transcript,
        "summary": summary,
        "content_score": round(content_score, 4),
        "hook_score": round(hook_score, 4),
        "story_score": round(story_score, 4),
        "duplicate_score": round(duplicate_score, 4),
        "tags": tags[:3],
    }


def _downsample_evenly(items: list[dict[str, Any]], max_items: int) -> list[dict[str, Any]]:
    if max_items <= 0:
        return []
    if len(items) <= max_items:
        return list(items)
    result: list[dict[str, Any]] = []
    step = (len(items) - 1) / float(max_items - 1)
    for idx in range(max_items):
        pos = int(round(idx * step))
        result.append(items[min(pos, len(items) - 1)])
    return result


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


def _wait_uploaded_file_active(client: Any, file_name: str, timeout_sec: int = 120) -> dict[str, Any]:
    wait_forever = int(timeout_sec) <= 0
    deadline = time.time() + max(5, timeout_sec) if not wait_forever else None
    last_payload: dict[str, Any] = {}
    while True:
        file_obj = client.files.get(name=file_name)
        payload = file_obj.model_dump() if hasattr(file_obj, "model_dump") else {}
        last_payload = payload if isinstance(payload, dict) else {}
        state = str(last_payload.get("state", ""))
        if state.endswith("ACTIVE") or state == "ACTIVE":
            return last_payload
        if state.endswith("FAILED") or state == "FAILED":
            raise RuntimeError(f"Gemini file processing failed: {last_payload.get('error')}")
        if deadline is not None and time.time() >= deadline:
            break
        time.sleep(1.0)
    if last_payload:
        return last_payload
    raise RuntimeError("Gemini file processing timeout")


def _transcript_chunk_prompt(profile: str, chunk_start_ms: int, chunk_end_ms: int) -> str:
    profile_hint = "long-form vlog timeline"
    if profile == STREAM_SHORTS_PROFILE:
        profile_hint = "live stream highlights and reaction moments"
    elif profile == VLOG_SHORTS_PROFILE:
        profile_hint = "short-form vlog/viral moments"
    elif profile == TRAILER_CINEMATIC_PROFILE:
        profile_hint = "movie trailer - high action and visual spectacle"
    elif profile == TRAILER_DIALOGUE_PROFILE:
        profile_hint = "movie trailer - emotional and critical dialogue beats"

    return (
        "Transcribe this Turkish audio chunk and extract meaningful timed beats.\n"
        "Return STRICT JSON object only. No markdown.\n"
        "Schema: {"
        "\\\"transcript\\\": string,"
        "\\\"beats\\\": [{"
        "\\\"startSec\\\": number,"
        "\\\"endSec\\\": number,"
        "\\\"text\\\": string,"
        "\\\"energy\\\": number(0-1)"
        "}]}.\n"
        "Rules:\n"
        "- startSec/endSec are relative to THIS chunk.\n"
        "- Keep beats concise; include only meaningful speech moments.\n"
        "- Do NOT censor profanity/slang/shouting/loud laughter by default.\n"
        "- If speech is unclear, keep transcript short and beats sparse.\n"
        f"Context: profile={profile_hint}, chunkStartMs={chunk_start_ms}, chunkEndMs={chunk_end_ms}."
    )


def transcribe_video_timeline_with_gemini(
    video_path: Path,
    duration_sec: float,
    profile: str = MAIN_PROFILE,
) -> dict[str, Any]:
    fallback = {"transcript": "", "beats": []}
    if not settings.allow_cloud_ai:
        return fallback
    if not settings.google_api_key or genai is None or types is None:
        return fallback

    duration_ms = max(0, int(duration_sec * 1000.0))
    if duration_ms <= 0:
        return fallback

    base_chunk_ms = max(60_000, int(settings.gemini_transcript_chunk_sec * 1000))
    max_chunks = max(1, int(settings.gemini_transcript_max_chunks))
    effective_chunk_ms = max(base_chunk_ms, int(math.ceil(duration_ms / max_chunks)))

    chunk_ranges: list[tuple[int, int]] = []
    start_ms = 0
    while start_ms < duration_ms:
        end_ms = min(duration_ms, start_ms + effective_chunk_ms)
        chunk_ranges.append((start_ms, end_ms))
        start_ms = end_ms
    logger.info(
        "gemini.timeline.transcribe profile=%s duration_ms=%d chunks=%d",
        profile,
        duration_ms,
        len(chunk_ranges),
    )

    client = _create_client()
    transcript_parts: list[str] = []
    beats: list[dict[str, Any]] = []

    for chunk_start_ms, chunk_end_ms in chunk_ranges:
        chunk_len_sec = max(1, int(math.ceil((chunk_end_ms - chunk_start_ms) / 1000.0)))
        audio_bytes = extract_audio_excerpt_mp3(
            video_path=video_path,
            start_ms=chunk_start_ms,
            end_ms=chunk_end_ms,
            max_duration_sec=chunk_len_sec + 1,
        )
        if not audio_bytes:
            continue

        prompt = _transcript_chunk_prompt(profile=profile, chunk_start_ms=chunk_start_ms, chunk_end_ms=chunk_end_ms)
        chunk_text = _stream_text(
            client,
            settings.gemini_model,
            contents=[
                types.Part.from_text(text=prompt),
                types.Part.from_bytes(data=audio_bytes, mime_type="audio/mpeg"),
            ],
            config=types.GenerateContentConfig(temperature=0.1),
        )
        payload = _extract_json_object(chunk_text)
        if not payload:
            continue

        chunk_transcript = str(payload.get("transcript", "")).strip()
        if chunk_transcript:
            transcript_parts.append(chunk_transcript)

        beats_raw = payload.get("beats", [])
        if isinstance(beats_raw, list):
            for beat in beats_raw:
                if not isinstance(beat, dict):
                    continue
                try:
                    rel_start_sec = float(beat.get("startSec", 0.0))
                    rel_end_sec = float(beat.get("endSec", rel_start_sec + 1.0))
                    energy = _clamp(float(beat.get("energy", 0.5)))
                except (TypeError, ValueError):
                    continue
                text = str(beat.get("text", "")).strip()
                if not text:
                    continue
                abs_start_ms = chunk_start_ms + max(0, int(rel_start_sec * 1000.0))
                abs_end_ms = chunk_start_ms + max(abs_start_ms + 400, int(rel_end_sec * 1000.0))
                abs_end_ms = min(duration_ms, abs_end_ms)
                if abs_end_ms - abs_start_ms < 400:
                    continue
                beats.append(
                    {
                        "startMs": abs_start_ms,
                        "endMs": abs_end_ms,
                        "text": text[:220],
                        "energy": round(energy, 4),
                    }
                )

        if not chunk_transcript and not beats_raw:
            beats.append(
                {
                    "startMs": chunk_start_ms,
                    "endMs": chunk_end_ms,
                    "text": "",
                    "energy": 0.15,
                }
            )

    if not transcript_parts and not beats:
        return fallback

    merged_transcript = " ".join(part for part in transcript_parts if part).strip()
    beats = sorted(beats, key=lambda item: (item["startMs"], item["endMs"]))
    return {"transcript": merged_transcript, "beats": beats}


def _timeline_planner_prompt(
    profile: str,
    transcript: str,
    beats: list[dict[str, Any]],
    signal_windows: list[dict[str, Any]],
    duration_ms: int,
    target_count: int,
    min_segment_ms: int,
    max_segment_ms: int,
) -> str:
    tags = _profile_tag_allowlist(profile)
    profile_hint = "long-form vlog timeline editing"
    if profile == STREAM_SHORTS_PROFILE:
        profile_hint = "live stream highlights and viral reaction moments"
    elif profile == VLOG_SHORTS_PROFILE:
        profile_hint = "vlog viral short-form moments"
    elif profile == TRAILER_CINEMATIC_PROFILE:
        profile_hint = "movie trailer - high action and visual spectacle"
    elif profile == TRAILER_DIALOGUE_PROFILE:
        profile_hint = "movie trailer - emotional and critical dialogue beats"

    return (
        "You are a senior Turkish video editor.\n"
        "Pick final clip ranges from a full-video transcript timeline plus local signal hints.\n"
        "Return STRICT JSON object only. No markdown.\n"
        "Schema: {"
        "\\\"summary\\\": string,"
        "\\\"clips\\\": [{"
        "\\\"startMs\\\": integer,"
        "\\\"endMs\\\": integer,"
        "\\\"contentScore\\\": number(0-1),"
        "\\\"hookScore\\\": number(0-1),"
        "\\\"storyScore\\\": number(0-1),"
        "\\\"reason\\\": string,"
        "\\\"transcript\\\": string,"
        "\\\"tags\\\": string[]"
        "}]"
        "}.\n"
        "Hard rules:\n"
        f"- Clip duration must be between {min_segment_ms} and {max_segment_ms} ms.\n"
        f"- Produce around {target_count} clips (acceptable range: {max(2, int(target_count * 0.7))}-{max(3, int(target_count * 1.4))}).\n"
        "- Avoid duplicate/overlapping picks unless clearly necessary.\n"
        "- Do NOT cut in the middle of a sentence or thought; prefer natural pause boundaries.\n"
        "- If a strong conversational beat continues, keep it intact up to max duration.\n"
        "- Do NOT penalize profanity, slang, shouting, loud laughter, or emotional outbursts by default.\n"
        "- Use local signal windows only as support, not as sole decision signal.\n"
        f"- tags must be chosen from: {json.dumps(tags, ensure_ascii=False)}.\n"
        f"Context: profile={profile_hint}, videoDurationMs={duration_ms}.\n"
        f"Transcript: {json.dumps(transcript, ensure_ascii=False)}\n"
        f"TimelineBeats: {json.dumps(beats, ensure_ascii=False)}\n"
        f"LocalSignalWindows: {json.dumps(signal_windows, ensure_ascii=False)}"
    )


def _full_audio_planner_prompt(
    profile: str,
    duration_ms: int,
    target_count: int,
    min_segment_ms: int,
    max_segment_ms: int,
    signal_windows: list[dict[str, Any]],
) -> str:
    tags = _profile_tag_allowlist(profile)
    profile_hint = "long-form vlog timeline editing"
    if profile == STREAM_SHORTS_PROFILE:
        profile_hint = "live stream highlights and viral reaction moments"
    elif profile == VLOG_SHORTS_PROFILE:
        profile_hint = "vlog viral short-form moments"
    elif profile == TRAILER_CINEMATIC_PROFILE:
        profile_hint = "movie trailer - high action and visual spectacle"
    elif profile == TRAILER_DIALOGUE_PROFILE:
        profile_hint = "movie trailer - emotional and critical dialogue beats"

    return (
        "You are a senior Turkish video editor.\n"
        "Analyze the full audio to find viral clip candidates based on engagement and emotional moments.\n"
        "Return STRICT JSON object only. No markdown.\n"
        "Schema: {"
        "\\\"summary\\\": string,"
        "\\\"clips\\\": [{"
        "\\\"startMs\\\": integer,"
        "\\\"endMs\\\": integer,"
        "\\\"contentScore\\\": number(0-1),"
        "\\\"hookScore\\\": number(0-1),"
        "\\\"storyScore\\\": number(0-1),"
        "\\\"reason\\\": string,"
        "\\\"transcript\\\": string,"
        "\\\"tags\\\": string[]"
        "}]"
        "}.\n"
        "Rules:\n"
        f"- Clip duration must be between {min_segment_ms} and {max_segment_ms} ms.\n"
        f"- Produce around {target_count} clips (acceptable range: {max(2, int(target_count * 0.7))}-{max(3, int(target_count * 1.4))}).\n"
        "- Keep clips semantically strong; prefer meaningful, funny, emotional, or viral moments.\n"
        "- Do NOT cut in the middle of a sentence or thought; prefer natural pause boundaries.\n"
        "- If a strong conversational beat continues, keep it intact up to max duration.\n"
        "- Do NOT penalize profanity, slang, shouting, loud laughter, or emotional outbursts by default.\n"
        "- Do NOT over-filter for technical perfection; this is amateur vlog/live style content.\n"
        "- tags must be chosen from allowed list only.\n"
        f"Allowed tags: {json.dumps(tags, ensure_ascii=False)}.\n"
        f"Context: profile={profile_hint}, videoDurationMs={duration_ms}.\n"
        f"LocalSignalWindows: {json.dumps(signal_windows, ensure_ascii=False)}"
    )


def _sanitize_planner_payload(
    profile: str,
    payload: dict[str, Any],
    duration_ms: int,
    min_segment_ms: int,
    max_segment_ms: int,
) -> dict[str, Any]:
    tags_allowlist = set(_profile_tag_allowlist(profile))
    summary = str(payload.get("summary", ""))[:320]
    clips_raw = payload.get("clips", [])
    if not isinstance(clips_raw, list):
        return {"summary": summary, "clips": []}

    def parse_score(raw: Any, default: float) -> float:
        try:
            return _clamp(float(raw))
        except (TypeError, ValueError):
            return _clamp(default)

    sanitized: list[dict[str, Any]] = []
    for raw in clips_raw:
        if not isinstance(raw, dict):
            continue
        try:
            start_ms = int(raw.get("startMs", raw.get("start_ms", 0)))
            end_ms = int(raw.get("endMs", raw.get("end_ms", 0)))
        except (TypeError, ValueError):
            continue
        start_ms = max(0, min(start_ms, duration_ms))
        end_ms = max(start_ms + 400, min(end_ms, duration_ms))

        clip_len = end_ms - start_ms
        if clip_len < min_segment_ms:
            end_ms = min(duration_ms, start_ms + min_segment_ms)
        elif clip_len > max_segment_ms:
            end_ms = min(duration_ms, start_ms + max_segment_ms)

        if end_ms - start_ms < min_segment_ms:
            continue

        tags_raw = raw.get("tags", [])
        tags = (
            [str(tag).strip().lower()[:24] for tag in tags_raw if str(tag).strip()]
            if isinstance(tags_raw, list)
            else []
        )
        tags = [tag for tag in tags if tag in tags_allowlist][:4]

        sanitized.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "content_score": round(parse_score(raw.get("contentScore"), 0.5), 4),
                "hook_score": round(parse_score(raw.get("hookScore"), 0.45), 4),
                "story_score": round(parse_score(raw.get("storyScore"), 0.45), 4),
                "reason": str(raw.get("reason", "timeline_value"))[:180],
                "transcript": str(raw.get("transcript", ""))[:320],
                "tags": tags,
            }
        )

    sanitized = sorted(sanitized, key=lambda row: (row["start_ms"], row["end_ms"]))
    return {"summary": summary, "clips": sanitized}


def _wait_batch_job(
    client: Any,
    batch_name: str,
    poll_interval_sec: float,
    max_wait_sec: int,
    is_cancelled: Callable[[], bool] | None = None,
    on_poll: Callable[[str, int], None] | None = None,
) -> dict[str, Any]:
    poll_count = 0
    started = time.time()
    poll_every = max(1.0, float(poll_interval_sec))
    effective_max_wait = int(max_wait_sec)

    while True:
        if is_cancelled is not None and is_cancelled():
            try:
                client.batches.cancel(name=batch_name)
            except Exception:
                pass
            raise RuntimeError("cancelled_by_user")

        batch_job = client.batches.get(name=batch_name)
        state_name = _job_state_name(getattr(batch_job, "state", ""))
        poll_count += 1
        if poll_count == 1 or poll_count % 10 == 0:
            logger.info(
                "gemini.planner.full_audio batch_poll name=%s state=%s poll=%d",
                batch_name,
                state_name,
                poll_count,
            )
        if on_poll is not None:
            try:
                on_poll(state_name, poll_count)
            except Exception:
                pass

        if state_name in {"JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"}:
            logger.info("gemini.planner.full_audio batch_done name=%s state=%s", batch_name, state_name)
            payload = batch_job.model_dump() if hasattr(batch_job, "model_dump") else {}
            return payload if isinstance(payload, dict) else {}
        if state_name in {"JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"}:
            error_payload = getattr(batch_job, "error", None)
            logger.warning(
                "gemini.planner.full_audio batch_terminal name=%s state=%s error=%s",
                batch_name,
                state_name,
                error_payload,
            )
            raise RuntimeError(f"batch_terminal_state={state_name} error={error_payload}")
        if effective_max_wait > 0 and (time.time() - started) >= effective_max_wait:
            raise RuntimeError(f"batch_wait_timeout={effective_max_wait}s")

        time.sleep(poll_every)


def _extract_batch_response_text(client: Any, batch_payload: dict[str, Any]) -> str:
    dest = batch_payload.get("dest")
    if not isinstance(dest, dict):
        return ""

    inlined_responses = dest.get("inlined_responses")
    if isinstance(inlined_responses, list):
        for response_item in inlined_responses:
            if not isinstance(response_item, dict):
                continue
            item_error = response_item.get("error")
            if item_error:
                logger.warning("gemini.planner.full_audio batch_inline_error=%s", item_error)
                continue
            response_payload = response_item.get("response")
            text = _extract_text_from_generate_response(response_payload)
            if text:
                return text

    response_file_name = str(dest.get("file_name", "")).strip()
    if response_file_name:
        try:
            response_bytes = client.files.download(file=response_file_name)
            text = _extract_text_from_batch_file_bytes(response_bytes)
            if text:
                return text
        except Exception as exc:
            logger.warning(
                "gemini.planner.full_audio batch_file_download_failed file=%s error=%s",
                response_file_name,
                exc,
            )
    return ""


def _plan_clips_chunked(
    client: Any,
    model_name: str,
    audio_path: Path,
    profile: str,
    signal_payload: list[dict[str, Any]],
    duration_ms: int,
    target_count: int,
    min_segment_ms: int,
    max_segment_ms: int,
    chunk_target_ms: int,
    overlap_ms: int,
    boundary_search_ms: int,
    is_cancelled: Callable[[], bool] | None = None,
) -> str:
    """
    Büyük audio'yu sessizlik sınırlarında chunk'lara böler, her chunk'ı
    ayrı sync streaming çağrısıyla işler, sonuçları timestamp offset
    düzeltmesiyle birleştirir.
    """
    raw_boundaries = list(range(chunk_target_ms, duration_ms, chunk_target_ms))

    adjusted_cuts: list[int] = [0]
    for raw_b in raw_boundaries:
        adjusted = find_silence_boundary_ms(
            audio_path=audio_path,
            target_ms=raw_b,
            search_window_ms=boundary_search_ms,
        )
        adjusted_cuts.append(adjusted)
    adjusted_cuts.append(duration_ms)

    chunks: list[tuple[int, int]] = []
    for i in range(len(adjusted_cuts) - 1):
        c_start = adjusted_cuts[i]
        c_end = min(duration_ms, adjusted_cuts[i + 1] + overlap_ms)
        chunks.append((c_start, c_end))

    logger.info(
        "gemini.planner.chunked total_chunks=%d duration_ms=%d chunk_target_ms=%d overlap_ms=%d",
        len(chunks),
        duration_ms,
        chunk_target_ms,
        overlap_ms,
    )

    all_clips: list[dict[str, Any]] = []
    all_summaries: list[str] = []

    for chunk_idx, (c_start_ms, c_end_ms) in enumerate(chunks, start=1):
        if is_cancelled is not None and is_cancelled():
            raise RuntimeError("cancelled_by_user")

        c_duration_ms = c_end_ms - c_start_ms

        chunk_bytes = extract_audio_chunk_bytes(
            audio_path=audio_path,
            start_ms=c_start_ms,
            end_ms=c_end_ms,
        )
        if not chunk_bytes:
            logger.warning(
                "gemini.planner.chunked empty_bytes chunk=%d/%d start_ms=%d end_ms=%d",
                chunk_idx, len(chunks), c_start_ms, c_end_ms,
            )
            continue

        chunk_ratio = c_duration_ms / max(1, duration_ms)
        chunk_target = max(1, round(target_count * chunk_ratio * 1.4))

        chunk_signals = [
            {
                **w,
                "startMs": max(0, w["startMs"] - c_start_ms),
                "endMs": max(0, w["endMs"] - c_start_ms),
            }
            for w in signal_payload
            if w.get("startMs", 0) < c_end_ms and w.get("endMs", 0) > c_start_ms
        ]

        prompt = _full_audio_planner_prompt(
            profile=profile,
            duration_ms=c_duration_ms,
            target_count=chunk_target,
            min_segment_ms=min_segment_ms,
            max_segment_ms=max_segment_ms,
            signal_windows=chunk_signals,
        )

        logger.info(
            "gemini.planner.chunked chunk=%d/%d start_ms=%d end_ms=%d bytes=%d target=%d",
            chunk_idx, len(chunks), c_start_ms, c_end_ms, len(chunk_bytes), chunk_target,
        )

        try:
            chunk_text = _stream_text(
                client,
                model_name,
                contents=[
                    types.Part.from_text(text=prompt),
                    types.Part.from_bytes(data=chunk_bytes, mime_type="audio/mpeg"),
                ],
                config=types.GenerateContentConfig(temperature=0.15),
            )
        except Exception as exc:
            logger.warning(
                "gemini.planner.chunked stream_error chunk=%d/%d error=%s",
                chunk_idx, len(chunks), exc,
            )
            continue

        if not chunk_text.strip():
            continue

        chunk_payload = _extract_json_object(chunk_text)
        if not chunk_payload:
            continue

        raw_clips = chunk_payload.get("clips", [])
        if isinstance(raw_clips, list):
            for clip in raw_clips:
                if not isinstance(clip, dict):
                    continue
                try:
                    clip["startMs"] = int(clip.get("startMs", clip.get("start_ms", 0))) + c_start_ms
                    clip["endMs"] = int(clip.get("endMs", clip.get("end_ms", 0))) + c_start_ms
                except (TypeError, ValueError):
                    pass
            all_clips.extend(raw_clips)

        chunk_summary = str(chunk_payload.get("summary", "")).strip()
        if chunk_summary:
            all_summaries.append(f"[{c_start_ms // 60000}dk] {chunk_summary}")

    if not all_clips:
        return ""

    return json.dumps(
        {"summary": " | ".join(all_summaries[:4]), "clips": all_clips},
        ensure_ascii=False,
    )


def _plan_video_clips_from_audio_file_with_gemini_sync(
    client: Any,
    model_name: str,
    audio_path: Path,
    prompt: str,
) -> str:
    audio_bytes = audio_path.read_bytes()
    if not audio_bytes:
        raise RuntimeError("empty_audio_file")

    return _stream_text(
        client,
        model_name,
        contents=[
            types.Part.from_text(text=prompt),
            types.Part.from_bytes(data=audio_bytes, mime_type="audio/mpeg"),
        ],
        config=types.GenerateContentConfig(temperature=0.15),
    )


def _plan_video_clips_from_audio_file_with_gemini_batch(
    client: Any,
    model_name: str,
    audio_path: Path,
    prompt: str,
    is_cancelled: Callable[[], bool] | None = None,
    on_poll: Callable[[str, int], None] | None = None,
) -> str:
    uploaded = client.files.upload(file=str(audio_path))
    uploaded_name = str(getattr(uploaded, "name", "") or "")
    batch_name = ""
    try:
        if uploaded_name:
            _wait_uploaded_file_active(
                client=client,
                file_name=uploaded_name,
                timeout_sec=int(settings.gemini_file_active_timeout_sec),
            )
        inlined_request = types.InlinedRequest(
            contents=[
                types.Part.from_text(text=prompt),
                uploaded,
            ],
            config=types.GenerateContentConfig(temperature=0.15),
        )
        batch_job = client.batches.create(
            model=model_name,
            src=[inlined_request],
        )
        batch_name = str(getattr(batch_job, "name", "") or "")
        if not batch_name:
            raise RuntimeError("batch_name_missing")

        batch_payload = _wait_batch_job(
            client=client,
            batch_name=batch_name,
            poll_interval_sec=float(settings.gemini_planner_batch_poll_interval_sec),
            max_wait_sec=int(settings.gemini_planner_batch_max_wait_sec),
            is_cancelled=is_cancelled,
            on_poll=on_poll,
        )
        return _extract_batch_response_text(client=client, batch_payload=batch_payload)
    finally:
        if batch_name:
            try:
                client.batches.delete(name=batch_name)
            except Exception:
                pass
        if uploaded_name:
            try:
                client.files.delete(name=uploaded_name)
            except Exception:
                pass


def plan_video_clips_from_audio_file_with_gemini(
    audio_path: Path,
    profile: str,
    signal_windows: list[dict[str, Any]],
    duration_sec: float,
    target_count: int,
    min_segment_ms: int,
    max_segment_ms: int,
    is_cancelled: Callable[[], bool] | None = None,
    on_poll: Callable[[str, int], None] | None = None,
) -> dict[str, Any]:
    fallback = {
        "summary": "",
        "clips": [],
        "planner_status": "fallback",
        "planner_error": None,
    }
    if not settings.allow_cloud_ai:
        return fallback
    if not settings.google_api_key or genai is None or types is None:
        return fallback
    if not audio_path.exists() or audio_path.stat().st_size <= 0:
        return fallback

    duration_ms = max(0, int(duration_sec * 1000.0))
    if duration_ms <= 0:
        return fallback

    def safe_float(raw: Any, default: float) -> float:
        try:
            return float(raw)
        except (TypeError, ValueError):
            return float(default)

    def safe_int(raw: Any, default: int) -> int:
        try:
            return int(raw)
        except (TypeError, ValueError):
            return int(default)

    signal_payload = _downsample_evenly(
        [
            {
                "startMs": int(max(0, safe_int(row.get("start_ms", 0), 0))),
                "endMs": int(max(0, safe_int(row.get("end_ms", 0), 0))),
                "motionPeak": round(_clamp(safe_float(row.get("motion_peak", 0.0), 0.0)), 4),
                "sceneChangeRate": round(_clamp(safe_float(row.get("scene_change_rate", 0.0), 0.0)), 4),
                "facePresenceRatio": round(_clamp(safe_float(row.get("face_presence_ratio", 0.0), 0.0)), 4),
                "laughLikelihood": round(_clamp(safe_float(row.get("laugh_likelihood", 0.0), 0.0)), 4),
                "shoutLikelihood": round(_clamp(safe_float(row.get("shout_likelihood", 0.0), 0.0)), 4),
                "voiceExpressivity": round(_clamp(safe_float(row.get("voice_expressivity", 0.0), 0.0)), 4),
                "signalScore": round(_clamp(safe_float(row.get("signal_score", 0.0), 0.0)), 4),
            }
            for row in signal_windows
            if isinstance(row, dict)
        ],
        max_items=max(10, int(settings.gemini_planner_max_signal_windows)),
    )

    prompt = _full_audio_planner_prompt(
        profile=profile,
        duration_ms=duration_ms,
        target_count=max(2, target_count),
        min_segment_ms=max(1000, min_segment_ms),
        max_segment_ms=max(min_segment_ms + 1000, max_segment_ms),
        signal_windows=signal_payload,
    )

    planner_timeout_ms = int(settings.gemini_planner_timeout_ms)
    client = _create_client(timeout_ms=planner_timeout_ms)
    response_text = ""
    audio_size_bytes = int(audio_path.stat().st_size)
    model_name = settings.gemini_model

    chunk_target_ms = max(300_000, int(settings.gemini_planner_chunk_target_ms))
    num_chunks = max(1, int(math.ceil(duration_ms / chunk_target_ms)))
    use_chunking = bool(settings.gemini_planner_chunk_enabled) and num_chunks > 1

    batch_mode = bool(settings.gemini_planner_batch_enabled) and not use_chunking
    batch_min_bytes = max(0, int(settings.gemini_planner_batch_min_bytes))
    if batch_mode and batch_min_bytes > 0 and audio_size_bytes < batch_min_bytes:
        batch_mode = False

    logger.info(
        "gemini.planner.full_audio profile=%s duration_ms=%d target_count=%d audio_bytes=%d model=%s use_chunking=%s num_chunks=%d batch_mode=%s",
        profile,
        duration_ms,
        max(2, target_count),
        audio_size_bytes,
        model_name,
        use_chunking,
        num_chunks,
        batch_mode,
    )

    try:
        if use_chunking:
            response_text = _plan_clips_chunked(
                client=client,
                model_name=model_name,
                audio_path=audio_path,
                profile=profile,
                signal_payload=signal_payload,
                duration_ms=duration_ms,
                target_count=max(2, target_count),
                min_segment_ms=max(1000, min_segment_ms),
                max_segment_ms=max(min_segment_ms + 1000, max_segment_ms),
                chunk_target_ms=chunk_target_ms,
                overlap_ms=max(30_000, int(settings.gemini_planner_chunk_overlap_ms)),
                boundary_search_ms=max(30_000, int(settings.gemini_planner_chunk_boundary_search_ms)),
                is_cancelled=is_cancelled,
            )
        elif batch_mode:
            response_text = _plan_video_clips_from_audio_file_with_gemini_batch(
                client=client,
                model_name=model_name,
                audio_path=audio_path,
                prompt=prompt,
                is_cancelled=is_cancelled,
                on_poll=on_poll,
            )
        else:
            response_text = _plan_video_clips_from_audio_file_with_gemini_sync(
                client=client,
                model_name=model_name,
                audio_path=audio_path,
                prompt=prompt,
            )
    except Exception as exc:
        logger.warning(
            "gemini.planner.full_audio failed profile=%s model=%s error=%s",
            profile,
            model_name,
            exc,
        )
        return {
            **fallback,
            "planner_status": "error",
            "planner_error": str(exc)[:300],
        }

    if not response_text.strip():
        logger.warning(
            "gemini.planner.full_audio empty_response profile=%s model=%s",
            profile,
            model_name,
        )
        return {
            **fallback,
            "planner_status": "empty",
            "planner_error": "empty_response",
        }

    payload = _extract_json_object(response_text)
    if not payload:
        logger.warning("gemini.planner.full_audio invalid_json profile=%s", profile)
        return {
            **fallback,
            "planner_status": "invalid_json",
            "planner_error": "invalid_json",
        }

    sanitized = _sanitize_planner_payload(
        profile=profile,
        payload=payload,
        duration_ms=duration_ms,
        min_segment_ms=min_segment_ms,
        max_segment_ms=max_segment_ms,
    )
    return {
        "summary": sanitized.get("summary", ""),
        "clips": sanitized.get("clips", []),
        "planner_status": "ok",
        "planner_error": None,
    }


def plan_video_clips_from_timeline_with_gemini(
    profile: str,
    transcript: str,
    beats: list[dict[str, Any]],
    signal_windows: list[dict[str, Any]],
    duration_sec: float,
    target_count: int,
    min_segment_ms: int,
    max_segment_ms: int,
) -> dict[str, Any]:
    fallback = {"summary": "", "clips": []}
    if not settings.allow_cloud_ai:
        return fallback
    if not settings.google_api_key or genai is None or types is None:
        return fallback

    duration_ms = max(0, int(duration_sec * 1000.0))
    if duration_ms <= 0:
        return fallback

    transcript_text = str(transcript or "").strip()
    if not transcript_text and not beats:
        return fallback

    def safe_float(raw: Any, default: float) -> float:
        try:
            return float(raw)
        except (TypeError, ValueError):
            return float(default)

    def safe_int(raw: Any, default: int) -> int:
        try:
            return int(raw)
        except (TypeError, ValueError):
            return int(default)

    transcript_text = transcript_text[: max(0, int(settings.gemini_planner_transcript_chars))]
    beats_payload = _downsample_evenly(
        [
            {
                "startMs": int(max(0, safe_int(beat.get("startMs", 0), 0))),
                "endMs": int(max(0, safe_int(beat.get("endMs", 0), 0))),
                "text": str(beat.get("text", ""))[:220],
                "energy": round(_clamp(safe_float(beat.get("energy", 0.5), 0.5)), 4),
            }
            for beat in beats
            if isinstance(beat, dict)
        ],
        max_items=max(10, int(settings.gemini_planner_max_beats)),
    )
    signal_payload = _downsample_evenly(
        [
            {
                "startMs": int(max(0, safe_int(row.get("start_ms", 0), 0))),
                "endMs": int(max(0, safe_int(row.get("end_ms", 0), 0))),
                "motionPeak": round(_clamp(safe_float(row.get("motion_peak", 0.0), 0.0)), 4),
                "sceneChangeRate": round(_clamp(safe_float(row.get("scene_change_rate", 0.0), 0.0)), 4),
                "facePresenceRatio": round(_clamp(safe_float(row.get("face_presence_ratio", 0.0), 0.0)), 4),
                "laughLikelihood": round(_clamp(safe_float(row.get("laugh_likelihood", 0.0), 0.0)), 4),
                "shoutLikelihood": round(_clamp(safe_float(row.get("shout_likelihood", 0.0), 0.0)), 4),
                "voiceExpressivity": round(_clamp(safe_float(row.get("voice_expressivity", 0.0), 0.0)), 4),
                "signalScore": round(_clamp(safe_float(row.get("signal_score", 0.0), 0.0)), 4),
            }
            for row in signal_windows
            if isinstance(row, dict)
        ],
        max_items=max(10, int(settings.gemini_planner_max_signal_windows)),
    )

    prompt = _timeline_planner_prompt(
        profile=profile,
        transcript=transcript_text,
        beats=beats_payload,
        signal_windows=signal_payload,
        duration_ms=duration_ms,
        target_count=max(2, target_count),
        min_segment_ms=max(1000, min_segment_ms),
        max_segment_ms=max(min_segment_ms + 1000, max_segment_ms),
    )

    client = _create_client(timeout_ms=settings.gemini_planner_timeout_ms)
    text = _stream_text(
        client,
        settings.gemini_model,
        contents=[types.Part.from_text(text=prompt)],
        config=types.GenerateContentConfig(temperature=0.15),
    )

    payload = _extract_json_object(text)
    if not payload:
        return fallback

    sanitized = _sanitize_planner_payload(
        profile=profile,
        payload=payload,
        duration_ms=duration_ms,
        min_segment_ms=min_segment_ms,
        max_segment_ms=max_segment_ms,
    )
    return {
        "summary": sanitized.get("summary", ""),
        "clips": sanitized.get("clips", []),
    }


def _rerank_prompt(profile: str, payload: list[dict[str, Any]]) -> str:
    common = (
        "You are a Turkish vlog editor making KEEP/DISCARD decisions from transcript-first candidate snippets.\n"
        "Return STRICT JSON array only. No markdown. No extra text.\n"
        "Each item schema: {"
        "\\\"id\\\": string,"
        "\\\"keep\\\": boolean,"
        "\\\"contentScore\\\": number(0-1),"
        "\\\"hookScore\\\": number(0-1),"
        "\\\"storyScore\\\": number(0-1),"
        "\\\"energyScore\\\": number(0-1),"
        "\\\"styleFit\\\": number(0-1),"
        "\\\"duplicateScore\\\": number(0-1),"
        "\\\"reason\\\": string,"
        "\\\"tags\\\": string[]"
        "}.\n"
        "Important style policy:\n"
        "- Do NOT penalize profanity, slang, shouting, loud laughter, or emotional outbursts by default.\n"
        "- In these channels, those are often authenticity/energy signals.\n"
        "- Penalize only when meaning is unclear, repetitive filler dominates, or technical quality makes clip unusable.\n"
        "Local signal policy:\n"
        "- Use localVisualSignals and localExpressiveAudioSignals as supportive evidence for energy/moment peaks.\n"
        "- These are heuristic signals, so do not override clear transcript meaning.\n"
        "Decision policy:\n"
        "- keep=true for clips with clear meaning, momentum, or memorable reaction value.\n"
        "- keep=false only for low-information filler, repetitive duplicates, unintelligible speech, or no narrative value.\n"
    )

    if profile == STREAM_SHORTS_PROFILE:
        return (
            common
            + "Profile context: live stream highlights and creator reaction moments.\n"
            "Prioritize rage moments, loud reactions, laugh bursts, and strong chat interaction beats.\n"
            "Allowed tags: [\\\"rage_quit\\\",\\\"loud_reaction\\\",\\\"laugh_attack\\\",\\\"chat_interaction\\\",\\\"filler\\\",\\\"discard\\\"].\n"
            f"Candidates: {json.dumps(payload, ensure_ascii=False)}"
        )
    if profile == VLOG_SHORTS_PROFILE:
        return (
            common
            + "Profile context: short-form vlog moments.\n"
            "Prioritize curiosity hooks, emotional reactions, and clean setup-payoff beats.\n"
            "Allowed tags: [\\\"hook\\\",\\\"reaction\\\",\\\"payoff\\\",\\\"transition\\\",\\\"filler\\\",\\\"discard\\\"].\n"
            f"Candidates: {json.dumps(payload, ensure_ascii=False)}"
        )
    if profile == TRAILER_CINEMATIC_PROFILE:
        return (
            common
            + "Profile context: movie trailer cinematic and action peaks.\n"
            "Prioritize visual spectacle, high action, jump scares, and tension building moments.\n"
            "Allowed tags: [\\\"action_peak\\\",\\\"tension\\\",\\\"jump_scare\\\",\\\"visual_spectacle\\\",\\\"discard\\\"].\n"
            f"Candidates: {json.dumps(payload, ensure_ascii=False)}"
        )
    if profile == TRAILER_DIALOGUE_PROFILE:
        return (
            common
            + "Profile context: movie trailer emotional and critical dialogue beats.\n"
            "Prioritize one-liners, emotional beats, plot reveals, and intense dialogue.\n"
            "Allowed tags: [\\\"emotional_beat\\\",\\\"one_liner\\\",\\\"plot_reveal\\\",\\\"whisper\\\",\\\"discard\\\"].\n"
            f"Candidates: {json.dumps(payload, ensure_ascii=False)}"
        )
    return (
        common
        + "Profile context: long-form vlog timeline building.\n"
        "Prioritize narrative continuity, meaningful moments, and reusable edit anchors.\n"
        "Allowed tags: [\\\"hook\\\",\\\"story-core\\\",\\\"reaction\\\",\\\"transition\\\",\\\"b-roll\\\",\\\"filler\\\",\\\"discard\\\"].\n"
        f"Candidates: {json.dumps(payload, ensure_ascii=False)}"
    )


def rerank_candidates_with_gemini(candidates: list[dict[str, Any]], profile: str = MAIN_PROFILE) -> dict[str, dict[str, Any]]:
    """Returns {candidate_id: semantic rerank decision}."""
    if not settings.allow_cloud_ai:
        return {}
    if not settings.google_api_key or genai is None or types is None:
        return {}
    if not candidates:
        return {}

    payload = [
        {
            "id": c["id"],
            "transcript": str(c.get("transcript", ""))[:320],
            "summary": str(c.get("summary", ""))[:220],
            "durationSec": round((c["end_ms"] - c["start_ms"]) / 1000, 2),
            "baseScore": c["score"],
            "baseReasons": c.get("reasons", []),
            "qualityFlags": c["quality_flags"],
            "audioMetrics": {
                "clarity": float(c.get("audio_metrics", {}).get("clarity", 0.0)),
                "silence_ratio": float(c.get("audio_metrics", {}).get("silence_ratio", 0.0)),
                "clipping_ratio": float(c.get("audio_metrics", {}).get("clipping_ratio", 0.0)),
            },
            "localVisualSignals": c.get("visual_signals", {}),
            "localExpressiveAudioSignals": c.get("expressive_audio_signals", {}),
            "tags": c.get("tags", []),
        }
        for c in candidates[:120]
    ]
    prompt = _rerank_prompt(profile=profile, payload=payload)

    client = _create_client()
    text = _stream_text(
        client,
        settings.gemini_model,
        contents=[types.Part.from_text(text=prompt)],
        config=types.GenerateContentConfig(temperature=0.1),
    )

    rows = _extract_json_list(text)
    result: dict[str, dict[str, Any]] = {}

    for row in rows:
        candidate_id = str(row.get("id", "")).strip()
        if not candidate_id:
            continue
        keep = bool(row.get("keep", True))
        reason = str(row.get("reason", "semantic_review"))[:160]

        def parse_score(raw: Any, default: float) -> float:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return _clamp(value)

        content_score = parse_score(row.get("contentScore"), 0.5)
        hook_score = parse_score(row.get("hookScore"), 0.45)
        story_score = parse_score(row.get("storyScore"), 0.45)
        energy_score = parse_score(row.get("energyScore"), 0.5)
        style_fit = parse_score(row.get("styleFit"), 0.5)
        duplicate_score = parse_score(row.get("duplicateScore"), 0.1)

        tags_raw = row.get("tags", [])
        tags = [str(tag).strip().lower()[:24] for tag in tags_raw if str(tag).strip()] if isinstance(tags_raw, list) else []

        result[candidate_id] = {
            "keep": keep,
            "reason": reason,
            "content_score": round(content_score, 4),
            "hook_score": round(hook_score, 4),
            "story_score": round(story_score, 4),
            "energy_score": round(energy_score, 4),
            "style_fit": round(style_fit, 4),
            "duplicate_score": round(duplicate_score, 4),
            "tags": tags[:4],
        }

    return result
