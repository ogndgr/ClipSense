# Features (Current Behavior)

## 1) Project and Purpose Model

- Projects are created with `name` and `purpose`.
- Supported `purpose` values:
  - `vlog_editing`
  - `live_stream_highlights`
  - `movie_trailer_cut`
- The analysis profile selector is purpose-aware and constrained in the workspace UI.

Purpose-to-profile mapping:

| Purpose | Allowed Profiles | UI Default |
| --- | --- | --- |
| `vlog_editing` | `main_vlog`, `viral_vlog_shorts` | `main_vlog` |
| `live_stream_highlights` | `main_vlog`, `viral_stream_shorts` | `main_vlog` |
| `movie_trailer_cut` | `trailer_cinematic`, `trailer_dialogue` | `trailer_cinematic` |

## 2) Ingest and Asset Management

- Two ingest modes:
  - `Video Picker` (managed upload): file is stored under `data/uploads/{uuid}/{original_filename}`.
  - `Source Path` (no-copy): stores only a host absolute path; raw media is not copied.
- Managed upload post-processing:
  - If data streams such as `timed_id3` are present, upload is remuxed automatically with FFmpeg (lossless container fix when needed).
- Analysis scope:
  - Jobs may run on all assets or only selected assets (`scope_asset_ids`).
- Metadata persistence:
  - `duration_sec` and `fps` are probed and stored.
- Path validation:
  - `assets/path` accepts only absolute paths and rejects runtime-inaccessible paths.

## 3) Playback and Viewer Stability

- Playback is asset-level (`/v1/assets/{asset_id}/media`) with backend-selected source strategy.
- Playback status contract (`/v1/assets/{asset_id}/playback-status`):
  - `status`: `ready | processing | failed`
  - `source`: `master | proxy`
  - `mode`: `passthrough | remux | transcode`
- Strategy rules:
  - `passthrough`: web-compatible master can be streamed directly.
  - `remux`: codec is compatible but container is not.
  - `transcode`: codec/pixel/HDR mismatch requires H.264/AAC MP4 proxy.
- While proxy is being prepared:
  - `/media` returns `425 Playback Preparing` with `Retry-After`.
- Proxy failure:
  - `/media` returns `500 Playback Proxy Failed`.
- Viewer robustness:
  - Empty `src` assignment is avoided.
  - Source-aware error messages and manual reload path are available.

## 4) AI Analysis Pipeline (Gemini + Local Signals)

- All Gemini content calls use streaming (`generate_content_stream`) to reduce long-response timeout risk.
- Planner-first pipeline:
  - Extract full audio MP3 per asset.
  - Plan clips from full audio with profile-specific prompts.
  - For long assets, chunked planning is enabled (`GEMINI_PLANNER_CHUNK_ENABLED=true`) with silence-boundary chunking.
- Fallback behavior:
  - If planner returns no clips and `GEMINI_CHUNK_FALLBACK_ENABLED=true`, timeline transcript + planner fallback can run.
  - If planner fails (`error | empty | invalid_json`), `planner_failed=True` and local segmentation fallback is forced.
  - If planner succeeds and `GEMINI_LOCAL_FALLBACK_ENABLED=false`, local fallback is skipped.
- Current semantic mode:
  - Single-request mode is active (`top_n = 0`), so post-planner semantic/rerank passes are disabled.
- Scoring/calibration:
  - Content/audio/visual/editability weighting is profile-specific.
  - Tag derivation enforces per-profile allowlists.

### 4.1) Profile-Specific Prompting and Tag Governance

Prompt templates are specialized by profile in `apps/api/app/services/gemini.py` (`_segment_prompt`, `_full_audio_planner_prompt`, `_timeline_planner_prompt`), with strict JSON schema and allowlisted tags.

| Profile | Editorial Intent | Allowed Tags |
| --- | --- | --- |
| `main_vlog` | Long-form vlog timeline continuity | `hook`, `story-core`, `reaction`, `transition`, `b-roll`, `filler`, `discard` |
| `viral_vlog_shorts` | Viral short-form vlog beats | `hook`, `reaction`, `payoff`, `transition`, `filler`, `discard` |
| `viral_stream_shorts` | Live stream reaction/rage/funny moments | `rage_quit`, `loud_reaction`, `laugh_attack`, `chat_interaction`, `filler`, `discard` |
| `trailer_cinematic` | Action/tension/visual trailer moments | `action_peak`, `tension`, `jump_scare`, `visual_spectacle`, `discard` |
| `trailer_dialogue` | Emotional dialogue/one-liner trailer beats | `emotional_beat`, `one_liner`, `plot_reveal`, `whisper`, `discard` |

## 5) Candidate, Timeline, and Review

- Candidate listing supports cursor pagination.
- Review statuses:
  - `pending | accepted | rejected`
- Timeline constraints:
  - Only `accepted` candidates can be ordered in timeline.
  - Drag-and-drop order persists via `/v1/projects/{project_id}/timeline-order`.
- Candidate Rack behavior:
  - Grouped by asset, with collapse/expand controls and independent scroll context.

## 6) Export (JSON / EDL / FCPXML)

- Exports reference source media paths, not temporary playback proxies.
- Runtime path resolution + mapping is applied before export output.
- FCPXML:
  - Uses original media references and supports path rewriting via `FCPXML_PATH_MAP_FROM -> FCPXML_PATH_MAP_TO`.
- EDL:
  - Writes mapped source path into `* SOURCE FILE:`.
- JSON:
  - Emits `assetPath` and `assetFileUri` fields.

## 7) Deletion and Data Safety Rules

- Deletion is blocked (`409`) while analysis is `queued` or `running`:
  - `DELETE /v1/assets/{asset_id}`
  - `DELETE /v1/projects/{project_id}`
- Cleanup behavior:
  - Managed upload files are deleted.
  - External source-path media files are never deleted.
  - Related playback/tmp/planner artifacts are cleaned.

## 8) Operational Behavior

- Startup stale-job cleanup:
  - `queued/running` jobs are marked failed (worker restart recovery behavior).
- Docker runtime:
  - `api` and `web` services are started with `docker compose`.
- Storage bootstrap:
  - API auto-creates required storage directories at startup.
- Host path mapping:
  - Runtime host path mapping supports `${HOME}` and optional secondary mappings (for example external volumes).

## 9) Branding and Documentation Baseline

- The web app now uses ClipSense branding assets (`clipsense-mark.svg`, `icon.svg`) instead of default Next.js starter icons.
- Repository documentation includes platform-specific installation notes for macOS, Linux, and Windows.
