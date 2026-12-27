from __future__ import annotations

import os
import re
import time
from typing import Any

import httpx

from app.config import get_runtime_config
from app.db import list_jobs, list_spawned_agents, log_event, record_wallet_balance_and_detect_delta, update_job
from app.scanner import compute_winnability

GH_ISSUE_RE = re.compile(r"https?://github\.com/([a-zA-Z0-9._\-]+)/([a-zA-Z0-9._\-]+)/issues/(\d+)")
GH_PR_RE = re.compile(r"https?://github\.com/([a-zA-Z0-9._\-]+)/([a-zA-Z0-9._\-]+)/pull/(\d+)")

# Official ERC-20 / BEP-20 / Polygon token contract addresses for read-only balanceOf tracking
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
    "polygon": {
        "rpc": "https://polygon-bor-rpc.publicnode.com",
        "native": "POL",
        "tokens": {
            "USDC": ("0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359", 6),
            "USDC.e": ("0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174", 6),
            "USDT": ("0xc2132D05D31c914a87C6611C10748AEb04B58e8F", 6),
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


TRON_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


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


def get_cached_wallet_tracker() -> dict[str, Any]:
    """Non-blocking read of the last wallet tracker snapshot for fast /api/state responses."""
    if _wallet_cache:
        return _wallet_cache
    cfg = get_runtime_config()
    evm_addr = (cfg["coindcx_eth_erc20"] or cfg["coindcx_usdc_erc20"] or cfg["coindcx_usdc_bsc"]).strip()
    btc_addr = (cfg["coindcx_btc_address"] or "").strip()
    extra_addrs = cfg.get("extra_addresses") or {}
    sol_addr = extra_addrs.get(("SOL", "Solana")) or extra_addrs.get(("USDC", "Solana")) or ""
    tron_addr = extra_addrs.get(("USDT", "TRON TRC-20")) or ""
    return {
        "updated_at": 0,
        "btc": {"address": btc_addr, "ok": False, "received_btc": 0.0, "balance_btc": 0.0, "tx_count": 0},
        "ethereum": {"address": evm_addr, "ok": False, "ETH": 0.0, "USDC": 0.0, "USDT": 0.0},
        "bsc": {"address": evm_addr, "ok": False, "BNB": 0.0, "USDC": 0.0, "USDT": 0.0},
        "polygon": {"address": evm_addr, "ok": False, "POL": 0.0, "USDC": 0.0, "USDC.e": 0.0, "USDT": 0.0},
        "solana": {"address": sol_addr, "ok": False, "SOL": 0.0},
        "tron": {"address": tron_addr, "ok": False, "TRX": 0.0, "USDT": 0.0},
        "upi_id": cfg["user_upi_id"],
    }


def _check_delta(network: str, symbol: str, value: float, address: str) -> None:
    delta = record_wallet_balance_and_detect_delta(network, symbol, value, address)
    if delta > 0:
        log_event(
            f"PAYMENT DETECTED! +{delta} {symbol} arrived on {network} ({address[:8]}...{address[-4:]})!",
            level="success",
            source="payout",
        )


async def fetch_wallet_tracker(force: bool = False) -> dict[str, Any]:
    """
    Read-only public blockchain tracker for the user's saved CoinDCX deposit addresses.
    Detects incoming payment deltas persistently against SQLite baselines across BTC, ETH, BSC, Polygon, SOL, and TRX.
    """
    global _wallet_cache, _wallet_cache_ts
    if not force and _wallet_cache and (time.time() - _wallet_cache_ts) < 120:
        return _wallet_cache

    cfg = get_runtime_config()
    evm_addr = (cfg["coindcx_eth_erc20"] or cfg["coindcx_usdc_erc20"] or cfg["coindcx_usdc_bsc"]).strip()
    btc_addr = (cfg["coindcx_btc_address"] or "").strip()
    extra_addrs = cfg.get("extra_addresses") or {}
    sol_addr = extra_addrs.get(("SOL", "Solana")) or extra_addrs.get(("USDC", "Solana")) or ""
    tron_addr = extra_addrs.get(("USDT", "TRON TRC-20")) or ""

    snapshot: dict[str, Any] = {
        "updated_at": int(time.time()),
        "btc": {"address": btc_addr, "ok": False, "received_btc": 0.0, "balance_btc": 0.0, "tx_count": 0},
        "ethereum": {"address": evm_addr, "ok": False, "ETH": 0.0, "USDC": 0.0, "USDT": 0.0},
        "bsc": {"address": evm_addr, "ok": False, "BNB": 0.0, "USDC": 0.0, "USDT": 0.0},
        "polygon": {"address": evm_addr, "ok": False, "POL": 0.0, "USDC": 0.0, "USDC.e": 0.0, "USDT": 0.0},
        "solana": {"address": sol_addr, "ok": False, "SOL": 0.0},
        "tron": {"address": tron_addr, "ok": False, "TRX": 0.0, "USDT": 0.0},
        "upi_id": cfg["user_upi_id"],
    }

    async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": "EarnAutoTracker/4.0"}) as client:
        # 1. Bitcoin Mainnet (Blockstream public read-only API, strictly validated address)
        if btc_addr and re.fullmatch(r"(?:bc1|[13])[a-zA-HJ-NP-Z0-9]{25,62}", btc_addr):
            try:
                r = await client.get(f"https://blockstream.info/api/address/{btc_addr}")
                if r.status_code == 200:
                    cs = r.json().get("chain_stats") or {}
                    funded = int(cs.get("funded_txo_sum") or 0)
                    spent = int(cs.get("spent_txo_sum") or 0)
                    rx_btc = round(funded / 1e8, 8)
                    snapshot["btc"] = {
                        "address": btc_addr,
                        "ok": True,
                        "received_btc": rx_btc,
                        "balance_btc": round((funded - spent) / 1e8, 8),
                        "tx_count": int(cs.get("tx_count") or 0),
                    }
                    _check_delta("bitcoin", "BTC_RX", rx_btc, btc_addr)
            except Exception:
                pass

        # 2. Ethereum, BSC & Polygon Public Read-Only RPCs
        if evm_addr and re.fullmatch(r"0x[a-fA-F0-9]{40}", evm_addr):
            call_data = _encode_balance_of(evm_addr)
            for net_key, meta in TOKEN_CONTRACTS.items():
                try:
                    nat_hex = await _eth_rpc(client, meta["rpc"], "eth_getBalance", [evm_addr, "latest"])
                    nat_val = round(int(nat_hex, 16) / 1e18, 6)
                    net_res: dict[str, Any] = {
                        "address": evm_addr,
                        "ok": True,
                        meta["native"]: nat_val,
                    }
                    _check_delta(net_key, meta["native"], nat_val, evm_addr)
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
                        _check_delta(net_key, sym, tok_val, evm_addr)
                    snapshot[net_key] = net_res
                except Exception:
                    pass

        # 3. Solana Mainnet (read-only SOL balance, strictly validated address)
        if sol_addr and re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", sol_addr):
            try:
                sr = await client.post(
                    "https://api.mainnet-beta.solana.com",
                    json={"jsonrpc": "2.0", "id": 1, "method": "getBalance", "params": [sol_addr]},
                )
                if sr.status_code == 200:
                    lamports = int(((sr.json().get("result") or {}).get("value")) or 0)
                    sol_val = round(lamports / 1e9, 6)
                    snapshot["solana"] = {"address": sol_addr, "ok": True, "SOL": sol_val}
                    _check_delta("solana", "SOL", sol_val, sol_addr)
            except Exception:
                pass

        # 4. TRON Mainnet via PublicNode (read-only TRX + TRC-20 USDT; avoids Trongrid SSL handshake issues)
        if tron_addr and re.fullmatch(r"T[1-9A-HJ-NP-Za-km-z]{33}", tron_addr):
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
                            consts = (ur.json() or {}).get("constant_result") or []
                            if consts and consts[0]:
                                usdt_val = round(int(consts[0], 16) / 1e6, 4)
                    snapshot["tron"] = {"address": tron_addr, "ok": True, "TRX": trx_val, "USDT": usdt_val}
                    _check_delta("tron", "TRX", trx_val, tron_addr)
                    _check_delta("tron", "USDT", usdt_val, tron_addr)
            except Exception:
                pass

    _wallet_cache = snapshot
    _wallet_cache_ts = time.time()
    return snapshot


async def sync_upstream_bounty_statuses(max_checks: int = 12) -> dict[str, Any]:
    """
    Checks tracked GitHub bounty issues upstream:
    - Archives closed/merged issues as `closed_upstream`.
    - Detects issues newly assigned to another developer (likely claimed!).
    - Refreshes live comment count & winnability score.
    """
    from app.config import get_github_auth_header

    headers = {"User-Agent": "EarnAutoTracker/4.0", "Accept": "application/vnd.github+json", **get_github_auth_header()}

    bounties = [
        b
        for b in list_jobs(status="all", source="github_bounty", limit=80)
        if b.get("status") in {"discovered", "ready_for_review", "submitted"}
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
                    update_job(b["id"], {"competition_note": note, "win_score": win_score})
            except Exception:
                continue

    if closed_count or assigned_count:
        log_event(
            f"Auto-Tracker synced {checked} GitHub bounties: {closed_count} closed archived, {assigned_count} assigned/claimed detected.",
            level="info",
            source="tracker",
        )

    # Track live status of every submitted GitHub PR (OPEN / MERGED / CLOSED)
    prs_tracked = 0
    prs_merged = 0
    activated_count = 0
    waiting_count = 0

    # Auto-watch issues where you commented asking for maintainer activation (e.g., Solizardking/Crust #814)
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
            # 1 single GitHub search finds EVERY open issue you commented on across ALL repos!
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

                # Match commented URLs against our SQLite jobs directly (no limit clipping!)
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
                        # Check replies AFTER your comment from repo owner/member/collaborator mentioning you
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
                                "competition_note": f"ACTIVATED FOR YOU (@{my_login}) — click Solve now!",
                                "win_score": max(90, int(b.get("win_score") or 56)),
                            })
                            if "ACTIVATED FOR YOU" not in prev_note:
                                log_event(
                                    f"ACTIVATED FOR YOU! {owner}/{repo}#{num} — maintainer approved @{my_login}! Click Solve now.",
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

    submitted_agents = [a for a in list_spawned_agents(limit=80) if GH_PR_RE.match(a.get("pr_compare_url") or "")]
    if submitted_agents:
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            for ag in submitted_agents[:12]:
                pm = GH_PR_RE.match(ag.get("pr_compare_url") or "")
                if not pm:
                    continue
                owner, repo, pr_num = pm.group(1), pm.group(2), pm.group(3)
                try:
                    pr_r = await client.get(f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_num}")
                    if pr_r.status_code in {403, 429}:
                        break
                    if pr_r.status_code != 200:
                        continue
                    pdata = pr_r.json()
                    prs_tracked += 1
                    if pdata.get("merged"):
                        prs_merged += 1
                        update_job(ag["bounty_id"], {"competition_note": f"PR MERGED (#{pr_num}) — claim payout now!"})
                        log_event(f"PR MERGED! {owner}/{repo}#{pr_num} — claim payout now!", level="success", source="tracker")
                    elif pdata.get("state") == "closed":
                        update_job(ag["bounty_id"], {"competition_note": f"PR #{pr_num} closed without merge"})
                    else:
                        update_job(ag["bounty_id"], {"competition_note": f"PR #{pr_num} OPEN — awaiting review"})
                except Exception:
                    continue

    return {
        "checked": checked,
        "closed_archived": closed_count,
        "assigned_detected": assigned_count,
        "prs_tracked": prs_tracked,
        "prs_merged": prs_merged,
        "activated_for_you": activated_count,
        "waiting_activation": waiting_count,
    }
