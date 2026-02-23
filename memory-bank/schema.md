# App Schema

## High-Level Architecture

```mermaid
flowchart LR
  U[Editor] --> W[Web App - Next.js 16]
  W --> A[API - FastAPI]
  A --> DB[(SQLite metadata.db)]
  A --> FS[(Storage: uploads/playback/tmp/exports)]
  A --> G[Gemini API]
  A --> H[(Host Media Paths: HOME or extra mappings)]
```

## Module Map

- `apps/web`
  - Project dashboard and workspace UI
  - Media Pool (`Video Picker` + `Source Path`)
  - Candidate Rack / Timeline Dock / Inspector / Export actions
- `apps/api`
  - Asset ingest and path registration
  - Playback proxy orchestration
  - Analysis orchestration (Gemini planner + local metrics)
  - Export generation (`json`, `edl`, `fcpxml`)
- `apps/api/app/services/media.py`
  - FFprobe/FFmpeg profile inspection, proxy/remux/transcode, quality and audio signal estimations
- `apps/api/app/services/analysis.py`
  - Planner flow, fallback routing, scoring, tag derivation, persistence
- `apps/api/app/services/gemini.py`
  - Full-audio planner, optional timeline fallback, profile-specific prompts, strict JSON parsing

## Purpose and Profile Contract

### Project Purposes

- `vlog_editing`
- `live_stream_highlights`
- `movie_trailer_cut`

### Analysis Profiles

- `main_vlog`
- `viral_vlog_shorts`
- `viral_stream_shorts`
- `trailer_cinematic`
- `trailer_dialogue`

### Purpose-to-Profile Mapping (Web UI)

| Purpose | Allowed Profiles | UI Default |
| --- | --- | --- |
| `vlog_editing` | `main_vlog`, `viral_vlog_shorts` | `main_vlog` |
| `live_stream_highlights` | `main_vlog`, `viral_stream_shorts` | `main_vlog` |
| `movie_trailer_cut` | `trailer_cinematic`, `trailer_dialogue` | `trailer_cinematic` |

### Tag Allowlists by Profile

| Profile | Allowed Tags |
| --- | --- |
| `main_vlog` | `hook`, `story-core`, `reaction`, `transition`, `b-roll`, `filler`, `discard` |
| `viral_vlog_shorts` | `hook`, `reaction`, `payoff`, `transition`, `filler`, `discard` |
| `viral_stream_shorts` | `rage_quit`, `loud_reaction`, `laugh_attack`, `chat_interaction`, `filler`, `discard` |
| `trailer_cinematic` | `action_peak`, `tension`, `jump_scare`, `visual_spectacle`, `discard` |
| `trailer_dialogue` | `emotional_beat`, `one_liner`, `plot_reveal`, `whisper`, `discard` |

## Storage Model

- `data/uploads`
  - Managed-upload files.
  - Path layout: `uploads/{uuid}/{original_filename}`.
  - Optional post-upload remux when data streams require normalization.
- `data/playback`
  - Browser-compatible playback proxy files.
- `data/tmp`
  - Planner audio, previews, and temporary processing files.
- `data/exports`
  - Generated `json/edl/fcpxml` files.
- `data/metadata.db`
  - SQLite metadata store.

Notes:

- API startup creates required storage directories automatically.
- External media registered via `Source Path` is not copied into storage.

## Analysis Data Flow (Current)

```mermaid
flowchart TD
  A[Asset] --> B[Silence/Speech interval preparation]
  B --> C[Optional planner signal windows]
  C --> D[Extract full audio MP3]
  D --> E{Chunked planner mode?}
  E -- long asset --> EC[Silence-boundary chunked planner]
  EC --> ES[Per-chunk Gemini stream call]
  ES --> EM[Timestamp offset reconciliation]
  E -- short asset --> EF[Single planner stream call]
  EM --> F{Planner clips available?}
  EF --> F
  F -- yes --> G[Clip-level quality/audio/signal scoring]
  F -- no and chunk fallback enabled --> H[Timeline transcript + fallback planner]
  F -- planner failed or local fallback path --> I[Local adaptive segmentation]
  H --> G
  I --> G
  G --> J[Deduplicate + sort + persist]
```

### Key Runtime Rules

- Planner execution is enabled when:
  - `GEMINI_GLOBAL_PLANNER_ENABLED=true`
  - `ALLOW_CLOUD_AI=true`
  - `GOOGLE_API_KEY` is present
- Long-asset planning uses chunk mode by default:
  - `GEMINI_PLANNER_CHUNK_ENABLED=true`
  - `GEMINI_PLANNER_CHUNK_TARGET_MS=1_200_000` (20 minutes)
- If planner returns no clips and `GEMINI_CHUNK_FALLBACK_ENABLED=true`, transcript+timeline fallback can run.
- If planner status is `error`, `empty`, or `invalid_json`, `planner_failed=True` and local fallback is forced.
- If planner succeeds and `GEMINI_LOCAL_FALLBACK_ENABLED=false`, local segmentation fallback is skipped.
- Current semantic/rerank stage is intentionally disabled in single-request mode (`top_n = 0`).
- Profile-specific prompts are used for:
  - Segment semantic scoring prompt
  - Full-audio planner prompt
  - Timeline fallback planner prompt

## Playback Data Flow

```mermaid
flowchart TD
  S[Asset selected] --> P[/v1/assets/{id}/playback-status]
  P --> R{status}
  R -- ready and master --> M[/v1/assets/{id}/media -> master]
  R -- ready and proxy --> X[/v1/assets/{id}/media -> proxy mp4]
  R -- processing --> W425[425 Playback Preparing]
  R -- failed --> E500[500 Playback Proxy Failed]
```

### Playback Strategy Rule

- `passthrough`:
  - Source is already web-compatible (`h264 4:2:0 8-bit SDR` + compatible audio/container).
- `remux`:
  - Codec is usable but container is incompatible.
- `transcode`:
  - Codec/pixel-format/HDR mismatch requires full proxy transcode.

## Export Data Flow

```mermaid
flowchart TD
  C[Accepted candidates] --> O[Timeline order]
  O --> R[Resolve runtime asset path]
  R --> M[Map to host-resolvable export path]
  M --> F[Build JSON/EDL/FCPXML]
  F --> D[data/exports/{id}.{ext}]
```

### Path Mapping Contracts

- Runtime host mapping (API media access):
  - `HOST_MEDIA_MAP_FROM -> HOST_MEDIA_MAP_TO`
  - `HOST_MEDIA_MAP_FROM_2 -> HOST_MEDIA_MAP_TO_2`
- Export path mapping (NLE import compatibility):
  - `FCPXML_PATH_MAP_FROM -> FCPXML_PATH_MAP_TO`

## DB Schema (SQLite)

### `projects`

- `id` (PK)
- `name`
- `purpose` (`vlog_editing | live_stream_highlights | movie_trailer_cut`)
- `created_at`

### `assets`

- `id` (PK)
- `project_id` (FK -> `projects.id`)
- `filename`
- `mime_type`
- `path`
- `duration_sec`
- `fps`
- `created_at`

### `analysis_jobs`

- `id` (PK)
- `project_id` (FK -> `projects.id`)
- `profile` (`main_vlog | viral_vlog_shorts | viral_stream_shorts | trailer_cinematic | trailer_dialogue`)
- `status` (`queued | running | completed | failed | cancelled`)
- `progress`
- `error_message`
- `started_at`
- `finished_at`
- `created_at`
- `updated_at`
- `scope_asset_ids` (JSON text)

### `candidates`

- `id` (PK)
- `job_id` (FK -> `analysis_jobs.id`)
- `project_id` (FK -> `projects.id`)
- `asset_id` (FK -> `assets.id`)
- `start_ms`, `end_ms`
- `score`
- `reasons` (JSON text)
- `quality_flags` (JSON text)
- `audio_metrics` (JSON text)
- `score_breakdown` (JSON text)
- `tags` (JSON text)
- `hard_reject_reason`
- `transcript_snippet`
- `content_summary`
- `review_status` (`pending | accepted | rejected`)
- `rank_index`
- `timeline_order`
- `created_at`

### `exports`

- `id` (PK)
- `project_id` (FK -> `projects.id`)
- `format` (`json | edl | fcpxml`)
- `path`
- `created_at`

## API Surface (v1)

### Health

- `GET /health`

### Projects

- `POST /v1/projects`
- `GET /v1/projects`
- `GET /v1/projects/{project_id}`
- `DELETE /v1/projects/{project_id}`

### Assets

- `POST /v1/projects/{project_id}/assets` (managed upload)
- `POST /v1/projects/{project_id}/assets/path` (no-copy source path registration)
- `GET /v1/projects/{project_id}/assets`
- `DELETE /v1/assets/{asset_id}`
- `GET /v1/assets/{asset_id}/playback-status`
- `GET|HEAD /v1/assets/{asset_id}/media`

### Analysis Jobs

- `POST /v1/projects/{project_id}/analysis-jobs`
- `GET /v1/projects/{project_id}/analysis-jobs`
- `GET /v1/analysis-jobs/{job_id}`
- `POST /v1/analysis-jobs/{job_id}/cancel`
- `DELETE /v1/analysis-jobs/{job_id}`

### Candidates

- `GET /v1/analysis-jobs/{job_id}/candidates`
- `PATCH /v1/candidates/{candidate_id}/review`
- `PATCH /v1/projects/{project_id}/timeline-order`
- `GET|HEAD /v1/candidates/{candidate_id}/media` (legacy compatibility route)
- `POST /v1/candidates/{candidate_id}/media/regenerate` (no-op/skip response)

### Export

- `POST /v1/projects/{project_id}/exports`
- `GET /v1/exports/{export_id}/download`

## Deletion and Safety Rules

- While any analysis is active (`queued` or `running`):
  - `DELETE /v1/assets/{asset_id}` returns `409`
  - `DELETE /v1/projects/{project_id}` returns `409`
- Cleanup behavior:
  - Managed upload files are deleted.
  - External source-path media files are preserved.
  - Related playback proxy, temp, and planner-audio artifacts are cleaned.
