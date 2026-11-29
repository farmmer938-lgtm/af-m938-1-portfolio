#!/usr/bin/env bash
# Keep AF Live View (:12000) alive. Launched by af_supervisor.py; safe to run twice.
cd "$(dirname "$0")/.." || exit 1
while true; do
  if ! pgrep -f "live_view.py --port" >/dev/null; then
    setsid nohup python3 src/live_view.py --port 12000 >> /workspace/.live-view.log 2>&1 &
  fi
  sleep 30
done
