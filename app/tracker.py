from __future__ import annotations

import os
import re
import time
from typing import Any

import httpx

from app.config import get_runtime_config
from app.db import list_jobs, log_event, update_job
from app.scanner import compute_winnability

GH_ISSUE_RE = re.compile(r"https?://github\.com/([a-zA-Z0-9._\-]+)/([a-zA-Z0-9._\-]+)/issues/(\d+)")

# Official ERC-20 / BEP-20 token contract addresses for read-only balanceOf tracking
TOKEN_CONTRACTS = {
    "ethereum": {
        "rpc": "https://ethereum-rpc.publicnode.com",
        "native": "ETH",
        "tokens": {
            "USDC": ("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", 6),
            "USDT": ("0xdAC17F958D2ee523a2206206994597C13D831ec7", 6),
        },
    },
    "bsc": {
        "rpc": "https://bsc-rpc.publicnode.com",
        "native": "BNB",
        "tokens": {
            "USDC": ("0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d", 18),
            "USDT": ("0x55d398326f99059fF775485246999027B3197955", 18),
        },
    },
}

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


async def fetch_wallet_tracker(force: bool = False) -> dict[str, Any]:
    """
    Read-only public blockchain tracker for the user's saved CoinDCX deposit addresses.
    Never touches private keys; purely tracks live on-chain balance & BTC received totals.
    """
    global _wallet_cache, _wallet_cache_ts
    if not force and _wallet_cache and (time.time() - _wallet_cache_ts) < 120:
        return _wallet_cache

    cfg = get_runtime_config()
    evm_addr = (cfg["coindcx_eth_erc20"] or cfg["coindcx_usdc_erc20"] or cfg["coindcx_usdc_bsc"]).strip()
    btc_addr = (cfg["coindcx_btc_address"] or "").strip()

    snapshot: dict[str, Any] = {
        "updated_at": int(time.time()),
        "btc": {"address": btc_addr, "ok": False, "received_btc": 0.0, "balance_btc": 0.0, "tx_count": 0},
        "ethereum": {"address": evm_addr, "ok": False, "ETH": 0.0, "USDC": 0.0, "USDT": 0.0},
        "bsc": {"address": evm_addr, "ok": False, "BNB": 0.0, "USDC": 0.0, "USDT": 0.0},
        "upi_id": cfg["user_upi_id"],
    }

    async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": "EarnAutoTracker/3.0"}) as client:
        # 1. Bitcoin Mainnet (Blockstream public read-only API)
        if btc_addr:
            try:
                r = await client.get(f"https://blockstream.info/api/address/{btc_addr}")
                if r.status_code == 200:
                    cs = r.json().get("chain_stats") or {}
                    funded = int(cs.get("funded_txo_sum") or 0)
                    spent = int(cs.get("spent_txo_sum") or 0)
                    snapshot["btc"] = {
                        "address": btc_addr,
                        "ok": True,
                        "received_btc": round(funded / 1e8, 8),
                        "balance_btc": round((funded - spent) / 1e8, 8),
                        "tx_count": int(cs.get("tx_count") or 0),
                    }
            except Exception:
                pass

        # 2. Ethereum & BSC Public Read-Only RPCs
        if evm_addr and evm_addr.startswith("0x") and len(evm_addr) == 42:
            call_data = _encode_balance_of(evm_addr)
            for net_key, meta in TOKEN_CONTRACTS.items():
                try:
                    nat_hex = await _eth_rpc(client, meta["rpc"], "eth_getBalance", [evm_addr, "latest"])
                    nat_val = int(nat_hex, 16) / 1e18
                    net_res: dict[str, Any] = {
                        "address": evm_addr,
                        "ok": True,
                        meta["native"]: round(nat_val, 6),
                    }
                    for sym, (contract, decimals) in meta["tokens"].items():
                        tok_hex = await _eth_rpc(
                            client,
                            meta["rpc"],
                            "eth_call",
                            [{"to": contract, "data": call_data}, "latest"],
                        )
                        raw_int = int(tok_hex, 16) if tok_hex and tok_hex != "0x" else 0
                        net_res[sym] = round(raw_int / (10**decimals), 4)
                    snapshot[net_key] = net_res
                except Exception:
                    pass

    _wallet_cache = snapshot
    _wallet_cache_ts = time.time()
    return snapshot


async def sync_upstream_bounty_statuses(max_checks: int = 10) -> dict[str, Any]:
    """
    Automatically checks tracked GitHub bounty issues upstream:
    - Marks closed/merged issues as `closed_upstream` so no wasted work occurs.
    - Refreshes live comment count / competition notes automatically.
    """
    headers = {"User-Agent": "EarnAutoTracker/3.0", "Accept": "application/vnd.github+json"}
    gh_tok = os.getenv("GITHUB_TOKEN", "").strip()
    if gh_tok:
        headers["Authorization"] = f"Bearer {gh_tok}"

    bounties = [
        b
        for b in list_jobs(status="all", source="github_bounty", limit=80)
        if b.get("status") in {"discovered", "ready_for_review", "submitted"}
        and GH_ISSUE_RE.match(b.get("url") or "")
    ][:max_checks]

    checked = 0
    closed_count = 0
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
                    update_job(
                        b["id"],
                        {
                            "status": "closed_upstream",
                            "competition_note": "Closed upstream on GitHub — auto-archived by tracker.",
                        },
                    )
                    closed_count += 1
                else:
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
                    update_job(b["id"], {"competition_note": note, "win_score": win_score})
            except Exception:
                continue

    if closed_count:
        log_event(
            f"Auto-Tracker synced {checked} GitHub bounties and auto-archived {closed_count} closed upstream issue(s).",
            level="info",
            source="tracker",
        )
    return {"checked": checked, "closed_archived": closed_count}
