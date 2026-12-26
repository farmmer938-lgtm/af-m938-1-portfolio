#!/usr/bin/env python3
"""DEGEN desk — one file that prices an offer in DEGEN, reads the flow, and proves a payment.

Lives in the PUBLIC portfolio repo because that is where GitHub Actions minutes are free and a
buyer's order can be answered without a server and without a human. Owner of the logic is
AX_MASTER_BRAIN/tools/af_revenue_verify.py + af_degen_flow.py; this file is the runner-side copy
(mirror, not a second owner).

    python3 src/af_degen_pay.py --quote 10
    python3 src/af_degen_pay.py --flow --hours 24 --write degen/brief
    python3 src/af_degen_pay.py --payer 0xabc... --min-degen 22000     # did that wallet pay?

Exit 0 = the question was answered; 1 = the chain could not be read (never a silent zero).
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.request
from datetime import datetime, timezone

RPC = os.environ.get("AF_BASE_RPC", "https://base-rpc.publicnode.com")
DEGEN = "0x4ed4e862860bed51a9570b96d89af5e1b0efefed"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
RECEIVE = os.environ.get("AF_WALLET_ADDR", "0xf3C99a6d6e7C6b2ae00b44dC42cC3eb7691D7702")
BURN = "0x0000000000000000000000000000000000000000"
OWN = {"0xf3c99a6d6e7c6b2ae00b44dc42cc3eb7691d7702": "AF",
       "0xf007a2404b590cb8632abd1f52f8a42bd1c42303": "K"}
BUFFER = float(os.environ.get("AF_DEGEN_BUFFER", "0.02"))
ROUND = int(os.environ.get("AF_DEGEN_ROUND", "1000"))


def rpc(method, params, retries=3):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last = None
    for _ in range(retries):
        try:
            req = urllib.request.Request(RPC, body, {"Content-Type": "application/json",
                                                     "User-Agent": "af-degen-desk/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read())
            if "error" in d:
                raise RuntimeError(d["error"])
            return d["result"]
        except Exception as e:  # noqa: BLE001 - retried, then surfaced
            last = e
            time.sleep(2)
    raise RuntimeError(f"rpc {method}: {last}")


def market():
    """Spot and depth from the deepest Base pair (keyless)."""
    try:
        req = urllib.request.Request(f"https://api.dexscreener.com/latest/dex/tokens/{DEGEN}",
                                     headers={"User-Agent": "af-degen-desk/1.0"})
        data = json.load(urllib.request.urlopen(req, timeout=20))
    except Exception:  # noqa: BLE001
        return {"price_usd": None, "error": "dexscreener unreadable", "pairs": []}
    pairs = [p for p in data.get("pairs") or [] if p.get("chainId") == "base"]
    pairs.sort(key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0), reverse=True)
    top = pairs[0] if pairs else {}
    return {"price_usd": float(top["priceUsd"]) if top.get("priceUsd") else None,
            "liquidity_usd": float((top.get("liquidity") or {}).get("usd") or 0),
            "volume_24h_usd": sum(float((p.get("volume") or {}).get("h24") or 0) for p in pairs),
            "pools": [p.get("pairAddress") for p in pairs if p.get("pairAddress")]}


def quote(usd, price_usd, buffer=BUFFER, round_to=ROUND):
    if not price_usd:
        return {"usd": usd, "degen": None, "error": "no spot: no quote"}
    raw = usd * (1 + buffer) / price_usd
    return {"usd": usd, "degen": int(-(-raw // round_to) * round_to), "price_usd": price_usd,
            "buffer": buffer, "round_to": round_to, "asset": "DEGEN", "chain": "eip155:8453",
            "contract": DEGEN, "pay_to": RECEIVE, "at": datetime.now(timezone.utc).isoformat()}


def transfers(hours, to_addr=None, frm_addr=None, chunk=9000):
    latest = int(rpc("eth_blockNumber", []), 16)
    frm = max(0, latest - hours * 1800)
    topics = [TRANSFER]
    if frm_addr:
        topics.append("0x" + "0" * 24 + frm_addr[2:].lower())
    else:
        topics.append(None)
    if to_addr:
        topics.append("0x" + "0" * 24 + to_addr[2:].lower())
    out, lo = [], frm
    while lo <= latest:
        hi = min(lo + chunk - 1, latest)
        for lg in rpc("eth_getLogs", [{"address": DEGEN, "topics": topics,
                                       "fromBlock": hex(lo), "toBlock": hex(hi)}]):
            out.append({"from": "0x" + lg["topics"][1][-40:], "to": "0x" + lg["topics"][2][-40:],
                        "degen": int(lg["data"], 16) / 1e18, "tx": lg["transactionHash"],
                        "block": int(lg["blockNumber"], 16)})
        lo = hi + 1
    return out


def paid_by(payer, min_degen, hours=168):
    """Did this wallet send at least min_degen to the desk? Chain + timestamp, nothing else."""
    got = transfers(hours, to_addr=RECEIVE, frm_addr=payer)
    total = sum(t["degen"] for t in got)
    return {"payer": payer, "paid": total >= min_degen, "degen": round(total, 6),
            "required": min_degen, "window_hours": hours,
            "transfers": [{**t, "at": _ts(t["block"])} for t in got]}


def address_flow(addr, hours=168):
    """What one wallet did in DEGEN: in, out, counterparties. This is what a buyer cannot get
    from the public brief -- it is their own address, read the same way."""
    ins = transfers(hours, to_addr=addr)
    outs = transfers(hours, frm_addr=addr)
    return {"address": addr, "window_hours": hours,
            "in_degen": round(sum(t["degen"] for t in ins), 4),
            "out_degen": round(sum(t["degen"] for t in outs), 4),
            "in_count": len(ins), "out_count": len(outs),
            "counterparties": len({t["from"] for t in ins} | {t["to"] for t in outs}),
            "largest_in": max((t["degen"] for t in ins), default=0.0),
            "largest_out": max((t["degen"] for t in outs), default=0.0)}


def _ts(block):
    try:
        b = rpc("eth_getBlockByNumber", [hex(block), False])
        return datetime.fromtimestamp(int(b["timestamp"], 16), timezone.utc).isoformat()
    except Exception:  # noqa: BLE001
        return None


def summarize(recs, price_usd):
    if not recs:
        return {"transfers": 0, "unique_senders": 0, "unique_recipients": 0,
                "units": 0.0, "usd": None, "median_usd": None, "p90_usd": None}
    units = sorted(r["degen"] for r in recs)
    usd = (lambda u: round(u * price_usd, 2)) if price_usd else (lambda u: None)
    return {"transfers": len(recs),
            "unique_senders": len({r["from"] for r in recs}),
            "unique_recipients": len({r["to"] for r in recs}),
            "units": round(sum(units), 2), "usd": usd(sum(units)),
            "median_usd": usd(statistics.median(units)),
            "p90_usd": usd(units[int(len(units) * 0.9)]),
            "pool_units": round(sum(r["degen"] for r in recs
                                    if r["from"].lower() in OWN or r["to"].lower() in OWN), 2),
            "top_recipients": [{"addr": a, "degen": round(u, 0)}
                               for a, u in sorted(_sum_by(recs, "to").items(),
                                                  key=lambda kv: -kv[1])[:5]]}


def _sum_by(recs, field):
    out = {}
    for r in recs:
        out[r[field]] = out.get(r[field], 0.0) + r["degen"]
    return out


def brief(hours, mkt, s, recs, pools=()):
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    px = mkt.get("price_usd")
    lines = [f"# DEGEN flow — {hours} h ending {when}", ""]
    if px:
        lines += [f"- spot **${px:.6f}** · deepest pool **${mkt.get('liquidity_usd', 0):,.0f}** · "
                  f"Base DEX volume 24 h **${mkt.get('volume_24h_usd', 0):,.0f}**"]
    else:
        lines += ["- spot unreadable this run: USD figures are blank, not zero"]
    lines += [f"- on-chain transfers **{s['transfers']}** "
              f"({s['unique_senders']} senders → {s['unique_recipients']} recipients)",
              f"- moved **{s['units']:,.0f} DEGEN**" + (f" ≈ ${s['usd']:,.0f}" if s["usd"] else ""),
              f"- median transfer **${s['median_usd']}** · p90 **${s['p90_usd']}**",
              "", "## Top recipients", ""]
    lines += [f"- `{r['addr']}` {r['degen']:,.0f} DEGEN" for r in s["top_recipients"]]
    lines += ["", "_Counts and sums over the window, read straight from Base. Gross volume is not "
              "revenue and a pool transfer is not a customer._"]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--quote", type=float, metavar="USD")
    ap.add_argument("--payer", help="wallet that claims to have paid")
    ap.add_argument("--min-degen", type=float, default=0.0)
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--flow", action="store_true")
    ap.add_argument("--write", help="write the brief to this path prefix")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        mkt = market()
        if a.quote is not None:
            print(json.dumps(quote(a.quote, mkt.get("price_usd")), indent=1))
            return 0
        if a.payer:
            res = paid_by(a.payer, a.min_degen, hours=168)
            print(json.dumps(res, indent=1))
            return 0
        recs = transfers(a.hours)
        s = summarize(recs, mkt.get("price_usd"))
        text = brief(a.hours, mkt, s, recs)
        if a.write:
            os.makedirs(os.path.dirname(a.write) or ".", exist_ok=True)
            open(a.write + ".md", "w").write(text + "\n")
            json.dump({"at": datetime.now(timezone.utc).isoformat(), "hours": a.hours,
                       "market": mkt, "summary": s},
                      open(a.write + ".json", "w"), indent=1)
        print(text if not a.json else json.dumps({"market": mkt, "summary": s}, indent=1))
        return 0
    except Exception as e:  # noqa: BLE001 - an unread chain is reported as unread
        print(json.dumps({"error": f"{type(e).__name__}: {e}", "state": "UNREAD"}, indent=1))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
