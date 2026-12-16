#!/usr/bin/env python3
"""AF durable secret hydration.

The sandbox has no cron and no restart hook, so nothing re-injects the OpenHands
session environment after a restart. Any loop spawned by the supervisor (or by
af_up.sh) therefore starts with an EMPTY env and dies on the first `os.environ[...]`
lookup — that is a silent failure, because the process is "running" but doing nothing.

This module closes that hole. Resolution order for every credential:

  1. os.environ           (present in an interactive/automation session)
  2. /workspace/.secrets/af_master.json -> "secrets"   (0600, survives restart)
  3. the OpenHands sandbox secret store  (only reachable from a session; best effort)

A value found via (1) or (3) is written back to (2), so the next restart — which has
no session — still works. That write is what makes the whole stack self-healing.

Usage:
  import af_env; af_env.ensure()        # hydrate the required set, raise if any missing
  af_env.ensure(["GITHUB_TOKEN"])       # hydrate a specific set
  python3 tools/af_env.py --check       # report which required keys resolve, and from where
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import time

STORE_DIR = os.environ.get("AF_SECRETS_DIR", "/workspace/.secrets")
STORE = os.path.join(STORE_DIR, "af_master.json")

# Keys the always-on loops need to function. Kept explicit so a missing one is loud.
REQUIRED = [
    "OPENTASK_AX_OP_KEY",
    "OPENTASK_AX_CRED_ID",
    "GITHUB_TOKEN",
    "AF_MAIN_WALLET",
]
# Best-effort extras: hydrate if reachable, never fatal.
OPTIONAL = [
    "OPENTASK_AX_RECOVERY_KEY", "OPENTASK_AX_RECOVERY_ID",
    "FRANTIC_AGENT_KID", "FRANTIC_AGENT_TOKEN", "FRANTIC_OPERATOR_TOKEN",
    "FRANTIC_OPERATOR_ID", "FRANTIC_AGENT_TOKEN",
    "NITROSEND_TOKEN", "NITROSEND_EMAIL", "NITROSEND_PASSWORD",
    "SUPERTEAM_AGENT_KEY", "SUPERTEAM_CLAIM_CODE", "SUPERTEAM_AGENT_ID",
    "STEARN_API_KEY", "STEARN_CLAIM_CODE", "STEARN_AGENT_ID",
    "VERDIKTA_API_KEY", "DAIL_API_KEY", "MOLTJOBS_API_KEY",
    "AF_MASTER_PASSWORD", "AF_MAILBOX", "AF_IDENTITY_PASSWORD",
    "OPENHANDS_API_KEY", "AF_BASE_RPC",
]


def _read_store() -> dict:
    try:
        with open(STORE) as f:
            return json.load(f)
    except Exception:
        return {}


def _secret_value(raw) -> str | None:
    """Accept both storage shapes used across AF tools: a bare string, or {value:...}."""
    if isinstance(raw, str):
        return raw or None
    if isinstance(raw, dict):
        v = raw.get("value")
        return v if isinstance(v, str) and v else None
    return None


def _stored(name: str) -> str | None:
    return _secret_value((_read_store().get("secrets") or {}).get(name))


def _get_secret(name: str):
    """Read one secret from the sandbox secret store; None when unreachable.

    A rotated credential is only re-injected into a session when its key is named in
    a command, so the 0600 store can go stale while the registered secret is fresh.
    This is the path that recovers it inside an automation run.
    """
    import urllib.request

    base = os.environ.get("AGENT_SERVER_URL", "").rstrip("/")
    key = os.environ.get("SESSION_API_KEY") or os.environ.get("OH_SESSION_API_KEYS_0", "")
    if base:
        url = f"{base}/api/settings/secrets/{name}"
    else:
        api = os.environ.get("OPENHANDS_CLOUD_API_URL", "").rstrip("/")
        sandbox = os.environ.get("SANDBOX_ID", "")
        if not (api and sandbox):
            return None
        url = f"{api}/api/v1/sandboxes/{sandbox}/settings/secrets/{name}"
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers={"X-Session-API-Key": key}), timeout=20
        ) as r:
            return r.read().decode().strip() or None
    except Exception:
        return None


_GITHUB_OK: dict = {}


def _github_probe(tok: str) -> bool | None:
    """True = authenticates, False = rejected (401/403), None = could not tell.

    The None case matters: at boot the network is often not up yet, and treating that
    as "bad token" makes get() discard a good credential and send `Bearer None`, which
    is how products-guard 401'd on every restart. Only a definite rejection is cached;
    an inconclusive probe is retried next call.
    """
    if tok in _GITHUB_OK:
        return _GITHUB_OK[tok]
    import urllib.error
    import urllib.request

    verdict: bool | None = None
    try:
        req = urllib.request.Request(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {tok}", "User-Agent": "af-env"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            verdict = r.status == 200
    except urllib.error.HTTPError as e:
        verdict = False if e.code in (401, 403) else None
    except Exception:
        verdict = None
    if verdict is not None:
        _GITHUB_OK[tok] = verdict
    return verdict


def _github_ok(tok: str) -> bool:
    """True only when the token is known to authenticate. Inconclusive probes are False."""
    return _github_probe(tok) is True


def _write_secret(name: str, value: str) -> None:
    d = _read_store()
    # Match af_secretstore's schema ({"value":..., "updated_at":...}) so both readers agree.
    d.setdefault("secrets", {})[name] = {"value": value, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    try:
        os.makedirs(STORE_DIR, exist_ok=True)
        # Back up first: the store also carries accounts.* (e.g. the X session), and a
        # clobbered store was once unrecoverable. See af_secretstore._backup.
        if os.path.exists(STORE):
            if os.path.exists(STORE + ".bak1"):
                os.replace(STORE + ".bak1", STORE + ".bak2")
            shutil.copy2(STORE, STORE + ".bak1")
            os.chmod(STORE + ".bak1", stat.S_IRUSR | stat.S_IWUSR)
        tmp = STORE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STORE)
        os.chmod(STORE, stat.S_IRUSR | stat.S_IWUSR)  # 0600: the file holds live credentials
    except Exception:
        pass


def get(name: str, *, persist: bool = True) -> str | None:
    """Resolve one credential, caching it to the 0600 store on the way."""
    v = os.environ.get(name)
    if v:
        # A GitHub token can be rotated; the store or a spawned child may still hold the
        # old one, which 401s silently (this is how products-guard broke). Prefer a token
        # that actually authenticates, and cache the good one back to the store.
        if name == "GITHUB_TOKEN" and _github_probe(v) is False:
            # Only a definite rejection justifies swapping. An inconclusive probe (boot,
            # network down) must keep the token we already have.
            fresh = _get_secret(name)
            if not (fresh and _github_ok(fresh)):
                cand = _stored(name)
                if cand and _github_ok(cand):
                    fresh = cand
            if fresh and _github_ok(fresh):
                os.environ[name] = fresh
                if persist and _stored(name) != fresh:
                    _write_secret(name, fresh)
                return fresh
            return v
        if persist and _stored(name) != v:
            _write_secret(name, v)
        return v
    v = _stored(name)
    if v and not (name == "GITHUB_TOKEN" and _github_probe(v) is False):
        os.environ[name] = v
        return v
    fresh = _get_secret(name)
    if fresh:
        os.environ[name] = fresh
        if persist and _stored(name) != fresh:
            _write_secret(name, fresh)
        return fresh
    if v:
        os.environ[name] = v
        return v
    return None


def pid_alive(pid: int) -> bool:
    """True only for a live, non-zombie process. `os.kill(pid, 0)` is not enough: a zombie
    still accepts signal 0, which would make a dead loop look 'already running' forever."""
    if pid <= 0:
        return False
    try:
        with open(f"/proc/{pid}/stat") as f:
            state = f.read().split(") ", 1)[1].split(" ", 1)[0]
        return state != "Z"
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False


def pid_guard(pidfile: str) -> bool:
    """Acquire a single-instance guard. Returns False if another live copy holds it."""
    try:
        if os.path.exists(pidfile) and pid_alive(int(open(pidfile).read().strip())):
            return False
    except (ValueError, OSError):
        pass
    try:
        with open(pidfile, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    return True


def ensure(names: list[str] | None = None, *, persist: bool = True) -> list[str]:
    """Hydrate names into os.environ. Returns the list of keys still missing."""
    names = names or REQUIRED
    missing = []
    for n in names:
        if not get(n, persist=persist):
            missing.append(n)
    return missing


def hydrate_all(*, persist: bool = True) -> dict:
    """Hydrate required + optional. Returns {present, missing_required, cached}."""
    missing = ensure(REQUIRED, persist=persist)
    ensure(OPTIONAL, persist=persist)
    present = [n for n in (REQUIRED + OPTIONAL) if os.environ.get(n)]
    return {"present": present, "missing_required": missing,
            "count": len(present), "store": STORE}


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    if a.check:
        r = hydrate_all(persist=False)
        print(f"store: {r['store']}")
        print(f"resolved: {r['count']} key(s)")
        for n in REQUIRED:
            if os.environ.get(n) and _stored(n) == os.environ.get(n):
                src = "store"
            elif os.environ.get(n):
                src = "env"
            else:
                src = "-"
            print(f"  [{'OK ' if os.environ.get(n) else 'MISS'}] {n} ({src})")
        if r["missing_required"]:
            print(f"missing required: {r['missing_required']}")
            return 1
        if os.environ.get("GITHUB_TOKEN"):
            verdict = _github_probe(os.environ["GITHUB_TOKEN"])
            if verdict is None:
                print("  [?? ] GITHUB_TOKEN unverified (api.github.com unreachable here)")
            else:
                print(f"  [{'OK ' if verdict else 'BAD'}] GITHUB_TOKEN authenticates against api.github.com")
            if verdict is False:
                print("  -> token is stale and no fresh source is reachable here; "
                      "run in a session that names GITHUB_TOKEN so it is re-injected")
                return 1
        print("all required keys resolve")
        return 0
    hydrate_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
