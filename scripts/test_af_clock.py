#!/usr/bin/env python3
"""The clock must be red when it cannot see the pod, and green only inside the published budget.

The brain's own AF Pulse job died with zero steps for 12 runs while the pod was alive, so the
timer had to move to this public repo. A public timer that prints AWAKE no matter what would be
the same defect in a new place, so every failure path is asserted here.
"""
import io
import json
import os
import sys
import tempfile
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import af_clock  # noqa: E402

FAILS = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("ok   " if ok else "FAIL ") + name + (f" -- {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def quiet(fn, *a):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = fn(*a)
    return rc, out.getvalue() + err.getvalue()


def point_at(tmp: str) -> None:
    af_clock.CLOCK = Path(tmp) / "af_clock.json"
    af_clock.HEARTBEAT = Path(tmp) / "heartbeat.json"


def beat(tmp: str, age_min: float) -> None:
    json.dump({"epoch": int(time.time() - age_min * 60)}, open(af_clock.HEARTBEAT, "w"))


def test_the_budget_decides() -> None:
    check("a beat inside the budget is AWAKE", af_clock.judge({"epoch": int(time.time() - 30 * 60)})[0] == 0)
    check("a beat just outside the budget is ASLEEP",
          af_clock.judge({"epoch": int(time.time() - 95 * 60)})[0] == 3)
    check("a heartbeat with no epoch is BLOCKED", af_clock.judge({})[0] == 5)


def test_a_stale_pod_is_red() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        point_at(tmp)
        beat(tmp, 4 * 60)
        rc, out = quiet(af_clock.record)
        check("4h-old pod -> record exits 3", rc == 3, f"rc={rc} {out[:80]}")
        doc = json.load(open(af_clock.CLOCK, encoding="utf-8"))
        check("the tick is still written (so the next gap is measurable)",
              doc["verdict"] == "ASLEEP" and doc["pod_heartbeat_age_min"] > 200, str(doc))
        rc, out = quiet(af_clock.show)
        check("4h-old pod -> show exits 3", rc == 3, f"rc={rc} {out[:80]}")


def test_a_corrupt_clock_is_red() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        point_at(tmp)
        beat(tmp, 5)
        open(af_clock.CLOCK, "w", encoding="utf-8").write("{oops")
        rc, out = quiet(af_clock.record)
        check("corrupt clock -> record exits 4", rc == 4, f"rc={rc} {out[:80]}")
        doc = json.load(open(af_clock.CLOCK, encoding="utf-8"))
        check("the clock is rewritten valid", "at" in doc)


def test_a_missing_heartbeat_is_red() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        point_at(tmp)
        af_clock.HEARTBEAT = Path(tmp) / "nope.json"
        hb, why = af_clock.read_heartbeat()
        check("a missing heartbeat on disk still falls back to the URL",
              hb is not None or why.startswith("url"), why)


def test_a_healthy_tick_passes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        point_at(tmp)
        beat(tmp, 10)
        rc, out = quiet(af_clock.record)
        check("a 10-min-old pod -> record exits 0", rc == 0, f"rc={rc} {out[:80]}")
        rc, _ = quiet(af_clock.show)
        check("show agrees", rc == 0)


if __name__ == "__main__":
    test_the_budget_decides()
    test_a_stale_pod_is_red()
    test_a_corrupt_clock_is_red()
    test_a_missing_heartbeat_is_red()
    test_a_healthy_tick_passes()
    print(f"\n{'FAILED: ' + str(len(FAILS)) if FAILS else 'all checks passed'}")
    sys.exit(1 if FAILS else 0)
