#!/usr/bin/env python3
"""AF trade ledger: what the book has actually earned, realized and unrealized.

"Developing the trading system" needs a number to move, otherwise every change is a guess.
This reads the decision log that af_portfolio_manager writes and reports:

  realized   closed round trips (sell value minus the USDC that funded them)
  open       positions valued live against their booked entry
  net        realized + open, i.e. the book's true PnL versus cash committed

Only closed sells count as realized; an open position is marked to market, never banked.
Exit reasons are tallied so a losing rule (e.g. a stop that only ever fires on a bad
valuation) is visible instead of buried.

Usage:
  AF_SWAP_KEY_FILE=/workspace/.secrets/af_swap.key python3 tools/af_trade_ledger.py
  python3 tools/af_trade_ledger.py --json
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter
from pathlib import Path

BRAIN = Path(__file__).resolve().parent.parent
DEFAULT_STATE = BRAIN / "artifacts" / "portfolio_state.json"
STATE = DEFAULT_STATE
EXIT_ACTIONS = {"take_profit", "trailing_stop", "stop_loss", "time_stop", "trend_break"}


def _valuer():
    """The module that prices a token, or None when it cannot be loaded.

    Kept as a function so tests can swap the valuation without a wallet or a network call;
    injecting a module attribute used to do nothing, so those tests silently measured the
    import failure path and asserted 0 by accident.
    """
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import af_cow_swap as C
        return C
    except Exception:  # noqa: BLE001
        return None


def _load_state(wallet: str | None = None) -> dict:
    if wallet:
        path = STATE.parent / f"portfolio_state_{wallet.lower()}.json"
        return json.loads(path.read_text()) if path.exists() else {"positions": [], "decisions": []}
    # The manager owns wallet -> state file. A hardcoded artifacts/portfolio_state.json
    # measured AF's dust book (-10.39 USDC, 4 closed) while K's funded book traded
    # (found 2026-12-11), so every PnL summary was about the wrong wallet.
    path = STATE
    if path == DEFAULT_STATE:
        # state_path() resolves the wallet from AF_SWAP_KEY_FILE only; without it every
        # direct run reads the legacy dust book. Point it at the key the loop trades.
        if not os.environ.get("AF_SWAP_KEY_FILE"):
            for kf in ("/workspace/.secrets/wallet.key", "/workspace/.secrets/af_swap.key"):
                if os.path.exists(kf):
                    os.environ["AF_SWAP_KEY_FILE"] = kf
                    break
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import af_portfolio_manager as PM  # type: ignore
            path = PM.state_path()
        except Exception:
            pass
    if not path.exists():
        return {"positions": [], "decisions": []}
    return json.loads(path.read_text())


def _value_open(positions: list[dict]) -> list[dict]:
    """Mark open positions to market. A valuation failure marks the position as unknown
    rather than assuming it is worth zero — an assumed zero is what produced the fake
    -99.8% stop-losses."""
    out = []
    C = _valuer()
    for p in positions:
        entry = float(p.get("entry_usdc") or 0)
        units = float(p.get("units") or 0)
        val, note = None, ""
        if C is None:
            note = "valuation unavailable"
        else:
            try:
                val = C.value_in_usdc(p["token"], units)
            except Exception as e:  # noqa: BLE001
                note = str(e)[:60]
        row = {"token": p["token"], "entry_usdc": round(entry, 6), "units": units,
               "value_usdc": None if val is None else round(val, 6), "note": note}
        if val is not None and entry > 0:
            row["pnl_usdc"] = round(val - entry, 6)
            row["pnl_pct"] = round((val - entry) / entry * 100, 2)
        out.append(row)
    return out


def build(wallet: str | None = None) -> dict:
    st = _load_state(wallet)
    decisions = st.get("decisions") or []

    # Each buy is a lot keyed by token; a sell closes the lot and realizes the difference.
    lots: dict[str, list[dict]] = {}
    realized: list[dict] = []
    for d in decisions:
        a = d.get("action")
        tok = d.get("token")
        if a in ("filled", "buy"):
            lots.setdefault(tok, []).append({"usdc": float(d.get("usdc") or 0),
                                             "at": d.get("at")})
        elif a in EXIT_ACTIONS:
            cost = sum(l["usdc"] for l in lots.get(tok, []))
            got = float(d.get("value_usdc") or 0)
            realized.append({"at": d.get("at"), "token": tok, "reason": a,
                             "cost_usdc": round(cost, 6), "proceeds_usdc": round(got, 6),
                             "pnl_usdc": round(got - cost, 6)})
            lots[tok] = []

    open_rows = _value_open(st.get("positions") or [])
    realized_pnl = sum(r["pnl_usdc"] for r in realized)
    open_pnl = sum(r["pnl_usdc"] for r in open_rows if "pnl_usdc" in r)
    unknown = [r["token"] for r in open_rows if "pnl_usdc" not in r]
    return {
        "realized": realized,
        "realized_pnl_usdc": round(realized_pnl, 6),
        "open": open_rows,
        "open_pnl_usdc": round(open_pnl, 6),
        "net_pnl_usdc": round(realized_pnl + open_pnl, 6),
        "unvalued_positions": unknown,
        "exit_reasons": dict(Counter(r["reason"] for r in realized)),
    }


def main() -> int:
    rep = build()
    if "--json" in sys.argv:
        print(json.dumps(rep, indent=1))
        return 0

    print("=== AF trade ledger ===")
    if rep["realized"]:
        print("\nrealized (closed round trips):")
        for r in rep["realized"]:
            print(f"  {r['token']:6s} {r['reason']:12s} cost ${r['cost_usdc']:.4f}"
                  f" -> ${r['proceeds_usdc']:.4f}   PnL ${r['pnl_usdc']:+.4f}")
    else:
        print("\nrealized: nothing closed yet")
    print("\nopen (marked to market, NOT banked):")
    for r in rep["open"]:
        if "pnl_pct" in r:
            print(f"  {r['token']:6s} ${r['entry_usdc']:.4f} -> ${r['value_usdc']:.4f}"
                  f"   PnL ${r['pnl_usdc']:+.4f} ({r['pnl_pct']:+.2f}%)")
        else:
            print(f"  {r['token']:6s} ${r['entry_usdc']:.4f} -> unknown ({r['note']})")
    print(f"\nrealized ${rep['realized_pnl_usdc']:+.6f} | open ${rep['open_pnl_usdc']:+.6f}"
          f" | NET ${rep['net_pnl_usdc']:+.6f}")
    if rep["exit_reasons"]:
        print("exit reasons:", rep["exit_reasons"])
    if rep["unvalued_positions"]:
        print(f"WARNING: could not value {rep['unvalued_positions']} -> net excludes them")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
