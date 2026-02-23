from __future__ import annotations

import json
import math
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
import fcntl
from typing import Any
import uuid

import cv2
import numpy as np

_FACE_CASCADE: cv2.CascadeClassifier | None = None


def run_command(command: list[str]) -> tuple[int, str, str]:
    process = subprocess.run(command, capture_output=True, text=True)
    return process.returncode, process.stdout, process.stderr


def run_binary_command(command: list[str]) -> tuple[int, bytes, bytes]:
    process = subprocess.run(command, capture_output=True)
    return process.returncode, process.stdout, process.stderr


def _safe_remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _is_valid_mp4_preview(path: Path) -> bool:
    if not path.exists() or path.stat().st_size <= 0:
        return False

    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,duration:format=duration",
        "-of",
        "json",
        str(path),
    ]
    code, out, _ = run_command(command)
    if code != 0 or not out.strip():
        return False

    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return False

    streams = payload.get("streams", [])
    if not isinstance(streams, list):
        return False
    has_video = any(isinstance(stream, dict) and stream.get("codec_type") == "video" for stream in streams)
    if not has_video:
        return False

    format_payload = payload.get("format", {})
    duration_candidates: list[float] = []
    if isinstance(format_payload, dict):
        raw = format_payload.get("duration")
        try:
            duration_candidates.append(float(raw))
        except (TypeError, ValueError):
            pass
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        raw = stream.get("duration")
        try:
            duration_candidates.append(float(raw))
        except (TypeError, ValueError):
            continue

    best_duration = max([duration for duration in duration_candidates if duration > 0.0], default=0.0)
    return best_duration >= 0.1


def _load_ffprobe_payload(video_path: Path) -> dict[str, Any]:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(video_path),
    ]
    code, out, err = run_command(command)
    if code != 0 or not out.strip():
        raise RuntimeError(f"ffprobe payload read failed: {err.strip()[:220]}")
    try:
        payload = json.loads(out)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ffprobe returned invalid json payload") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("ffprobe returned unexpected payload format")
    return payload


def _first_stream(payload: dict[str, Any], codec_type: str) -> dict[str, Any]:
    streams = payload.get("streams", [])
    if not isinstance(streams, list):
        return {}
    for stream in streams:
        if isinstance(stream, dict) and str(stream.get("codec_type", "")).lower() == codec_type:
            return stream
    return {}


def _extract_bit_depth(stream: dict[str, Any]) -> int:
    for key in ("bits_per_raw_sample", "bits_per_sample"):
        raw = stream.get(key)
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value

    pix_fmt = str(stream.get("pix_fmt", "")).lower()
    match = re.search(r"p(\d+)(?:le|be)?$", pix_fmt)
    if match:
        try:
            value = int(match.group(1))
        except ValueError:
            value = 8
        if value > 0:
            return value
    return 8


def inspect_media_profile(video_path: Path) -> dict[str, Any]:
    payload = _load_ffprobe_payload(video_path)
    format_payload = payload.get("format", {})
    if not isinstance(format_payload, dict):
        format_payload = {}

    video_stream = _first_stream(payload, "video")
    audio_stream = _first_stream(payload, "audio")

    format_name_raw = str(format_payload.get("format_name", "")).lower()
    format_names = {part.strip() for part in format_name_raw.split(",") if part.strip()}

    video_codec = str(video_stream.get("codec_name", "")).lower()
    audio_codec = str(audio_stream.get("codec_name", "")).lower()
    pix_fmt = str(video_stream.get("pix_fmt", "")).lower()
    profile = str(video_stream.get("profile", "")).lower()
    color_transfer = str(video_stream.get("color_transfer", "")).lower()
    color_primaries = str(video_stream.get("color_primaries", "")).lower()
    bit_depth = _extract_bit_depth(video_stream)

    hdr_transfer = {"smpte2084", "arib-std-b67"}
    hdr_primaries = {"bt2020"}
    is_hdr = (
        color_transfer in hdr_transfer
        or color_primaries in hdr_primaries
        or bit_depth > 8
        or "10" in profile
    )

    is_h264_420 = video_codec == "h264" and "420" in pix_fmt
    is_h264_8bit_sdr = is_h264_420 and bit_depth <= 8 and not is_hdr
    audio_web_ok = (not audio_codec) or audio_codec in {"aac", "mp3", "opus", "vorbis"}

    is_mpegts = "mpegts" in format_names
    is_mp4_family = bool(format_names & {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"})

    strategy = "transcode"
    reason = "codec_or_color_requires_transcode"
    requires_proxy = True

    if is_h264_8bit_sdr and audio_web_ok and is_mp4_family and not is_mpegts:
        strategy = "passthrough"
        reason = "already_web_compatible"
        requires_proxy = False
    elif is_h264_8bit_sdr and audio_web_ok:
        strategy = "remux"
        reason = "container_not_web_compatible"

    return {
        "strategy": strategy,
        "reason": reason,
        "requires_proxy": requires_proxy,
        "video_codec": video_codec,
        "audio_codec": audio_codec,
        "pix_fmt": pix_fmt,
        "bit_depth": bit_depth,
        "is_hdr": is_hdr,
        "format_name": format_name_raw,
    }


def is_valid_web_playback_file(path: Path) -> bool:
    return _is_valid_mp4_preview(path)


@contextmanager
def preview_generation_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = lock_path.open("a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()


def _has_data_streams(video_path: Path) -> bool:
    """ffprobe ile dosyada data stream var mı kontrol eder."""
    command = [
        "ffprobe", "-v", "error",
        "-show_entries", "stream=codec_type",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        return "data" in result.stdout
    except Exception:
        return False


def remux_clean_video(video_path: Path) -> bool:
    """
    Dosyada timed_id3 gibi data stream varsa remux ederek temizler.
    Temiz dosyalara dokunmaz. Re-encode yok — sadece stream copy.
    Başarılı olursa True, gerek yoksa veya hata olursa False döner.
    """
    if not _has_data_streams(video_path):
        return False

    tmp_path = video_path.with_suffix(".remux_tmp.mp4")
    command = [
        "ffmpeg",
        "-i", str(video_path),
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-c", "copy",
        "-f", "mp4",
        "-y",
        str(tmp_path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=3600)
        if result.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size < 1024:
            _safe_remove(tmp_path)
            return False
        tmp_path.replace(video_path)
        return True
    except Exception:
        _safe_remove(tmp_path)
        return False


def probe_duration_seconds(video_path: Path) -> float:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    code, out, _ = run_command(command)
    if code != 0:
        raise RuntimeError(f"ffprobe failed for {video_path.name}")
    try:
        return max(float(out.strip()), 0.0)
    except ValueError as exc:
        raise RuntimeError(f"Invalid duration from ffprobe for {video_path.name}") from exc


def _parse_ffprobe_rate(raw_value: str) -> float:
    cleaned = str(raw_value or "").strip()
    if not cleaned:
        return 0.0
    if "/" in cleaned:
        numerator, denominator = cleaned.split("/", 1)
        try:
            num = float(numerator)
            den = float(denominator)
            if den <= 0:
                return 0.0
            return max(num / den, 0.0)
        except ValueError:
            return 0.0
    try:
        return max(float(cleaned), 0.0)
    except ValueError:
        return 0.0


def probe_fps(video_path: Path) -> float:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=avg_frame_rate,r_frame_rate",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    code, out, _ = run_command(command)
    if code != 0:
        raise RuntimeError(f"ffprobe failed for {video_path.name}")

    lines = [line.strip() for line in out.splitlines() if line.strip()]
    for line in lines:
        fps = _parse_ffprobe_rate(line)
        if fps > 0.0:
            return fps
    return 0.0


def detect_silence_intervals(video_path: Path, noise_db: float = -34.0, min_duration: float = 0.8) -> list[tuple[float, float]]:
    command = [
        "ffmpeg",
        "-hide_banner",
        "-nostats",
        "-i",
        str(video_path),
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        "1",
        "-af",
        f"silencedetect=n={noise_db}dB:d={min_duration}",
        "-f",
        "null",
        "-",
    ]
    code, _, err = run_command(command)
    if code not in (0, 1):
        return []

    silence_starts = [float(value) for value in re.findall(r"silence_start:\s*([0-9.]+)", err)]
    silence_ends = [float(value) for value in re.findall(r"silence_end:\s*([0-9.]+)", err)]

    intervals: list[tuple[float, float]] = []
    for idx, start in enumerate(silence_starts):
        end = silence_ends[idx] if idx < len(silence_ends) else start + min_duration
        if end > start:
            intervals.append((start, end))
    return intervals


def invert_intervals(silence_intervals: list[tuple[float, float]], duration_sec: float) -> list[tuple[float, float]]:
    if duration_sec <= 0:
        return []

    if not silence_intervals:
        return [(0.0, duration_sec)]

    intervals = sorted(silence_intervals)
    speech: list[tuple[float, float]] = []

    cursor = 0.0
    for start, end in intervals:
        clamped_start = max(0.0, min(start, duration_sec))
        clamped_end = max(0.0, min(end, duration_sec))
        if clamped_start > cursor:
            speech.append((cursor, clamped_start))
        cursor = max(cursor, clamped_end)

    if cursor < duration_sec:
        speech.append((cursor, duration_sec))

    return [(start, end) for start, end in speech if end - start >= 1.0]


def merge_adjacent_intervals(
    intervals: list[tuple[float, float]],
    max_gap_sec: float = 1.2,
    min_merged_sec: float = 3.5,
) -> list[tuple[float, float]]:
    if not intervals:
        return []

    ordered = sorted(intervals, key=lambda item: item[0])
    merged: list[tuple[float, float]] = []
    current_start, current_end = ordered[0]

    for start, end in ordered[1:]:
        if start - current_end <= max_gap_sec:
            current_end = max(current_end, end)
            continue
        if current_end - current_start >= min_merged_sec:
            merged.append((current_start, current_end))
        current_start, current_end = start, end

    if current_end - current_start >= min_merged_sec:
        merged.append((current_start, current_end))

    return merged


def split_intervals(
    intervals: list[tuple[float, float]],
    min_segment_sec: float = 4.0,
    max_segment_sec: float = 75.0,
    target_segment_sec: float = 28.0,
) -> list[tuple[float, float]]:
    segments: list[tuple[float, float]] = []

    for start, end in intervals:
        length = end - start
        if length < min_segment_sec:
            continue
        if length <= max_segment_sec:
            segments.append((start, end))
            continue

        chunk_count = max(1, int(math.ceil(length / target_segment_sec)))
        chunk_size = length / chunk_count
        for chunk_index in range(chunk_count):
            chunk_start = start + chunk_index * chunk_size
            chunk_end = min(end, chunk_start + chunk_size)
            if chunk_end - chunk_start >= min_segment_sec:
                segments.append((chunk_start, chunk_end))

    return segments


def split_interval_adaptive_by_audio(
    video_path: Path,
    start_sec: float,
    end_sec: float,
    min_segment_sec: float,
    max_segment_sec: float,
    target_segment_sec: float,
    sample_rate: int = 8000,
) -> list[tuple[float, float]]:
    total_length = end_sec - start_sec
    if total_length < min_segment_sec:
        return []
    if total_length <= max_segment_sec:
        return [(start_sec, end_sec)]

    samples = extract_audio_pcm_samples(
        video_path=video_path,
        start_ms=int(start_sec * 1000),
        end_ms=int(end_sec * 1000),
        sample_rate=sample_rate,
    )
    if samples.size < sample_rate:
        return split_intervals(
            [(start_sec, end_sec)],
            min_segment_sec=min_segment_sec,
            max_segment_sec=max_segment_sec,
            target_segment_sec=target_segment_sec,
        )

    absolute_samples = np.abs(samples.astype(np.float32))
    frame_duration_sec = 0.20
    frame_size = max(1, int(sample_rate * frame_duration_sec))
    if absolute_samples.size < frame_size * 3:
        return split_intervals(
            [(start_sec, end_sec)],
            min_segment_sec=min_segment_sec,
            max_segment_sec=max_segment_sec,
            target_segment_sec=target_segment_sec,
        )

    frame_starts = np.arange(0, absolute_samples.size - frame_size + 1, frame_size)
    if frame_starts.size == 0:
        return split_intervals(
            [(start_sec, end_sec)],
            min_segment_sec=min_segment_sec,
            max_segment_sec=max_segment_sec,
            target_segment_sec=target_segment_sec,
        )

    energy = np.array(
        [float(np.mean(absolute_samples[idx: idx + frame_size])) for idx in frame_starts],
        dtype=np.float32,
    )
    smooth_window_frames = max(3, int(round(1.2 / frame_duration_sec)))
    if smooth_window_frames % 2 == 0:
        smooth_window_frames += 1
    kernel = np.ones(smooth_window_frames, dtype=np.float32) / float(smooth_window_frames)
    smooth_energy = np.convolve(energy, kernel, mode="same")
    low_energy_threshold = float(np.percentile(smooth_energy, 30))

    frame_times = start_sec + frame_starts.astype(np.float64) / float(sample_rate)
    segments: list[tuple[float, float]] = []
    cursor = start_sec

    while end_sec - cursor > max_segment_sec:
        min_cut = cursor + min_segment_sec
        max_cut = min(cursor + max_segment_sec, end_sec - min_segment_sec)
        desired_cut = min(cursor + target_segment_sec, max_cut)

        search_radius = target_segment_sec * 0.45
        search_start = max(min_cut, desired_cut - search_radius)
        search_end = min(max_cut, desired_cut + search_radius)

        indices = np.where((frame_times >= search_start) & (frame_times <= search_end))[0]
        if indices.size > 0:
            local_idx = int(indices[np.argmin(smooth_energy[indices])])
            candidate_cut = float(frame_times[local_idx])
            candidate_energy = float(smooth_energy[local_idx])
            if candidate_energy <= low_energy_threshold * 1.35:
                cut_point = candidate_cut
            else:
                cut_point = candidate_cut
        else:
            cut_point = desired_cut

        cut_point = max(min_cut, min(cut_point, max_cut))
        if cut_point - cursor < min_segment_sec:
            cut_point = min(cursor + min_segment_sec, max_cut)
        if cut_point <= cursor:
            cut_point = min(cursor + max(min_segment_sec, 0.25), max_cut)
        if cut_point <= cursor:
            break

        segments.append((cursor, cut_point))
        cursor = cut_point

    if end_sec - cursor >= min_segment_sec:
        segments.append((cursor, end_sec))
    elif segments:
        previous_start, _ = segments[-1]
        segments[-1] = (previous_start, end_sec)
    else:
        segments.append((start_sec, end_sec))

    return segments


def estimate_visual_quality(video_path: Path, start_ms: int, end_ms: int) -> dict[str, float]:
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return {"blur": 0.5, "shake": 0.5, "noise": 0.4}

    midpoint_ms = max(start_ms, int((start_ms + end_ms) / 2))
    cap.set(cv2.CAP_PROP_POS_MSEC, float(midpoint_ms))
    ok1, frame1 = cap.read()

    cap.set(cv2.CAP_PROP_POS_MSEC, float(midpoint_ms + 150))
    ok2, frame2 = cap.read()
    cap.release()

    if not ok1 or frame1 is None:
        return {"blur": 0.5, "shake": 0.5, "noise": 0.4}

    gray1 = cv2.cvtColor(frame1, cv2.COLOR_BGR2GRAY)
    lap_var = float(cv2.Laplacian(gray1, cv2.CV_64F).var())
    blur = float(np.clip(1.0 - min(lap_var / 320.0, 1.0), 0.0, 1.0))

    if ok2 and frame2 is not None:
        diff = cv2.absdiff(frame1, frame2)
        motion = float(np.mean(diff) / 255.0)
        shake = float(np.clip(motion * 1.7, 0.0, 1.0))
    else:
        shake = 0.45

    brightness = float(np.mean(gray1) / 255.0)
    noise = float(np.clip(abs(0.55 - brightness) * 1.8, 0.0, 1.0))

    return {
        "blur": round(blur, 4),
        "shake": round(shake, 4),
        "noise": round(noise, 4),
    }


def extract_audio_pcm_samples(
    video_path: Path, start_ms: int, end_ms: int, sample_rate: int = 16000
) -> np.ndarray:
    start_sec = max(0.0, start_ms / 1000.0)
    end_sec = max(start_sec + 0.2, end_ms / 1000.0)

    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{start_sec:.3f}",
        "-to",
        f"{end_sec:.3f}",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    code, out, _ = run_binary_command(command)
    if code != 0 or not out:
        return np.zeros(0, dtype=np.int16)
    return np.frombuffer(out, dtype=np.int16)


def estimate_audio_quality(video_path: Path, start_ms: int, end_ms: int) -> dict[str, float]:
    samples = extract_audio_pcm_samples(video_path, start_ms, end_ms)
    if samples.size == 0:
        return {
            "rms_db": -90.0,
            "peak_db": -90.0,
            "clipping_ratio": 0.0,
            "silence_ratio": 1.0,
            "voice_activity": 0.0,
            "clarity": 0.0,
        }

    abs_samples = np.abs(samples.astype(np.float64))
    max_amplitude = 32768.0
    eps = 1e-9

    rms = float(np.sqrt(np.mean(np.square(abs_samples))))
    peak = float(np.max(abs_samples))

    rms_db = 20.0 * math.log10(max(rms / max_amplitude, eps))
    peak_db = 20.0 * math.log10(max(peak / max_amplitude, eps))
    clipping_ratio = float(np.mean(abs_samples >= 0.98 * max_amplitude))
    silence_ratio = float(np.mean(abs_samples <= 0.015 * max_amplitude))
    voice_activity = float(np.clip(1.0 - silence_ratio, 0.0, 1.0))

    rms_score = float(np.clip((rms_db + 45.0) / 30.0, 0.0, 1.0))
    clipping_score = float(np.clip(1.0 - clipping_ratio * 12.0, 0.0, 1.0))
    silence_score = float(np.clip(1.0 - max(0.0, silence_ratio - 0.38) / 0.52, 0.0, 1.0))
    clarity = float(np.clip(0.5 * rms_score + 0.3 * clipping_score + 0.2 * silence_score, 0.0, 1.0))

    return {
        "rms_db": round(rms_db, 4),
        "peak_db": round(peak_db, 4),
        "clipping_ratio": round(clipping_ratio, 4),
        "silence_ratio": round(silence_ratio, 4),
        "voice_activity": round(voice_activity, 4),
        "clarity": round(clarity, 4),
    }


def extract_audio_excerpt_mp3(
    video_path: Path, start_ms: int, end_ms: int, max_duration_sec: int = 18
) -> bytes:
    start_sec = max(0.0, start_ms / 1000.0)
    end_sec = max(start_sec + 0.2, end_ms / 1000.0)
    clipped_end = min(end_sec, start_sec + float(max_duration_sec))

    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{start_sec:.3f}",
        "-to",
        f"{clipped_end:.3f}",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "48k",
        "-f",
        "mp3",
        "pipe:1",
    ]
    code, out, _ = run_binary_command(command)
    if code != 0:
        return b""
    return out


def extract_audio_chunk_bytes(
    audio_path: Path,
    start_ms: int,
    end_ms: int,
    sample_rate: int = 16000,
    bitrate_kbps: int = 32,
) -> bytes:
    """Büyük audio dosyasından belirli bir zaman aralığını MP3 bytes olarak döndürür."""
    start_sec = max(0.0, start_ms / 1000.0)
    end_sec = max(start_sec + 0.2, end_ms / 1000.0)
    bitrate = max(16, min(96, int(bitrate_kbps)))
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start_sec:.3f}",
        "-to", f"{end_sec:.3f}",
        "-i", str(audio_path),
        "-vn", "-ac", "1",
        "-ar", str(max(8000, int(sample_rate))),
        "-b:a", f"{bitrate}k",
        "-f", "mp3",
        "pipe:1",
    ]
    code, out, _ = run_binary_command(command)
    if code != 0 or not out:
        return b""
    return out


def find_silence_boundary_ms(
    audio_path: Path,
    target_ms: int,
    search_window_ms: int = 90_000,
    sample_rate: int = 4000,
) -> int:
    """
    target_ms etrafında ±search_window_ms/2 pencerede en sessiz noktayı bulup döndürür.
    Konuşmanın ortasında chunk kesimini önlemek için kullanılır.
    """
    half = search_window_ms // 2
    start_ms = max(0, target_ms - half)
    end_ms = target_ms + half

    samples = extract_audio_pcm_samples(audio_path, start_ms, end_ms, sample_rate=sample_rate)
    if samples.size < sample_rate:
        return target_ms

    window_samples = max(1, int(sample_rate * 0.5))
    step = max(1, window_samples // 4)
    min_rms = float("inf")
    best_offset = samples.size // 2

    for i in range(0, samples.size - window_samples + 1, step):
        window = samples[i : i + window_samples].astype(np.float64)
        rms = float(np.sqrt(np.mean(np.square(window))))
        if rms < min_rms:
            min_rms = rms
            best_offset = i + window_samples // 2

    offset_ms = int(best_offset * 1000 / sample_rate)
    return start_ms + offset_ms


def extract_full_audio_mp3(
    video_path: Path,
    output_path: Path,
    sample_rate: int = 16000,
    bitrate_kbps: int = 32,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.unlink(missing_ok=True)

    bitrate = max(16, min(96, int(bitrate_kbps)))
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(max(8000, int(sample_rate))),
        "-b:a",
        f"{bitrate}k",
        str(output_path),
    ]
    code, _, err = run_command(command)
    if code != 0 or not output_path.exists() or output_path.stat().st_size == 0:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(f"Full audio extraction failed: {err.strip()[:300]}")
    return output_path


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _get_face_cascade() -> cv2.CascadeClassifier | None:
    global _FACE_CASCADE
    if _FACE_CASCADE is not None:
        return _FACE_CASCADE
    try:
        cascade_path = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        if not cascade_path.exists():
            return None
        cascade = cv2.CascadeClassifier(str(cascade_path))
        if cascade.empty():
            return None
        _FACE_CASCADE = cascade
        return _FACE_CASCADE
    except Exception:
        return None


def estimate_structured_visual_signals(
    video_path: Path,
    start_ms: int,
    end_ms: int,
    sample_frames: int = 24,
) -> dict[str, float]:
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return {
            "motion_mean": 0.0,
            "motion_peak": 0.0,
            "scene_change_rate": 0.0,
            "face_presence_ratio": 0.0,
        }

    start_sec = max(0.0, start_ms / 1000.0)
    end_sec = max(start_sec + 0.2, end_ms / 1000.0)
    sample_count = max(8, min(sample_frames, 48))

    sample_times = np.linspace(start_sec, end_sec, num=sample_count, dtype=np.float64)
    face_cascade = _get_face_cascade()

    motion_values: list[float] = []
    scene_cut_count = 0
    face_frames = 0
    decoded_frames = 0

    prev_gray: np.ndarray | None = None
    prev_hist: np.ndarray | None = None

    for second in sample_times:
        cap.set(cv2.CAP_PROP_POS_MSEC, float(second * 1000.0))
        ok, frame = cap.read()
        if not ok or frame is None:
            continue
        decoded_frames += 1

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        if face_cascade is not None:
            small_gray = cv2.resize(gray, (0, 0), fx=0.5, fy=0.5)
            faces = face_cascade.detectMultiScale(
                small_gray,
                scaleFactor=1.1,
                minNeighbors=3,
                minSize=(28, 28),
            )
            if len(faces) > 0:
                face_frames += 1

        frame_hist = cv2.calcHist([gray], [0], None, [64], [0, 256])
        frame_hist = cv2.normalize(frame_hist, frame_hist).flatten()

        if prev_gray is not None:
            diff = cv2.absdiff(gray, prev_gray)
            motion = float(np.mean(diff) / 255.0)
            motion_values.append(motion)

            if prev_hist is not None:
                hist_similarity = float(
                    cv2.compareHist(
                        prev_hist.astype(np.float32),
                        frame_hist.astype(np.float32),
                        cv2.HISTCMP_CORREL,
                    )
                )
                if hist_similarity < 0.72 or motion > 0.22:
                    scene_cut_count += 1

        prev_gray = gray
        prev_hist = frame_hist

    cap.release()

    if decoded_frames <= 1:
        return {
            "motion_mean": 0.0,
            "motion_peak": 0.0,
            "scene_change_rate": 0.0,
            "face_presence_ratio": 0.0,
        }

    motion_mean = float(np.mean(motion_values)) if motion_values else 0.0
    motion_peak = float(np.max(motion_values)) if motion_values else 0.0
    scene_change_rate = float(scene_cut_count / max(1, decoded_frames - 1))
    face_presence_ratio = float(face_frames / max(1, decoded_frames))

    return {
        "motion_mean": round(_clamp01(motion_mean), 4),
        "motion_peak": round(_clamp01(motion_peak), 4),
        "scene_change_rate": round(_clamp01(scene_change_rate), 4),
        "face_presence_ratio": round(_clamp01(face_presence_ratio), 4),
    }


def estimate_expressive_audio_signals(
    video_path: Path,
    start_ms: int,
    end_ms: int,
    sample_rate: int = 16000,
) -> dict[str, float]:
    samples = extract_audio_pcm_samples(
        video_path=video_path,
        start_ms=start_ms,
        end_ms=end_ms,
        sample_rate=sample_rate,
    )
    if samples.size == 0:
        return {
            "laugh_likelihood": 0.0,
            "shout_likelihood": 0.0,
            "burst_density": 0.0,
            "dynamic_range": 0.0,
            "voice_expressivity": 0.0,
        }

    normalized = np.abs(samples.astype(np.float32)) / 32768.0
    frame_size = max(1, int(sample_rate * 0.04))
    hop_size = max(1, int(sample_rate * 0.02))
    if normalized.size < frame_size:
        return {
            "laugh_likelihood": 0.0,
            "shout_likelihood": 0.0,
            "burst_density": 0.0,
            "dynamic_range": 0.0,
            "voice_expressivity": 0.0,
        }

    frame_starts = np.arange(0, normalized.size - frame_size + 1, hop_size)
    if frame_starts.size == 0:
        return {
            "laugh_likelihood": 0.0,
            "shout_likelihood": 0.0,
            "burst_density": 0.0,
            "dynamic_range": 0.0,
            "voice_expressivity": 0.0,
        }

    rms_frames = np.array(
        [
            float(np.sqrt(np.mean(np.square(normalized[idx: idx + frame_size]))))
            for idx in frame_starts
        ],
        dtype=np.float32,
    )
    if rms_frames.size == 0:
        return {
            "laugh_likelihood": 0.0,
            "shout_likelihood": 0.0,
            "burst_density": 0.0,
            "dynamic_range": 0.0,
            "voice_expressivity": 0.0,
        }

    mean_rms = float(np.mean(rms_frames))
    std_rms = float(np.std(rms_frames))
    p20 = float(np.percentile(rms_frames, 20))
    p90 = float(np.percentile(rms_frames, 90))
    p98 = float(np.percentile(rms_frames, 98))
    eps = 1e-9

    burst_threshold = mean_rms + 1.5 * std_rms
    burst_density = float(np.mean(rms_frames >= burst_threshold))
    voiced_threshold = max(0.002, p20 * 1.7)
    voice_activity_ratio = float(np.mean(rms_frames >= voiced_threshold))

    dynamic_range_db = 20.0 * math.log10(max((p90 + eps) / (p20 + eps), 1.0))
    dynamic_range_score = _clamp01(dynamic_range_db / 26.0)

    shout_ratio = (p98 + eps) / max(p90 + eps, eps)
    shout_likelihood = _clamp01((shout_ratio - 1.02) / 0.55)
    voice_expressivity = _clamp01(0.55 * burst_density + 0.45 * dynamic_range_score)
    laugh_likelihood = _clamp01(0.45 * burst_density + 0.30 * dynamic_range_score + 0.25 * voice_activity_ratio)

    return {
        "laugh_likelihood": round(laugh_likelihood, 4),
        "shout_likelihood": round(shout_likelihood, 4),
        "burst_density": round(_clamp01(burst_density), 4),
        "dynamic_range": round(dynamic_range_score, 4),
        "voice_expressivity": round(voice_expressivity, 4),
    }


def ensure_web_preview(video_path: Path, preview_path: Path) -> Path:
    with preview_generation_lock(preview_path.with_suffix(".lock")):
        if preview_path.exists() and preview_path.stat().st_size > 0:
            if _is_valid_mp4_preview(preview_path):
                try:
                    if preview_path.stat().st_mtime >= video_path.stat().st_mtime:
                        return preview_path
                except OSError:
                    pass
            _safe_remove(preview_path)

        preview_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = preview_path.parent / f"{preview_path.stem}.{uuid.uuid4().hex}.tmp.mp4"
        _safe_remove(temp_path)

        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(video_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ac",
            "2",
            str(temp_path),
        ]
        code, _, err = run_command(command)
        if code != 0 or not _is_valid_mp4_preview(temp_path):
            # Secondary fallback for problematic audio streams.
            command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(video_path),
                "-map",
                "0:v:0",
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(temp_path),
            ]
            code, _, err = run_command(command)

        if code != 0 or not _is_valid_mp4_preview(temp_path):
            _safe_remove(temp_path)
            raise RuntimeError(f"Preview transcode failed: {err.strip()[:300]}")

        temp_path.replace(preview_path)
        return preview_path


def ensure_asset_playback_proxy(video_path: Path, proxy_path: Path) -> tuple[Path, str]:
    profile = inspect_media_profile(video_path)
    strategy = str(profile.get("strategy", "transcode"))
    if strategy == "passthrough":
        return video_path, strategy

    with preview_generation_lock(proxy_path.with_suffix(".lock")):
        if proxy_path.exists() and proxy_path.stat().st_size > 0:
            if _is_valid_mp4_preview(proxy_path):
                try:
                    if proxy_path.stat().st_mtime >= video_path.stat().st_mtime:
                        return proxy_path, strategy
                except OSError:
                    pass
            _safe_remove(proxy_path)

        proxy_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = proxy_path.parent / f"{proxy_path.stem}.{uuid.uuid4().hex}.tmp.mp4"
        _safe_remove(temp_path)

        errors: list[str] = []
        command_plan: list[list[str]] = []
        if strategy == "remux":
            command_plan.append(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(video_path),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0?",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(temp_path),
                ]
            )
            command_plan.append(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(video_path),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0?",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-ac",
                    "2",
                    "-movflags",
                    "+faststart",
                    str(temp_path),
                ]
            )

        command_plan.append(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(video_path),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-ac",
                "2",
                str(temp_path),
            ]
        )
        command_plan.append(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(video_path),
                "-map",
                "0:v:0",
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(temp_path),
            ]
        )

        for command in command_plan:
            code, _, err = run_command(command)
            if code == 0 and _is_valid_mp4_preview(temp_path):
                temp_path.replace(proxy_path)
                return proxy_path, strategy
            errors.append(err.strip()[:220])
            _safe_remove(temp_path)

        joined = " | ".join([entry for entry in errors if entry])[:520]
        raise RuntimeError(f"Playback proxy conversion failed: {joined}")


def ensure_candidate_preview(video_path: Path, preview_path: Path, start_ms: int, end_ms: int) -> Path:
    with preview_generation_lock(preview_path.with_suffix(".lock")):
        if preview_path.exists() and preview_path.stat().st_size > 0:
            if _is_valid_mp4_preview(preview_path):
                return preview_path
            _safe_remove(preview_path)

        preview_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = preview_path.parent / f"{preview_path.stem}.{uuid.uuid4().hex}.tmp.mp4"
        _safe_remove(temp_path)

        start_sec = max(0.0, start_ms / 1000.0)
        end_sec = max(start_sec + 0.2, end_ms / 1000.0)
        clipped_end = min(end_sec, start_sec + 50.0)
        clip_duration = max(0.2, clipped_end - start_sec)
        transcode_errors: list[str] = []

        primary_command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(video_path),
            "-ss",
            f"{start_sec:.3f}",
            "-t",
            f"{clip_duration:.3f}",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ac",
            "2",
            "-shortest",
            str(temp_path),
        ]
        code, _, err = run_command(primary_command)
        if code != 0 or not _is_valid_mp4_preview(temp_path):
            transcode_errors.append(err.strip()[:220])
            _safe_remove(temp_path)

            secondary_command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(video_path),
                "-ss",
                f"{start_sec:.3f}",
                "-t",
                f"{clip_duration:.3f}",
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-ac",
                "2",
                "-shortest",
                str(temp_path),
            ]
            code, _, err = run_command(secondary_command)

        if code != 0 or not _is_valid_mp4_preview(temp_path):
            transcode_errors.append(err.strip()[:220])
            _safe_remove(temp_path)

            no_audio_command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(video_path),
                "-ss",
                f"{start_sec:.3f}",
                "-t",
                f"{clip_duration:.3f}",
                "-map",
                "0:v:0",
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(temp_path),
            ]
            code, _, err = run_command(no_audio_command)

        if code != 0 or not _is_valid_mp4_preview(temp_path):
            transcode_errors.append(err.strip()[:220])
            _safe_remove(temp_path)
            joined = " | ".join([entry for entry in transcode_errors if entry])[:480]
            raise RuntimeError(f"Candidate preview transcode failed: {joined}")

        temp_path.replace(preview_path)
        return preview_path
