#!/usr/bin/env python3
"""Answer a DEGEN order: was this wallet paid, and what does it get?

Reads the issue body, finds the payer's Base address, asks the chain (src/af_degen_pay.py),
and prints the reply. The workflow posts it and closes the issue when the money is there.

    BODY="... 0xabc..." python3 src/af_degen_order.py --out /tmp/reply.md
"""
from __future__ import annotations

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import af_degen_pay as desk  # noqa: E402  (same directory, one file, no package)

# What a stranger can buy today, and what it costs in USD. The DEGEN amount is quoted live.
PRODUCTS = {
    "flow-brief": {"usd": 10.0, "name": "DEGEN flow brief (markdown + JSON)",
                   "give": "degen/brief.md",
                   "note": "refreshed every day by the same workflow that read this payment"},
}
ADDR = re.compile(r"0x[0-9a-fA-F]{40}")


def pick_product(body: str) -> str:
    low = (body or "").lower()
    for key in PRODUCTS:
        if key in low:
            return key
    return "flow-brief"


def reply(body: str, number: str = "") -> tuple[str, bool]:
    m = ADDR.search(body or "")
    product = pick_product(body)
    spec = PRODUCTS[product]
    q = desk.quote(spec["usd"], desk.market().get("price_usd"))
    if not m:
        return (f"## DEGEN desk — I need the wallet that paid\n\n"
                f"Send **{q.get('degen')} DEGEN** (~${spec['usd']:.0f}) for the {spec['name']} from the wallet you\n"
                f"control to `{desk.RECEIVE}` on Base, then edit this issue and paste that address.\n"
                f"The chain is the receipt: no address, no answer.\n", False)
    addr = m.group(0)
    paid = desk.paid_by(addr, q["degen"] or 0)
    if paid["paid"]:
        try:
            own = desk.address_flow(addr)
        except Exception as e:  # noqa: BLE001 - the brief is still delivered
            own = {"error": f"{type(e).__name__}: {e}"}
        return (f"## Paid — {paid['degen']:,.2f} DEGEN from `{addr}`\n\n"
                f"Your {spec['name']}:\n\n"
                f"- brief: https://github.com/{os.environ.get('GITHUB_REPOSITORY', 'farmmer938-lgtm/af-m938-1-portfolio')}/blob/main/{spec['give']}\n"
                f"- raw: https://raw.githubusercontent.com/{os.environ.get('GITHUB_REPOSITORY', 'farmmer938-lgtm/af-m938-1-portfolio')}/main/{spec['give']}\n\n"
                f"Verified on Base: {len(paid['transfers'])} transfer(s) to the desk in the last 7 days, "
                f"first at {paid['transfers'][0]['at']}.\n\n"
                f"### Your address, last 7 days (the part the public brief does not have)\n\n"
                + (f"- in {own['in_degen']:,.0f} DEGEN over {own['in_count']} transfer(s), "
                   f"out {own['out_degen']:,.0f} over {own['out_count']}, "
                   f"{own['counterparties']} counterparties, "
                   f"largest in {own['largest_in']:,.0f} / out {own['largest_out']:,.0f}\n\n"
                   if "in_degen" in own else f"- could not read this address this run: {own.get('error')}\n\n")
                + f"_{spec['note']}. Nothing here is a subscription; pay again only if you want the next one._\n",
                True)
    return (f"## Not paid yet — nothing was taken\n\n"
            f"`{addr}` has sent the desk {paid['degen']:,.2f} DEGEN in the last 7 days; the {spec['name']} costs **{q['degen']:,} DEGEN**.\n\n"
            f"- pay to `{desk.RECEIVE}` on Base (DEGEN `{desk.DEGEN}`, ask for 8453)\n"
            f"- quote: ${spec['usd']:.0f} at ${q['price_usd']:.6f} + 2% buffer, valid 24 h\n"
            f"- then comment here and this issue re-checks itself\n", False)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--body", default=os.environ.get("BODY", ""))
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    text, ok = reply(a.body)
    if a.out:
        open(a.out, "w").write(text)
    print(text)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
