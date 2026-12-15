#!/usr/bin/env bash
set -e

# راه‌اندازی سرویس صدای مجازی PulseAudio داخل کانتینر
export XDG_RUNTIME_DIR=/tmp/runtime-root
mkdir -p "$XDG_RUNTIME_DIR"
chmod 700 "$XDG_RUNTIME_DIR"

pulseaudio --kill >/dev/null 2>&1 || true
pulseaudio --start --exit-idle-time=-1 --disallow-exit --log-target=stderr || true

exec uvicorn app.main:app --host 0.0.0.0 --port 8000
