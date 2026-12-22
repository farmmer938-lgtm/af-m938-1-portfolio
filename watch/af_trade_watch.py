#!/usr/bin/env python3
"""AF trade watchdog — the 24/7 monitor that runs OUTSIDE the ephemeral sandbox.

Why this exists (K directive 2026-11-16: the trading portfolio is the primary
revenue stream and must be watched 24/7): the trading loop lives inside a
sandbox that is wiped on restart, so it cannot watch itself. This job runs in a
GitHub Actions runner (durable, independent of AF's sandbox) on a schedule and
answers one question every tick: "is the trading book healthy, and if not, is
anyone being told?"

Design, from a >=5-vendor consult (artifacts/vendor_consult/trading_team_design.json):
  * Monitor GROUND TRUTH (chain + CoW orderbook) via the heartbeat AF's sandbox
    publishes; never trust a process-liveness probe of the sandbox.
  * Fail closed and LOUD: a stale heartbeat is a finding, not a silent pass.
  * Watch the watcher: this job itself pings a dead-man's-switch URL each run so
    a broken watchdog is noticed by a third party.
  * Alert through a free, keyless channel (ntfy.sh) so no human setup is required.

It writes AF_TRADE_WATCH.json (machine-readable verdict + findings) and
AF_TRADE_ALERTS.md (human digest) into the brain repo, and exits non-zero when a
CRITICAL finding is present so the Actions run shows red.

Usage:
  python3 tools/af_trade_watch.py            # check + write reports
  python3 tools/af_trade_watch.py --json      # print the verdict
  python3 tools/af_trade_watch.py --self-test # run built-in unit tests
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

REPO = os.environ.get("AF_BRAIN_REPO", "farmmer938-lgtm/AX_MASTER_BRAIN")
HEARTBEAT_PATH = "AF_TRADE_HEARTBEAT.json"
WATCH_PATH = "AF_TRADE_WATCH.json"
ALERTS_PATH = "AF_TRADE_ALERTS.md"
BRAIN = Path(os.environ.get("AF_BRAIN_DIR", "."))

# Thresholds. A stale heartbeat means the autopilot (and thus the position) is
# unmanaged — the exact silent failure this job exists to catch.
STALE_WARN_MIN = 35          # heartbeat older than this -> WARN
STALE_CRIT_MIN = 90          # -> CRITICAL (autopilot presumed dead)
DRAWDOWN_WARN_PCT = 15.0     # vs stored high-water mark
DRAWDOWN_CRIT_PCT = 30.0
NTFY_TOPIC = os.environ.get("AF_NTFY_TOPIC", "af-m938-2-trade")
HCDSN = os.environ.get("AF_HEALTHCHECK_PING_URL", "")  # optional dead-man's switch


def _get_json(url: str, timeout: int = 25, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "af-trade-watch"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def fetch_heartbeat(token: str | None) -> tuple[dict | None, str]:
    """Read the heartbeat from the repo via the Contents API (raw JSON)."""
    url = (f"https://api.github.com/repos/{REPO}/contents/{HEARTBEAT_PATH}"
           f"?ref=main&t={int(time.time())}")
    headers = {"User-Agent": "af-trade-watch", "Accept": "application/vnd.github.raw+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode()), ""
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"


def evaluate(hb: dict | None, err: str, now: float | None = None) -> dict:
    """Pure function: heartbeat -> verdict. No network, so it is unit-testable."""
    now = now if now is not None else time.time()
    findings: list[dict] = []

    if hb is None:
        findings.append({"level": "CRITICAL", "code": "NO_HEARTBEAT",
                         "detail": f"cannot read {HEARTBEAT_PATH}: {err}"})
        return {"verdict": "CRITICAL", "findings": findings, "checked_at": int(now)}

    age_min = (now - float(hb.get("epoch") or 0)) / 60.0
    nxt = hb.get("next_expected_epoch")
    if nxt:
        # A scheduled executor promises its next heartbeat. Judge the promise, not the age:
        # a 6-hour cadence is healthy at 5 h 59 m old and dead an hour after it was due.
        late_min = (now - float(nxt)) / 60.0
        if late_min > STALE_CRIT_MIN:
            findings.append({"level": "CRITICAL", "code": "HEARTBEAT_LATE",
                             "detail": f"heartbeat is {late_min:.0f} min past its own "
                                       f"next_expected_epoch ({hb.get('cadence_min')} min cadence); "
                                       f"executor presumed DEAD, position unmanaged"})
        elif late_min > 0:
            findings.append({"level": "WARN", "code": "HEARTBEAT_LATE",
                             "detail": f"heartbeat {late_min:.0f} min past next_expected_epoch"})
    elif age_min >= STALE_CRIT_MIN:
        findings.append({"level": "CRITICAL", "code": "HEARTBEAT_STALE",
                         "detail": f"heartbeat {age_min:.0f} min old (>= {STALE_CRIT_MIN}); "
                                   f"autopilot presumed DEAD, position unmanaged"})
    elif age_min >= STALE_WARN_MIN:
        findings.append({"level": "WARN", "code": "HEARTBEAT_STALE",
                         "detail": f"heartbeat {age_min:.0f} min old (>= {STALE_WARN_MIN})"})

    # Absent telemetry is UNKNOWN, never healthy: a heartbeat that lost the drawdown cannot prove
    # the book is intact. An unpriced holding (valuation=unpriced) publishes no drawdown on
    # purpose — that is a WARN, not a silent OK and not a fabricated 100% loss.
    dd_raw = hb.get("drawdown_pct")
    if dd_raw is None:
        findings.append({"level": "WARN", "code": "DRAWDOWN_UNKNOWN",
                         "detail": f"book value {hb.get('value_usdc')} (valuation="
                                   f"{hb.get('valuation', 'missing')}); cannot measure a drawdown"})
        dd = None
    else:
        dd = float(dd_raw)
        if dd <= -DRAWDOWN_CRIT_PCT:
            findings.append({"level": "CRITICAL", "code": "DRAWDOWN",
                             "detail": f"drawdown {dd:.1f}% vs HWM ${hb.get('hwm_usdc')} "
                                       f"(<= -{DRAWDOWN_CRIT_PCT}%)"})
        elif dd <= -DRAWDOWN_WARN_PCT:
            findings.append({"level": "WARN", "code": "DRAWDOWN",
                             "detail": f"drawdown {dd:.1f}% vs HWM ${hb.get('hwm_usdc')}"})

    # Absent telemetry is UNKNOWN, never healthy: a heartbeat that lost the field cannot prove
    # the key is present or the orderbook was read. Fail closed with WARN, not OK.
    cow_ok = (hb.get("open_cow_orders") or {}).get("ok")
    if cow_ok is False:
        findings.append({"level": "WARN", "code": "COW_ORDERS_UNREADABLE",
                         "detail": "CoW orderbook read failed; pending-order state unknown"})
    elif cow_ok is None:
        findings.append({"level": "WARN", "code": "COW_ORDERS_UNKNOWN",
                         "detail": "heartbeat has no open_cow_orders.ok; pending-order state unknown"})

    ap = hb.get("autopilot") or {}
    key_present = ap.get("key_file_present")
    if ap.get("applicable") is False and ap.get("executor"):
        # The heartbeat declares autopilot out of this executor's scope (a GitHub runner has no
        # long-lived loop and holds no signing key by design, and says which executor it is).
        # Warning every cycle about a key the executor never claimed trains the reader to ignore
        # this rail. An unexplained "not applicable" is still unknown, below.
        pass
    elif key_present is False:
        findings.append({"level": "CRITICAL", "code": "NO_SWAP_KEY",
                         "detail": "swap key file missing in the sandbox; autopilot cannot trade"})
    elif key_present is None:
        findings.append({"level": "WARN", "code": "AUTOPILOT_UNKNOWN",
                         "detail": "heartbeat has no autopilot.key_file_present; cannot prove the key exists"})

    levels = {f["level"] for f in findings}
    verdict = "CRITICAL" if "CRITICAL" in levels else "WARN" if "WARN" in levels else "OK"
    return {"verdict": verdict, "findings": findings, "checked_at": int(now),
            "wallet": hb.get("wallet"),
            "heartbeat_age_min": round(age_min, 1), "value_usdc": hb.get("value_usdc"),
            "hwm_usdc": hb.get("hwm_usdc"), "drawdown_pct": dd,
            "pending_orders": hb.get("open_cow_orders", {}).get("count")}


def notify(verdict: dict) -> str:
    """Free, keyless push via ntfy.sh. Best-effort; never blocks the verdict."""
    if os.environ.get("AF_NTFY_DISABLE") == "1":
        return "notify disabled (AF_NTFY_DISABLE=1)"
    if verdict["verdict"] == "OK":
        return "no alert (OK)"
    lines = [f"AF trade {verdict['verdict']}: " +
             "; ".join(f"{f['code']}" for f in verdict["findings"])]
    for f in verdict["findings"]:
        lines.append(f"- [{f['level']}] {f['detail']}")
    body = "\n".join(lines)
    try:
        req = urllib.request.Request(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=body.encode(),
            headers={"Title": f"AF trade {verdict['verdict']}",
                     "Priority": "urgent" if verdict["verdict"] == "CRITICAL" else "high",
                     "Tags": "rotating_light" if verdict["verdict"] == "CRITICAL" else "warning"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return f"ntfy {r.status} -> {NTFY_TOPIC}"
    except Exception as e:  # noqa: BLE001
        return f"ntfy FAIL {type(e).__name__}: {e}"


def ping_deadman() -> str:
    """Watch the watcher: ping the dead-man's switch so ITS absence alerts us."""
    if not HCDSN:
        return "no dead-man switch configured"
    try:
        with urllib.request.urlopen(HCDSN, timeout=20) as r:
            return f"dead-man ping {r.status}"
    except Exception as e:  # noqa: BLE001
        return f"dead-man FAIL {type(e).__name__}: {e}"


def write_reports(verdict: dict, notify_result: str, deadman: str,
                  out_dir: Path | None = None) -> None:
    out = out_dir or BRAIN
    out.mkdir(parents=True, exist_ok=True)
    WATCH_PATH_full = out / WATCH_PATH
    verdict = dict(verdict)
    verdict["notify"] = notify_result
    verdict["deadman"] = deadman
    WATCH_PATH_full.write_text(json.dumps(verdict, indent=1))
    md = [f"# AF trade watchdog — {verdict['verdict']}", "",
          f"- checked: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(verdict['checked_at']))}",
          f"- heartbeat age: {verdict.get('heartbeat_age_min')} min",
          f"- book: `{verdict.get('wallet')}`",
          f"- wallet value: ${verdict.get('value_usdc')} (HWM ${verdict.get('hwm_usdc')}, "
          f"drawdown {verdict.get('drawdown_pct')}%)",
          f"- pending CoW orders: {verdict.get('pending_orders')}",
          f"- alert: {notify_result}",
          f"- dead-man: {deadman}", ""]
    if verdict["findings"]:
        md.append("## Findings")
        for f in verdict["findings"]:
            md.append(f"- **[{f['level']}] {f['code']}** — {f['detail']}")
    else:
        md.append("No findings — book healthy.")
    md.append("")
    md.append("_Generated by an AI agent (OpenHands) on behalf of K._")
    (out / ALERTS_PATH).write_text("\n".join(md))


# ------------------------------------------------------------------ unit tests

def _self_test() -> int:
    now = 1_000_000_000.0
    base = {"epoch": now - 60, "value_usdc": 3.5, "hwm_usdc": 4.03, "drawdown_pct": -0.5,
            "open_cow_orders": {"ok": True, "count": 0},
            "autopilot": {"key_file_present": True}}
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name)
        ok = ok and cond

    check("healthy -> OK", evaluate(base, "", now=now)["verdict"] == "OK")
    check("no heartbeat -> CRITICAL", evaluate(None, "404", now=now)["verdict"] == "CRITICAL")
    stale = dict(base, epoch=now - (STALE_CRIT_MIN + 5) * 60)
    check("stale heartbeat -> CRITICAL", evaluate(stale, "", now=now)["verdict"] == "CRITICAL")
    warn = dict(base, epoch=now - (STALE_WARN_MIN + 5) * 60)
    check("slightly stale -> WARN", evaluate(warn, "", now=now)["verdict"] == "WARN")
    # A scheduled executor promises its next beat; a 6 h old heartbeat is healthy if the next
    # beat is still due, and dead an hour after the deadline passed.
    sched = dict(base, epoch=now - 6 * 3600, cadence_min=360, next_expected_epoch=now + 300)
    check("scheduled: old but on time -> OK", evaluate(sched, "", now=now)["verdict"] == "OK")
    late = dict(sched, next_expected_epoch=now - 10 * 60)
    check("scheduled: 10 min late -> WARN", evaluate(late, "", now=now)["verdict"] == "WARN")
    dead = dict(sched, next_expected_epoch=now - (STALE_CRIT_MIN + 5) * 60)
    check("scheduled: missed deadline -> CRITICAL",
          evaluate(dead, "", now=now)["verdict"] == "CRITICAL")
    dd = dict(base, drawdown_pct=-(DRAWDOWN_CRIT_PCT + 1))
    check("big drawdown -> CRITICAL", evaluate(dd, "", now=now)["verdict"] == "CRITICAL")
    ddw = dict(base, drawdown_pct=-(DRAWDOWN_WARN_PCT + 1))
    check("moderate drawdown -> WARN", evaluate(ddw, "", now=now)["verdict"] == "WARN")
    nokey = dict(base, autopilot={"key_file_present": False})
    check("missing key -> CRITICAL", evaluate(nokey, "", now=now)["verdict"] == "CRITICAL")
    cowbad = dict(base, open_cow_orders={"ok": False, "count": 0})
    check("CoW unreadable -> WARN", evaluate(cowbad, "", now=now)["verdict"] == "WARN")
    # Absent telemetry must not read as healthy (fail closed).
    noauto = {k: v for k, v in base.items() if k != "autopilot"}
    check("absent autopilot field -> WARN", evaluate(noauto, "", now=now)["verdict"] == "WARN")
    nocow = {k: v for k, v in base.items() if k != "open_cow_orders"}
    check("absent CoW field -> WARN", evaluate(nocow, "", now=now)["verdict"] == "WARN")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    # The free public rail (public repo = free Actions minutes) runs this same owner on a
    # mirrored heartbeat file, so the logic has one home and the runner needs no token.
    ap.add_argument("--heartbeat", metavar="PATH", help="read the heartbeat from a local file")
    ap.add_argument("--out-dir", metavar="DIR", help="write the reports here (default: the brain)")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return _self_test()

    if a.heartbeat:
        try:
            hb, err = json.loads(Path(a.heartbeat).read_text()), ""
        except Exception as e:  # noqa: BLE001
            hb, err = None, f"{type(e).__name__}: {e}"
    else:
        token = os.environ.get("GITHUB_TOKEN")
        try:
            import af_env  # noqa: E402
            token = af_env.get("GITHUB_TOKEN") or token
        except Exception:
            pass
        hb, err = fetch_heartbeat(token)
    verdict = evaluate(hb, err)
    notify_result = notify(verdict)
    deadman = ping_deadman()
    write_reports(verdict, notify_result, deadman,
                  Path(a.out_dir) if a.out_dir else None)
    if a.json:
        print(json.dumps(verdict, indent=1))
    else:
        print(f"AF trade watchdog: {verdict['verdict']}  "
              f"book {verdict.get('wallet')}  "
              f"age {verdict.get('heartbeat_age_min')}min  "
              f"value ${verdict.get('value_usdc')}  dd {verdict.get('drawdown_pct')}%  "
              f"| {notify_result} | {deadman}")
        for f in verdict["findings"]:
            print(f"  [{f['level']}] {f['code']}: {f['detail']}")
    return 1 if verdict["verdict"] == "CRITICAL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
