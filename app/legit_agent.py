from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

import httpx

from app.config import get_runtime_config
from app.db import list_jobs, log_event, update_job
from app.scanner import detect_trap_or_injection

GH_ISSUE_RE = re.compile(r"https?://github\.com/([a-zA-Z0-9._\-]+)/([a-zA-Z0-9._\-]+)/issues/(\d+)")
URL_RE = re.compile(r"https?://[a-zA-Z0-9.\-/_#?=&%]+")
FOREIGN_WALLET_RE = re.compile(r"(?:bc1[a-z0-9]{25,}|ltc1[a-z0-9]{25,}|0x[a-fA-F0-9]{40})")


def _user_known_wallets(cfg: dict[str, Any]) -> set[str]:
    vals = {
        str(cfg.get("coindcx_btc_address") or "").lower(),
        str(cfg.get("coindcx_eth_erc20") or "").lower(),
        str(cfg.get("coindcx_usdc_erc20") or "").lower(),
        str(cfg.get("coindcx_usdc_bsc") or "").lower(),
        str(cfg.get("coindcx_usdt_erc20") or "").lower(),
        str(cfg.get("coindcx_usdt_bsc") or "").lower(),
    }
    for v in (cfg.get("extra_addresses") or {}).values():
        vals.add(str(v or "").lower())
    return {v for v in vals if v}


def _find_foreign_wallets(text: str, cfg: dict[str, Any]) -> list[str]:
    known = _user_known_wallets(cfg)
    hits = []
    for m in FOREIGN_WALLET_RE.findall(text or ""):
        if m.lower() not in known:
            hits.append(m)
    return list(dict.fromkeys(hits))


def _is_zero_budget(budget_text: str) -> bool:
    bt = (budget_text or "").strip().lower()
    return bt in {"0 usd", "0 usdc", "0 usdt", "$0", "0 sol", "0 btc", "0 eth"} or bt.startswith("0.0000")


def _extract_claim_url(text: str) -> str:
    for u in URL_RE.findall(text or ""):
        if any(k in u.lower() for k in ("claim", "algora.io", "opire.dev", "polar.sh", "issuehunt.io", "superteam.fun")):
            return u.rstrip(".,);")
    return ""


def _build_manual_steps(
    bounty: dict[str, Any],
    status: str,
    body_low: str,
    claim_url: str,
    needs_comment_first: bool,
    no_public_wallet: bool,
    is_not_escrowed: bool,
    has_pr_button: bool = True,
) -> list[str]:
    cur = (bounty.get("currency") or "USD").upper()
    net = bounty.get("network") or "exact network"
    src = bounty.get("source") or "github_bounty"
    acc = str(bounty.get("agent_access") or "CHECK_RULES").upper()

    if status == "FAKE_OR_MIRROR":
        return ["SKIP this card — fake/mirror/trap repo or $0 reward. Do not submit anything."]
    if status == "CROWDED":
        return ["SKIP this card — too many existing PRs/comments. Pick a fresh bounty (0–2 PRs)."]

    if src == "superteam_bounty":
        return [
            "Click Post in X ↗ (free pre-filled Tweet 1 + 1-click Copy buttons for Tweet 2..N — no password or API key needed).",
            "Click Post 1/N in X ↗, click '+' in X to add each remaining tweet with Copy, and post from your logged-in account.",
            "Copy the live X thread URL, click Open Bounty ↗ → log in to Superteam Earn → paste & submit.",
            f"Click Copy {cur} and double-check network is {net} (Solana starts with G7MV..., NEVER 0x...).",
            f"If selected and paid into CoinDCX, sell {cur} → INR inside CoinDCX and withdraw to your bank.",
        ]

    if src == "bug_bounty":
        return [
            "Open the program link ↗ and read the exact in-scope rules and KYC/tax terms.",
            "Do manual authorized testing only (never run automated exploit tools against targets).",
            "Submit your responsible-disclosure report inside the official HackerOne/Bugcrowd/Immunefi portal.",
            "If accepted, provide your exact matching payout method inside the portal.",
        ]

    steps: list[str] = ["Open the GitHub issue link ↗ to confirm it is still open and read the acceptance criteria."]
    if is_not_escrowed:
        steps.append("NOTE: Reward is NOT escrowed yet — payout depends on maintainer approval.")
    if needs_comment_first:
        steps.append("FIRST comment your plan on GitHub (star/fork if asked) and WAIT for maintainer assignment before submitting a PR.")
    if acc in {"HUMAN_ONLY", "NO_AI_POLICY"}:
        steps.append(f"This repo is marked {acc.replace('_', ' ')} — do NOT auto-submit an AI PR. Write/review manually if allowed.")
    elif has_pr_button:
        steps.append("Click Review & Submit PR, carefully read the diff inside the card, then click Confirm & Submit PR.")
    else:
        steps.append("No auto-PR button (repo clone/patch not ready) — click ZIP to inspect files, or click Re-Solve/Check on GitHub.")
    if claim_url and no_public_wallet:
        steps.append(f"Do NOT post your wallet publicly. After merge, claim ONLY via: {claim_url}")
    elif claim_url:
        steps.append(f"After merge/approval, claim via {claim_url} using exact {cur} on {net}.")
    elif cur == "INR":
        steps.append("After merge/approval, click QR / Copy UPI to share your receive-only UPI ID.")
    else:
        steps.append(f"After merge/approval, click Copy {cur} and verify network ({net}) inside CoinDCX before pasting.")
    steps.append(f"Once received in CoinDCX, convert {cur} → INR and withdraw to your bank.")
    return steps


def _classify_bounty_data(
    bounty: dict[str, Any],
    issue_body: str = "",
    state: str = "open",
    comments: int = 0,
    assignees: list[str] | None = None,
    open_prs: int = 0,
    has_pr_button: bool = True,
    last_merged_days: int | None = None,
) -> dict[str, Any]:
    cfg = get_runtime_config()
    title = str(bounty.get("title") or "")
    company = str(bounty.get("company") or "")
    desc = f"{bounty.get('description') or ''}\n{issue_body or ''}"
    low = f"{title}\n{desc}".lower()
    assignees = assignees or []

    trap = detect_trap_or_injection(company, title, desc)
    if trap:
        return {
            "legit_status": "FAKE_OR_MIRROR",
            "legit_reason": trap,
            "manual_steps": _build_manual_steps(bounty, "FAKE_OR_MIRROR", low, "", False, False, False),
        }
    if _is_zero_budget(bounty.get("budget_text") or ""):
        return {
            "legit_status": "FAKE_OR_MIRROR",
            "legit_reason": "Zero reward ($0 / 0 USD) — not a paid bounty.",
            "manual_steps": _build_manual_steps(bounty, "FAKE_OR_MIRROR", low, "", False, False, False),
        }
    if state == "closed":
        return {
            "legit_status": "FAKE_OR_MIRROR",
            "legit_reason": "Closed upstream on GitHub — no longer accepting submissions.",
            "manual_steps": _build_manual_steps(bounty, "FAKE_OR_MIRROR", low, "", False, False, False, has_pr_button),
        }

    # Catch regular GitHub feature/question issues that happen to mention "$20" + "USDC" with NO actual bounty!
    if bounty.get("source") == "github_bounty":
        real_tags = [
            str(t) for t in (bounty.get("tags") or [])
            if str(t).lower() not in {"code-bounty", "crypto-bounty", "github", "obscura", "opire"}
        ]
        tags_blob = " ".join(real_tags).lower()
        check_blob = f"{title} {tags_blob} {(issue_body or bounty.get('description') or '')[:1400]}".lower()
        real_bounty_words = (
            "bounty", "reward", "prize", "escrow", "algora.io", "opire.dev", "polar.sh",
            "issuehunt.io", "will pay", "paid in", "grant", "stipend", "compensation",
        )
        if not any(w in check_blob for w in real_bounty_words):
            return {
                "legit_status": "FAKE_OR_MIRROR",
                "legit_reason": "Not a paid bounty — looks like a regular GitHub issue mentioning a dollar figure.",
                "manual_steps": ["SKIP this card — no bounty/reward is offered on this GitHub issue."],
            }

    foreign_wallets = _find_foreign_wallets(issue_body, cfg)
    if len(foreign_wallets) >= 2 and any(k in low for k in ("developer from", "payment details", "ltc:", "donation", "tip jar")):
        return {
            "legit_status": "FAKE_OR_MIRROR",
            "legit_reason": "Contains another developer's personal crypto wallet addresses (mirror/scraper repo).",
            "manual_steps": _build_manual_steps(bounty, "FAKE_OR_MIRROR", low, "", False, False, False),
        }

    if assignees:
        return {
            "legit_status": "CROWDED",
            "legit_reason": f"Already assigned to @{assignees[0]} ({open_prs} PRs, {comments} comments).",
            "manual_steps": _build_manual_steps(bounty, "CROWDED", low, "", False, False, False),
        }
    if open_prs >= 6 or comments >= 25:
        return {
            "legit_status": "CROWDED",
            "legit_reason": f"Very crowded: {open_prs} competing PRs · {comments} comments — low chance to win.",
            "manual_steps": _build_manual_steps(bounty, "CROWDED", low, "", False, False, False),
        }

    is_not_escrowed = any(
        p in low for p in ("not escrowed", "not funded", "proposal", "commitment, not", "unfunded")
    )
    has_escrow = (
        not is_not_escrowed
        and any(p in low for p in ("algora.io", "opire.dev", "polar.sh", "issuehunt.io", "escrowed", "superteam earn"))
    )
    needs_comment_first = any(
        p in low for p in ("comment with your plan", "wait for explicit maintainer", "comment before", "apply first", "/attempt")
    )
    no_public_wallet = any(p in low for p in ("no dms or public wallet", "no public wallet", "do not post wallet"))
    claim_url = _extract_claim_url(desc)

    if bounty.get("chain_match") == "usd_only":
        reason_bits = ["USD only (no USD payout rail configured)"]
        status = "UNFUNDED_OR_CLAIM_FIRST"
    elif last_merged_days is not None and last_merged_days > 60:
        status = "UNFUNDED_OR_CLAIM_FIRST"
        reason_bits = [f"Repo inactive (last merged PR {last_merged_days}d ago — verify maintainer before working)"]
    elif is_not_escrowed:
        status = "UNFUNDED_OR_CLAIM_FIRST"
        reason_bits = ["Open", f"{open_prs} PRs", f"{comments} comments", "NOT escrowed yet"]
    elif has_escrow:
        status = "LEGIT_ESCROWED"
        reason_bits = ["Open", f"{open_prs} PRs", f"{comments} comments", "Escrow/platform link found"]
    else:
        status = "LIKELY_LEGIT"
        reason_bits = ["Open", f"{open_prs} PRs", f"{comments} comments", "Verify escrow before heavy work"]

    if needs_comment_first:
        reason_bits.append("Comment & wait first")
    if no_public_wallet:
        reason_bits.append("No public wallet")

    return {
        "legit_status": status,
        "legit_reason": " · ".join(reason_bits),
        "manual_steps": _build_manual_steps(
            bounty, status, low, claim_url, needs_comment_first, no_public_wallet, is_not_escrowed, has_pr_button
        ),
    }


async def verify_bounty_legitimacy(bounty_id_or_dict: str | dict[str, Any]) -> dict[str, Any]:
    """Run the Legitimacy Verifier Agent on one bounty (live GitHub check when applicable) & persist results."""
    from app.db import get_agents_for_bounty, get_job

    bounty = get_job(bounty_id_or_dict) if isinstance(bounty_id_or_dict, str) else bounty_id_or_dict
    if not bounty:
        raise ValueError("Bounty not found")

    bid = bounty["id"]
    url = str(bounty.get("url") or "")
    gm = GH_ISSUE_RE.match(url)
    issue_body = ""
    state = "open"
    comments = 0
    assignees: list[str] = []
    open_prs = 0
    last_merged_days: int | None = None

    if gm:
        from datetime import datetime, timezone
        from app.config import get_github_auth_header

        owner, repo, num = gm.group(1), gm.group(2), gm.group(3)
        headers = {"User-Agent": "EarnLegitAgent/1.0", "Accept": "application/vnd.github+json", **get_github_auth_header()}
        timeout = httpx.Timeout(connect=6.0, read=10.0, write=6.0, pool=6.0)
        try:
            async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
                ir, pr_r, mr = await asyncio.gather(
                    client.get(f"https://api.github.com/repos/{owner}/{repo}/issues/{num}"),
                    client.get(f"https://api.github.com/search/issues?q=is:pr+repo:{owner}/{repo}+{num}&per_page=1"),
                    client.get(f"https://api.github.com/search/issues?q=is:pr+is:merged+repo:{owner}/{repo}&sort=updated&order=desc&per_page=1"),
                    return_exceptions=True,
                )
                if not isinstance(ir, BaseException) and ir.status_code == 200:
                    idata = ir.json()
                    issue_body = str(idata.get("body") or "")[:4000]
                    state = str(idata.get("state") or "open")
                    comments = int(idata.get("comments") or 0)
                    assignees = [a.get("login", "") for a in (idata.get("assignees") or []) if a.get("login")]
                if not isinstance(pr_r, BaseException) and pr_r.status_code == 200:
                    open_prs = int(pr_r.json().get("total_count") or 0)
                if not isinstance(mr, BaseException) and mr.status_code == 200:
                    items = mr.json().get("items") or []
                    if items and items[0].get("closed_at"):
                        try:
                            dt = datetime.fromisoformat(str(items[0]["closed_at"]).replace("Z", "+00:00"))
                            last_merged_days = max(0, (datetime.now(timezone.utc) - dt).days)
                        except Exception:
                            pass
        except Exception:
            pass

    elif bounty.get("source") == "superteam_bounty":
        sm = re.search(r"superteam\.fun/listings/[^/]+/([^/?#]+)", url)
        if sm:
            slug = sm.group(1).strip()
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(connect=5.0, read=8.0, write=5.0, pool=5.0),
                    headers={"User-Agent": "EarnLegitAgent/1.0"},
                    follow_redirects=True,
                ) as client:
                    dr = await client.get(f"https://earn.superteam.fun/api/listings/details/{slug}")
                    if dr.status_code == 200:
                        dd = dr.json()
                        region = str(dd.get("region") or "").strip()
                        if region and region.lower() not in {"global", "worldwide", "india", "apac", "asia"}:
                            verdict = {
                                "legit_status": "FAKE_OR_MIRROR",
                                "legit_reason": f"Regional listing: ONLY open to {region} (not eligible from India).",
                                "manual_steps": [f"SKIP — this Superteam bounty is ONLY open to people in {region}."],
                            }
                            update_job(bid, {
                                "legit_status": verdict["legit_status"],
                                "legit_reason": verdict["legit_reason"],
                                "manual_steps": json.dumps(verdict["manual_steps"]),
                            })
                            return verdict
            except Exception:
                pass

    ags = get_agents_for_bounty(bid)
    has_pr_button = any(
        a.get("status") == "completed"
        and a.get("repo_cloned")
        and "solution.patch" in (a.get("files_created") or [])
        and a.get("syntax_ok")
        and int(a.get("review_score") or 0) >= 70
        for a in ags
    )
    verdict = _classify_bounty_data(
        bounty, issue_body, state, comments, assignees, open_prs,
        has_pr_button=has_pr_button, last_merged_days=last_merged_days,
    )
    updates: dict[str, Any] = {
        "legit_status": verdict["legit_status"],
        "legit_reason": verdict["legit_reason"],
        "manual_steps": json.dumps(verdict["manual_steps"]),
    }
    if state == "closed":
        updates["status"] = "closed_upstream"
    elif verdict["legit_status"] == "FAKE_OR_MIRROR":
        updates["scam_risk"] = "high"
    update_job(bid, updates)
    return verdict


async def verify_batch_legitimacy(max_checks: int = 10) -> dict[str, int]:
    """Verify ready_for_review/submitted bounties FIRST, then top unchecked crypto/INR discoveries."""
    ready = [
        b
        for b in list_jobs(status="all", source="all", limit=120)
        if b.get("status") in {"ready_for_review", "submitted"}
        and b.get("legit_status", "UNCHECKED") == "UNCHECKED"
    ]
    queued_crypto = [
        b
        for b in list_jobs(status="discovered", source="all", limit=200)
        if b.get("chain_match") in {"matched", "check"}
        and b.get("legit_status", "UNCHECKED") == "UNCHECKED"
    ]
    targets = (ready + queued_crypto)[:max_checks]
    stats = {"checked": 0, "escrowed": 0, "crowded": 0, "fake": 0}
    for b in targets:
        try:
            v = await verify_bounty_legitimacy(b)
            stats["checked"] += 1
            if v["legit_status"] == "LEGIT_ESCROWED":
                stats["escrowed"] += 1
            elif v["legit_status"] == "CROWDED":
                stats["crowded"] += 1
            elif v["legit_status"] == "FAKE_OR_MIRROR":
                stats["fake"] += 1
        except Exception:
            continue
    if stats["checked"]:
        log_event(
            f"Legit Agent checked {stats['checked']} bounties: {stats['escrowed']} escrowed, {stats['crowded']} crowded, {stats['fake']} fake/mirror.",
            level="info",
            source="legit",
        )
    return stats
