#!/usr/bin/env python3
"""AF autonomous portfolio manager for K's wallet on Base.

Deploys the risk budget into a basket, then manages it on its own. Everything
runs through CoW Protocol so it works with **zero ETH** (solver pays gas; the
allowance is granted by an EIP-2612 permit pre-hook, not a gas-paying approve tx).

Basket = AERO + DEGEN: both implement EIP-2612 (so they can be SOLD gaslessly too)
and have real DEX liquidity. BRETT/TOSHI were rejected because they have no permit
-> could be bought but never exited without gas.

Exit rules (evaluated each cycle, first match wins):
  take_profit   pnl >= +TP%            lock the win
  trailing      peak >= +TRAIL_ARM% AND pnl <= peak - TRAIL_GAP%   let winners run, keep gains
  stop_loss     pnl <= -SL%            cut the loss
  time_stop     held >= MAX_HOLD_DAYS AND pnl < 0   free capital from a dead position
The trailing arm/gap lets a small, high-beta book compound. Defaults (TP +30 / SL -15 /
trail +10/-10 / hold 5d) come from the 2026-11-16 momentum-growth consult; a fixed wide
+50%/-40% swing rule left a small book stuck in a loser for two weeks.

Sizing keeps a cash reserve: a new buy is capped so at least MIN_CASH_USDC stays
undeployed (dry powder for a better entry, and it survives a correlated dump).

Lifecycle (idempotent, survives restarts via artifacts/portfolio_state.json):
  pending  --(order fulfilled on chain)-->  positions  --(TP/trail/SL/time)-->  sold
  pending  --(order expired/cancelled)-->  dropped, re-posted on the next cycle
A pending order is only re-posted after its validTo has passed, so AF never spams
duplicate orders for the same token.

Usage:
  AF_SWAP_KEY_FILE=/workspace/.secrets/k_wallet.key python3 tools/af_portfolio_manager.py report
  AF_SWAP_KEY_FILE=/workspace/.secrets/k_wallet.key python3 tools/af_portfolio_manager.py hunt --execute
  AF_SWAP_KEY_FILE=/workspace/.secrets/k_wallet.key python3 tools/af_portfolio_manager.py monitor --execute
  AF_SWAP_KEY_FILE=/workspace/.secrets/k_wallet.key python3 tools/af_portfolio_manager.py auto --execute

`hunt` (K's 2026-11-16 order) scans the WHOLE Base market each cycle for the best tradeable
opportunity and deploys the book into it (see tools/af_trade_hunter.py). `allin` is the older
fixed-basket path, kept for manual use.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import af_cow_swap as C  # noqa: E402

BASKET = [("AERO", 2.45), ("DEGEN", 2.45)]     # USDC per token; leaves a small buffer
# K's 2026-11-13 order ("use ALL capital to trade"): AF_BASKET + AF_MIN_CASH override the
# defaults so the whole wallet can be deployed. A single liquid token is preferred over a
# split: two sub-$2 legs on CoW are what turned the first attempt into dust.
if os.environ.get("AF_BASKET"):
    BASKET = [(t, float(a)) for t, a in (x.split(":") for x in os.environ["AF_BASKET"].split(","))]
# Exit rules. 2026-11-17: the strategy switched to the ONLY signal that survived a fair
# walk-forward test (tools/af_edge_search.py): MEAN-REVERSION — buy an ~8-12% 1-day dip, hold
# ~3 days. The 5/7 quorum set the exits: TP +3.5%, SL -5%, time-stop 3 days. In momentum mode
# (AF_HUNT_MODE=momentum) the old 5-7 day swing profile (TP+20/SL-20/trail 12-8/6d) applies.
HUNT_MODE = os.environ.get("AF_HUNT_MODE", "meanrev")
if HUNT_MODE == "meanrev":
    TAKE_PROFIT_PCT = float(os.environ.get("AF_TP_PCT", "3.5"))
    STOP_LOSS_PCT = float(os.environ.get("AF_SL_PCT", "5"))
    TRAIL_ARM_PCT = float(os.environ.get("AF_TRAIL_ARM_PCT", "99"))   # no trailing in meanrev
    TRAIL_GAP_PCT = float(os.environ.get("AF_TRAIL_GAP_PCT", "8"))
    MAX_HOLD_DAYS = float(os.environ.get("AF_MAX_HOLD_DAYS", "3"))
else:
    TAKE_PROFIT_PCT = float(os.environ.get("AF_TP_PCT", "20"))
    STOP_LOSS_PCT = float(os.environ.get("AF_SL_PCT", "20"))
    TRAIL_ARM_PCT = float(os.environ.get("AF_TRAIL_ARM_PCT", "12"))   # start trailing after +12%
    TRAIL_GAP_PCT = float(os.environ.get("AF_TRAIL_GAP_PCT", "8"))    # exit 8% below the peak
    MAX_HOLD_DAYS = float(os.environ.get("AF_MAX_HOLD_DAYS", "6"))
MIN_CASH_USDC = float(os.environ.get("AF_MIN_CASH_USDC", "0.50"))
STATE = Path(__file__).resolve().parent.parent / "artifacts" / "portfolio_state.json"


def _addr_from_keyfile() -> str | None:
    kf = os.environ.get("AF_SWAP_KEY_FILE", "")
    if not kf or not os.path.exists(kf):
        return None
    try:
        raw = open(kf).read().strip()
        if raw.startswith("{"):
            raw = json.loads(raw).get("private_key", "")
        from eth_account import Account
        return Account.from_key(raw if raw.startswith("0x") else "0x" + raw).address
    except Exception:
        return None


def state_path():
    """One book per wallet: K's positions must never reconcile against AF's history."""
    addr = _addr_from_keyfile()
    if addr:
        return STATE.parent / f"portfolio_state_{addr.lower()}.json"
    return STATE


def load():
    STATE = state_path()
    if STATE.exists():
        st = json.loads(STATE.read_text())
    else:
        st = {}
    st.setdefault("wallet", None)
    if not st["wallet"]:
        st["wallet"] = _addr_from_keyfile()
    st.setdefault("pending", [])
    st.setdefault("positions", [])
    st.setdefault("rotating", [])
    st.setdefault("decisions", [])
    return st


def save(st):
    STATE = state_path()
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, indent=1))


def _retry(fn, tries=6, wait=12, label=""):
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            if i == tries - 1:
                raise
            print(f"    retry {i+1}/{tries} {label} after {wait}s ({str(e)[:70]})")
            time.sleep(wait)


def balance(token):
    me, _ = C._key_and_addr()
    # Native ETH (the CoW sentinel address) has no balanceOf(); it is the account balance.
    if token == "ETH":
        raw = int(_retry(lambda: C._rpc("eth_getBalance", [me, "latest"])), 16)
        return raw / 10 ** C._token(token)[1]
    data = "0x70a08231" + "0" * 24 + me[2:].lower()
    raw = int(_retry(lambda: C._rpc("eth_call", [{"to": C._token(token)[0], "data": data}, "latest"])), 16)
    return raw / 10 ** C._token(token)[1]


def _fill_price_sane(token, units, spent_usdc):
    """Guard against a misparsed fill: the implied price must be within 3x of the quote.

    Returns True when it cannot be checked (no quote), so the guard never blocks a normal fill.
    """
    if units <= 0 or spent_usdc <= 0:
        return False
    implied = spent_usdc / units
    try:
        quoted = C.value_in_usdc(token, 1.0)
    except Exception:  # noqa: BLE001
        return True
    if not quoted or quoted <= 0:
        return True
    ratio = implied / quoted
    return 0.33 <= ratio <= 3.0


def reconcile(st):
    """Promote fulfilled pending orders to positions; drop expired ones."""
    for p in list(st["pending"]):
        try:
            _, d = C.order_status(p["order_uid"])
        except Exception as e:
            print(f"  {p['token']}: status read failed ({str(e)[:50]})")
            continue
        status = d.get("status")
        filled = int(d.get("executedBuyAmount") or 0)
        if status == "fulfilled" and filled > 0:
            units = filled / 10 ** C._token(p["token"])[1]
            # A partially fillable order can execute LESS than posted; book what was actually
            # paid, otherwise entry_usdc overstates cost and the position reads as a huge loss
            # (that bug sold real positions as dust at a fake -99.8%).
            sold = int(d.get("executedSellAmount") or 0)
            spent = sold / 10 ** C.TOKENS["USDC"][1] if sold > 0 else p["usdc"]
            spent = min(spent, p["usdc"])
            # Never open a position on a fill whose implied price is wildly off the market:
            # a misparsed fill once booked 8.175 DEGEN for $2.45, read as -99.8%, and sold the
            # real holding as dust. Fail closed and leave it pending for the next reconcile.
            if not _fill_price_sane(p["token"], units, spent):
                print(f"  {p['token']}: fill parse looks wrong ({units:.6f} units for ${spent:.4f})"
                      f" -> NOT opening a position; left pending")
                continue
            # A top-up (K's all-in order) adds to an existing position; average the entry
            # and keep the original open time so the hold clock is not reset by a sweep.
            ex = next((q for q in st["positions"] if q["token"] == p["token"]), None)
            if ex:
                ex["entry_usdc"] += spent
                ex["units"] += units
                ex["order_uid"] = p["order_uid"]
            else:
                pos = {"token": p["token"], "entry_usdc": spent,
                       "units": units, "order_uid": p["order_uid"],
                       "opened_at": time.time()}
                if p.get("exit_plan"):
                    pos["exit_plan"] = p["exit_plan"]
                st["positions"].append(pos)
            st["pending"].remove(p)
            st["decisions"].append({"at": time.time(), "action": "filled", "token": p["token"],
                                    "usdc": spent, "units": units, "order_uid": p["order_uid"]})
            print(f"  {p['token']}: FILLED -> position (spent ${spent:.4f}, {units:.6f} units)")
        elif status in ("cancelled", "expired") or int(d.get("validTo") or 0) < time.time():
            st["pending"].remove(p)
            st["decisions"].append({"at": time.time(), "action": "expired", "token": p["token"],
                                    "order_uid": p["order_uid"]})
            print(f"  {p['token']}: order expired unfilled -> will re-post")
        else:
            print(f"  {p['token']}: pending (status={status}, no fill yet)")
    save(st)
    # Rotation orders: a single gasless token->token CoW swap. On fill the old position is
    # gone and the target token becomes the new position (entry = the value that went in).
    for r in list(st.get("rotating", [])):
        try:
            _, d = C.order_status(r["order_uid"])
        except Exception as e:  # noqa: BLE001
            print(f"  rotate {r['token']}->{r['target']}: status read failed ({str(e)[:40]})")
            continue
        status = d.get("status")
        filled = int(d.get("executedBuyAmount") or 0)
        if status == "fulfilled" and filled > 0:
            units = filled / 10 ** C._token(r["target"])[1]
            st["positions"] = [q for q in st["positions"] if q["token"] != r["token"]]
            st["positions"].append({"token": r["target"], "entry_usdc": r["usdc"], "units": units,
                                    "order_uid": r["order_uid"], "opened_at": time.time()})
            st["rotating"].remove(r)
            st["decisions"].append({"at": time.time(), "action": "rotated", "from": r["token"],
                                    "token": r["target"], "usdc": r["usdc"], "order_uid": r["order_uid"]})
            print(f"  rotate {r['token']}->{r['target']}: FILLED -> new position (${r['usdc']})")
        elif status in ("cancelled", "expired") or int(d.get("validTo") or 0) < time.time():
            st["rotating"].remove(r)
            st["decisions"].append({"at": time.time(), "action": "rotate_expired", "token": r["token"],
                                    "order_uid": r["order_uid"]})
            print(f"  rotate {r['token']}->{r['target']}: order expired unfilled")
        else:
            print(f"  rotate {r['token']}->{r['target']}: pending (status={status})")
    save(st)


def size_buys(todo, usdc_balance):
    """Cap desired buys so the USDC cash reserve survives; drop dust orders."""
    spendable = max(0.0, usdc_balance - MIN_CASH_USDC)
    return [(t, min(a, spendable)) for t, a in todo if min(a, spendable) >= 0.10]


def run(execute):
    st = load()
    me, _ = C._key_and_addr()
    st["wallet"] = me
    reconcile(st)
    held = {p["token"] for p in st["positions"]}
    pend = {p["token"] for p in st["pending"]}
    want = [(t, a) for t, a in BASKET if t not in held and t not in pend]
    try:
        usdc = balance("USDC")
    except Exception as e:
        print(f"USDC balance read failed ({str(e)[:50]}) -> no buys this cycle")
        save(st)
        return
    todo = size_buys(want, usdc)
    print(f"wallet {me}  |  positions {sorted(held)}  pending {sorted(pend)}  |  "
          f"USDC {usdc:.4f}  reserve {MIN_CASH_USDC:.2f}  |  to buy: {todo or 'none'}")
    for token, amount in todo:
        print(f"\n=== buy {amount} USDC -> {token} ===")
        r = _retry(lambda: C.do("USDC", token, amount, execute), label=f"buy {token}")
        if execute and r and r.get("order_uid"):
            st["pending"].append({"token": token, "usdc": amount, "order_uid": r["order_uid"],
                                  "posted_at": time.time()})
            st["decisions"].append({"at": time.time(), "action": "order_posted", "token": token,
                                    "usdc": amount, "order_uid": r["order_uid"]})
            save(st)
    save(st)


def decide(pnl_pct, peak_pct, age_days, plan=None):
    """Return the exit action for a position, or None to hold. First match wins.

    Two modes, and the difference matters:
      - No plan (legacy positions): the module defaults, where the time stop only fires on a
        LOSER so a winner is allowed to run past max_hold.
      - A plan (opened by the trade commander): the advisor's numbers are obeyed literally.
        A null tp_pct means NO take-profit, not "use the default" — the advisor sets null to
        match the verified fixed-horizon edge, and silently re-imposing a tight TP would
        reproduce the negative-expectancy rule the whole design exists to avoid. A plan's
        hold is a fixed horizon, so it closes the trade whether it is up or down.
    """
    if plan:
        tp = plan.get("tp_pct")
        sl = plan.get("sl_pct")
        hold = plan.get("max_hold_days")
        if tp is not None and pnl_pct >= float(tp):
            return "take_profit"
        if peak_pct >= TRAIL_ARM_PCT and pnl_pct <= peak_pct - TRAIL_GAP_PCT:
            return "trailing_stop"
        if sl is not None and pnl_pct <= -abs(float(sl)):
            return "stop_loss"
        if hold is not None and age_days >= float(hold):
            return "time_stop"
        return None

    if pnl_pct >= TAKE_PROFIT_PCT:
        return "take_profit"
    if peak_pct >= TRAIL_ARM_PCT and pnl_pct <= peak_pct - TRAIL_GAP_PCT:
        return "trailing_stop"
    if pnl_pct <= -STOP_LOSS_PCT:
        return "stop_loss"
    # The dip edge was measured as a FIXED horizon (tools/af_wavetrend.py: hold ~3 days), so a
    # winner that has not reached +3.5% still closes on day 3. Letting it run past the horizon is a
    # different, untested strategy. Momentum keeps the old "only stop a loser" rule.
    if age_days >= MAX_HOLD_DAYS and (HUNT_MODE == "meanrev" or pnl_pct < 0):
        return "time_stop"
    return None


    # Chain truth: a position that is no longer in the wallet was sold or swept outside this
    # loop (K's capital sweep did exactly that). Trusting the state file made the book read
    # $3.62 when the wallet held $0.04, and posted sell orders that could never fill.
    for p in list(st["positions"]):
        try:
            on = C.balance_of(p["token"])
        except Exception as e:
            print(f"  {p['token']}: balance read failed ({str(e)[:50]})")
            continue
        if on <= 0:
            st["positions"].remove(p)
            st["decisions"].append({"at": time.time(), "action": "reconciled_missing",
                                    "token": p["token"], "units": p["units"],
                                    "note": "no on-chain balance; sold or swept outside the loop"})
            print(f"  {p['token']}: RECONCILED — 0 on chain, position dropped")
        elif on < p["units"] * 0.99:
            st["decisions"].append({"at": time.time(), "action": "reconciled_trim",
                                    "token": p["token"], "from_units": p["units"], "to_units": on})
            print(f"  {p['token']}: RECONCILED — trimmed {p['units']:.6f} -> {on:.6f} units")
            p["units"] = on
    save(st)


def monitor(execute):
    st = load()
    # Promote fulfilled pending orders first. Without this a commander buy stays pending
    # forever: nothing else in the loop opens positions, so the book would never see the fill.
    reconcile(st)
    st = load()
    print(f"managing {len(st['positions'])} position(s)  TP=+{TAKE_PROFIT_PCT}%  "
          f"trail=+{TRAIL_ARM_PCT}%/-{TRAIL_GAP_PCT}%  SL=-{STOP_LOSS_PCT}%  "
          f"max_hold={MAX_HOLD_DAYS:g}d")
    for p in list(st["positions"]):
        token = p["token"]
        # Value the recorded position size, not the wallet total: for native ETH the
        # wallet also holds the gas reserve, which is not part of the trade.
        units = p["units"]
        if units <= 0:
            print(f"  {token}: 0 units")
            continue
        val = _retry(lambda: C.value_in_usdc(token, units), label=f"val {token}")
        if val is None:
            print(f"  {token}: no valuation path")
            continue
        entry = p["entry_usdc"]
        pnl = (val - entry) / entry * 100
        peak = max(p.get("peak_pct", pnl), pnl)
        age_days = (time.time() - p.get("opened_at", time.time())) / 86400
        print(f"  {token}: {units:.6f} = ${val:.4f}  entry ${entry:.2f}  "
              f"PnL {pnl:+.1f}%  peak {peak:+.1f}%  age {age_days:.1f}d")
        action = decide(pnl, peak, age_days, p.get("exit_plan"))
        if peak != p.get("peak_pct"):
            p["peak_pct"] = peak
            save(st)
        if not action:
            continue
        print(f"    -> {action}")
        if not execute:
            continue
        r = _retry(lambda: C.do(token, "USDC", units, True), label=f"sell {token}")
        if r and r.get("order_uid"):
            st["decisions"].append({"at": time.time(), "action": action, "token": token,
                                    "units": units, "value_usdc": val, "pnl_pct": round(pnl, 1),
                                    "peak_pct": round(peak, 1), "order_uid": r["order_uid"]})
            st["positions"].remove(p)
            save(st)
    save(st)


def allin(execute):
    """K's 2026-11-13 order: keep ALL capital deployed in the trade and sweep new income in.

    Deploys the entire USDC balance into the first basket token as ONE liquid order —
    splitting into tiny legs is what turned the first attempt into dust. If a position
    already exists the fill merges into it (see reconcile), so this is a top-up, not a
    second bet.
    """
    if not BASKET:
        print("no basket configured"); return
    st = load()
    me, _ = C._key_and_addr()
    st["wallet"] = me
    reconcile(st)
    token = BASKET[0][0]
    try:
        usdc = balance("USDC")
    except Exception as e:
        print(f"USDC balance read failed ({str(e)[:50]}) -> nothing to deploy")
        save(st); return
    if usdc < 0.20:
        print(f"USDC {usdc:.4f} below the 0.20 dust floor -> nothing to deploy")
        save(st); return
    if any(p["token"] == token for p in st["pending"]):
        print(f"{token}: a top-up order is already pending -> waiting for the fill")
        save(st); return
    # After an exit, wait before re-deploying: re-buying the instant a take-profit fills
    # just pays the spread twice. New income is still swept once the cooldown lapses.
    cooldown = float(os.environ.get("AF_REENTRY_COOLDOWN", "21600"))
    exits = [d for d in st["decisions"] if d.get("action") in ("take_profit", "stop_loss", "trailing_stop")]
    if exits and time.time() - exits[-1]["at"] < cooldown:
        left = cooldown - (time.time() - exits[-1]["at"])
        print(f"re-entry cooldown: {left/3600:.1f}h left after last {exits[-1]['action']}")
        save(st); return
    amount = round(usdc, 4)
    held = any(p["token"] == token for p in st["positions"])
    print(f"ALL-IN: deploy {amount} USDC -> {token} (existing position: {'yes' if held else 'no'})")
    r = _retry(lambda: C.do("USDC", token, amount, execute), label=f"allin {token}")
    if execute and r and r.get("order_uid"):
        st["pending"].append({"token": token, "usdc": amount, "order_uid": r["order_uid"],
                              "posted_at": time.time()})
        st["decisions"].append({"at": time.time(), "action": "allin_posted", "token": token,
                                "usdc": amount, "order_uid": r["order_uid"]})
        save(st)
    save(st)


def _maybe_rotate(st, pick, execute):
    """K's 2026-11-16 order ("grow the book"): if the hunter's pick is materially stronger
    than the CURRENT holding, rotate the whole book into it (even at a loss) — but only when
    the extra round-trip friction is clearly covered and the anti-churn guards hold
    (see af_trade_hunter.rotation_verdict + the 6/7-vendor consult). Returns True if a
    rotation order was posted (so hunt() does not also try to buy with idle USDC)."""
    if not st["positions"]:
        return False
    if st.get("rotating"):
        print(f"HUNT: a rotation ({st['rotating'][0]['token']}->{st['rotating'][0]['target']}) is "
              f"already pending -> waiting for the fill")
        return True
    import af_trade_hunter as H  # noqa: PLC0415
    pos = st["positions"][0]
    token = pos["token"]
    if token == pick["symbol"]:
        return False
    cur = H.holding_metrics(C._token(token)[0])
    if cur is None:
        print(f"HUNT: rotate skipped — no live pool data for held {token} (fail closed)")
        return False
    units = pos["units"]
    val = _retry(lambda: C.value_in_usdc(token, units), label=f"rot val {token}")
    entry = pos["entry_usdc"]
    pnl = ((val - entry) / entry * 100) if (val and entry) else 0.0
    age_days = (time.time() - pos.get("opened_at", time.time())) / 86400
    rots = [x for x in st["decisions"] if x.get("action") == "rotated" and time.time() - x["at"] < 86400]
    last_rot = max((x["at"] for x in st["decisions"] if x.get("action") == "rotated"), default=0.0)
    v = H.rotation_verdict(pick, cur, pnl, age_days, last_rot, len(rots))
    print(f"HUNT: rotate check {token}->{pick['symbol']}: {v['reason']}")
    if not v["ok"]:
        return False
    print(f"HUNT: ROTATE {token} ({units:.6f} = ${val:.4f}, PnL {pnl:+.1f}%) -> {pick['symbol']} "
          f"(score {pick['score']:.2f})")
    r = _retry(lambda: C.do(token, pick["symbol"], units, execute), label=f"rotate {token}->{pick['symbol']}")
    if execute and r and r.get("order_uid"):
        st["rotating"].append({"token": token, "target": pick["symbol"], "usdc": round(val or entry, 4),
                               "order_uid": r["order_uid"], "posted_at": time.time()})
        st["decisions"].append({"at": time.time(), "action": "rotate_posted", "from": token,
                                "token": pick["symbol"], "pnl_pct": round(pnl, 1),
                                "score": pick["score"], "order_uid": r["order_uid"]})
        save(st)
    return True


def hunt(execute):
    """K's 2026-11-16 order: pick the best tradeable opportunity from the WHOLE Base market
    each cycle, and deploy the whole book into it. The hunter only ever returns a token that
    passed the pool gates + a live CoW round-trip cost gate + GoPlus security; if it returns
    nothing, AF does NOT force a trade. At this budget the pick is all-in (splitting into
    sub-$2 legs is what turned the first attempt into dust)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import af_trade_hunter as H  # noqa: PLC0415
    st = load()
    me, _ = C._key_and_addr()
    st["wallet"] = me
    reconcile(st)
    d = H.hunt(write=True)
    pick = d.get("pick")
    if not pick:
        print(f"HUNT: no candidate cleared the gates this cycle ({d.get('note')})")
        save(st); return
    token = pick["symbol"]
    if any(p["token"] == token for p in st["pending"]):
        print(f"HUNT: pick {token} already has a pending order -> waiting for the fill")
        save(st); return
    if any(p["token"] == token for p in st["positions"]):
        print(f"HUNT: pick {token} already held -> nothing to do")
        save(st); return
    # K's 2026-11-16 "grow the book": if the whole book is already committed to a WEAKER
    # holding, a materially stronger pick should trigger a ROTATION (sell the holding, buy the
    # pick) rather than being blocked by an empty USDC balance. The guards live in
    # af_trade_hunter.rotation_verdict.
    if _maybe_rotate(st, pick, execute):
        save(st); return
    try:
        usdc = balance("USDC")
    except Exception as e:  # noqa: BLE001
        print(f"HUNT: USDC balance read failed ({str(e)[:50]}) -> nothing to deploy")
        save(st); return
    if usdc < 0.20:
        print(f"HUNT: USDC {usdc:.4f} below the 0.20 dust floor -> nothing to deploy")
        save(st); return
    # After an exit, wait before re-deploying (re-buying the instant a take-profit fills pays
    # the spread twice).
    cooldown = float(os.environ.get("AF_REENTRY_COOLDOWN", "21600"))
    exits = [x for x in st["decisions"] if x.get("action") in ("take_profit", "stop_loss", "trailing_stop")]
    if exits and time.time() - exits[-1]["at"] < cooldown:
        left = cooldown - (time.time() - exits[-1]["at"])
        print(f"HUNT: re-entry cooldown {left/3600:.1f}h left after last {exits[-1]['action']}")
        save(st); return
    amount = round(usdc, 4)
    print(f"HUNT: pick {token} (score {pick['score']:.2f}, friction {pick['cost']['friction_pct']:.3f}%) "
          f"-> deploy {amount} USDC")
    r = _retry(lambda: C.do("USDC", token, amount, execute), label=f"hunt {token}")
    if execute and r and r.get("order_uid"):
        st["pending"].append({"token": token, "usdc": amount, "order_uid": r["order_uid"],
                              "posted_at": time.time()})
        st["decisions"].append({"at": time.time(), "action": "hunt_posted", "token": token,
                                "usdc": amount, "score": pick["score"],
                                "order_uid": r["order_uid"]})
        save(st)
    save(st)


def trend(execute):
    """K's 2026-11-17 order ("trade only"): the single strategy a >=5-vendor quorum agreed on.

    One deep pair (WETH/USDC), low-frequency trend-follow, WIDE exits — instead of the
    negative-EV micro-cap momentum rotation (see tools/af_trend_strategy.py). Long only when
    the trend gate confirms; otherwise flat in USDC. Exits: hard stop -25%, trail 15/8, and a
    trend-break (close < 7d EMA) only after the 7-day minimum hold, so friction is amortised.
    """
    import af_trend_strategy as T  # noqa: PLC0415
    st = load()
    me, _ = C._key_and_addr()
    st["wallet"] = me
    reconcile(st)

    sig = None
    try:
        sig = T.signal(T.fetch_daily())
    except Exception as e:  # noqa: BLE001
        print(f"TREND: candle fetch failed ({str(e)[:70]}) -> FAIL CLOSED (hold, no entry)")
    close = sig.get("close") if sig else None
    ema = sig.get("ema") if sig else None

    for p in list(st["positions"]):
        units = p["units"]
        if units <= 0:
            print(f"  {p['token']}: 0 units"); continue
        val = _retry(lambda: C.value_in_usdc(p["token"], units), label=f"val {p['token']}")
        if val is None:
            print(f"  {p['token']}: no valuation path -> hold (fail closed)"); continue
        entry = p["entry_usdc"]
        pnl = (val - entry) / entry * 100
        peak = max(p.get("peak_pct", pnl), pnl)
        age = (time.time() - p.get("opened_at", time.time())) / 86400
        print(f"  {p['token']}: {units:.6f} = ${val:.4f}  entry ${entry:.2f}  "
              f"PnL {pnl:+.1f}%  peak {peak:+.1f}%  age {age:.1f}d")
        action = T.trend_decide(close, ema, pnl, peak, age)
        if peak != p.get("peak_pct"):
            p["peak_pct"] = peak
            save(st)
        if not action:
            continue
        print(f"    -> {action}")
        if not execute:
            continue
        r = _retry(lambda: C.do(p["token"], "USDC", units, True), label=f"sell {p['token']}")
        if r and r.get("order_uid"):
            st["decisions"].append({"at": time.time(), "action": action, "token": p["token"],
                                    "units": units, "value_usdc": val, "pnl_pct": round(pnl, 1),
                                    "peak_pct": round(peak, 1), "order_uid": r["order_uid"]})
            st["positions"].remove(p)
            save(st)

    if not st["positions"] and not st["pending"]:
        if not sig or not sig.get("long"):
            print(f"TREND: flat in USDC — no entry ({sig.get('reason') if sig else 'no signal'})")
        else:
            try:
                usdc = balance("USDC")
            except Exception as e:  # noqa: BLE001
                print(f"TREND: USDC balance read failed ({str(e)[:50]})"); save(st); return
            if usdc < 0.20:
                print(f"TREND: USDC {usdc:.4f} below the 0.20 dust floor -> nothing to deploy")
            else:
                amount = round(usdc, 4)
                print(f"TREND: LONG entry — close {close:.2f} > EMA {ema:.2f} (rising) "
                      f"-> deploy {amount} USDC into ETH")
                r = _retry(lambda: C.do("USDC", "ETH", amount, execute), label="trend buy ETH")
                if execute and r and r.get("order_uid"):
                    st["pending"].append({"token": "ETH", "usdc": amount,
                                          "order_uid": r["order_uid"], "posted_at": time.time()})
                    st["decisions"].append({"at": time.time(), "action": "trend_entry_posted",
                                            "token": "ETH", "usdc": amount,
                                            "order_uid": r["order_uid"]})
                    save(st)
    save(st)


def report():
    st = load()
    print(f"wallet {st.get('wallet')}")
    print(f"pending : {[(p['token'], p['order_uid'][:18]) for p in st['pending']]}")
    print(f"positions: {[(p['token'], p['entry_usdc']) for p in st['positions']]}")
    print(f"decisions: {len(st['decisions'])}")
    for d in st["decisions"][-12:]:
        print("  ", json.dumps(d)[:170])


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    cmd, execute = sys.argv[1], "--execute" in sys.argv
    if cmd == "run":
        run(execute)
    elif cmd == "monitor":
        monitor(execute)
    elif cmd == "report":
        report()
    elif cmd == "auto":
        run(execute)
        monitor(execute)
        report()
    elif cmd == "allin":
        allin(execute)
    elif cmd == "hunt":
        hunt(execute)
    elif cmd == "trend":
        trend(execute)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
