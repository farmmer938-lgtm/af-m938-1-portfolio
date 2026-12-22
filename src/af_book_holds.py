"""What the book holds that no position tracks — one owner for the whole concept.

On 2026-12-19 an external EIP-7702 execution turned the entire USDC book into 9,824.62 DEGEN.
A USDC-only read then called a recoverable book a 100% loss and latched the kill switch. K has
since confirmed he made the swap himself and wants a long hold, so the holding is priced for the
record and never traded. The manager (decisions) and the heartbeat (pulse) both read this module,
so neither can disagree with the other about what the book is worth.
"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

BRAIN = Path(__file__).resolve().parent.parent
INCIDENTS = BRAIN / "artifacts" / "incidents"
TOKENS = {"DEGEN": "0x4ed4e862860bed51a9570b96d89af5e1b0efefed"}
DECIMALS = {"0x4ed4e862860bed51a9570b96d89af5e1b0efefed": 18}


def untracked_holdings(addr: str, reader=None) -> dict | None:
    """What the wallet holds beyond the tracked positions.

    Chain first: a balance is a fact, so the book is priced correctly even on a machine that has
    never seen the incident record (the public runner had none, valued K's 9,824 DEGEN at zero and
    alarmed a fabricated -100% drawdown every 15 minutes on 2026-12-22). The incident record still
    supplies the policy and the history.
    """
    incident = _incident_record(addr)
    if reader is not None:
        on_chain = {}
        for sym, token in TOKENS.items():
            try:
                units = float(reader(token, DECIMALS.get(token, 18)) or 0)
            except Exception:  # noqa: BLE001 - an unreadable balance is unknown, not zero
                continue
            if units > 0:
                on_chain[sym] = units
        if on_chain:
            return {"incident": (incident or {}).get("incident", "chain"),
                    "holdings": on_chain,
                    "policy": (incident or {}).get("policy", "untracked")}
    if incident:
        return incident
    return None


def _incident_record(addr: str) -> dict | None:
    """Chain-sourced units from an incident record, never a guess."""
    if not INCIDENTS.is_dir():
        return None
    for p in sorted(INCIDENTS.glob("*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if (rec.get("wallet") or "").lower() != addr.lower():
            continue
        bal = (rec.get("chain_facts") or {}).get("balance_after") or {}
        held = {k: float(v or 0) for k, v in bal.items() if k != "USDC" and float(v or 0) > 0}
        if held:
            return {"incident": p.name, "holdings": held,
                    "policy": ((rec.get("resolution") or {}).get("policy") or "untracked")}
    return None


def mark(addr: str) -> float | None:
    """Keyless spot from DexScreener, deepest Base pair for the token."""
    try:
        req = urllib.request.Request(f"https://api.dexscreener.com/latest/dex/tokens/{addr}",
                                     headers={"User-Agent": "af-brain/1.0"})
        pairs = [p for p in json.load(urllib.request.urlopen(req, timeout=20)).get("pairs") or []
                 if p.get("chainId") == "base"]
        pairs.sort(key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0), reverse=True)
        for p in pairs:
            if str(p.get("baseToken", {}).get("address", "")).lower() == addr.lower():
                return float(p["priceUsd"])
    except Exception:  # noqa: BLE001 - an unreadable mark is None, never zero
        return None
    return None


def long_hold_value(untracked: dict | None) -> dict | None:
    if not untracked:
        return None
    total, detail, priced = 0.0, [], True
    for sym, units in untracked["holdings"].items():
        px = mark(TOKENS[sym.upper()]) if sym.upper() in TOKENS else None
        if px is None:
            priced = False
            detail.append({"symbol": sym, "units": units, "usd": None, "source": "no mark"})
            continue
        total += units * px
        detail.append({"symbol": sym, "units": units, "usd": round(units * px, 4),
                       "price_usd": px, "source": "dexscreener"})
    return {"policy": untracked.get("policy", "untracked"), "incident": untracked["incident"],
            "value_usdc": round(total, 4) if priced else None, "detail": detail}


def book_measure(nav: float, long_usd: float | None, has_long: bool) -> float | None:
    """What the book is worth for the drawdown, or None when a holding has no price.
    A long hold that cannot be priced must not read as a loss."""
    if not has_long:
        return nav
    return None if long_usd is None else nav + long_usd
