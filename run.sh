#!/usr/bin/env bash
# First time: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && cp .env.example .env
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
exec .venv/bin/uvicorn app:app --host 0.0.0.0 --port "${PORT:-7860}" --timeout-graceful-shutdown 2
