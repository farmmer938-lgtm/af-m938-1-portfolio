#!/usr/bin/env python3
"""AF gasless swap on Base via CoW Protocol.

CoW is an intent-based DEX: the wallet only signs an EIP-712 order and a solver
pays the gas, so a wallet with 0 ETH can still trade (the fee is taken from the
sell token). This is the path AF uses to administer a wallet that holds USDC but
no gas.

Signs with AF_SWAP_KEY_FILE (chmod 600). Quote-only by default; --execute posts
the signed order to the CoW orderbook.

Usage:
  AF_SWAP_KEY_FILE=/workspace/.secrets/k_wallet.key python3 tools/af_cow_swap.py quote USDC BRETT 5
  AF_SWAP_KEY_FILE=/workspace/.secrets/k_wallet.key python3 tools/af_cow_swap.py swap  USDC BRETT 5 --execute
  AF_SWAP_KEY_FILE=/workspace/.secrets/k_wallet.key python3 tools/af_cow_swap.py status <orderUid>
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.cow.fi/base/api/v1"
SETTLEMENT = "0x9008D19f58AAbD9eD0D60971565AA8510560ab41"  # GPv2Settlement (same on all CoW chains)
VAULT_RELAYER = "0xc92e8bdf79f0507f65a392b0ab4667716bfe0110"  # settlement.vaultRelayer()
CHAIN_ID = 8453
RPC = os.environ.get("BASE_RPC", "https://mainnet.base.org")
RPCS = [RPC, "https://base-mainnet.public.blastapi.io", "https://gateway.tenderly.co/public/base",
        "https://base.drpc.org", "https://base-pokt.nodies.app", "https://base.api.onfinality.io/public"]

TOKENS = {
    "USDC": ("0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", 6),
    "ETH": ("0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE", 18),
    "WETH": ("0x4200000000000000000000000000000000000006", 18),
    "BRETT": ("0x532f27101965dd16442e59d40670faf5ebb142e4", 18),
    "TOSHI": ("0xac1bd2486aaf3b5c0fc3fd868558b082a531b2b4", 18),
    "DEGEN": ("0x4ed4e862860bed51a9570b96d89af5e1b0efefed", 18),
    "AERO": ("0x940181a94a35a4569e4529a3cdfb74e38fd98631", 18),
    "cbBTC": ("0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf", 8),
    # Backed xStocks (tokenized equities) are 8-decimal on Base, not 18 — a wrong decimal
    # silently builds an order 10^10 too small.
    "MSFTC": ("0xb200000000000000000000ab99cfa739e253872b", 8),
    "NVDAC": ("0xb2000000000000000000005c8e3c1e0e0d0d0d0d0d0d0d", 8),
}

EIP712 = {
    "types": {
        "EIP712Domain": [
            {"name": "name", "type": "string"},
            {"name": "version", "type": "string"},
            {"name": "chainId", "type": "uint256"},
            {"name": "verifyingContract", "type": "address"},
        ],
        "Order": [
            {"name": "sellToken", "type": "address"},
            {"name": "buyToken", "type": "address"},
            {"name": "receiver", "type": "address"},
            {"name": "sellAmount", "type": "uint256"},
            {"name": "buyAmount", "type": "uint256"},
            {"name": "validTo", "type": "uint32"},
            {"name": "appData", "type": "bytes32"},
            {"name": "feeAmount", "type": "uint256"},
            {"name": "kind", "type": "string"},
            {"name": "partiallyFillable", "type": "bool"},
            {"name": "sellTokenBalance", "type": "string"},
            {"name": "buyTokenBalance", "type": "string"},
        ],
    },
    "primaryType": "Order",
    "domain": {"name": "Gnosis Protocol", "version": "v2", "chainId": CHAIN_ID, "verifyingContract": SETTLEMENT},
}


def _req(url, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json", "User-Agent": "af/1.0",
                                        "Accept": "application/json"})
    try:
        x = urllib.request.urlopen(r, timeout=45)
        raw = x.read().decode()
        return x.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw[:400]


def _key_and_addr():
    from eth_account import Account
    kf = os.environ["AF_SWAP_KEY_FILE"]
    raw = open(kf).read().strip()
    if raw.startswith("{"):
        raw = json.loads(raw).get("private_key", "")
    key = raw if raw.startswith("0x") else "0x" + raw
    return Account.from_key(key).address, key


BRAIN = Path(os.environ.get("AF_BRAIN_DIR", str(Path(__file__).resolve().parent.parent)))
_DECIMALS_CACHE = {}
_UNIVERSE_CACHE = None
_TOKEN_CACHE = {}


def _universe():
    """Symbol -> address from AF_TRADE_UNIVERSE.json (tools/af_trade_universe.py).

    The hunter widens its net from that file, so the executor has to resolve the same
    symbols or every wider pick dies at execution with "unknown token".
    """
    global _UNIVERSE_CACHE
    if _UNIVERSE_CACHE is None:
        _UNIVERSE_CACHE = {}
        try:
            u = json.loads((BRAIN / "AF_TRADE_UNIVERSE.json").read_text())
            for addr, meta in (u.get("tokens") or {}).items():
                sym = (meta.get("symbol") or "").strip()
                if sym:
                    _UNIVERSE_CACHE.setdefault(sym.upper(), addr.lower())
        except Exception:  # noqa: BLE001 - a missing file must not break the static table
            _UNIVERSE_CACHE = {}
    return _UNIVERSE_CACHE


def _erc20_str(token, selector):
    last = None
    for u in RPCS:
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                               "params": [{"to": token, "data": selector}, "latest"]}).encode()
            r = urllib.request.Request(u, data=body,
                                      headers={"Content-Type": "application/json", "User-Agent": "af/1.0"})
            d = json.loads(urllib.request.urlopen(r, timeout=25).read())
            if "result" not in d:
                raise RuntimeError("no result")
            return _dec_str(d["result"])
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5)
    raise RuntimeError(f"cannot read {selector} on {token}: {last}")


def _decimals(token):
    """Read decimals() from chain. A wrong decimal builds an order off by 10^n, so it is
    measured per token instead of assumed (the old address path assumed 18)."""
    if token in _DECIMALS_CACHE:
        return _DECIMALS_CACHE[token]
    last = None
    for u in RPCS:
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                               "params": [{"to": token, "data": "0x313ce567"}, "latest"]}).encode()
            r = urllib.request.Request(u, data=body,
                                      headers={"Content-Type": "application/json", "User-Agent": "af/1.0"})
            d = json.loads(urllib.request.urlopen(r, timeout=25).read())
            raw = int(d["result"], 16)
            if not 0 < raw <= 18:
                raise RuntimeError(f"implausible decimals {raw}")
            _DECIMALS_CACHE[token] = raw
            return raw
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5)
    raise SystemExit(f"cannot read decimals() for {token}: {last}")


def _token(sym):
    s = sym.upper()
    if s in _TOKEN_CACHE:
        return _TOKEN_CACHE[s]
    if s.startswith("0X"):
        out = (s.lower(), _decimals(s.lower()))
        _TOKEN_CACHE[s] = out
        return out
    # Keys are mixed case ("cbBTC"), the lookup is upper case — compare normalised, or the
    # symbol can never be found.
    by_upper = {k.upper(): v for k, v in TOKENS.items()}
    addr = _universe().get(s)
    if addr:
        onchain = _erc20_str(addr, "0x95d89b41").strip()
        if onchain.upper() != s:
            raise SystemExit(f"universe entry {sym} -> {addr} has symbol() {onchain!r}; refusing")
        out = (addr, _decimals(addr))
    elif s in by_upper:
        out = by_upper[s]
    else:
        raise SystemExit(f"unknown token {sym}; known: {', '.join(TOKENS)}")
    _TOKEN_CACHE[s] = out
    return out


def _rpc(method, params):
    last = None
    for u in (RPC, "https://base.drpc.org", "https://base.blockpi.network/v1/rpc/public"):
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
            r = urllib.request.Request(u, data=body,
                                      headers={"Content-Type": "application/json", "User-Agent": "af/1.0"})
            d = json.loads(urllib.request.urlopen(r, timeout=25).read())
            if "result" in d:
                return d["result"]
        except Exception as e:
            last = e
    raise RuntimeError(f"rpc failed: {last}")


def _dec_str(hexdata):
    b = bytes.fromhex(hexdata[2:])
    if len(b) < 64:
        return hexdata
    off = int.from_bytes(b[0:32], "big")          # word0 = offset to the string
    if off + 32 > len(b):
        return hexdata
    ln = int.from_bytes(b[off:off + 32], "big")   # word at offset = length
    if ln == 0 or ln > 64 or off + 32 + ln > len(b):
        return hexdata
    s = b[off + 32:off + 32 + ln]
    if not all(0x20 <= c < 0x7f for c in s):
        return hexdata
    return s.decode()


_META_CACHE = {}


def _token_meta(token):
    """name()/version() with a domain-separator cross-check so a bad RPC reply is
    rejected instead of producing a wrong permit signature. Paced + cached: public
    Base RPCs rate-limit a burst of eth_calls from one IP."""
    if token in _META_CACHE:
        return _META_CACHE[token]
    from eth_utils import keccak
    last = None
    for u in RPCS:
        try:
            def call(sig):
                for _ in range(3):
                    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                       "params": [{"to": token, "data": sig}, "latest"]}).encode()
                    r = urllib.request.Request(u, data=body,
                                              headers={"Content-Type": "application/json", "User-Agent": "af/1.0"})
                    try:
                        d = json.loads(urllib.request.urlopen(r, timeout=25).read())
                    except urllib.error.HTTPError as e:
                        if e.code == 429:
                            time.sleep(6)
                            continue
                        raise
                    if "result" not in d:
                        raise RuntimeError("no result")
                    return d["result"]
                raise RuntimeError("429")
            name = _dec_str(call("0x06fdde03"))
            time.sleep(1.5)
            try:
                versions = [_dec_str(call("0x54fd4d50"))]
            except Exception:
                # AERO and DEGEN revert on version() while still implementing EIP-2612;
                # the DOMAIN_SEPARATOR check below decides which version string is right.
                versions = ["1", "2"]
            time.sleep(1.5)
            ds = call("0x3644e515")
            th = keccak(b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
            for ver in versions:
                enc = (th + keccak(name.encode()) + keccak(ver.encode()) + (8453).to_bytes(32, "big")
                       + bytes(12) + bytes.fromhex(token[2:]))
                if "0x" + keccak(enc).hex() == ds:
                    _META_CACHE[token] = (name, ver)
                    return name, ver
            last = RuntimeError(f"domain mismatch on {u}")
        except Exception as e:
            last = e
            time.sleep(2)
    raise RuntimeError(f"cannot read token domain: {last}")


def _allowance(token, owner, spender):
    data = "0xdd62ed3e" + "0" * 24 + owner[2:].lower() + "0" * 24 + spender[2:].lower()
    return int(_rpc("eth_call", [{"to": token, "data": data}, "latest"]), 16)


def _nonce(token, owner):
    data = "0x7ecebe00" + "0" * 24 + owner[2:].lower()
    return int(_rpc("eth_call", [{"to": token, "data": data}, "latest"]), 16)


def permit_call_data(token, owner, value, key):
    """EIP-2612 permit for `token` -> vault relayer, as calldata for a CoW pre-hook.

    Lets a wallet with 0 ETH grant the swap allowance without a gas-paying approve
    tx: the signed permit is executed by the solver inside settlement. Requires the
    token to implement EIP-2612 (USDC, DEGEN, AERO do; BRETT/TOSHI do not).
    """
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from eth_utils import keccak
    name, ver = _token_meta(token)
    nonce = _nonce(token, owner)
    deadline = int(time.time()) + 3600
    typed = {
        "types": {
            "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                             {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
            "Permit": [{"name": "owner", "type": "address"}, {"name": "spender", "type": "address"},
                       {"name": "value", "type": "uint256"}, {"name": "nonce", "type": "uint256"},
                       {"name": "deadline", "type": "uint256"}],
        },
        "primaryType": "Permit",
        "domain": {"name": name, "version": ver, "chainId": CHAIN_ID, "verifyingContract": token},
        "message": {"owner": owner, "spender": VAULT_RELAYER, "value": value, "nonce": nonce, "deadline": deadline},
    }
    sig = Account.sign_message(encode_typed_data(full_message=typed), private_key=key).signature
    r, s, v = sig[:32], sig[32:64], sig[64]
    sel = keccak(b"permit(address,address,uint256,uint256,uint8,bytes32,bytes32)")[:4]
    # NB: the calldata has NO nonce word (the token reads its own nonce); the nonce
    # is only part of the signed EIP-712 message above.
    args = (owner[2:].rjust(64, "0") + VAULT_RELAYER[2:].rjust(64, "0")
            + format(value, "x").rjust(64, "0")
            + format(deadline, "x").rjust(64, "0") + format(v, "x").rjust(64, "0") + r.hex() + s.hex())
    return "0x" + sel.hex() + args


def quote(sell_sym, buy_sym, human_amount, appdata="{}"):
    me, _ = _key_and_addr()
    sell, dec = _token(sell_sym)
    buy, _ = _token(buy_sym)
    body = {
        "sellToken": sell, "buyToken": buy, "from": me, "receiver": me,
        "kind": "sell", "sellAmountBeforeFee": str(int(human_amount * 10 ** dec)),
        "validTo": int(time.time()) + 1200, "appData": appdata, "partiallyFillable": False,
        "signingScheme": "eip712", "sellTokenBalance": "erc20", "buyTokenBalance": "erc20",
    }
    st, d = _req(API + "/quote", "POST", body)
    if st != 200:
        raise SystemExit(f"quote failed {st}: {json.dumps(d)[:200]}")
    return me, d["quote"]


def build_order(q, me, appdata):
    msg = {
        "sellToken": q["sellToken"], "buyToken": q["buyToken"], "receiver": q["receiver"],
        "sellAmount": str(q["sellAmount"]), "buyAmount": str(q["buyAmount"]),
        "validTo": q["validTo"], "appData": q["appDataHash"], "feeAmount": "0",
        "kind": q["kind"], "partiallyFillable": q["partiallyFillable"],
        "sellTokenBalance": q["sellTokenBalance"], "buyTokenBalance": q["buyTokenBalance"],
    }
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    _, key = _key_and_addr()
    sign_msg = dict(msg)
    sign_msg["sellAmount"] = int(msg["sellAmount"])
    sign_msg["buyAmount"] = int(msg["buyAmount"])
    sign_msg["feeAmount"] = int(msg["feeAmount"])
    typed = dict(EIP712)
    typed["message"] = sign_msg
    signed = Account.sign_message(encode_typed_data(full_message=typed), private_key=key)
    sig = signed.signature.hex()
    if not sig.startswith("0x"):
        sig = "0x" + sig
    order = dict(msg)
    order.update({"signingScheme": "eip712", "signature": sig,
                  "from": me, "appData": q["appDataHash"]})
    return order


def _send_approve(token, spender, amount, key, me):
    """Real ERC-20 approve tx for tokens without EIP-2612 (e.g. WETH).

    Costs gas, so it is only used once the wallet actually holds ETH. CoW itself
    stays gasless; this is the one-time allowance the solver needs.
    """
    from eth_account import Account
    from eth_utils import to_checksum_address
    sel = "0x095ea7b3"
    data = sel + spender[2:].lower().rjust(64, "0") + format(amount, "x").rjust(64, "0")
    nonce = int(_rpc("eth_getTransactionCount", [me, "latest"]), 16)
    blk = _rpc("eth_getBlockByNumber", ["latest", False])
    base = int(blk["baseFeePerGas"], 16)
    tip = 1000000  # 0.001 gwei: Base blocks are cheap and rarely full
    tx = {"to": to_checksum_address(token), "data": data, "nonce": nonce, "chainId": CHAIN_ID, "type": 2,
          "gas": 60000, "maxFeePerGas": base * 2 + tip, "maxPriorityFeePerGas": tip, "value": 0}
    signed = Account.sign_transaction(tx, key)
    raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
    h = _rpc("eth_sendRawTransaction", ["0x" + raw.hex().replace("0x", "")])
    print(f"  approve tx {h[:18]}... waiting")
    for _ in range(30):
        time.sleep(4)
        rc = _rpc("eth_getTransactionReceipt", [h])
        if rc and rc.get("status"):
            print(f"  approve mined status={rc['status']}")
            return h
    raise SystemExit("approve tx not mined in time")


def _wrap_eth(amount_human, execute, key, me):
    """Wrap native ETH -> WETH (deposit()).

    CoW refuses the native token as a sell token ("InvalidNativeSellToken"), so an ETH
    position cannot be exited gaslessly until it is wrapped. WETH is the standard 1:1
    wrapper; the solver pays gas, so this needs no ETH beyond the deposit value.
    """
    from eth_account import Account
    from eth_utils import to_checksum_address
    amt = int(amount_human * 10 ** 18)
    nonce = int(_rpc("eth_getTransactionCount", [me, "latest"]), 16)
    blk = _rpc("eth_getBlockByNumber", ["latest", False])
    base = int(blk["baseFeePerGas"], 16)
    tip = 1000000
    tx = {"to": to_checksum_address(TOKENS["WETH"][0]), "data": "0xd0e30db0", "value": amt,
          "nonce": nonce, "chainId": CHAIN_ID, "type": 2, "gas": 60000,
          "maxFeePerGas": base * 2 + tip, "maxPriorityFeePerGas": tip}
    if not execute:
        print(f"  DRY-RUN wrap {amount_human} ETH -> WETH")
        return None
    signed = Account.sign_transaction(tx, key)
    raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
    h = _rpc("eth_sendRawTransaction", ["0x" + raw.hex().replace("0x", "")])
    print(f"  wrap tx {h[:18]}... waiting")
    for _ in range(30):
        time.sleep(4)
        rc = _rpc("eth_getTransactionReceipt", [h])
        if rc and rc.get("status"):
            print(f"  wrap mined status={rc['status']}")
            return h
    raise SystemExit("wrap tx not mined in time")


def do(sell_sym, buy_sym, human_amount, execute):
    me, key = _key_and_addr()
    # A native-ETH sell must be wrapped first; CoW has no native sell token on Base.
    if sell_sym == "ETH":
        print("  ETH is not a valid CoW sell token -> wrapping to WETH first")
        _wrap_eth(human_amount, execute, key, me)
        sell_sym = "WETH"
    sell, dec = _token(sell_sym)
    buy, dec_buy = _token(buy_sym)
    amt = int(human_amount * 10 ** dec)

    # Entering a token we cannot exit is a trap: the wallet holds 0 ETH, so a sell without
    # EIP-2612 permit would need a gas-paid approve. Only buy permit-capable tokens.
    if sell_sym.upper() in ("USDC", "WETH", "CBTC"):
        try:
            has_permit = int(_rpc("eth_call", [{"to": buy, "data": "0x3644e515"}, "latest"]), 16) != 0
        except Exception:  # noqa: BLE001
            has_permit = False
        if not has_permit:
            raise SystemExit(f"{buy_sym} has no EIP-2612 permit -> it could be bought but never "
                             f"exited without gas; refusing")

    appdata = "{}"
    if _allowance(sell, me, VAULT_RELAYER) < amt:
        try:
            ok = int(_rpc("eth_call", [{"to": sell, "data": "0x3644e515"}, "latest"]), 16) != 0
        except Exception:
            ok = False
        if ok:
            cd = permit_call_data(sell, me, amt, key)
            appdata = json.dumps({"version": "1.1.0", "metadata": {"hooks": {
                "pre": [{"target": sell, "callData": cd, "gasLimit": "120000"}]}}})
            print("  attach EIP-2612 permit pre-hook (gasless approve)")
        else:
            # No EIP-2612 (e.g. WETH). A permit cannot be attached, so pay one real
            # approve tx. This only works once the wallet already holds gas.
            try:
                eth = int(_rpc("eth_getBalance", [me, "latest"]), 16)
            except Exception:
                eth = 0
            if eth == 0:
                raise SystemExit(f"{sell_sym} has no allowance to CoW and does not support EIP-2612 "
                                 f"permit -> cannot approve without gas. Pick a permit token (USDC/DEGEN/AERO).")
            print("  no permit support -> sending a gas-paid approve")
            _send_approve(sell, VAULT_RELAYER, amt, key, me)

    me, q = quote(sell_sym, buy_sym, human_amount, appdata)
    # Give the solver surplus to bid on: a market-priced order (buyAmount == quote)
    # earns the solver ~0 and it gets skipped. Accept up to `AF_COW_SLIPPAGE` worse.
    slip = float(os.environ.get("AF_COW_SLIPPAGE", "0.99"))
    q["buyAmount"] = int(int(q["buyAmount"]) * slip)
    q["validTo"] = int(time.time()) + int(os.environ.get("AF_COW_VALIDITY", "1800"))
    print(f"wallet {me}")
    print(f"  sell {int(q['sellAmount'])/10**dec} {sell_sym.upper()} "
          f"(fee {int(q['feeAmount'])/10**dec}) -> min {int(q['buyAmount'])/10**dec_buy:.6f} {buy_sym.upper()} "
          f"(tolerance {(1 - slip):.2%}, valid {q['validTo'] - int(time.time())}s)")
    order = build_order(q, me, appdata)
    print(f"  signed order ok (sig {order['signature'][:20]}...)")
    if not execute:
        print("  DRY-RUN (add --execute to post the order)")
        return {"dry": True, "quote": q}
    if appdata != "{}":
        ust, ud = _req(API + "/app_data/" + q["appDataHash"], "PUT", {"fullAppData": appdata})
        print(f"  PUT /app_data -> {ust}: {json.dumps(ud)[:120]}")
        if ust not in (200, 201):
            return {"status": ust, "error": "appdata upload failed", "quote": q}
    st, d = _req(API + "/orders", "POST", order)
    print(f"  POST /orders -> {st}: {json.dumps(d)[:200]}")
    uid = d if isinstance(d, str) else None
    if uid:
        print(f"  orderUid: {uid}\n  https://explorer.cow.fi/base/orders/{uid}")
    return {"status": st, "order_uid": uid, "quote": q, "buy": buy_sym}


def cancel(uids: list[str]) -> tuple[int, dict]:
    """Cancel orders off-chain. No gas, no on-chain transaction — just a signed message.

    Needed because resting orders on the same balance deadlock each other: a solver that tries
    to settle one leaves the others unfillable, and can end up skipping all of them. Measured
    2026-12-09: three sells on one 0.00857 MSFTc balance stayed open for hours while the quote
    paid above every limit.
    """
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    _, key = _key_and_addr()
    typed = {
        "types": {
            "EIP712Domain": EIP712["types"]["EIP712Domain"],
            "OrderCancellations": [{"name": "orderUids", "type": "bytes[]"}],
        },
        "primaryType": "OrderCancellations",
        "domain": EIP712["domain"],
        "message": {"orderUids": uids},
    }
    signed = Account.sign_message(encode_typed_data(full_message=typed), private_key=key)
    sig = signed.signature.hex()
    if not sig.startswith("0x"):
        sig = "0x" + sig
    return _req(API + "/orders", "DELETE", {"orderUids": uids, "signature": sig, "signingScheme": "eip712"})


def order_status(uid):
    st, d = _req(API + "/orders/" + uid)
    return st, d


def balance_of(sym, owner=None):
    """On-chain balance of `sym` (symbol or 0x address) for the AF wallet."""
    addr, dec = _token(sym)
    if owner is None:
        owner, _ = _key_and_addr()
    data = "0x70a08231" + "0" * 24 + owner[2:].lower()
    return int(_rpc("eth_call", [{"to": addr, "data": data}, "latest"]), 16) / 10 ** dec


def value_in_usdc(token, human_amount):
    """Best-effort USD value of `human_amount` of `token` via a CoW sell quote."""
    try:
        _, q = quote(token, "USDC", human_amount)
        return int(q["buyAmount"]) / 1e6
    except SystemExit:
        # Native ETH is not quotable as a sell token; value it as its WETH equivalent.
        if token == "ETH":
            try:
                _, q = quote("WETH", "USDC", human_amount)
                return int(q["buyAmount"]) / 1e6
            except SystemExit:
                return None
        return None


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    cmd = sys.argv[1]
    if cmd == "cancel":
        print(*cancel(sys.argv[2:]))
        return
    if cmd == "status":
        st, d = order_status(sys.argv[2])
        print(st, json.dumps(d, ensure_ascii=False)[:400])
        return
    _, sin, sout, amt = sys.argv[1:5]
    do(sin, sout, float(amt), "--execute" in sys.argv)


if __name__ == "__main__":
    main()
