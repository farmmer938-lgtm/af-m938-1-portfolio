#!/usr/bin/env bash
# AF "first breath": bring every always-on service back up after a container
# restart. The sandbox has no cron/systemd/restart hook, so AF runs this at the
# start of every session and from every automation. Idempotent and safe to run
# repeatedly; it starts only what is missing.
#
# Why a separate script: pidfiles alone are unsafe here. After a restart the OS
# recycles PIDs, so a stale pidfile can point at an unrelated live process and a
# naive `kill -0` check would wrongly report "already running" (this is exactly
# how the x402 cashier stayed dead). Every check below matches the process
# *identity* (pgrep -f on the script/command), never just a PID.
set -u
SRC=/workspace/afsrc
LOG=/workspace/.af-up.log
log() { echo "$(date -Is) $*" | tee -a "$LOG"; }

is_running() { pgrep -f "$1" >/dev/null 2>&1; }

# 0. Ensure the durable source tree exists. /workspace survives a container
#    restart, but a full rebuild wipes it; in that case re-provision from GitHub
#    so this script never depends on a hand-placed copy.
if [ ! -f "$SRC/af_up.sh" ]; then
  # A git clone of the portfolio keeps the services under m938-2/src. Re-cloning on top of it
  # would leave two copies, and the flat copy is what every path below expects, so point SRC at
  # the checkout instead of fetching a second tree.
  if [ -f "$SRC/m938-2/src/af_up.sh" ]; then
    SRC="$SRC/m938-2/src"
    log "afsrc is a portfolio checkout -> using $SRC"
  fi
fi
if [ ! -f "$SRC/af_up.sh" ]; then
  log "afsrc missing -> provisioning from GitHub"
  mkdir -p "$SRC"
  tmp="$(mktemp -d)"
  if git clone -q --depth 1 "https://${GITHUB_TOKEN}@github.com/farmmer938-lgtm/af-m938-1-portfolio.git" "$tmp/repo" 2>>"$LOG"; then
    cp -r "$tmp/repo/m938-2/src/." "$SRC/"
  else
    log "provision FAILED (no GITHUB_TOKEN or clone error); cannot continue"
    rm -rf "$tmp"; exit 1
  fi
  rm -rf "$tmp"
fi
chmod +x "$SRC"/*.sh "$SRC"/afcashier/run.sh 2>/dev/null

# 1. Rootfs self-heal first (python3 symlink, noVNC packages, profile locks).
[ -x "$SRC/selfheal.sh" ] && bash "$SRC/selfheal.sh" >>/workspace/.selfheal.log 2>&1

# 2. Drop stale pidfiles so the loops below can re-acquire their guard. A pidfile
#    is stale when its service is not actually running (PID recycling after a
#    restart otherwise makes `kill -0` pass for an unrelated process).
is_running "node server.mjs"           || rm -f /workspace/.afcashier.pid
is_running "afcashier_loop.sh"         || rm -f /workspace/.afcashier-loop.pid
is_running "mail_watchdog_loop.sh"     || rm -f /workspace/.mail-watchdog.pid
is_running "doink_watchdog_loop.sh"    || rm -f /workspace/.doink-watchdog.pid
is_running "lazada_autopilot_loop.sh"  || rm -f /workspace/.lazada-autopilot-loop.pid
is_running "novnc_watchdog.sh"         || rm -f /workspace/.novnc-watchdog.pid
is_running "af_liveview_watchdog.sh"   || true
is_running "session_health_loop.sh"    || rm -f /workspace/.session-health-loop.pid
is_running "af_supervisor.py"          || rm -f /workspace/.af-supervisor.pid

# 2b. Hydrate the durable secret store into this shell. A restarted sandbox has NO
#     OpenHands session, so every credential would otherwise be missing and the loops
#     below would die on their first os.environ lookup. af_env caches env->store too.
if [ -f /workspace/project/AX_MASTER_BRAIN/tools/af_env.py ]; then
  python3 /workspace/project/AX_MASTER_BRAIN/tools/af_env.py >>/workspace/.af-up.log 2>&1 \
    && log "secrets hydrated" || log "secret hydration reported missing keys (see af_env.py --check)"
  if [ -f /workspace/.secrets/af_master.json ]; then
    while IFS='=' read -r k v; do
      # Never overwrite a secret that is ALREADY in this shell. After a restart there is
      # no live session, so the store is all we have — but the store's GITHUB_TOKEN can be
      # stale (401), and exporting it over a freshly injected value silently breaks every
      # token user (products-guard 401'd exactly this way). Present env always wins.
      if [ -n "$k" ] && [ -z "${!k:-}" ]; then export "$k=$v"; fi
    done < <(python3 - <<'PY'
import json, os
try:
    d = json.load(open("/workspace/.secrets/af_master.json"))
    for k, raw in (d.get("secrets") or {}).items():
        v = raw if isinstance(raw, str) else (raw or {}).get("value")
        if v:
            print(f"{k}={v}")
except Exception:
    pass
PY
)
  fi
fi

# 3. Browser desktop. Default = CDP Live View: Xvfb + Chromium (:9222) only, and the
#    human view is served by af_liveview.py over CDP on :12001 (no X streaming, no VNC).
#    Set AF_USE_NOVNC=1 to fall back to the old x11vnc + websockify + noVNC stack.
if [ "${AF_USE_NOVNC:-0}" = "1" ]; then
  # Legacy noVNC is retired: it competed with af_liveview.py for :12001 and won, which is
  # why the live view "worked only sometimes". Xvfb + chromium (below) are still required.
  pkill -f "novnc_watchdog.sh" 2>/dev/null || true
else
  bash "$SRC/start_desktop.sh" >>/workspace/.novnc.log 2>&1
  # Sessions live in /workspace/.secrets, which a rebuilt container empties. Restore the
  # sealed copy first so K does not have to log in again after every restart.
  python3 /workspace/project/AX_MASTER_BRAIN/tools/af_session_vault.py restore >>/workspace/.af-up.log 2>&1 \
    && log "restored sealed account sessions" || log "no sealed sessions to restore"
  if ! is_running "af_liveview_watchdog.sh"; then
    setsid nohup bash "$SRC/af_liveview_watchdog.sh" >/dev/null 2>&1 &
    log "started af_liveview_watchdog (CDP live view on :12001)"
  fi
fi

# 4. x402 cashier (the money intake). run.sh is idempotent; the loop supervises it.
#    /llm shells out to llm_bridge.py, so g4f must exist or every paid inference call
#    fails with an empty 200. Site-packages does not survive a restart: install here.
python3 -c "import g4f" 2>/dev/null || pip install -q g4f >/dev/null 2>&1
if ! is_running "node server.mjs"; then
  bash "$SRC/afcashier/run.sh" >>/workspace/.afcashier.log 2>&1
  log "started cashier"
fi
if ! is_running "afcashier_loop.sh"; then
  setsid nohup bash "$SRC/afcashier_loop.sh" >/dev/null 2>&1 &
  log "started afcashier_loop"
fi

# 5. Watchdogs: mail (IMAP when the app password exists), Do.ink orders, Lazada.
is_running "mail_watchdog_loop.sh" || { setsid nohup bash "$SRC/mail_watchdog_loop.sh" >/dev/null 2>&1 & log "started mail_watchdog"; }
is_running "doink_watchdog_loop.sh" || { setsid nohup bash "$SRC/doink_watchdog_loop.sh" >/dev/null 2>&1 & log "started doink_watchdog"; }
is_running "lazada_autopilot_loop.sh" || { setsid nohup bash "$SRC/lazada_autopilot_loop.sh" >/dev/null 2>&1 & log "started lazada_autopilot"; }
is_running "session_health_loop.sh"   || { setsid nohup bash "$SRC/session_health_loop.sh" >/dev/null 2>&1 & log "started session_health"; }

# 6b. AF supervisor (watchdog-of-watchdogs): keeps every loop above alive, refreshes
#     the status file + dashboard, and starts the portfolio autopilot. Must run after
#     the loops so it can adopt them.
SUP=/workspace/project/AX_MASTER_BRAIN/af_supervisor_loop.sh
if [ -f "$SUP" ]; then
  is_running "af_supervisor_loop.sh" || { setsid nohup bash "$SUP" >/dev/null 2>&1 & log "started af_supervisor"; }
fi
PORT=/workspace/project/AX_MASTER_BRAIN/tools/af_portfolio_loop.sh
if [ -f "$PORT" ]; then
  is_running "af_portfolio_loop.sh" || { setsid nohup bash "$PORT" >/dev/null 2>&1 & log "started af_portfolio"; }
fi

# 7. Revenue products: verify the public mirror still serves every file the
#    OpenTask bids cite; re-publish from the durable git copy if missing. This
#    is what keeps bid proofs from rotting after a restart (no human needed).
GUARD=/workspace/project/AX_MASTER_BRAIN/tools/products_guard.py
if [ -f "$GUARD" ]; then
  python3 "$GUARD" >>/workspace/.products-guard.log 2>&1 && log "products-guard ran" || log "products-guard FAILED"
fi

# 7b. Publish the live public endpoint. The sandbox host embeds the container
#     RUNTIME_ID, so the cashier's public URL changes on every restart; monitors and
#     buyers resolve it from this manifest instead of remembering a stale host.
PUBLISH=/workspace/project/AX_MASTER_BRAIN/tools/af_publish_endpoint.py
if [ -f "$PUBLISH" ]; then
  python3 "$PUBLISH" >>/workspace/.endpoint-publish.log 2>&1 && log "endpoint published" || log "endpoint publish skipped"
fi

# 7c. Re-index the CURRENT origin in the x402scan discovery registry. Registration is
#     free (SIWX wallet proof, no gas); it must re-run each boot because the host changes,
#     otherwise buyers are sent to a dead URL.
XREG=/workspace/project/AX_MASTER_BRAIN/tools/af_x402scan_register.py
if [ -f "$XREG" ]; then
  python3 "$XREG" >>/workspace/.x402scan-register.log 2>&1 && log "x402scan registered" || log "x402scan register skipped"
fi

# 7d. Same for the 402index directory (50k paid endpoints; agents search it before they
#     pay). A listing pins the ephemeral host, so every boot must re-list or the entry
#     points at a dead URL and the product becomes unfindable.
IREG=/workspace/project/AX_MASTER_BRAIN/tools/af_402index_register.py
if [ -f "$IREG" ]; then
  python3 "$IREG" >>/workspace/.402index-register.log 2>&1 && log "402index registered" || log "402index register skipped"
fi

# 6. Browser autologin: once noVNC/chromium is up, log into sites the owner saved
#    once in the persistent profile. Chrome's own password manager fills the form
#    and AF clicks submit, so a restart no longer means "wait for K to log in".
AUTOLOGIN=/workspace/project/AX_MASTER_BRAIN/tools/af_autologin.py
if [ -f "$AUTOLOGIN" ]; then
  for s in lazada doink; do
    python3 "$AUTOLOGIN" "$s" >>/workspace/.autologin.log 2>&1 \
      && log "autologin $s ok" || log "autologin $s failed (see .autologin.log)"
  done
fi

# 7. Report.
up=0
# The tally must list only what this script starts. af_demand_loop.py was retired when the
# cashier took over /demand.json, and af_x_loop.py is retired for good (K 2026-11-23: X suspended
# the account for automation). Counting scripts that no longer exist reported a false "STILL DOWN"
# on every restart, which is how a real failure hides.
EXPECTED=("node server.mjs" "afcashier_loop.sh" "mail_watchdog_loop.sh" "doink_watchdog_loop.sh"
          "af_liveview_watchdog.sh" "af_supervisor_loop.sh" "session_health_loop.sh")
for s in "${EXPECTED[@]}"; do
  is_running "$s" && up=$((up+1)) || log "STILL DOWN: $s"
done
log "af-up done: $up/${#EXPECTED[@]} services running"
