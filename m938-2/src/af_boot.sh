#!/usr/bin/env bash
# AF m938-2 boot / recovery. A container restart wipes the rootfs (apt/pip pkgs,
# processes) but keeps /workspace, so this reinstalls what's missing and relaunches
# every unattended service. Idempotent — safe to run any time, from anywhere.
#
# One command to bring AF fully back:
#   bash /workspace/af-m938-1-portfolio/m938-2/src/af_boot.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
BRAIN=/workspace/project/AX_MASTER_BRAIN

# 1. noVNC desktop: Xvfb :99 + chromium (CDP :9222) + x11vnc + websockify :12001.
#    restore_novnc.sh apt-installs anything missing; start_novnc.sh clears the stale
#    Chromium SingletonLock left by the previous container host.
bash "$HERE/restore_novnc.sh"

# 2. AF supervisor — the watchdog-of-watchdogs. It health-checks the desktop and
#    (re)starts every worker loop (noVNC watchdog, Do.ink orders, Lazada onboarding,
#    rail monitor) and writes /workspace/.af-supervisor-status.json every 60s.
python3 -c "import websocket" 2>/dev/null || pip install -q websocket-client
setsid nohup bash "$BRAIN/af_supervisor_loop.sh" >/dev/null 2>&1 &

# 3. AF Live View :12000 — the browser-only UI. Started here too, not only by the
#    supervisor, so one boot command brings back every UI K opens.
python3 -c "import websocket" 2>/dev/null || pip install -q websocket-client
pgrep -f "live_view.py --port" >/dev/null || setsid nohup bash "$HERE/live_view_loop.sh" >/dev/null 2>&1 &
sleep 2

echo "AF booted: noVNC :12001 + Live View :12000 + supervisor (workers under it)"
