# API (FastAPI)

## Setup

```bash
cd apps/api
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Important env vars:
- `ALLOW_CLOUD_AI=true|false`
- `GEMINI_MODEL=...`
- `GEMINI_MAX_SEGMENTS=36`
- `GEMINI_AUDIO_EXCERPT_SEC=18`

## Run

```bash
uvicorn app.main:app --reload --port 8000
```

## Test

```bash
pytest -q
```
