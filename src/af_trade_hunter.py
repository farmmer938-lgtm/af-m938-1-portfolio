#!/usr/bin/env python3
"""AF market hunter — continuously scan the WHOLE Base market for a tradeable edge.

K directive 2026-11-16: "ใช้กลยุทธ์ตามงบที่มีปั้นพอร์ตก่อน ... ตลาดคริปโตมีเยอะแยะหาโอกาสให้เจอ
ทีมค้นหาก็ต้องค้นหาโอกาสตลอดเวลา." So the hunt is not ETH/USDC-only and not daily — it scans
the market every cycle and only ever proposes a token that clears BOTH a safety gate and a
cost gate.

Method (built from a >=5-vendor consult, artifacts/vendor_consult/trading_growth_design.json):
  1. SCAN  GeckoTerminal base trending + new + top pools (keyless, live) with multi-timeframe
           momentum (m5..h24), 24h volume, liquidity and pool age.
  2. GATE  pool filters -> CoW tradeability (real buy + sell quotes = can AF exit?) -> GoPlus
           token security (honeypot / sell-tax / open-source / holders). Fail CLOSED: any check
           that cannot be verified rejects the token.
  3. COST  a real round-trip USDC->X->USDC quote gives the true friction (fee + impact + spread).
           A pick ships only if friction is a small fraction of the target move.
  4. PICK  the single highest-momentum survivor (all-in at this budget: splitting sub-$2 legs is
           what turned the first attempt into dust) -> AF_TRADE_HUNTER.json for the loop to act on.

The edge signal (momentum) is a forecast; the gates are deterministic. AF never invents a number:
every figure in the output comes from a live fetch or a live quote.

Usage:
  python3 tools/af_trade_hunter.py scan                 # scan + write AF_TRADE_HUNTER.json
  python3 tools/af_trade_hunter.py pick                 # print the current best pick
  python3 tools/af_trade_hunter.py --self-test          # unit tests (no network)
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
BRAIN = Path(os.environ.get("AF_BRAIN_DIR", str(HERE.parent)))
OUT = BRAIN / "AF_TRADE_HUNTER.json"

GT = "https://api.geckoterminal.com/api/v2"
GOPLUS = "https://api.gopluslabs.io/api/v1/token_security/8453"
COW = "https://api.cow.fi/base/api/v1/quote"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
WETH = "0x4200000000000000000000000000000000000006"
# The CoW `from`/`receiver` must be AF's real Base address. AF_MAIN_WALLET is a 140-char
# secret blob (NOT an address), so never use it here: derive from the swap key, else use the
# known address.
AF_ADDR_FALLBACK = "0xf3C99a6d6e7C6b2ae00b44dC42cC3eb7691D7702"


def _wallet() -> str:
    try:
        sys.path.insert(0, str(HERE))
        import af_cow_swap as C  # noqa: PLC0415
        me, _ = C._key_and_addr()
        if me and len(me) == 42:
            return me
    except Exception:  # noqa: BLE001
        pass
    return AF_ADDR_FALLBACK


WALLET = _wallet()
# Tokens AF can actually trade on CoW today (present in af_cow_swap.TOKENS, so AF can both
# BUY and EXIT gaslessly). The hunter scans the WHOLE market for momentum but only ever PICKS
# from this set — that is what makes the exit always possible on a $4 book with no gas.
# Extend as more tokens are verified tradeable. Env override: AF_HUNT_ALLOWLIST=addr:SYM,addr:SYM
TRADEABLE = {
    "0x940181a94a35a4569e4529a3cdfb74e38fd98631": "AERO",
    "0x4ed4e862860bed51a9570b96d89af5e1b0efefed": "DEGEN",
    "0x532f27101965dd16442e59d40670faf5ebb142e4": "BRETT",
    "0xac1bd2486aaf3b5c0fc3fd868558b082a531b2b4": "TOSHI",
    "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": "cbBTC",
}
if os.environ.get("AF_HUNT_ALLOWLIST"):
    TRADEABLE = {a.lower(): s for a, s in (x.split(":") for x in os.environ["AF_HUNT_ALLOWLIST"].split(","))}
else:
    # Tokens proven tradeable at our size by tools/af_trade_universe.py (live CoW round-trip
    # quote + GoPlus). Five hand-picked tokens meant a dip had to land in one of five; the file
    # widens the net without loosening a gate, because every entry already passed both.
    try:
        _u = json.loads((BRAIN / "AF_TRADE_UNIVERSE.json").read_text())
        for _a, _m in (_u.get("tokens") or {}).items():
            TRADEABLE.setdefault(_a.lower(), _m.get("symbol") or _a[:8])
    except Exception:  # noqa: BLE001 - a missing/stale file must not break the hunt
        pass
# Quote assets: never pick these as the "base" token (they are the denominator, not a trade).
QUOTES = {
    "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",  # USDC
    "0x4200000000000000000000000000000000000006",  # WETH
    "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf",  # cbBTC
    "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",  # native ETH sentinel
}

# --- thresholds (env-overridable; defaults = the consensus of the 5-vendor consult) ---
MIN_LIQ_USD = float(os.environ.get("AF_HUNT_MIN_LIQ", "25000"))
MIN_VOL24_USD = float(os.environ.get("AF_HUNT_MIN_VOL", "50000"))
MIN_AGE_HOURS = float(os.environ.get("AF_HUNT_MIN_AGE_H", "6"))
MIN_VOL_LIQ = float(os.environ.get("AF_HUNT_MIN_VOL_LIQ", "0.05"))  # reject stagnant pools; the
# precise liquidity test is the live CoW round-trip cost gate below (it measures real slippage).
MIN_M5 = float(os.environ.get("AF_HUNT_MIN_M5", "-2.0"))     # not dumping right now
MIN_H1 = float(os.environ.get("AF_HUNT_MIN_H1", "-1.0"))     # not crashing this hour
MIN_H6 = float(os.environ.get("AF_HUNT_MIN_H6", "-2.0"))     # not collapsing this 6h
MIN_H24 = float(os.environ.get("AF_HUNT_MIN_H24", "3.0"))    # UP on the day = the trend filter
MAX_M5 = float(os.environ.get("AF_HUNT_MAX_M5", "8.0"))      # reject blow-off spikes
MAX_H24 = float(os.environ.get("AF_HUNT_MAX_H24", "150.0"))
# --- strategy mode (2026-11-17): the ONLY signal that survived a fair walk-forward test with a
# 95% bootstrap CI excluding zero (tools/af_edge_search.py, 35 symbols x ~10y) is MEAN-REVERSION:
# buy after an ~8-12% 1-day drop, hold ~3 days. Momentum (buying pumps) tested NEGATIVE OOS.
# Default is therefore the measured edge, not the old momentum chase. Set AF_HUNT_MODE=momentum
# to revert. The regime kill switch (below) guards the single biggest risk: a market-wide crash
# where "buy the dip" becomes a value trap. ---
HUNT_MODE = os.environ.get("AF_HUNT_MODE", "meanrev")
MR_MIN_DROP = float(os.environ.get("AF_HUNT_MR_MIN_DROP", "-25.0"))   # not deeper than this (depeg/rug)
MR_MAX_DROP = float(os.environ.get("AF_HUNT_MR_MAX_DROP", "-12.0"))   # a real dip, not noise
# Measured 2026-12-16 (tools/af_wavetrend.py, 35 daily majors, OOS 60/40, fee 0.30%): the dip rule
# earns +1.15%/trade at -8% (n=962, t=3.21), +3.92% at -12% (n=286, t=5.15) and +5.03% at -15%
# (n=129). The WaveTrend green dot was tested as an entry and fails out-of-sample (-0.18%, n=362).
# Shallower dips are kept out by default; AF_HUNT_MR_MAX_DROP=-8.0 restores the old band.
MR_MAX_H6 = float(os.environ.get("AF_HUNT_MR_MAX_H6", "1.0"))         # h6 must be <= this: no buying into a 6h bounce
CRASH_ETH_H24 = float(os.environ.get("AF_HUNT_CRASH_ETH_H24", "-12.0"))  # market-wide crash guard
# The friction gate is a fraction of the move the trade is actually aiming at. The executor's TP is
# +3.5% in meanrev and +20% in momentum (af_portfolio_manager.TAKE_PROFIT_PCT); a stale 30% default
# here let a pick through with up to 7.5% round-trip friction against a 3.5% target.
TARGET_GAIN_PCT = float(os.environ.get("AF_HUNT_TARGET_PCT",
                                       "3.5" if HUNT_MODE == "meanrev" else "20.0"))
MAX_FRICTION_FRAC = float(os.environ.get("AF_HUNT_MAX_FRICTION_FRAC", "0.25"))  # friction < 25% of target
MIN_HOLDERS = int(os.environ.get("AF_HUNT_MIN_HOLDERS", "200"))
MAX_TAX = float(os.environ.get("AF_HUNT_MAX_TAX", "0.10"))
NOTIONAL = float(os.environ.get("AF_HUNT_NOTIONAL", "4.0"))    # the size we actually quote for
VERIFY_N = int(os.environ.get("AF_HUNT_VERIFY_N", "8"))
ETH_ADDR = "0x4200000000000000000000000000000000000006"       # WETH on Base (market proxy)
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"


def book_usdc() -> float | None:
    """USDC the wallet can actually commit. A $4 quote against a $0.01 book is a fiction, and
    the hunter used to print it as if it were the size it would trade."""
    if WALLET == AF_ADDR_FALLBACK and not os.environ.get("AF_SWAP_KEY_FILE"):
        # Without the book key this process resolves to AF's own dust wallet (0.01 USDC), and
        # reporting that as the book is the 2026-12-09 defect. Unknown, never a wrong number.
        return None
    data = "0x70a08231" + "0" * 24 + WALLET[2:].lower()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                       "params": [{"to": USDC, "data": data}, "latest"]}).encode()
    try:
        req = urllib.request.Request("https://base-rpc.publicnode.com", data=body,
                                     headers={"Content-Type": "application/json"})
        return int(json.load(urllib.request.urlopen(req, timeout=15))["result"], 16) / 1e6
    except Exception:  # noqa: BLE001 - a failed read must not invent a balance
        return None


def market_regime() -> dict:
    """Market-wide crash guard — the single biggest risk the 5/7 quorum named. In a broad
    drawdown 'buy the dip' becomes a value trap, so when the market proxy (WETH) is down hard
    on the day we FAIL CLOSED: no new entry this cycle."""
    try:
        d = _get(f"{GT}/networks/base/tokens/{ETH_ADDR}/pools?page=1")
        best, best_liq = None, 0.0
        for p in d.get("data", []):
            a = p["attributes"]
            liq = _pct(a, "reserve_in_usd")
            if liq > best_liq:
                best, best_liq = a, liq
        if not best:
            return {"ok": False, "reason": "no ETH pool data (fail closed)"}
        h24 = _pct(best.get("price_change_percentage") or {}, "h24")
        if h24 <= CRASH_ETH_H24:
            return {"ok": False, "reason": f"market-wide crash: ETH h24 {h24:.1f}% <= {CRASH_ETH_H24}%"}
        return {"ok": True, "eth_h24": h24}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"regime read failed: {str(e)[:50]}"}

# --- rotation (K 2026-11-16 "grow the book"; 6/7-vendor consult artifacts/vendor_consult/
# rotation_rule_design.json). When the hunter finds a candidate materially stronger than the
# CURRENT holding, AF may sell the holding (even at a loss) and rotate in — but only when the
# new edge clearly covers the extra round-trip friction and anti-churn guards hold. ---
ROTATE_SCORE_DELTA = float(os.environ.get("AF_ROTATE_SCORE_DELTA", "2.0"))    # median of consult
ROTATE_MOM_DELTA = float(os.environ.get("AF_ROTATE_MOM_DELTA", "3.0"))        # h24 % advantage
ROTATE_EDGE_MULT = float(os.environ.get("AF_ROTATE_EDGE_MULT", "2.0"))        # edge >= mult * friction
ROTATE_COOLDOWN_S = float(os.environ.get("AF_ROTATE_COOLDOWN_S", "21600"))    # 6h (KiloCode)
ROTATE_MAX_PER_DAY = int(os.environ.get("AF_ROTATE_MAX_PER_DAY", "1"))
ROTATE_WEAK_PNL = float(os.environ.get("AF_ROTATE_WEAK_PNL", "-5.0"))         # holding is weak
ROTATE_MIN_AGE_D = float(os.environ.get("AF_ROTATE_MIN_AGE_D", "2.0"))        # ...or held long
ROTATE_HOLD_DAYS = float(os.environ.get("AF_ROTATE_HOLD_DAYS", "2.0"))        # edge horizon (48h)


_LAST_GET = [0.0]
_GET_GAP = float(os.environ.get("AF_HUNT_GET_GAP", "4.0"))


def _get(url: str, timeout: int = 25, tries: int = 5) -> dict:
    # GeckoTerminal's free tier rate-limits by IP (~30 req/min, shared); pace calls hard
    # and back off on 429 so a scan never dies half-way.
    for i in range(tries):
        gap = _GET_GAP - (time.time() - _LAST_GET[0])
        if gap > 0:
            time.sleep(gap)
        req = urllib.request.Request(url, headers={"User-Agent": "af/1.0", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                _LAST_GET[0] = time.time()
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            _LAST_GET[0] = time.time()
            if e.code == 429 and i < tries - 1:
                time.sleep(15 * (i + 1))
                continue
            raise


def _post(url: str, body: dict, timeout: int = 30) -> dict:
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "af/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def cow_quote(sell: str, buy: str, sell_amount_units: int) -> dict | None:
    """A real CoW quote. Returns None if CoW cannot route it (=> AF could not trade it)."""
    body = {"sellToken": sell, "buyToken": buy, "sellAmountBeforeFee": str(sell_amount_units),
            "kind": "sell", "from": WALLET, "receiver": WALLET, "validTo": int(time.time()) + 1800}
    try:
        d = _post(COW, body)
    except urllib.error.HTTPError as e:
        return {"error": f"http {e.code}"}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:80]}
    q = d.get("quote") or {}
    if not q.get("buyAmount"):
        return {"error": "no route"}
    return {"buyAmount": int(q["buyAmount"]), "feeAmount": int(q.get("feeAmount") or 0)}


def _pct(d: dict, k: str) -> float:
    try:
        return float(d.get(k) or 0)
    except (TypeError, ValueError):
        return 0.0


LAST_RAW = 0   # pools actually seen this scan, before any gate: 0 means "no data", not "no setup"
REJECTS: dict[str, int] = {}   # why pools failed, so "no trade" can be read as a reason, not a mood


def _rej(reason: str) -> None:
    REJECTS[reason] = REJECTS.get(reason, 0) + 1


def pool_candidates(attrs: dict, base_addr: str, quote_addr: str, now: float) -> dict | None:
    """Apply the pool-level gates. Return a normalized candidate or None."""
    if (base_addr or "").lower() in QUOTES:
        _rej("quote_as_base")
        return None
    pc = attrs.get("price_change_percentage") or {}
    vol = attrs.get("volume_usd") or {}
    liq = _pct(attrs, "reserve_in_usd")
    vol24 = _pct(vol, "h24")
    m5, h1, h6, h24 = _pct(pc, "m5"), _pct(pc, "h1"), _pct(pc, "h6"), _pct(pc, "h24")
    try:
        age_h = (now - time.mktime(time.strptime(attrs["pool_created_at"], "%Y-%m-%dT%H:%M:%SZ"))) / 3600
    except Exception:  # noqa: BLE001
        age_h = 0.0
    if liq < MIN_LIQ_USD or vol24 < MIN_VOL24_USD or age_h < MIN_AGE_HOURS:
        _rej("thin_pool")
        return None
    if liq <= 0 or vol24 / liq < MIN_VOL_LIQ:
        _rej("stagnant")
        return None
    fdv = _pct(attrs, "fdv_usd")
    if HUNT_MODE == "meanrev":
        # BUY THE DIP: the measured edge. Entry gate = a real 1-day drop, still liquid, not a
        # continuing collapse. (h24 in [-25%, -8%], h6 not still falling hard.)
        if not (MR_MIN_DROP <= h24 <= MR_MAX_DROP):
            _rej("no_dip" if h24 > MR_MAX_DROP else "too_deep")
            return None
        if h6 > MR_MAX_H6:
            _rej("already_bouncing")
            return None
        score = (-h24) * 0.5 + 0.2 * (-h6) + 2.0 * min(vol24 / liq, 3.0)
        return {"name": attrs.get("name"), "base_token": base_addr, "quote_token": quote_addr,
                "pool": (attrs.get("address") or ""), "liquidity_usd": round(liq, 2),
                "vol24_usd": round(vol24, 2), "vol_liq_ratio": round(vol24 / liq, 3),
                "age_hours": round(age_h, 1), "fdv_usd": round(fdv, 2),
                "m5": m5, "h1": h1, "h6": h6, "h24": h24, "score": round(score, 3),
                "mode": "meanrev"}
    # Momentum mode (legacy): up on the day, not crashing now, and not a blow-off spike.
    if not (MIN_H24 <= h24 <= MAX_H24) or h1 < MIN_H1 or h6 < MIN_H6:
        _rej("momentum_trend")
        return None
    if not (MIN_M5 <= m5 <= MAX_M5):
        return None
    score = 0.35 * h24 + 0.25 * h6 + 0.20 * h1 + 0.10 * m5 + 5.0 * min(vol24 / liq, 3.0)
    return {"name": attrs.get("name"), "base_token": base_addr, "quote_token": quote_addr,
            "pool": (attrs.get("address") or ""), "liquidity_usd": round(liq, 2),
            "vol24_usd": round(vol24, 2), "vol_liq_ratio": round(vol24 / liq, 3),
            "age_hours": round(age_h, 1), "fdv_usd": round(fdv, 2),
            "m5": m5, "h1": h1, "h6": h6, "h24": h24, "score": round(score, 3),
            "mode": "momentum"}


def scan_market(pages: int | None = None) -> list[dict]:
    """Fetch base trending + new + top pools AND each allowlist token's own top pools, then
    return pool-level candidates. The per-token fetch is what guarantees the tradeable tokens
    are always evaluated, not only when they happen to appear on a generic list."""
    # Eight pages, not two (2026-12-08): a two-page scan saw 101 pools and produced no
    # candidate in two cycles running. The gates below are what decide, so a wider net
    # costs four API calls and cannot loosen a trade.
    if pages is None:
        pages = int(os.environ.get("AF_HUNT_PAGES", "8"))
    now = time.time()
    seen: dict[str, dict] = {}
    sources = [f"{GT}/networks/base/trending_pools", f"{GT}/networks/base/new_pools"]
    sources += [f"{GT}/networks/base/pools?page={p}&sort=h24_volume_usd_desc" for p in range(1, pages + 1)]
    sources += [f"{GT}/networks/base/tokens/{addr}/pools?page=1" for addr in TRADEABLE]
    for url in sources:
        try:
            d = _get(url)
        except Exception as e:  # noqa: BLE001
            print(f"  scan source failed ({url.split('/networks/base/')[1][:24]}): {str(e)[:60]}")
            continue
        for p in d.get("data", []):
            rel = p.get("relationships", {})
            base = (rel.get("base_token", {}).get("data", {}) or {}).get("id", "")
            quote = (rel.get("quote_token", {}).get("data", {}) or {}).get("id", "")
            base_addr = base.split("_", 1)[-1].lower()
            quote_addr = quote.split("_", 1)[-1].lower()
            if not base_addr:
                continue
            c = pool_candidates(p.get("attributes") or {}, base_addr, quote_addr, now)
            if not c:
                continue
            prev = seen.get(base_addr)
            if prev is None or c["liquidity_usd"] > prev["liquidity_usd"]:
                seen[base_addr] = c
    return sorted(seen.values(), key=lambda c: c["score"], reverse=True)


def scan_market_dex(notional: float = 0.0) -> list[dict]:
    """DexScreener fallback: build the same candidates when GeckoTerminal is rate-limited.

    GeckoTerminal's free tier is shared-IP and answers 429 here for long stretches, which made
    every scan return 0 and read as "no opportunity" instead of "no data". DexScreener needs no
    key, so the allowlist is still evaluated. Pool gates are applied through the same
    pool_candidates() so a fallback pick obeys identical rules.
    """
    now = time.time()
    seen: dict[str, dict] = {}
    for addr in TRADEABLE:
        url = f"https://api.dexscreener.com/token-pairs/v1/base/{addr}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "af/1.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                pairs = json.loads(r.read().decode())
        except Exception as e:  # noqa: BLE001
            print(f"  dex source failed ({addr[:10]}): {str(e)[:60]}")
            continue
        if not isinstance(pairs, list):
            continue
        global LAST_RAW
        for p in pairs:
            base_addr = ((p.get("baseToken") or {}).get("address") or "").lower()
            quote_addr = ((p.get("quoteToken") or {}).get("address") or "").lower()
            if base_addr.lower() != addr.lower() or quote_addr not in QUOTES:
                continue
            LAST_RAW += 1
            ch = p.get("priceChange") or {}
            created = p.get("pairCreatedAt")
            attrs = {
                "name": (p.get("baseToken") or {}).get("symbol"),
                "address": p.get("pairAddress"),
                "reserve_in_usd": (p.get("liquidity") or {}).get("usd") or 0,
                "volume_usd": {"h24": (p.get("volume") or {}).get("h24") or 0},
                "fdv_usd": p.get("fdv") or 0,
                "price_change_percentage": {k: ch.get(k) or 0 for k in ("m5", "h1", "h6", "h24")},
                "pool_created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created / 1000)) if created else None,
            }
            c = pool_candidates(attrs, base_addr, quote_addr, now)
            if not c:
                continue
            prev = seen.get(base_addr)
            if prev is None or c["liquidity_usd"] > prev["liquidity_usd"]:
                seen[base_addr] = c
        time.sleep(1.2)  # DexScreener allows ~60/min; keep well clear
    return sorted(seen.values(), key=lambda c: c["score"], reverse=True)


def holding_metrics(base_addr: str) -> dict | None:
    """Score the CURRENT holding's own top pool, for the rotation comparison.
    Unlike pool_candidates this does NOT apply the trend gate: the position is already held,
    so we only need its present momentum/score to decide whether a strictly stronger
    candidate justifies paying to rotate out of it (see af_portfolio_manager._maybe_rotate)."""
    addr = base_addr.lower()
    # Native ETH has no USD pools of its own; score it via its WETH wrapper's pools.
    if addr == "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee":
        addr = "0x4200000000000000000000000000000000000006"
    try:
        d = _get(f"{GT}/networks/base/tokens/{addr}/pools?page=1")
    except Exception:  # noqa: BLE001
        return None
    best = None
    for p in d.get("data", []):
        rel = p.get("relationships", {})
        quote = ((rel.get("quote_token", {}).get("data", {}) or {}).get("id", "")).split("_", 1)[-1].lower()
        if quote not in QUOTES:
            continue
        a = p.get("attributes") or {}
        liq = _pct(a, "reserve_in_usd")
        if liq <= 0:
            continue
        vol24 = _pct(a.get("volume_usd") or {}, "h24")
        pc = a.get("price_change_percentage") or {}
        m5, h1, h6, h24 = _pct(pc, "m5"), _pct(pc, "h1"), _pct(pc, "h6"), _pct(pc, "h24")
        score = 0.35 * h24 + 0.25 * h6 + 0.20 * h1 + 0.10 * m5 + 5.0 * min(vol24 / liq, 3.0)
        cand = {"name": a.get("name"), "score": round(score, 3), "h24": h24, "h6": h6,
                "liquidity_usd": round(liq, 2)}
        if best is None or liq > best["liquidity_usd"]:
            best = cand
    return best



def cost_gate(base_addr: str, notional: float = NOTIONAL) -> dict:
    """Real round-trip quote -> true friction. Returns a gate verdict dict."""
    units_in = int(round(notional * 1e6))                       # USDC has 6 decimals
    buy = cow_quote(USDC, base_addr, units_in)
    if not buy or "buyAmount" not in buy:
        return {"ok": False, "reason": f"no buy quote ({buy.get('error') if buy else 'none'})"}
    bought = buy["buyAmount"]                                   # token units (18 dec assumed; ratio-only use)
    sell_units = int(bought * 0.999)                            # leave a hair for rounding
    sell = cow_quote(base_addr, USDC, sell_units)
    if not sell or "buyAmount" not in sell:
        return {"ok": False, "reason": f"no sell quote ({sell.get('error') if sell else 'none'})"}
    usdc_out = sell["buyAmount"] / 1e6
    net = usdc_out - notional
    friction_pct = -net / notional * 100.0                     # same-instant round trip loses ~fee+spread
    allowed = TARGET_GAIN_PCT * MAX_FRICTION_FRAC
    return {"ok": friction_pct <= allowed, "roundtrip_usdc_out": round(usdc_out, 6),
            "net_usdc": round(net, 6), "friction_pct": round(friction_pct, 4),
            "allowed_friction_pct": round(allowed, 4),
            "reason": "" if friction_pct <= allowed else f"friction {friction_pct:.3f}% > allowed {allowed:.3f}%"}


def security_gate(base_addr: str) -> dict:
    """GoPlus token security. Fail CLOSED: if we cannot verify, reject."""
    try:
        d = _get(f"{GOPLUS}?contract_addresses={base_addr}")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"goplus unreachable ({str(e)[:50]})"}
    res = (d.get("result") or {})
    v = res.get(base_addr) or res.get(base_addr.lower()) or (next(iter(res.values())) if res else None)
    if not v:
        return {"ok": False, "reason": "goplus: no data (fail closed)"}
    def flag(name: str, bad: str = "1") -> bool:
        return str(v.get(name, "")).strip() == bad
    checks = {
        "is_honeypot": not flag("is_honeypot"),
        "cannot_sell_all": not flag("cannot_sell_all"),
        "is_open_source": flag("is_open_source", "1"),
        "is_blacklisted": not flag("is_blacklisted"),
        "hidden_owner": not flag("hidden_owner"),
        "can_take_back_ownership": not flag("can_take_back_ownership"),
        "transfer_pausable": not flag("transfer_pausable"),
        "owner_change_balance": not flag("owner_change_balance"),
    }
    try:
        buy_tax = float(v.get("buy_tax") or 0)
        sell_tax = float(v.get("sell_tax") or 0)
        holders = int(float(v.get("holder_count") or 0))
    except (TypeError, ValueError):
        return {"ok": False, "reason": "goplus: unparseable tax/holder fields (fail closed)"}
    checks["buy_tax_ok"] = buy_tax <= MAX_TAX
    checks["sell_tax_ok"] = sell_tax <= MAX_TAX
    checks["holders_ok"] = holders >= MIN_HOLDERS
    failed = [k for k, ok in checks.items() if not ok]
    return {"ok": not failed, "failed": failed, "buy_tax": buy_tax, "sell_tax": sell_tax,
            "holder_count": holders,
            "reason": "" if not failed else "failed: " + ",".join(failed)}


def rotation_verdict(pick: dict, cur_metrics: dict | None, cur_pnl_pct: float, cur_age_days: float,
                     last_rot_ts: float, rots_last_24h: int, now: float | None = None) -> dict:
    """Pure decision: rotate the CURRENT holding into `pick`? All gates must pass. Returns
    {"ok": bool, "reason": str, "edge_pct": float|None}. No network — testable in isolation."""
    now = now or time.time()
    if not pick:
        return {"ok": False, "reason": "no candidate", "edge_pct": None}
    if cur_metrics is None:
        return {"ok": False, "reason": "current holding has no live pool data (fail closed)", "edge_pct": None}
    # 1) the new pick must be materially stronger
    d_score = pick["score"] - cur_metrics["score"]
    d_mom = pick["h24"] - cur_metrics["h24"]
    if d_score < ROTATE_SCORE_DELTA:
        return {"ok": False, "reason": f"score delta {d_score:.2f} < {ROTATE_SCORE_DELTA}", "edge_pct": None}
    if d_mom < ROTATE_MOM_DELTA:
        return {"ok": False, "reason": f"momentum delta {d_mom:.2f}% < {ROTATE_MOM_DELTA}%", "edge_pct": None}
    # 2) the new edge must clearly cover the EXTRA round-trip friction of the rotation
    friction_pct = pick["cost"]["friction_pct"]   # a full round-trip quote = both legs of the rotation
    edge_pct = d_mom * ROTATE_HOLD_DAYS              # d_mom is a 24h rate; extend to the hold window
    if edge_pct < ROTATE_EDGE_MULT * friction_pct:
        return {"ok": False, "reason": f"edge {edge_pct:.2f}% < {ROTATE_EDGE_MULT}x friction {friction_pct:.2f}%",
                "edge_pct": edge_pct}
    # 3) the current position must actually be weak (else let the winner run)
    if cur_pnl_pct > ROTATE_WEAK_PNL and cur_age_days < ROTATE_MIN_AGE_D:
        return {"ok": False, "reason": f"holding not weak (pnl {cur_pnl_pct:.1f}%, age {cur_age_days:.1f}d)",
                "edge_pct": edge_pct}
    # 4) anti-churn
    if rots_last_24h >= ROTATE_MAX_PER_DAY:
        return {"ok": False, "reason": f"already rotated {rots_last_24h}x in 24h (max {ROTATE_MAX_PER_DAY})",
                "edge_pct": edge_pct}
    if last_rot_ts and now - last_rot_ts < ROTATE_COOLDOWN_S:
        left = (ROTATE_COOLDOWN_S - (now - last_rot_ts)) / 3600
        return {"ok": False, "reason": f"rotation cooldown {left:.1f}h left", "edge_pct": edge_pct}
    return {"ok": True, "reason": f"rotate: score {cur_metrics['score']:.2f}->{pick['score']:.2f}, "
            f"h24 {cur_metrics['h24']:.2f}%->{pick['h24']:.2f}%, edge {edge_pct:.2f}% > {ROTATE_EDGE_MULT}x"
            f" friction {friction_pct:.2f}%", "edge_pct": edge_pct}


def hunt(verify_n: int = VERIFY_N, write: bool = True) -> dict:
    t0 = time.time()
    # Market-wide crash guard first (mean-reversion's biggest risk): fail closed, no new entry.
    if HUNT_MODE == "meanrev":
        reg = market_regime()
        if not reg["ok"]:
            out = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "mode": HUNT_MODE,
                   "scanned": 0, "verified": 0, "pick": None, "candidates": [],
                   "note": f"regime guard: {reg['reason']}"}
            if write:
                OUT.write_text(json.dumps(out, indent=1))
            print(f"HUNT: {out['note']} -> no entry this cycle")
            return out
    pools = scan_market()
    source = "geckoterminal"
    # Only consider tokens AF can actually exit gaslessly (allowlist). Everything else in the
    # market is scanned for context but cannot be picked, because a $4 book with no gas must
    # never end up holding a token it cannot sell.
    pools = [c for c in pools if c["base_token"] in TRADEABLE]
    if not pools:
        # GT is shared-IP rate-limited (429) here for long stretches, so an empty result usually
        # means "no data", not "no opportunity". Re-scan the allowlist through DexScreener.
        print("scan: no tradeable candidate from geckoterminal, falling back to dexscreener")
        pools = [c for c in scan_market_dex() if c["base_token"] in TRADEABLE]
        source = "dexscreener"
    if not pools and LAST_RAW == 0:
        # Zero raw pools means both feeds were rate-limited or empty. Reporting that as
        # "no-trade" is how AF sat out real setups while looking healthy.
        out = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "mode": HUNT_MODE,
               "scanned": 0, "verified": 0, "pick": None, "candidates": [], "raw_pools": 0,
               "secs": round(time.time() - t0, 1),
               "note": "SCAN_FAILED: no market data from geckoterminal or dexscreener — verdict UNKNOWN, not a no-trade"}
        if write:
            OUT.write_text(json.dumps(out, indent=1))
        print(f"HUNT: {out['note']}")
        return out
    print(f"scan: {len(pools)} tradeable pool candidates passed the pool gates (source={source})")
    survivors = []
    for c in pools[:verify_n]:
        c["symbol"] = TRADEABLE[c["base_token"]]
        cg = cost_gate(c["base_token"])
        if not cg["ok"]:
            print(f"  {c['name'][:22]:22s} cost gate FAIL: {cg['reason']}")
            continue
        sg = security_gate(c["base_token"])
        if not sg["ok"]:
            print(f"  {c['name'][:22]:22s} security gate FAIL: {sg['reason']}")
            continue
        c.update({"cost": cg, "security": sg, "verified": True})
        survivors.append(c)
        print(f"  {c['name'][:22]:22s} PASS  score {c['score']:.2f}  friction {cg['friction_pct']:.3f}%  holders {sg['holder_count']}")
    pick = survivors[0] if survivors else None
    book = book_usdc()
    quoted = NOTIONAL if book is None else round(min(NOTIONAL, book), 6)
    out = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "mode": HUNT_MODE,
           "scanned": len(pools), "raw_pools": LAST_RAW, "gate_fails": dict(sorted(REJECTS.items(), key=lambda kv: -kv[1])),
           "verified": len(survivors), "pick": pick, "candidates": survivors[:5],
           "notional_usdc": quoted, "book_usdc": book,
           "target_gain_pct": TARGET_GAIN_PCT,
           "secs": round(time.time() - t0, 1),
           "note": ("all-in one pick at this budget; no forced trade when nothing clears the gates"
                    if pick else f"no candidate cleared the gates (raw pools seen: {LAST_RAW}) — honest no-trade")
                   + ("" if book is not None else
                      " · book unknown: this process has no book key, so AF's dust wallet is not read as the book")}
    if write:
        OUT.write_text(json.dumps(out, indent=1))
    return out


def _self_test() -> int:
    now = time.time()
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30 * 3600))
    if HUNT_MODE == "meanrev":
        # A -10% 1-day dip that has stopped falling is the good pool; a pump is rejected.
        good = {"price_change_percentage": {"m5": "-0.3", "h1": "-1.5", "h6": "-2", "h24": "-10"},
                "volume_usd": {"h24": "200000"}, "reserve_in_usd": "100000",
                "pool_created_at": iso, "fdv_usd": "2000000", "address": "0xabc", "name": "DIP/USDC"}
        r = pool_candidates(good, "0xdeadbeef", USDC, now)
        assert r and r["h24"] == -10.0, "dip pool should pass"
        assert r["mode"] == "meanrev", "candidate must be tagged with the mode"
        up = json.loads(json.dumps(good)); up["price_change_percentage"]["h24"] = "12"
        assert pool_candidates(up, "0xdeadbeef", USDC, now) is None, "pump must be rejected in meanrev"
        shallow = json.loads(json.dumps(good)); shallow["price_change_percentage"]["h24"] = "-3"
        assert pool_candidates(shallow, "0xdeadbeef", USDC, now) is None, "shallow dip must be rejected"
        still = json.loads(json.dumps(good)); still["price_change_percentage"]["h6"] = "5"
        assert pool_candidates(still, "0xdeadbeef", USDC, now) is None, "rebounding h6 must be rejected"
    else:
        good = {"price_change_percentage": {"m5": "0.3", "h1": "1.5", "h6": "3", "h24": "12"},
                "volume_usd": {"h24": "200000"}, "reserve_in_usd": "100000",
                "pool_created_at": iso, "fdv_usd": "2000000", "address": "0xabc", "name": "GOOD/USDC"}
        r = pool_candidates(good, "0xdeadbeef", USDC, now)
        assert r and r["h24"] == 12.0, "good pool should pass"
        # blow-off spike rejected
        spike = json.loads(json.dumps(good)); spike["price_change_percentage"]["m5"] = "20"
        assert pool_candidates(spike, "0xdeadbeef", USDC, now) is None, "blow-off must be rejected"
        # DOWN on the day rejected (trend filter)
        down = json.loads(json.dumps(good)); down["price_change_percentage"]["h24"] = "-3"
        assert pool_candidates(down, "0xdeadbeef", USDC, now) is None, "down-day must be rejected"
        # crashing this hour rejected even if up on the day
        crash = json.loads(json.dumps(good)); crash["price_change_percentage"]["h1"] = "-4"
        assert pool_candidates(crash, "0xdeadbeef", USDC, now) is None, "crashing hour must be rejected"
    # quote token must be rejected (both modes)
    assert pool_candidates(good, USDC, WETH, now) is None, "quote token must be rejected"
    # low liquidity rejected
    bad = dict(good); bad["reserve_in_usd"] = "5000"
    assert pool_candidates(bad, "0xdeadbeef", USDC, now) is None, "low liq must be rejected"
    # young pool rejected
    young = json.loads(json.dumps(good))
    young["pool_created_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
    assert pool_candidates(young, "0xdeadbeef", USDC, now) is None, "young pool must be rejected"
    print(f"PASS pool gate tests (mode={HUNT_MODE})")
    return 0


def _rotation_test() -> int:
    """Rotation decision is a pure function — test it without any network."""
    now = 1_000_000.0
    pick = {"symbol": "BRETT", "score": 10.69, "h24": 3.48, "cost": {"friction_pct": 0.771}}
    cur = {"score": 4.9, "h24": 0.07}
    # clearly stronger + weak holding -> rotate
    assert rotation_verdict(pick, cur, -10.4, 3.7, 0.0, 0, now)["ok"], "strong pick vs weak holding should rotate"
    # same pick but holding is fine and fresh -> hold (let the winner run)
    assert not rotation_verdict(pick, cur, 5.0, 0.5, 0.0, 0, now)["ok"], "healthy holding must not rotate"
    # not materially stronger -> no
    weak = {"symbol": "AERO", "score": 5.5, "h24": 0.5, "cost": {"friction_pct": 0.3}}
    assert not rotation_verdict(weak, cur, -10.0, 4.0, 0.0, 0, now)["ok"], "small score delta must not rotate"
    # already rotated today -> blocked
    assert not rotation_verdict(pick, cur, -10.4, 3.7, 0.0, 1, now)["ok"], "max rotations/day must block"
    # within cooldown -> blocked
    assert not rotation_verdict(pick, cur, -10.4, 3.7, now - 3600, 0, now)["ok"], "cooldown must block"
    # no live data on the holding -> fail closed
    assert not rotation_verdict(pick, None, -10.4, 3.7, 0.0, 0, now)["ok"], "missing holding data must fail closed"
    print("PASS 6/6 rotation tests")
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "--self-test":
        return _self_test()
    if cmd == "--rotation-test":
        return _rotation_test()
    if cmd == "pick":
        d = json.loads(OUT.read_text()) if OUT.exists() else hunt(write=True)
        p = d.get("pick")
        print(json.dumps(p, indent=1) if p else f"no pick ({d.get('note')})")
        return 0 if p else 1
    d = hunt()
    p = d.get("pick")
    print(f"\nhunt {d['at']}  scanned {d['scanned']}  verified {d['verified']}  in {d['secs']}s")
    if p:
        print(f"PICK: {p['name']}  score {p['score']:.2f}  m5 {p['m5']}% h1 {p['h1']}% h24 {p['h24']}%  "
              f"friction {p['cost']['friction_pct']:.3f}%  holders {p['security']['holder_count']}")
    else:
        print("no trade this cycle (honest)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
