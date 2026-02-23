# Memory Bank

This directory is the persistent technical memory for ClipSense.

Last updated: 2026-02-23

## Purpose

The memory-bank documents **what is currently shipped and running**. It is not a brainstorming area.

## Contents

- `memory-bank/schema.md`
  - System architecture, data flows, storage model, API contract, and SQLite schema.
- `memory-bank/features.md`
  - Current product behavior across ingest, analysis, playback, review, export, and ops.
- `memory-bank/phases.md`
  - Delivery phases from MVP to scale/productization, with status and exit criteria.

## Update Protocol

1. Update `schema.md` first when any API contract, enum, DB table, request/response, or status behavior changes.
2. Update `features.md` when product behavior changes (UI flows, analysis logic, playback behavior, export behavior, safety guards).
3. Update `phases.md` when roadmap priorities or phase status changes.
4. After each release wave, refresh the date in this file.

## Writing Standard

- Use professional English.
- Document only verified behavior from the codebase.
- Mark non-shipped items explicitly as `planned`.
- Keep enum names and endpoint paths exactly as implemented.
- Prefer concise, operationally useful language over long narrative text.
