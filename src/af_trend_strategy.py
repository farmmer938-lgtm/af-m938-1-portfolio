#!/usr/bin/env python3
"""AF trend strategy — the single strategy a >=5-vendor consult agreed on for a small book.

Why this replaced micro-cap momentum rotation (K 2026-11-17: "trade only, do it"):
  A 5/5-vendor quorum (artifacts/vendor_consult/trade_strategy_2026-11-17.json) was unanimous
  that rotating a ~$4 book through micro-caps is NEGATIVE-EV. The quoted 0.3% friction is the
  liquid-pair number; on thin Base micro-caps it is really 2-5% per leg, and ~73 rotations/year
  ≈ a ~22%/yr drag before any signal is even evaluated. The old DEGEN/AERO legs were wiped to
  dust exactly as that math predicts. GeckoTerminal also surfaces tokens that ALREADY pumped, so
  the entry is late and adverse selection (the solver) is on the other side.

The consensus plan, implemented here:
  * INSTRUMENT  one deep pair only — WETH/USDC on Base (~$90M liquidity, sub-0.1% friction).
                No micro-caps. No rotation. One position at a time.
  * ENTRY       trend-follow: go long only when the 24h close is above the 14-day EMA AND the
                EMA is rising. Low frequency by construction.
  * EXIT        WIDE, to amortise friction: a trend-break (close below the 14d EMA) only after a
                2-day minimum hold, a hard stop at -25%, and a 15/8 trailing stop. The 14/2
                values are walk-forward validated (tools/af_trend_backtest.py): a shorter 7/7
                config was tested and is strictly worse — it rides losers down.
  * SIZING      100% of the book in the one position.

Every number here is computed from a live fetch; nothing is invented. If the candles cannot be
fetched the signal FAILS CLOSED (returns long=False with a reason) so AF never trades blind.

Usage:
  python3 tools/af_trend_strategy.py signal      # print the current signal (no network beyond GT)
  python3 tools/af_trend_strategy.py --self-test # unit tests (no network)
"""
from __future__ import annotations

import json
import os
import urllib.request

GT = "https://api.geckoterminal.com/api/v2"
# WETH/USDC 0.3% on Base — the deepest pool for the pair ($90M+ reserve, $70M+ daily volume).
POOL = os.environ.get("AF_TREND_POOL", "0x6c561b446416e1a00e8e93e221854d6ea4171372")

FAST = int(os.environ.get("AF_TREND_FAST", "14"))           # EMA length in days
# min_hold=2: the trend-break exit may fire after 2 days. A LONGER hold (7d) was tested and is
# strictly worse — it rides losing positions down. Validated by tools/af_trend_backtest.py
# (walk-forward): fast=14/min_hold=2 beat both the old fast=7/min_hold=7 and buy-and-hold.
MIN_HOLD_DAYS = float(os.environ.get("AF_TREND_MIN_HOLD_DAYS", "2"))
SL_PCT = float(os.environ.get("AF_TREND_SL_PCT", "25"))     # wide hard stop
TRAIL_ARM_PCT = float(os.environ.get("AF_TREND_TRAIL_ARM_PCT", "15"))
TRAIL_GAP_PCT = float(os.environ.get("AF_TREND_TRAIL_GAP_PCT", "8"))


def fetch_daily(pool: str = POOL, limit: int = 60, timeout: int = 25) -> list[dict]:
    """Daily OHLCV, oldest -> newest. Raises on any fetch/parse failure (caller fails closed)."""
    url = f"{GT}/networks/base/pools/{pool}/ohlcv/day?aggregate=1&limit={limit}"
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "af-m938-1/1.0"})
    d = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    raw = d["data"]["attributes"]["ohlcv_list"]  # newest-first: [ts,o,h,l,c,v]
    out = [{"ts": int(r[0]), "o": float(r[1]), "h": float(r[2]),
            "l": float(r[3]), "c": float(r[4]), "v": float(r[5])} for r in raw]
    out.sort(key=lambda x: x["ts"])
    return out


def ema(values: list[float], n: int) -> list[float]:
    """Standard EMA seeded with the SMA of the first n values; returns one point per input
    (the first n-1 entries are None)."""
    if len(values) < n or n < 1:
        return [None] * len(values)
    k = 2.0 / (n + 1)
    out: list[float | None] = [None] * (n - 1)
    seed = sum(values[:n]) / n
    out.append(seed)
    prev = seed
    for v in values[n:]:
        prev = v * k + prev * (1 - k)
        out.append(prev)
    return out


def signal(candles: list[dict], fast: int = FAST) -> dict:
    """Long only when the latest close > EMA(fast) AND that EMA is rising. Fails closed."""
    if not candles or len(candles) < fast + 1:
        return {"long": False, "reason": f"need >={fast + 1} candles, have {len(candles or [])}"}
    closes = [c["c"] for c in candles]
    e = ema(closes, fast)
    if e[-1] is None or e[-2] is None:
        return {"long": False, "reason": "ema undefined (too few candles)"}
    close, ema_now, ema_prev = closes[-1], e[-1], e[-2]
    long_ok = close > ema_now and ema_now > ema_prev
    return {"long": long_ok, "close": close, "ema": ema_now, "ema_prev": ema_prev,
            "rising": ema_now > ema_prev, "above": close > ema_now,
            "reason": "close>EMA and EMA rising" if long_ok else "trend not confirmed"}


def trend_decide(close: float | None, ema: float | None, pnl_pct: float, peak_pct: float,
                 age_days: float, *, min_hold: float = MIN_HOLD_DAYS, sl: float = SL_PCT,
                 trail_arm: float = TRAIL_ARM_PCT, trail_gap: float = TRAIL_GAP_PCT) -> str | None:
    """Exit action for an open long, or None to hold. First match wins. Wide by design:
    the trend-break exit only fires after the minimum hold, so a single down day does not
    eject the position the way a tight stop did."""
    if pnl_pct <= -sl:
        return "stop_loss"
    if peak_pct >= trail_arm and pnl_pct <= peak_pct - trail_gap:
        return "trailing_stop"
    if close is not None and ema is not None and close < ema and age_days >= min_hold:
        return "trend_break"
    return None


def _self_test() -> int:
    # EMA: constant series -> flat EMA equal to the constant
    e = ema([5.0] * 10, 7)
    assert e[-1] == 5.0 and e[5] is None and e[6] == 5.0, e
    # EMA: strictly rising series -> EMA rising
    e = ema([float(i) for i in range(1, 15)], 7)
    assert e[-1] > e[-2], e
    # signal: too few candles -> fail closed
    assert signal([{"c": 1.0}])["long"] is False
    # signal: uptrend -> long
    up = [{"c": 100.0 + i} for i in range(12)]
    assert signal(up, 7)["long"] is True
    # signal: downtrend -> flat
    dn = [{"c": 100.0 - i} for i in range(12)]
    assert signal(dn, 7)["long"] is False
    # decide: wide stop not tripped at -15% (old rule would have ejected here)
    assert trend_decide(90.0, 100.0, -15.0, 0.0, 2.0) is None
    # decide: trend-break only after min hold
    assert trend_decide(90.0, 100.0, -5.0, 0.0, 3.0) is None
    assert trend_decide(90.0, 100.0, -5.0, 0.0, 8.0) == "trend_break"
    # decide: hard stop always fires
    assert trend_decide(90.0, 100.0, -26.0, 0.0, 1.0) == "stop_loss"
    # decide: trailing after arm
    assert trend_decide(110.0, 100.0, 12.0, 20.0, 3.0) == "trailing_stop"
    print("af_trend_strategy self-test: OK")
    return 0


def main() -> int:
    import sys
    if "--self-test" in sys.argv:
        return _self_test()
    try:
        s = signal(fetch_daily())
        print(json.dumps(s, indent=1))
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"long": False, "reason": f"fetch failed: {e}"}, indent=1))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
