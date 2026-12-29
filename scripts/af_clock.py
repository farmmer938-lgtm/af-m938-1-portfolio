#!/usr/bin/env python3
"""The AF clock: a timer and an external dead-man that lives on a public repo.

K's decision 2026-12-29: the private brain's Actions minutes are gone, so a clock inside it cannot
run (measured: AF Pulse jobs ended with zero steps, 12/12 red, while the pod was alive). This runs
on the public portfolio repo instead, where standard runners are free, and it holds **nothing from
the brain** -- no secrets, no code, no state. It reads the two public files it needs and writes one.

Exit codes (a monitor that cannot answer must be red, not silent):
    0  the pod beat is inside the budget
    3  the pod beat is older than the budget (AF is asleep)
    4  this clock's own file is unreadable (cannot measure the gap)
    5  the pod heartbeat is unreadable (cannot answer at all)

    python3 scripts/af_clock.py            # record a tick and judge the pod
    python3 scripts/af_clock.py --show     # judge only, write nothing
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLOCK = ROOT / "clock" / "af_clock.json"
HEARTBEAT = ROOT / "watch" / "heartbeat.json"
# The pod publishes its own next promise (`next_expected_epoch` = last beat + its cadence, 3.0 h
# measured on 2026-12-29). Judging the age against a fixed 90 minutes called a healthy pod asleep
# for 90 of every 180 minutes -- the same "monitor that guesses its own threshold cries wolf"
# defect the brain already paid for once. So the pod's own promise decides, with the 20-minute
# grace the trade watch already uses before it hunts. BUDGET_MIN is only the fallback for a
# heartbeat that carries no promise at all.
BUDGET_MIN = 90.0
GRACE_MIN = 20.0


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_clock() -> tuple[dict | None, bool]:
    if not CLOCK.exists():
        return None, False
    try:
        return json.loads(CLOCK.read_text(encoding="utf-8")), False
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, True


def read_heartbeat() -> tuple[dict | None, str]:
    """(heartbeat, why-not). Prefers the checked-out file; falls back to raw.githubusercontent."""
    for src, loader in (
        ("file", lambda: json.loads(HEARTBEAT.read_text(encoding="utf-8"))),
        ("url", lambda: json.loads(urllib.request.urlopen(
            "https://raw.githubusercontent.com/farmmer938-lgtm/af-m938-1-portfolio/main/watch/heartbeat.json",
            timeout=25).read().decode())),
    ):
        try:
            return loader(), ""
        except (OSError, ValueError, urllib.error.URLError) as exc:
            why = f"{src}: {type(exc).__name__}"
    return None, why


def judge(hb: dict) -> tuple[int, float]:
    """(exit code, overdue minutes). Overdue is measured against the pod's own promise."""
    epoch = float(hb.get("epoch") or 0)
    if not epoch:
        return 5, -1.0
    due = float(hb.get("next_expected_epoch") or 0)
    if due:
        overdue = (time.time() - due) / 60
        return (3 if overdue > GRACE_MIN else 0), overdue
    overdue = (time.time() - epoch) / 60 - BUDGET_MIN
    return (3 if overdue > 0 else 0), overdue


def show() -> int:
    hb, why = read_heartbeat()
    if hb is None:
        print(f"BLOCKED: cannot read the pod heartbeat ({why})", file=sys.stderr)
        return 5
    rc, overdue = judge(hb)
    if rc == 5:
        print("BLOCKED: the heartbeat has no epoch", file=sys.stderr)
        return 5
    print(f"pod beat {overdue:+.0f} min vs its own promise (grace {GRACE_MIN:.0f}) -> "
          f"{'AWAKE' if rc == 0 else 'ASLEEP'}")
    if rc:
        print(f"ASLEEP: the pod is {overdue:.0f} min past the beat it promised", file=sys.stderr)
    return rc


def record() -> int:
    prev, corrupt = read_clock()
    at = now_iso()
    gap_h = None
    if prev and prev.get("at"):
        try:
            gap_h = round((datetime.fromisoformat(at)
                           - datetime.fromisoformat(prev["at"])).total_seconds() / 3600, 2)
        except ValueError:
            corrupt = True
    hb, why = read_heartbeat()
    rc, overdue = judge(hb) if hb is not None else (5, -1.0)
    doc = {"at": at, "epoch": int(time.time()), "gap_since_previous_h": gap_h,
           "run_id": os.environ.get("GITHUB_RUN_ID", "local"),
           "event": os.environ.get("GITHUB_EVENT_NAME", "local"),
           "pod_overdue_min": round(overdue, 1) if overdue != -1.0 else None,
           "grace_min": GRACE_MIN,
           "verdict": {0: "AWAKE", 3: "ASLEEP", 5: "BLOCKED"}[rc]}
    CLOCK.parent.mkdir(parents=True, exist_ok=True)
    CLOCK.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    print(f"clock {at} event={doc['event']} gap={gap_h}h pod_overdue={doc['pod_overdue_min']}min "
          f"verdict={doc['verdict']}")
    if corrupt:
        print("BLOCKED: the previous clock file was unreadable -- the gap cannot be measured",
              file=sys.stderr)
        return 4
    if rc == 5:
        print(f"BLOCKED: cannot read the pod heartbeat ({why})", file=sys.stderr)
        return 5
    if rc == 3:
        print(f"ASLEEP: the pod is {overdue:.0f} min past the beat it promised "
              f"(grace {GRACE_MIN:.0f} min)", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(show() if "--show" in sys.argv else record())
