# Product Roadmap

Status date: 2026-02-23

## Phase 1 - Foundation (Completed)

Objective: establish a usable end-to-end editing workflow from ingest to export.

Delivered:

- Project creation and purpose selection
- Asset ingest and metadata persistence
- Analysis job lifecycle (`queued/running/completed/failed/cancelled`)
- Candidate review (`pending/accepted/rejected`)
- Timeline export (`json`, `edl`, `fcpxml`)

## Phase 2 - Reliability Hardening (Completed)

Objective: remove workflow blockers in long-form editor sessions.

Delivered:

- Dual ingest model (`Video Picker` managed upload + `Source Path` no-copy)
- Backend-controlled playback source strategy (`master` vs `proxy`)
- Playback status API and deterministic UI handling for `ready/processing/failed`
- Active-job deletion guards (`409` for project/asset deletion)
- Path mapping corrections for NLE export reliability
- Upload remux handling for problematic data streams (for example `timed_id3`)

## Phase 3 - Current Focus: AI Throughput + Profile Quality (In Progress)

Objective: keep analysis latency and cloud failure rates under control while improving editorial precision per profile.

Completed in this phase:

- Streaming Gemini request flow (`generate_content_stream`) for better long-response stability
- Full-audio planner flow with silence-boundary chunking for long assets
- Correct planner failure semantics (`planner_failed`) and deterministic fallback routing
- New production profiles:
  - `viral_stream_shorts`
  - `trailer_cinematic`
  - `trailer_dialogue`
- Profile-specific prompt contracts and strict tag allowlists

Remaining scope:

- Profile-level threshold calibration (precision/recall tuning)
- Telemetry for planner/fallback quality by profile and asset duration
- More accurate progress estimation for long analysis queues

Phase 3 exit criteria:

- Planner timeout/failure rate is materially lower on 60-90+ minute assets.
- Mean planner request count per asset remains close to 1 in the default path.
- Playback preparation states do not block review flow in normal operations.

## Phase 4 - Scale Architecture (Planned)

Objective: improve isolation and recoverability for heavier workloads.

Planned:

- Split heavy analysis and proxy generation into dedicated worker processes
- Retry/backoff strategy with idempotent job re-run behavior
- Export validation suite for EDL/FCPXML output quality checks
- Cache policy for proxy and metadata reuse

Phase 4 exit criteria:

- Worker split is complete and operational.
- Long-running tasks have reliable retry and failure isolation.

## Phase 5 - Productization (Planned)

Objective: evolve from single-editor workflow to team-grade product operations.

Planned:

- Authentication and workspace isolation
- Team review and approval workflow
- Usage/cost visibility dashboards
- Quota and billing guardrails

Phase 5 exit criteria:

- Multi-user, role-aware, billable SaaS baseline is operational.
