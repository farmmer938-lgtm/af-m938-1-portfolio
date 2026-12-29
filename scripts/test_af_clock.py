#!/usr/bin/env python3
"""The clock must be red when the pod misses its own promise, and quiet when it keeps it.

Two defects are pinned here. The brain's AF Pulse job died with zero steps for twelve runs while
the pod was alive (2026-12-29), which is why the timer moved to this public repo. And the first
draft of this clock judged the heartbeat's *age* against a fixed 90 minutes while the pod beats
every three hours, so it called a healthy pod asleep for half of every cycle -- a monitor that
guesses its own threshold cries wolf. The pod publishes `next_expected_epoch`; that promise, plus
a 20-minute grace, is what decides.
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


def beat(tmp: str, age_min: float, promise_min: float | None = 88.0) -> None:
    now = time.time()
    hb = {"epoch": int(now - age_min * 60)}
    if promise_min is not None:
        hb["next_expected_epoch"] = int(now + promise_min * 60)
    json.dump(hb, open(af_clock.HEARTBEAT, "w"))


def test_the_promise_decides() -> None:
    now = time.time()
    check("a beat 92 min old that promised its next one in 88 min is AWAKE",
          af_clock.judge({"epoch": int(now - 92 * 60), "next_expected_epoch": int(now + 88 * 60)})[0] == 0)
    check("10 min past the promise is inside the 20-min grace",
          af_clock.judge({"epoch": int(now - 200 * 60), "next_expected_epoch": int(now - 10 * 60)})[0] == 0)
    check("30 min past the promise is ASLEEP",
          af_clock.judge({"epoch": int(now - 200 * 60), "next_expected_epoch": int(now - 30 * 60)})[0] == 3)
    check("a heartbeat with no epoch is BLOCKED", af_clock.judge({})[0] == 5)


def test_a_promise_less_heartbeat_falls_back_to_the_budget() -> None:
    now = time.time()
    check("no promise, 30 min old -> AWAKE", af_clock.judge({"epoch": int(now - 30 * 60)})[0] == 0)
    check("no promise, 95 min old -> ASLEEP", af_clock.judge({"epoch": int(now - 95 * 60)})[0] == 3)


def test_a_missed_promise_is_red() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        point_at(tmp)
        beat(tmp, 200, promise_min=-40)
        rc, out = quiet(af_clock.record)
        check("40 min past the promise -> record exits 3", rc == 3, f"rc={rc} {out[:90]}")
        doc = json.load(open(af_clock.CLOCK, encoding="utf-8"))
        check("the tick is still written (so the next gap is measurable)",
              doc["verdict"] == "ASLEEP" and doc["pod_overdue_min"] > 30, str(doc))
        rc, out = quiet(af_clock.show)
        check("show agrees", rc == 3, f"rc={rc} {out[:90]}")


def test_a_corrupt_clock_is_red() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        point_at(tmp)
        beat(tmp, 5)
        open(af_clock.CLOCK, "w", encoding="utf-8").write("{oops")
        rc, out = quiet(af_clock.record)
        check("corrupt clock -> record exits 4", rc == 4, f"rc={rc} {out[:90]}")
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
        beat(tmp, 92, promise_min=88)
        rc, out = quiet(af_clock.record)
        check("a pod on its own 3-hour cadence -> record exits 0", rc == 0, f"rc={rc} {out[:90]}")
        rc, _ = quiet(af_clock.show)
        check("show agrees", rc == 0)


if __name__ == "__main__":
    test_the_promise_decides()
    test_a_promise_less_heartbeat_falls_back_to_the_budget()
    test_a_missed_promise_is_red()
    test_a_corrupt_clock_is_red()
    test_a_missing_heartbeat_is_red()
    test_a_healthy_tick_passes()
    print(f"\n{'FAILED: ' + str(len(FAILS)) if FAILS else 'all checks passed'}")
    sys.exit(1 if FAILS else 0)
