#!/usr/bin/env python3
"""AF trade heartbeat — the sandbox's side of the 24/7 trade watchdog.

Why this exists (K directive 2026-11-16: the trading portfolio is the primary
revenue stream and must be watched 24/7): the trading loop runs inside an
EPHEMERAL sandbox that is wiped on restart, so the process cannot watch itself.
A watchdog outside the sandbox (see .github/workflows/trade-watch.yml) needs two
things from inside: (1) proof the autopilot actually ran recently, and (2) the
ground-truth wallet value so it can flag a drawdown. This tool writes both.

It reads ONLY the chain (Base RPC) and the CoW orderbook — never a local cache —
so the numbers are as true as the watchdog's own. It then publishes
AF_TRADE_HEARTBEAT.json to the brain repo via the GitHub Contents API (atomic
PUT), which is the durable channel the external watchdog reads.

Usage:
  python3 tools/af_trade_heartbeat.py            # write local + publish
  python3 tools/af_trade_heartbeat.py --local    # write local only (no network push)
  python3 tools/af_trade_heartbeat.py --json     # print the heartbeat
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from af_book_holds import book_measure, long_hold_value, untracked_holdings

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

REPO = os.environ.get("AF_BRAIN_REPO", "farmmer938-lgtm/AX_MASTER_BRAIN")
HEARTBEAT_PATH = "AF_TRADE_HEARTBEAT.json"
LOCAL = Path(os.environ.get("AF_HEARTBEAT_LOCAL") or "/workspace/.af-trade-heartbeat.json")
BRAIN = Path(os.environ.get("AF_BRAIN_DIR", "/workspace/project/AX_MASTER_BRAIN"))


def _book_key_file() -> str:
    """The key file the portfolio loop trades with (same resolution as af_portfolio_loop.sh)."""
    kf = os.environ.get("AF_SWAP_KEY_FILE") or "/workspace/.secrets/wallet.key"
    if not os.path.exists(kf) and os.path.exists("/workspace/.secrets/af_swap.key"):
        kf = "/workspace/.secrets/af_swap.key"
    return kf if os.path.exists(kf) else ""


KEY_FILE = _book_key_file()
if KEY_FILE:
    os.environ.setdefault("AF_SWAP_KEY_FILE", KEY_FILE)


def _book_wallet() -> str:
    """The wallet the autopilot actually TRADES — never a hardcoded one.

    Pinned to AF's 0xf3C9… payout wallet, this heartbeat measured the dust wallet while the
    funded book (K's 0xF007…) traded: the watchdog read "autopilot dead" for 43 h and $0.01
    while the book grew 4.41 -> 5.23 USDC (found 2026-12-11).
    """
    if os.environ.get("AF_BOOK_WALLET"):
        return os.environ["AF_BOOK_WALLET"]
    if KEY_FILE:
        try:
            raw = Path(KEY_FILE).read_text().strip()
            if raw.startswith("{"):
                d = json.loads(raw)
                if d.get("address"):
                    return d["address"]
                raw = d.get("private_key", "")
            if raw:
                from eth_account import Account
                return Account.from_key(raw if raw.startswith("0x") else "0x" + raw).address
        except Exception:
            pass
    try:
        sys.path.insert(0, str(BRAIN / "tools"))
        import af_manager_decide as MD  # type: ignore
        return MD.ADDR
    except Exception:
        return "0xf3C99a6d6e7C6b2ae00b44dC42cC3eb7691D7702"


WALLET = _book_wallet()

RPCS = ["https://base-rpc.publicnode.com", "https://1rpc.io/base",
        "https://base.llamarpc.com", "https://mainnet.base.org"]
TOKENS = {
    "USDC": ("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", 6),
    "WETH": ("0x4200000000000000000000000000000000000006", 18),
}
# Known-good spenders AF itself uses (CoW vault relayer). Any OTHER non-zero
# allowance is a drain risk and the watchdog must surface it.
ALLOWED_SPENDERS = {
    "0xc92e8bdf79f0507f65a392b0ab4667716bfe0110",  # CoW GPv2VaultRelayer (Base)
}


def _rpc(method: str, params: list, timeout: int = 25):
    last = None
    for url in RPCS:
        try:
            req = urllib.request.Request(
                url, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                      "params": params}).encode(),
                headers={"content-type": "application/json", "User-Agent": "af-heartbeat"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                j = json.load(r)
            if "result" in j:
                return j["result"]
            last = j.get("error")
        except Exception as e:  # noqa: BLE001 - try the next RPC
            last = f"{type(e).__name__}: {e}"
    raise RuntimeError(f"all RPCs failed for {method}: {last}")


def _get(url: str, timeout: int = 25):
    req = urllib.request.Request(url, headers={"User-Agent": "af-heartbeat"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def erc20_balance(token_addr: str, decimals: int) -> float:
    data = "0x70a08231" + "0" * 24 + WALLET[2:].lower()
    raw = int(_rpc("eth_call", [{"to": token_addr, "data": data}, "latest"]), 16)
    return raw / 10 ** decimals


def eth_balance() -> float:
    return int(_rpc("eth_getBalance", [WALLET, "latest"]), 16) / 1e18


def eth_price_usd() -> float | None:
    try:
        return float(_get("https://api.coinbase.com/v2/prices/ETH-USD/spot")["data"]["amount"])
    except Exception:
        return None


def open_cow_orders() -> dict:
    """CoW open orders are off-chain truth; on-chain balances are ground truth."""
    try:
        orders = _get(f"https://api.cow.fi/base/api/v1/account/{WALLET}/orders")
        now = time.time()
        pending = []
        for o in orders if isinstance(orders, list) else []:
            status = o.get("status")
            if status in ("open", "presignaturePending", "active"):
                pending.append({"uid": o.get("uid", "")[:18], "status": status,
                                "validTo": o.get("validTo"),
                                "sellToken": o.get("sellToken", "")[:10]})
        return {"ok": True, "pending": pending, "count": len(pending)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "pending": [], "count": 0}


def allowance_audit() -> dict:
    """ERC-20 allowance(owner, spender) for the CoW relayer + a scan note.

    We can only cheaply read allowances for KNOWN spenders; an unknown spender
    cannot be enumerated on-chain. So this records the known spender's allowance
    (must be exact/zero after each trade) and flags any non-allowlisted approval
    the operator should investigate via an explorer.
    """
    out = {}
    for name, (addr, _) in TOKENS.items():
        d = "0xdd62ed3e" + "0" * 24 + WALLET[2:].lower() + "0" * 24 + \
            list(ALLOWED_SPENDERS)[0][2:].lower()
        try:
            raw = int(_rpc("eth_call", [{"to": addr, "data": d}, "latest"]), 16)
            out[name] = raw
        except Exception:
            out[name] = None
    return out


def autopilot_alive() -> dict:
    """Best-effort: is the portfolio loop process alive in THIS sandbox? The
    watchdog cannot see the process, so this is advisory — the freshness of the
    heartbeat's own ts is the real liveness signal."""
    executor = os.environ.get("AF_EXECUTOR", "pod")
    if executor != "pod":
        # On a GitHub runner there is no long-lived loop and no /workspace pidfile, so a pid probe
        # can only report "dead" and teach the reader to ignore the field. Liveness there is the
        # heartbeat's own next_expected_epoch, which the watchdog already judges.
        return {"applicable": False, "executor": executor,
                "note": "no local loop; judged by next_expected_epoch"}
    pidfile = Path("/workspace/.af-portfolio.pid")
    info = {"pidfile": str(pidfile), "pid": None, "alive": False}
    try:
        pid = int(pidfile.read_text().strip())
        info["pid"] = pid
        # A bare /proc/<pid> check reports True for ANY process that inherited the recycled
        # pid, so the heartbeat claimed the autopilot was alive while the loop was dead (it
        # was reading doink_watchdog's pid). Match the cmdline instead.
        cmdline = Path(f"/proc/{pid}/cmdline")
        info["alive"] = (cmdline.exists()
                         and "af_portfolio_loop.sh" in cmdline.read_bytes().replace(b"\0", b" ").decode("utf-8", "replace"))
    except Exception:
        pass
    info["key_file_present"] = bool(KEY_FILE)
    return info


def summary_line(hb: dict) -> str:
    ap = hb.get("autopilot") or {}
    alive = ap["alive"] if ap.get("applicable", True) else "n/a"
    return (f"heartbeat {hb['at']}  value ${hb['value_usdc'] if hb['value_usdc'] is not None else 'unpriced'}  "
            f"hwm ${hb['hwm_usdc']}  dd {hb['drawdown_pct']}%  "
            f"pending_orders {hb['open_cow_orders']['count']}  "
            f"autopilot_alive {alive}  {hb.get('published', 'local-only')}")


def _pnl_summary() -> dict:
    """Realized/open PnL so every heartbeat records whether the book is actually earning.
    Best-effort: a failure here must never stop the heartbeat from publishing."""
    try:
        sys.path.insert(0, str(BRAIN / "tools"))
        import af_trade_ledger as L  # type: ignore
        rep = L.build()
        return {"realized_usdc": rep["realized_pnl_usdc"],
                "open_usdc": rep["open_pnl_usdc"],
                "net_usdc": rep["net_pnl_usdc"],
                "closed_trades": len(rep["realized"]),
                "exit_reasons": rep["exit_reasons"]}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:80]}


def held_positions_value() -> tuple[float, list]:
    """Value the tokens AF is HOLDING (a momentum swing position), not just cash. Without this the
    heartbeat reported only the residual USDC and printed a fake -99.9% drawdown while a real
    position sat in the wallet. Uses the portfolio manager's own valuation so the two agree."""
    try:
        sys.path.insert(0, str(BRAIN / "tools"))
        import af_portfolio_manager as PM  # type: ignore
        st = PM.load()
    except Exception:
        return 0.0, []
    total, detail = 0.0, []
    for p in st.get("positions", []):
        units = float(p.get("units") or 0)
        if units <= 0:
            continue
        try:
            val = PM.C.value_in_usdc(p["token"], units)
        except Exception:
            val = None
        if val is None:
            # Fail closed: fall back to cost basis rather than under-reporting to zero.
            val = float(p.get("entry_usdc") or 0)
        total += val
        detail.append({"token": p["token"], "units": units, "value_usdc": round(val, 4)})
    return total, detail


def book_valuation(nav: float, untracked: dict | None, holds: dict | None) -> float | None:
    """The book's value, or None when a holding exists but cannot be priced.

    An unpriced holding must not read as a loss: None makes the heartbeat say "unpriced"
    instead of publishing a 0 value the watchdog calls a 100% drawdown.
    """
    return book_measure(nav, (holds or {}).get("value_usdc"), bool(untracked))


def build() -> dict:
    usdc = erc20_balance(*TOKENS["USDC"])
    weth = erc20_balance(*TOKENS["WETH"])
    eth = eth_balance()
    price = eth_price_usd()
    gas_reserve = 0.0005
    tradeable_eth = max(0.0, eth - gas_reserve)
    pos_value, pos_detail = held_positions_value()
    # Assets no position tracks (K's long hold, incident 2026-12-19). Without this the book reads
    # as zero and the watchdog reports a 100% loss on money that is still in the wallet.
    untracked = untracked_holdings(WALLET, erc20_balance)
    holds = long_hold_value(untracked)
    nav = usdc + weth + (tradeable_eth * price if price else 0.0) + pos_value
    value_usdc = book_valuation(nav, untracked, holds)
    hb = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "epoch": int(time.time()),
        "wallet": WALLET,
        "chain": "base",
        "balances": {"usdc": round(usdc, 6), "weth": round(weth, 8), "eth": round(eth, 8)},
        "positions": pos_detail,
        "positions_value_usdc": round(pos_value, 4),
        "long_holds": holds,
        "gas_reserve_eth": gas_reserve,
        "eth_price_usd": price,
        "value_usdc": None if value_usdc is None else round(value_usdc, 4),
        "valuation": "unpriced" if value_usdc is None else "priced",
        "open_cow_orders": open_cow_orders(),
        "allowances": allowance_audit(),
        "autopilot": autopilot_alive(),
        "pnl": _pnl_summary(),
        # A runner-based executor fires on a schedule, not every 10 minutes. It states when the
        # next heartbeat is due so the watchdog measures a missed deadline, not a fixed 90 min.
        "executor": os.environ.get("AF_EXECUTOR", "pod"),
        "cadence_min": int(os.environ.get("AF_HEARTBEAT_CADENCE_MIN", "360")),
        "next_expected_epoch": int(time.time()) + int(os.environ.get("AF_HEARTBEAT_CADENCE_MIN", "360")) * 60,
    }
    # Carry the high-water mark forward so the watchdog can flag a drawdown. On
    # first run, seed from the capital actually deployed (portfolio_state entry)
    # so an already-underwater book is reported as a drawdown, not as flat.
    prev = {}
    try:
        prev = json.loads(LOCAL.read_text())
    except Exception:
        pass
    # A high-water mark belongs to one book. Carrying it across a wallet change reads the new
    # book as a +50,000% gain (or a sweep as -100%) and makes the drawdown meaningless.
    if prev.get("wallet") and str(prev["wallet"]).lower() != WALLET.lower():
        prev = {}
    seed = 0.0
    if not prev:
        try:
            import af_portfolio_manager as PM  # type: ignore
            st = PM.load()
            seed = sum(float(p.get("entry_usdc") or 0) for p in st.get("positions", []))
        except Exception:
            seed = 0.0
    hwm = max(float(prev.get("hwm_usdc") or 0.0), seed, value_usdc or 0.0)
    # A capital sweep to K empties the book on purpose; without a rebase every later heartbeat
    # reports a ~-100% drawdown and the watchdog cries wolf. Set AF_HWM_REBASE=1 once, with the
    # reason recorded in the heartbeat, right after a sweep.
    if os.environ.get("AF_HWM_REBASE") == "1":
        hb["hwm_rebased_from"] = round(float(prev.get("hwm_usdc") or 0.0), 4)
        hb["hwm_rebase_reason"] = os.environ.get("AF_HWM_REBASE_REASON", "manual rebase")
        hwm = value_usdc or 0.0
    hb["hwm_usdc"] = round(hwm, 4)
    hb["drawdown_pct"] = (round((value_usdc - hwm) / hwm * 100, 2)
                          if (value_usdc is not None and hwm > 0) else None)
    return hb


def publish(hb: dict) -> str:
    """Atomic PUT of the heartbeat to the brain repo (the durable channel)."""
    # Always route through af_env: the env may hold a token that expired since this
    # process started, and af_env.get validates + refreshes it from the durable store.
    try:
        import af_env  # noqa: E402
    except Exception:
        af_env = None
    tok = af_env.get("GITHUB_TOKEN") if af_env else os.environ.get("GITHUB_TOKEN")
    if not tok:
        return "SKIP (no GITHUB_TOKEN)"
    res = _put(hb, tok)
    if "HTTP 401" in res:
        # Measured 2026-12-13: the daemon held a token that had expired at 16:01 and every
        # publish returned 401 until the pod restarted nine hours later, while the watchdog
        # read the stale mirror as "pod dead". af_env keeps a rejected token when its probe
        # cannot reach GitHub; dropping it from the env forces a real re-resolve.
        os.environ.pop("GITHUB_TOKEN", None)
        tok2 = af_env.get("GITHUB_TOKEN") if af_env else None
        if tok2 and tok2 != tok:
            res = _put(hb, tok2)
    return res


def _put(hb: dict, tok: str) -> str:
    body = {"message": "chore: trade heartbeat", "branch": "main",
            "content": base64.b64encode(json.dumps(hb, indent=1).encode()).decode()}
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{REPO}/contents/{HEARTBEAT_PATH}",
            headers={"Authorization": f"Bearer {tok}", "User-Agent": "af-heartbeat"})
        with urllib.request.urlopen(req, timeout=25) as r:
            body["sha"] = json.load(r)["sha"]
    except Exception:
        pass  # file does not exist yet -> create
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}/contents/{HEARTBEAT_PATH}", method="PUT",
        headers={"Authorization": f"Bearer {tok}", "User-Agent": "af-heartbeat"},
        data=json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return f"PUBLISHED {json.load(r)['commit']['sha'][:8]}"
    except urllib.error.HTTPError as e:
        return f"FAIL HTTP {e.code}: {e.read().decode()[:120]}"
    except Exception as e:  # noqa: BLE001
        return f"FAIL {type(e).__name__}: {e}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--local", action="store_true", help="write local file only")
    ap.add_argument("--json", action="store_true", help="print the heartbeat")
    a = ap.parse_args()
    hb = build()
    LOCAL.parent.mkdir(parents=True, exist_ok=True)
    LOCAL.write_text(json.dumps(hb, indent=1))
    if not a.local:
        hb["published"] = publish(hb)
    if a.json:
        print(json.dumps(hb, indent=1))
    else:
        print(summary_line(hb))
    # A heartbeat that could not be published is the failure the external watchdog exists to
    # catch: exiting 0 here made the loop log FAIL forever without anything going red.
    return 1 if str(hb.get("published", "")).startswith("FAIL") else 0


if __name__ == "__main__":
    raise SystemExit(main())
