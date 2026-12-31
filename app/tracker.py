from __future__ import annotations

import asyncio
import re
import time
from typing import Any

import httpx

from app.config import get_runtime_config
from app.db import (
    add_ledger_entry,
    get_job,
    list_jobs,
    list_spawned_agents,
    log_event,
    record_wallet_balance_and_detect_delta,
    update_job,
)
from app.prices import convert_to_inr, fetch_live_inr_rates, get_cached_inr_rates
from app.scanner import compute_winnability

GH_ISSUE_RE = re.compile(r"https?://github\.com/([a-zA-Z0-9._\-]+)/([a-zA-Z0-9._\-]+)/issues/(\d+)")
GH_PR_RE = re.compile(r"https?://github\.com/([a-zA-Z0-9._\-]+)/([a-zA-Z0-9._\-]+)/pull/(\d+)")

# Official ERC-20 / BEP-20 / Polygon / Base / Arbitrum token contract addresses for read-only balanceOf tracking
TOKEN_CONTRACTS = {
    "ethereum": {
        "rpc": "https://ethereum-rpc.publicnode.com",
        "native": "ETH",
        "addr_keys": [("USDC", "ERC-20"), ("USDT", "ERC-20")],
        "tokens": {
            "USDC": ("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", 6),
            "USDT": ("0xdAC17F958D2ee523a2206206994597C13D831ec7", 6),
        },
    },
    "bsc": {
        "rpc": "https://bsc-rpc.publicnode.com",
        "native": "BNB",
        "addr_keys": [("USDC", "BSC"), ("USDT", "BSC")],
        "tokens": {
            "USDC": ("0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d", 18),
            "USDT": ("0x55d398326f99059fF775485246999027B3197955", 18),
        },
    },
    "polygon": {
        "rpc": "https://polygon-bor-rpc.publicnode.com",
        "native": "POL",
        "addr_keys": [("USDC", "Polygon"), ("USDT", "Polygon")],
        "tokens": {
            "USDC": ("0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359", 6),
            "USDC.e": ("0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174", 6),
            "USDT": ("0xc2132D05D31c914a87C6611C10748AEb04B58e8F", 6),
        },
    },
    "base": {
        "rpc": "https://base-rpc.publicnode.com",
        "native": "ETH",
        "addr_keys": [("USDC", "Base")],
        "tokens": {
            "USDC": ("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", 6),
        },
    },
    "arbitrum": {
        "rpc": "https://arbitrum-one-rpc.publicnode.com",
        "native": "ETH",
        "addr_keys": [("USDC", "Arbitrum"), ("USDT", "Arbitrum")],
        "tokens": {
            "USDC": ("0xaf88d065e77c8cC2239327C5EDb3A432268e5831", 6),
            "USDT": ("0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9", 6),
        },
    },
}

SOLANA_RPC = "https://api.mainnet-beta.solana.com"
SOLANA_SPL_MINTS = {
    "USDC": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    "USDT": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
}

TRON_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

_wallet_cache: dict[str, Any] = {}
_wallet_cache_ts: float = 0.0


def _encode_balance_of(address: str) -> str:
    clean = address.lower().replace("0x", "").rjust(64, "0")
    return "0x70a08231" + clean


async def _eth_rpc(client: httpx.AsyncClient, rpc_url: str, method: str, params: list[Any]) -> str:
    resp = await client.post(
        rpc_url,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    resp.raise_for_status()
    return str(resp.json().get("result") or "0x0")


def _tron_b58_to_param_hex(addr: str) -> str:
    """Decode TRON Base58Check address to 64-char ABI-encoded hex parameter (no extra deps)."""
    num = 0
    for ch in addr.strip():
        idx = _B58_ALPHABET.find(ch)
        if idx < 0:
            return ""
        num = num * 58 + idx
    raw = num.to_bytes(25, byteorder="big")
    if len(raw) != 25 or raw[0] != 0x41:
        return ""
    return raw[1:21].hex().rjust(64, "0")


def _resolve_evm_addr_for_chain(net_key: str, cfg: dict[str, Any], default_evm: str) -> str:
    extra = cfg.get("extra_addresses") or {}
    for pair in TOKEN_CONTRACTS[net_key].get("addr_keys") or []:
        found = (extra.get(pair) or "").strip()
        if found and re.fullmatch(r"0x[a-fA-F0-9]{40}", found):
            return found
    return default_evm


def get_cached_wallet_tracker() -> dict[str, Any]:
    """Non-blocking read of the last 8-chain wallet tracker snapshot for fast /api/state responses."""
    if _wallet_cache:
        return _wallet_cache
    cfg = get_runtime_config()
    evm_addr = (cfg["coindcx_eth_erc20"] or cfg["coindcx_usdc_erc20"] or cfg["coindcx_usdc_bsc"]).strip()
    btc_addr = (cfg["coindcx_btc_address"] or "").strip()
    extra_addrs = cfg.get("extra_addresses") or {}
    sol_addr = extra_addrs.get(("SOL", "Solana")) or extra_addrs.get(("USDC", "Solana")) or ""
    sol_usdc_addr = extra_addrs.get(("USDC", "Solana")) or sol_addr
    tron_addr = extra_addrs.get(("USDT", "TRON TRC-20")) or ""
    rates_bundle = get_cached_inr_rates()
    return {
        "updated_at": 0,
        "chains_total": 8,
        "chains_synced": 0,
        "total_onchain_inr": 0.0,
        "rates_inr": rates_bundle.get("rates_inr") or {},
        "rates_source": rates_bundle.get("source") or "uninitialized",
        "btc": {"address": btc_addr, "ok": False, "received_btc": 0.0, "balance_btc": 0.0, "tx_count": 0, "inr_value": 0.0},
        "ethereum": {"address": evm_addr, "ok": False, "ETH": 0.0, "USDC": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "bsc": {"address": evm_addr, "ok": False, "BNB": 0.0, "USDC": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "polygon": {"address": _resolve_evm_addr_for_chain("polygon", cfg, evm_addr), "ok": False, "POL": 0.0, "USDC": 0.0, "USDC.e": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "base": {"address": _resolve_evm_addr_for_chain("base", cfg, evm_addr), "ok": False, "ETH": 0.0, "USDC": 0.0, "inr_value": 0.0},
        "arbitrum": {"address": _resolve_evm_addr_for_chain("arbitrum", cfg, evm_addr), "ok": False, "ETH": 0.0, "USDC": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "solana": {"address": sol_addr, "usdc_address": sol_usdc_addr, "ok": False, "SOL": 0.0, "USDC": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "tron": {"address": tron_addr, "ok": False, "TRX": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "upi_id": cfg["user_upi_id"],
    }


def _check_delta(
    network: str,
    symbol: str,
    value: float,
    address: str,
    rates_inr: dict[str, float],
) -> float:
    """
    Compare live on-chain balance against persistent SQLite baseline.
    If real funds arrived (delta > 0), automatically record a VERIFIED ON-CHAIN earning entry in INR!
    """
    delta = record_wallet_balance_and_detect_delta(network, symbol, value, address)
    if delta > 0:
        clean_sym = "BTC" if symbol.upper() == "BTC_RX" else symbol.upper()
        inr_val = convert_to_inr(delta, clean_sym, rates_inr)
        rate = float(rates_inr.get(clean_sym) or 0.0)
        add_ledger_entry(
            entry_type="client_earning",
            amount_inr=inr_val,
            note=f"VERIFIED ON-CHAIN: +{delta} {clean_sym} arrived on {network} ({address[:8]}...{address[-4:]})",
            verification_source="onchain_verified",
            currency=clean_sym,
            crypto_amount=delta,
            network=network,
            inr_rate=rate,
            tx_ref=f"onchain:{network}:{clean_sym}:{address[-6:]}",
        )
        log_event(
            f"VERIFIED ON-CHAIN PAYMENT! +{delta} {clean_sym} (~₹{inr_val:,.2f} INR) arrived on {network} ({address[:8]}...{address[-4:]})!",
            level="success",
            source="payout",
        )
    return delta


async def _fetch_solana_spl_balance(client: httpx.AsyncClient, owner_addrs: list[str], mint: str) -> float:
    total = 0.0
    for addr in owner_addrs:
        if not addr or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", addr):
            continue
        try:
            r = await client.post(
                SOLANA_RPC,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "getTokenAccountsByOwner",
                    "params": [addr, {"mint": mint}, {"encoding": "jsonParsed"}],
                },
            )
            if r.status_code != 200:
                continue
            accts = ((r.json().get("result") or {}).get("value")) or []
            for acct in accts:
                info = (((acct.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
                ta = info.get("tokenAmount") or {}
                ui_amt = ta.get("uiAmount")
                if ui_amt is not None:
                    total += float(ui_amt)
        except Exception:
            continue
    return round(total, 6)


async def fetch_wallet_tracker(force: bool = False) -> dict[str, Any]:
    """
    Read-only public 8-chain blockchain tracker for the user's saved CoinDCX deposit addresses:
    BTC, Ethereum, BSC, Polygon, Base, Arbitrum, Solana (SOL + SPL USDC/USDT), and TRON (TRX + TRC-20 USDT).
    Valuates balances in live INR using CoinDCX ticker & auto-records verified incoming payment deltas.
    """
    global _wallet_cache, _wallet_cache_ts
    if not force and _wallet_cache and (time.time() - _wallet_cache_ts) < 120:
        return _wallet_cache

    rates_bundle = await fetch_live_inr_rates(force=force)
    rates_inr = rates_bundle.get("rates_inr") or {}

    cfg = get_runtime_config()
    evm_addr = (cfg["coindcx_eth_erc20"] or cfg["coindcx_usdc_erc20"] or cfg["coindcx_usdc_bsc"]).strip()
    btc_addr = (cfg["coindcx_btc_address"] or "").strip()
    extra_addrs = cfg.get("extra_addresses") or {}
    sol_addr = (extra_addrs.get(("SOL", "Solana")) or extra_addrs.get(("USDC", "Solana")) or "").strip()
    sol_usdc_addr = (extra_addrs.get(("USDC", "Solana")) or sol_addr).strip()
    tron_addr = (extra_addrs.get(("USDT", "TRON TRC-20")) or "").strip()

    snapshot: dict[str, Any] = {
        "updated_at": int(time.time()),
        "chains_total": 8,
        "chains_synced": 0,
        "total_onchain_inr": 0.0,
        "rates_inr": rates_inr,
        "rates_source": rates_bundle.get("source") or "uninitialized",
        "btc": {"address": btc_addr, "ok": False, "received_btc": 0.0, "balance_btc": 0.0, "tx_count": 0, "inr_value": 0.0},
        "ethereum": {"address": evm_addr, "ok": False, "ETH": 0.0, "USDC": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "bsc": {"address": evm_addr, "ok": False, "BNB": 0.0, "USDC": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "polygon": {"address": _resolve_evm_addr_for_chain("polygon", cfg, evm_addr), "ok": False, "POL": 0.0, "USDC": 0.0, "USDC.e": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "base": {"address": _resolve_evm_addr_for_chain("base", cfg, evm_addr), "ok": False, "ETH": 0.0, "USDC": 0.0, "inr_value": 0.0},
        "arbitrum": {"address": _resolve_evm_addr_for_chain("arbitrum", cfg, evm_addr), "ok": False, "ETH": 0.0, "USDC": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "solana": {"address": sol_addr, "usdc_address": sol_usdc_addr, "ok": False, "SOL": 0.0, "USDC": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "tron": {"address": tron_addr, "ok": False, "TRX": 0.0, "USDT": 0.0, "inr_value": 0.0},
        "upi_id": cfg["user_upi_id"],
    }

    async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": "dev-workspace/1.0"}) as client:
        async def _sync_btc() -> None:
            if not btc_addr or not re.fullmatch(r"(?:bc1|[13])[a-zA-HJ-NP-Z0-9]{25,62}", btc_addr):
                return
            try:
                r = await client.get(f"https://blockstream.info/api/address/{btc_addr}")
                if r.status_code == 200:
                    cs = r.json().get("chain_stats") or {}
                    funded = int(cs.get("funded_txo_sum") or 0)
                    spent = int(cs.get("spent_txo_sum") or 0)
                    rx_btc = round(funded / 1e8, 8)
                    bal_btc = round((funded - spent) / 1e8, 8)
                    inr_val = convert_to_inr(bal_btc, "BTC", rates_inr)
                    snapshot["btc"] = {
                        "address": btc_addr,
                        "ok": True,
                        "received_btc": rx_btc,
                        "balance_btc": bal_btc,
                        "tx_count": int(cs.get("tx_count") or 0),
                        "inr_value": inr_val,
                    }
                    _check_delta("bitcoin", "BTC_RX", rx_btc, btc_addr, rates_inr)
            except Exception:
                pass

        async def _sync_evm_chain(net_key: str) -> None:
            meta = TOKEN_CONTRACTS[net_key]
            target_addr = _resolve_evm_addr_for_chain(net_key, cfg, evm_addr)
            if not target_addr or not re.fullmatch(r"0x[a-fA-F0-9]{40}", target_addr):
                return
            call_data = _encode_balance_of(target_addr)
            try:
                nat_hex = await _eth_rpc(client, meta["rpc"], "eth_getBalance", [target_addr, "latest"])
                nat_val = round(int(nat_hex, 16) / 1e18, 6)
                chain_inr = convert_to_inr(nat_val, meta["native"], rates_inr)
                net_res: dict[str, Any] = {
                    "address": target_addr,
                    "ok": True,
                    meta["native"]: nat_val,
                }
                _check_delta(net_key, meta["native"], nat_val, target_addr, rates_inr)
                for sym, (contract, decimals) in meta["tokens"].items():
                    tok_hex = await _eth_rpc(
                        client,
                        meta["rpc"],
                        "eth_call",
                        [{"to": contract, "data": call_data}, "latest"],
                    )
                    raw_int = int(tok_hex, 16) if tok_hex and tok_hex != "0x" else 0
                    tok_val = round(raw_int / (10**decimals), 4)
                    net_res[sym] = tok_val
                    chain_inr += convert_to_inr(tok_val, sym, rates_inr)
                    _check_delta(net_key, sym, tok_val, target_addr, rates_inr)
                net_res["inr_value"] = round(chain_inr, 2)
                snapshot[net_key] = net_res
            except Exception:
                pass

        async def _sync_solana() -> None:
            sol_addrs = list(dict.fromkeys(a for a in [sol_addr, sol_usdc_addr] if a and re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", a)))
            if not sol_addrs:
                return
            try:
                sr = await client.post(
                    SOLANA_RPC,
                    json={"jsonrpc": "2.0", "id": 1, "method": "getBalance", "params": [sol_addrs[0]]},
                )
                if sr.status_code == 200:
                    lamports = int(((sr.json().get("result") or {}).get("value")) or 0)
                    sol_val = round(lamports / 1e9, 6)
                    usdc_val, usdt_val = await asyncio.gather(
                        _fetch_solana_spl_balance(client, sol_addrs, SOLANA_SPL_MINTS["USDC"]),
                        _fetch_solana_spl_balance(client, sol_addrs, SOLANA_SPL_MINTS["USDT"]),
                    )
                    sol_inr = (
                        convert_to_inr(sol_val, "SOL", rates_inr)
                        + convert_to_inr(usdc_val, "USDC", rates_inr)
                        + convert_to_inr(usdt_val, "USDT", rates_inr)
                    )
                    snapshot["solana"] = {
                        "address": sol_addr,
                        "usdc_address": sol_usdc_addr,
                        "ok": True,
                        "SOL": sol_val,
                        "USDC": usdc_val,
                        "USDT": usdt_val,
                        "inr_value": round(sol_inr, 2),
                    }
                    _check_delta("solana", "SOL", sol_val, sol_addrs[0], rates_inr)
                    _check_delta("solana", "USDC", usdc_val, sol_usdc_addr or sol_addrs[0], rates_inr)
                    _check_delta("solana", "USDT", usdt_val, sol_usdc_addr or sol_addrs[0], rates_inr)
            except Exception:
                pass

        async def _sync_tron() -> None:
            if not tron_addr or not re.fullmatch(r"T[1-9A-HJ-NP-Za-km-z]{33}", tron_addr):
                return
            try:
                tr = await client.post(
                    "https://tron-rpc.publicnode.com/wallet/getaccount",
                    json={"address": tron_addr, "visible": True},
                )
                if tr.status_code == 200:
                    acct = tr.json() or {}
                    trx_val = round(int(acct.get("balance") or 0) / 1e6, 4)
                    usdt_val = 0.0
                    param_hex = _tron_b58_to_param_hex(tron_addr)
                    if param_hex:
                        ur = await client.post(
                            "https://tron-rpc.publicnode.com/wallet/triggerconstantcontract",
                            json={
                                "owner_address": tron_addr,
                                "contract_address": TRON_USDT_CONTRACT,
                                "function_selector": "balanceOf(address)",
                                "parameter": param_hex,
                                "visible": True,
                            },
                        )
                        if ur.status_code == 200:
                            consts = (ur.json().get("constant_result") or []) if isinstance(ur.json(), dict) else []
                            if consts and consts[0]:
                                usdt_val = round(int(consts[0], 16) / 1e6, 4)
                    tron_inr = convert_to_inr(trx_val, "TRX", rates_inr) + convert_to_inr(usdt_val, "USDT", rates_inr)
                    snapshot["tron"] = {
                        "address": tron_addr,
                        "ok": True,
                        "TRX": trx_val,
                        "USDT": usdt_val,
                        "inr_value": round(tron_inr, 2),
                    }
                    _check_delta("tron", "TRX", trx_val, tron_addr, rates_inr)
                    _check_delta("tron", "USDT", usdt_val, tron_addr, rates_inr)
            except Exception:
                pass

        await asyncio.gather(
            _sync_btc(),
            _sync_evm_chain("ethereum"),
            _sync_evm_chain("bsc"),
            _sync_evm_chain("polygon"),
            _sync_evm_chain("base"),
            _sync_evm_chain("arbitrum"),
            _sync_solana(),
            _sync_tron(),
            return_exceptions=True,
        )

    chain_keys = ("btc", "ethereum", "bsc", "polygon", "base", "arbitrum", "solana", "tron")
    snapshot["chains_synced"] = sum(1 for k in chain_keys if snapshot[k].get("ok"))
    snapshot["total_onchain_inr"] = round(
        sum(float(snapshot[k].get("inr_value") or 0.0) for k in chain_keys), 2
    )

    _wallet_cache = snapshot
    _wallet_cache_ts = time.time()
    return snapshot


async def _inspect_pr_ci_and_reviews(
    client: httpx.AsyncClient, owner: str, repo: str, pr_num: str, head_sha: str
) -> tuple[str, str]:
    """Return (ci_status_label, review_status_label) for a live GitHub PR."""
    ci_label = "NO CHECKS"
    review_label = "AWAITING REVIEW"

    tasks = [
        client.get(f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_num}/reviews?per_page=10"),
    ]
    if head_sha:
        tasks.append(client.get(f"https://api.github.com/repos/{owner}/{repo}/commits/{head_sha}/status"))
        tasks.append(client.get(f"https://api.github.com/repos/{owner}/{repo}/commits/{head_sha}/check-runs?per_page=20"))

    res = await asyncio.gather(*tasks, return_exceptions=True)

    # 1. Reviews
    rev_r = res[0]
    if not isinstance(rev_r, BaseException) and rev_r.status_code == 200 and isinstance(rev_r.json(), list):
        states = [str(r.get("state") or "").upper() for r in rev_r.json() if r.get("state")]
        if "CHANGES_REQUESTED" in states[-3:]:
            review_label = "CHANGES REQUESTED"
        elif "APPROVED" in states:
            review_label = "APPROVED"
        elif "COMMENTED" in states:
            review_label = "REVIEW COMMENTED"

    # 2. Commit Statuses (CLA bots, legacy CI) + GitHub Actions Check Runs
    failures: list[str] = []
    pendings: list[str] = []
    passes = 0
    if len(res) >= 2 and not isinstance(res[1], BaseException) and res[1].status_code == 200:
        sdata = res[1].json() or {}
        for st in (sdata.get("statuses") or []):
            sv = str(st.get("state") or "").lower()
            ctx = str(st.get("context") or "status")
            if sv in {"failure", "error"}:
                failures.append(ctx)
            elif sv == "pending":
                pendings.append(ctx)
            elif sv == "success":
                passes += 1
    if len(res) >= 3 and not isinstance(res[2], BaseException) and res[2].status_code == 200:
        cdata = res[2].json() or {}
        for run in (cdata.get("check_runs") or []):
            conc = str(run.get("conclusion") or "").lower()
            st = str(run.get("status") or "").lower()
            name = str(run.get("name") or "check")
            if conc in {"failure", "timed_out", "action_required"}:
                failures.append(name)
            elif st != "completed":
                pendings.append(name)
            elif conc in {"success", "neutral", "skipped"}:
                passes += 1

    if failures:
        first_fail = failures[0]
        ff_low = first_fail.lower()
        if "cla" in ff_low:
            ci_label = f"CLA REQUIRED ({first_fail[:28]})"
        elif any(p in ff_low for p in ("vercel", "netlify", "cloudflare pages", "render", "chromatic")):
            # External fork PRs lack repo preview deployment secrets — NOT a real code CI failure!
            ci_label = f"PREVIEW AUTH ({first_fail[:24]})"
        else:
            ci_label = f"CI FAIL ({first_fail[:28]})"
    elif pendings:
        ci_label = f"CI PENDING ({len(pendings)})"
    elif passes > 0:
        ci_label = f"CI PASS ({passes})"

    return ci_label, review_label


async def _user_replied_cla_signed(
    client: httpx.AsyncClient, owner: str, repo: str, pr_num: str, pr_author: str
) -> tuple[bool, bool]:
    """
    Inspect PR comments to see if the PR author already commented confirming they signed the CLA
    after cla-bot's prompt. Returns (user_replied_signed, bot_recheck_commented).
    """
    try:
        r = await client.get(f"https://api.github.com/repos/{owner}/{repo}/issues/{pr_num}/comments?per_page=25")
        if r.status_code != 200 or not isinstance(r.json(), list):
            return False, False
        comments = r.json()
        last_bot_idx = -1
        for idx, c in enumerate(comments):
            login = str((c.get("user") or {}).get("login") or "").lower()
            if "cla" in login and "bot" in login:
                last_bot_idx = idx
        replied_signed = False
        recheck_posted = False
        for c in comments[last_bot_idx + 1:]:
            login = str((c.get("user") or {}).get("login") or "").lower()
            if pr_author and login != pr_author.lower():
                continue
            body = str(c.get("body") or "").lower()
            if "@cla-bot check" in body or "cla-assistant" in body:
                recheck_posted = True
                replied_signed = True
            elif "cla" in body and any(w in body for w in ("signed", "completed", "done", "agreed", "submitted")):
                replied_signed = True
        return replied_signed, recheck_posted
    except Exception:
        return False, False


async def _extract_pr_action_url(
    client: httpx.AsyncClient, owner: str, repo: str, pr_num: str, mode: str
) -> str:
    """Extract the exact CLA signing URL or private bounty claim URL from live PR comments."""
    try:
        r = await client.get(f"https://api.github.com/repos/{owner}/{repo}/issues/{pr_num}/comments?per_page=15")
        if r.status_code != 200 or not isinstance(r.json(), list):
            return ""
        url_re = re.compile(r"https://[a-zA-Z0-9.\-/_#?=&%]+")
        for c in reversed(r.json()):
            body = str(c.get("body") or "")
            author = str((c.get("user") or {}).get("login") or "").lower()
            for u in url_re.findall(body):
                clean = u.rstrip(".,);]")
                u_low = clean.lower()
                if mode == "cla":
                    if "cla" in u_low or "cla" in author or "license" in u_low:
                        if "s3.amazonaws.com" not in u_low:
                            return clean
                elif mode == "claim":
                    if any(k in u_low for k in ("claim", "algora.io", "opire.dev", "polar.sh", "issuehunt", "superteam", "forms.gle", "typeform", "airtable")):
                        return clean
    except Exception:
        pass
    return ""


async def sync_upstream_bounty_statuses(max_checks: int = 12) -> dict[str, Any]:
    """
    Checks tracked GitHub bounty issues and submitted PRs upstream:
    - Archives closed/merged issues as `closed_upstream`.
    - Detects issues newly assigned to another developer (likely claimed!).
    - Watches commented issues for maintainer activation.
    - Tracks live PR merge status, merge conflicts, CI check runs, CLA status, and maintainer review decisions.
    """
    from app.config import get_github_auth_header

    headers = {"User-Agent": "gh-dev-client/1.0", "Accept": "application/vnd.github+json", **get_github_auth_header()}

    bounties = [
        b
        for b in list_jobs(status="all", source="all", limit=150)
        if b.get("source") in {"github_bounty", "bountyhub_bounty", "algora_bounty", "opire_bounty"}
        and b.get("status") in {"discovered", "ready_for_review", "submitted"}
        and GH_ISSUE_RE.match(b.get("url") or "")
    ][:max_checks]

    checked = 0
    closed_count = 0
    assigned_count = 0
    async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
        for b in bounties:
            m = GH_ISSUE_RE.match(b.get("url") or "")
            if not m:
                continue
            owner, repo, num = m.group(1), m.group(2), m.group(3)
            try:
                r = await client.get(f"https://api.github.com/repos/{owner}/{repo}/issues/{num}")
                if r.status_code in {403, 429}:
                    break
                if r.status_code != 200:
                    continue
                checked += 1
                data = r.json()
                if data.get("state") == "closed":
                    if b.get("status") != "submitted":
                        update_job(
                            b["id"],
                            {
                                "status": "closed_upstream",
                                "competition_note": "Closed upstream on GitHub — auto-archived.",
                            },
                        )
                        closed_count += 1
                else:
                    assignees = [a.get("login", "") for a in (data.get("assignees") or []) if a.get("login")]
                    c_cnt = int(data.get("comments") or 0)
                    win_score, note = compute_winnability(
                        int(b.get("fit_score") or 60),
                        b.get("chain_match") or "check",
                        c_cnt,
                        b.get("budget_text") or "",
                        "github_bounty",
                        len(b.get("description") or "") > 160,
                        data.get("created_at") or b.get("published_at") or "",
                    )
                    if assignees:
                        assigned_count += 1
                        note = f"ASSIGNED to @{assignees[0]} — likely claimed ({c_cnt} comments)"
                        win_score = max(10, win_score - 35)
                    if b.get("status") != "submitted":
                        update_job(b["id"], {"competition_note": note, "win_score": win_score})
            except Exception:
                continue

    if closed_count or assigned_count:
        log_event(
            f"Auto-Tracker synced {checked} GitHub bounties: {closed_count} closed archived, {assigned_count} assigned/claimed detected.",
            level="info",
            source="tracker",
        )

    prs_tracked = 0
    prs_merged = 0
    prs_needing_action = 0
    merged_prs_list: list[dict[str, str]] = []
    prs_to_maintain: list[dict[str, str]] = []
    prs_to_rebase: list[dict[str, str]] = []
    stale_prs_to_nudge: list[dict[str, str]] = []
    activated_count = 0
    waiting_count = 0

    # Auto-watch issues where user commented asking for maintainer activation
    if "Authorization" in headers:
        my_login = ""
        try:
            async with httpx.AsyncClient(timeout=8.0, headers=headers) as me_client:
                mr = await me_client.get("https://api.github.com/user")
                if mr.status_code == 200:
                    my_login = str(mr.json().get("login") or "").strip().lower()
        except Exception:
            pass
        if my_login:
            approve_words = ("activated", "go ahead", "approved", "assigned", "you can start", "proceed", "slot confirmed", "green light")
            deny_words = ("not activated", "already taken", "slot is full", "cannot activate", "wait for", "declined")
            commented_urls: set[str] = set()
            async with httpx.AsyncClient(timeout=10.0, headers=headers) as wc:
                try:
                    sr = await wc.get(
                        f"https://api.github.com/search/issues?q=is:issue+is:open+commenter:{my_login}&sort=updated&order=desc&per_page=15"
                    )
                    if sr.status_code == 200:
                        for it in sr.json().get("items") or []:
                            if it.get("html_url"):
                                commented_urls.add(str(it["html_url"]).rstrip("/"))
                except Exception:
                    pass

                from app.db import get_conn as _get_conn

                watch_rows: list[dict[str, Any]] = []
                if commented_urls:
                    placeholders = ",".join("?" for _ in commented_urls)
                    with _get_conn() as _conn:
                        watch_rows = [
                            dict(r)
                            for r in _conn.execute(
                                f"SELECT id, url, title, win_score, competition_note, status FROM jobs WHERE status != 'closed_upstream' AND RTRIM(url, '/') IN ({placeholders})",
                                list(commented_urls),
                            ).fetchall()
                        ]

                for b in watch_rows[:12]:
                    m = GH_ISSUE_RE.match(b.get("url") or "")
                    if not m:
                        continue
                    owner, repo, num = m.group(1), m.group(2), m.group(3)
                    try:
                        cr = await wc.get(f"https://api.github.com/repos/{owner}/{repo}/issues/{num}/comments?per_page=50")
                        if cr.status_code in {403, 429}:
                            break
                        if cr.status_code != 200:
                            continue
                        comments_list = cr.json() if isinstance(cr.json(), list) else []
                        my_idx = -1
                        for idx, c in enumerate(comments_list):
                            if str((c.get("user") or {}).get("login") or "").lower() == my_login:
                                my_idx = idx
                        if my_idx < 0:
                            continue
                        activated = False
                        for c in comments_list[my_idx + 1:]:
                            assoc = str(c.get("author_association") or "").upper()
                            author = str((c.get("user") or {}).get("login") or "").lower()
                            if assoc not in {"OWNER", "MEMBER", "COLLABORATOR"} and author != owner.lower():
                                continue
                            txt = str(c.get("body") or "").lower()
                            if my_login not in txt and f"@{my_login}" not in txt:
                                continue
                            if any(d in txt for d in deny_words):
                                continue
                            if any(a in txt for a in approve_words):
                                activated = True
                                break
                        if activated:
                            activated_count += 1
                            prev_note = str(b.get("competition_note") or "")
                            update_job(b["id"], {
                                "status": "discovered" if b.get("status") == "failed" else b.get("status"),
                                "competition_note": f"ACTIVATED FOR YOU (@{my_login}) — ready to solve!",
                                "win_score": max(90, int(b.get("win_score") or 56)),
                            })
                            if "ACTIVATED FOR YOU" not in prev_note:
                                log_event(
                                    f"ACTIVATED FOR YOU! {owner}/{repo}#{num} — maintainer approved @{my_login}!",
                                    level="success",
                                    source="tracker",
                                )
                        else:
                            waiting_count += 1
                            update_job(b["id"], {
                                "competition_note": f"Waiting for activation (@{my_login} commented) — auto-checking...",
                            })
                    except Exception:
                        continue

    # Track live status + CI checks + reviews of EVERY submitted GitHub PR + live BountyHub claim state
    submitted_agents = [a for a in list_spawned_agents(limit=80) if GH_PR_RE.match(a.get("pr_compare_url") or "")]
    bh_status_by_url: dict[str, dict[str, Any]] = {}
    if any((get_job(a["bounty_id"]) or {}).get("source") == "bountyhub_bounty" for a in submitted_agents):
        try:
            async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": "dev-workspace/1.0"}) as bhc:
                br = await bhc.get("https://api.bountyhub.dev/api/bounties?page=1&limit=50")
                if br.status_code == 200 and isinstance(br.json(), dict):
                    for it in (br.json().get("data") or []):
                        if isinstance(it, dict) and it.get("htmlURL"):
                            bh_status_by_url[str(it["htmlURL"]).rstrip("/")] = it
        except Exception:
            pass

    if submitted_agents:
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            for ag in submitted_agents[:25]:
                pm = GH_PR_RE.match(ag.get("pr_compare_url") or "")
                if not pm:
                    continue
                owner, repo, pr_num = pm.group(1), pm.group(2), pm.group(3)
                job_now = get_job(ag["bounty_id"]) or {}
                existing_act_url = str(job_now.get("action_url") or "").strip().replace("/en/bounty/view?id=", "/en/bounty/view/")
                click_st = str(job_now.get("human_click_status") or "").strip()
                is_bh = job_now.get("source") == "bountyhub_bounty"
                if is_bh:
                    bh_live = bh_status_by_url.get(str(job_now.get("url") or "").rstrip("/")) or {}
                    if bh_live.get("id"):
                        existing_act_url = f"https://www.bountyhub.dev/en/bounty/view/{bh_live['id']}"
                try:
                    pr_r = await client.get(f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_num}")
                    if pr_r.status_code in {403, 429}:
                        break
                    if pr_r.status_code != 200:
                        continue
                    pdata = pr_r.json()
                    prs_tracked += 1
                    head_sha = str(((pdata.get("head") or {}).get("sha")) or "")
                    mergeable = pdata.get("mergeable")
                    if pdata.get("merged"):
                        prs_merged += 1
                        pr_url_str = str(ag.get("pr_compare_url") or "")
                        claim_url = await _extract_pr_action_url(client, owner, repo, pr_num, "claim")
                        final_act_url = (
                            existing_act_url if (is_bh and "bountyhub.dev" in existing_act_url) else (claim_url or existing_act_url or pr_url_str)
                        )
                        merged_prs_list.append({"bounty_id": ag["bounty_id"], "agent_id": ag["id"], "pr_url": pr_url_str})
                        bh_info = bh_status_by_url.get(str(job_now.get("url") or "").rstrip("/")) or {}
                        prog_note = job_now.get("human_progress_note") or ""
                        if is_bh and (bh_info.get("solved") or bh_info.get("claimed")):
                            prog_note = "BountyHub Escrow Approved ✓ — payout releasing to Stripe/PayPal INR bank!"
                        elif is_bh:
                            prog_note = "PR MERGED ✓ — click 'Refresh Claim' on BountyHub now to trigger INR payout!"
                        elif click_st == "payout_claimed":
                            prog_note = "PR MERGED & Payout Claimed ✓ — watching CoinDCX / Indian bank arrival"
                        else:
                            prog_note = f"PR #{pr_num} MERGED ✓ — ready for payout settlement!"
                        update_job(
                            ag["bounty_id"],
                            {
                                "competition_note": f"PR MERGED (#{pr_num}) — claim payout now!",
                                "pr_ci_status": "MERGED",
                                "pr_review_status": "MERGED",
                                "action_url": final_act_url,
                                "human_progress_note": prog_note,
                            },
                        )
                        log_event(f"PR MERGED! {owner}/{repo}#{pr_num} — auto-claiming payout...", level="success", source="tracker")
                    elif pdata.get("state") == "closed":
                        update_job(
                            ag["bounty_id"],
                            {
                                "competition_note": f"PR #{pr_num} closed without merge",
                                "pr_ci_status": "CLOSED",
                                "pr_review_status": "CLOSED",
                                "action_url": existing_act_url if is_bh else "",
                                "human_progress_note": "PR closed upstream without merge" if click_st else (job_now.get("human_progress_note") or ""),
                            },
                        )
                    else:
                        pr_url_str = str(ag.get("pr_compare_url") or "")
                        ci_label, rev_label = await _inspect_pr_ci_and_reviews(client, owner, repo, pr_num, head_sha)
                        act_url = existing_act_url if (is_bh and "bountyhub.dev" in existing_act_url) else ""
                        if mergeable is False:
                            rev_label = "MERGE CONFLICT"
                            prs_needing_action += 1
                            prs_to_rebase.append({"bounty_id": ag["bounty_id"], "agent_id": ag["id"], "pr_url": pr_url_str})
                        elif "CLA" in ci_label:
                            pr_author = str(((pdata.get("user") or {}).get("login")) or "").strip()
                            user_signed, recheck_posted = await _user_replied_cla_signed(client, owner, repo, pr_num, pr_author)
                            if user_signed or click_st == "cla_signed":
                                ci_label = "CLA SIGNED · WAITING BOT"
                                if not is_bh:
                                    act_url = ""
                                # Auto-trigger `@cla-bot check` once if user already signed & replied but bot wasn't pinged
                                if not recheck_posted:
                                    from app.db import has_recorded_action, record_daily_action
                                    from app.agent import _post_pr_comment_sync

                                    if not has_recorded_action("auto_cla_recheck", ag["bounty_id"]):
                                        try:
                                            await asyncio.to_thread(_post_pr_comment_sync, pr_url_str.rstrip("/"), "@cla-bot check")
                                            record_daily_action("auto_cla_recheck", ag["bounty_id"], pr_url_str)
                                            log_event(f"Auto-triggered '@cla-bot check' on {owner}/{repo}#{pr_num} (you already signed).", level="info", source="github_pr")
                                        except Exception:
                                            pass
                            else:
                                prs_needing_action += 1
                                act_url = await _extract_pr_action_url(client, owner, repo, pr_num, "cla")
                        elif "FAIL" in ci_label or rev_label in {"CHANGES REQUESTED", "REVIEW COMMENTED"}:
                            prs_needing_action += 1
                            prs_to_maintain.append({"bounty_id": ag["bounty_id"], "agent_id": ag["id"], "pr_url": pr_url_str})
                        else:
                            # Detect stale open mergeable PR with 0 reviews after 7+ days for polite 1-time follow-up nudge
                            upd_ts = str(pdata.get("updated_at") or "")
                            if upd_ts and int(pdata.get("comments") or 0) == 0 and rev_label == "AWAITING REVIEW":
                                try:
                                    from datetime import datetime, timezone

                                    age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(upd_ts.replace("Z", "+00:00"))).days
                                    if age_days >= 7:
                                        stale_prs_to_nudge.append({"bounty_id": ag["bounty_id"], "agent_id": ag["id"], "pr_url": pr_url_str})
                                except Exception:
                                    pass

                        # Live post-click progress update!
                        prog_note = str(job_now.get("human_progress_note") or "")
                        if click_st == "bountyhub_claimed":
                            prog_note = f"BountyHub Claim Linked ✓ · PR #{pr_num} OPEN ({ci_label} · {rev_label})"
                        elif click_st == "cla_signed":
                            if "CLA" not in ci_label:
                                prog_note = f"CLA VERIFIED GREEN ✓ · PR #{pr_num} ({ci_label} · {rev_label})"
                            else:
                                prog_note = f"CLA Signed ✓ · Waiting bot check on PR #{pr_num}"

                        update_job(
                            ag["bounty_id"],
                            {
                                "competition_note": f"PR #{pr_num} OPEN · {ci_label} · {rev_label}",
                                "pr_ci_status": ci_label,
                                "pr_review_status": rev_label,
                                "action_url": act_url,
                                "human_progress_note": prog_note,
                            },
                        )
                except Exception:
                    continue

    return {
        "checked": checked,
        "closed_archived": closed_count,
        "assigned_detected": assigned_count,
        "prs_tracked": prs_tracked,
        "prs_merged": prs_merged,
        "prs_needing_action": prs_needing_action,
        "merged_prs": merged_prs_list,
        "prs_to_maintain": prs_to_maintain,
        "prs_to_rebase": prs_to_rebase,
        "stale_prs_to_nudge": stale_prs_to_nudge,
        "activated_for_you": activated_count,
        "waiting_activation": waiting_count,
    }
