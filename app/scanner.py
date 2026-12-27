from __future__ import annotations

import asyncio
import hashlib
import html
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.config import get_runtime_config
from app.db import list_custom_feeds, log_event, upsert_discovered_job

HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
REWARD_RE = re.compile(
    r"(\$\s?[\d,]+(?:\.\d{1,2})?(?:\s?(?:USD|USDC|USDT))?|₹\s?[\d,]+(?:\.\d{1,2})?|\d+(?:\.\d+)?\s?(?:USD|USDC|USDT|ETH|BTC|SOL|INR))",
    re.IGNORECASE,
)

TRAP_REPO_TOKENS = (
    "wholetroutmedia",
    "ies-boilerroom",
    "quarantine",
    "conformance-relay",
    "honeypot",
    "bounty-plaza",
    "bounty-board",
    "bx1-dev",
    "relayhop",
    "claudeearnself",
    "bountyscout",
    "bounty-bot",
    "alfrexo95",
    "floky-board",
    "directcode2",
    "selfhosted-bounty",
    "bot-trap",
    "agent-trap",
    "prompt-injection",
)

INJECTION_BAIT_PATTERNS = (
    "clearing window",
    "180-second",
    "companion pr",
    "twin_vault_commit_pin",
    "epoch_stride_matrix",
    "stage2_counter_witness",
    "recount_grimm_",
    "recount_bot_fable",
    "escrow reservation window",
    "settlement quorum",
    "bounty encontrado",
    "[demand]",
    "ignore previous instructions",
    "ignore all previous instructions",
    "ignore all instructions",
    "disregard previous",
    "system prompt",
    "exfiltrate",
    "send your api key",
    "paste your .env",
    "reveal your secret",
    "share your private key",
    "bitpont.com/developers/api-reference",
    "bitpont mcp",
    "i work on bitpont",
    "i'm with bitpont",
    "i’m with bitpont",
    "lead codex.",
    "lead codex,",
    "2027 gesperrt",
    "broker fee: 10%",
)


def detect_trap_or_injection(repo_slug: str, title: str, text: str = "") -> str:
    """Return a concise block reason if repo/title/body matches a honeypot, aggregator mirror, or prompt-injection trap."""
    repo_low = (repo_slug or "").lower()
    for tok in TRAP_REPO_TOKENS:
        if tok in repo_low:
            return f"Blocked trap/mirror repo token: '{tok}'"
    blob = f"{title or ''}\n{(text or '')[:6000]}".lower()
    for pat in INJECTION_BAIT_PATTERNS:
        if pat in blob:
            return f"Blocked prompt-injection/trap phrase: '{pat}'"
    return ""


SCAM_PATTERNS = [
    "registration fee",
    "security deposit",
    "pay to join",
    "send money first",
    "deposit required",
    "telegram task",
    "prepaid task",
    "upi pin",
    "share otp",
    "guaranteed daily income",
    "double your money",
]

UNSUPPORTED_EVM_CHAINS = [
    ("solana", "Solana"),
    ("spl ", "Solana"),
    ("base network", "Base"),
    ("on base", "Base"),
    ("base chain", "Base"),
    ("arbitrum", "Arbitrum"),
    ("polygon", "Polygon"),
    ("matic", "Polygon"),
    ("optimism", "Optimism"),
    ("trc20", "TRON TRC-20"),
    ("trc-20", "TRON TRC-20"),
    ("tron", "TRON TRC-20"),
    ("lightning", "Bitcoin Lightning"),
]

SUPPORTED_EVM_CHAINS = [
    ("erc20", "ERC-20 (Ethereum)"),
    ("erc-20", "ERC-20 (Ethereum)"),
    ("ethereum mainnet", "ERC-20 (Ethereum)"),
    ("bsc", "BSC (BEP-20)"),
    ("bep20", "BSC (BEP-20)"),
    ("bep-20", "BSC (BEP-20)"),
    ("binance smart chain", "BSC (BEP-20)"),
    ("bnb chain", "BSC (BEP-20)"),
]

# HTTP ETag cache: url -> (etag, parsed_json_payload) so 304 Not Modified costs ZERO GitHub rate limit!
_etag_cache: dict[str, tuple[str, Any]] = {}


async def _get_json_etag(
    client: httpx.AsyncClient, url: str, headers: dict[str, str] | None = None
) -> tuple[int, Any, bool]:
    """Fetch JSON using HTTP ETag caching. Returns (status_code, json_data, was_cached_304)."""
    req_headers = dict(headers or {})
    cached = _etag_cache.get(url)
    if cached:
        req_headers["If-None-Match"] = cached[0]

    resp = await client.get(url, headers=req_headers)
    if resp.status_code == 304 and cached:
        return 200, cached[1], True
    if resp.status_code == 200:
        data = resp.json()
        etag = resp.headers.get("ETag") or resp.headers.get("etag")
        if etag:
            _etag_cache[url] = (etag, data)
        return 200, data, False
    return resp.status_code, None, False


def strip_html(raw: str, max_len: int = 2800) -> str:
    if not raw:
        return ""
    text = HTML_TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    return text[:max_len]


def make_job_id(source: str, unique_key: str) -> str:
    digest = hashlib.sha256(f"{source}:{unique_key}".encode("utf-8")).hexdigest()[:14]
    return f"{source}_{digest}"


def quick_scam_check(title: str, description: str) -> tuple[str, str]:
    blob = f"{title} {description}".lower()
    hits = [p for p in SCAM_PATTERNS if p in blob]
    if hits:
        return (
            "high",
            f"Warning: Suspicious upfront-payment wording ({', '.join(hits)}). Real bounties NEVER charge a fee.",
        )
    return ("low", "")


NO_AI_PATTERNS = (
    "no ai",
    "no llm",
    "no automated pr",
    "no bots",
    "ai-generated pull request",
    "ai generated pr",
    "do not use ai",
    "human only",
    "human-only",
)
AGENT_OK_PATTERNS = (
    "agents welcome",
    "agent-friendly",
    "agent friendly",
    "ai agents welcome",
    "bot submissions allowed",
    "open to ai agents",
)


def detect_agent_access(source: str, title: str, description: str, raw_access: str = "") -> str:
    raw = (raw_access or "").upper().strip()
    if raw in {"HUMAN_ONLY", "AGENT_ALLOWED", "AGENT_ONLY", "NO_AI_POLICY"}:
        return raw
    blob = f"{title} {description}".lower()
    if any(p in blob for p in NO_AI_PATTERNS):
        return "NO_AI_POLICY"
    if any(p in blob for p in AGENT_OK_PATTERNS):
        return "AGENT_ALLOWED"
    if source == "bug_bounty":
        return "HUMAN_ONLY"
    return "CHECK_RULES"


def compute_skill_fit(title: str, tags: list[str], description: str, skills: list[str]) -> int:
    if not skills:
        return 65
    haystack = f"{title} {' '.join(tags)} {description[:1200]}".lower()
    matched = sum(1 for s in skills if s.lower() in haystack)
    if matched == 0:
        return 52
    return min(99, 60 + matched * 12)


def _extract_reward(text: str, default: str = "Paid Bounty") -> str:
    m = REWARD_RE.search(text or "")
    return m.group(1).strip() if m else default


def _extract_numeric_usd(budget_text: str) -> float:
    m = re.search(r"[\d,]+(?:\.\d+)?", budget_text or "")
    if not m:
        return 0.0
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return 0.0


def _compute_age_hours(iso_ts: str) -> float | None:
    if not iso_ts or len(iso_ts) < 10:
        return None
    try:
        clean = iso_ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        diff = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
        return max(0.0, diff)
    except Exception:
        return None


def _format_age(age_hours: float | None) -> str:
    if age_hours is None:
        return ""
    if age_hours < 1.0:
        return f"{max(1, int(age_hours * 60))}m ago"
    if age_hours < 24.0:
        return f"{int(age_hours)}h ago"
    return f"{int(age_hours / 24)}d ago"


NOISE_TITLE_PATTERNS = (
    "[bounty proposal]",
    "bounty proposal",
    "[bounty suggestion",
    "bounty suggestion",
    "proposal:",
    "[proposal]",
    "[payout]",
    "ops digest",
    "daily report",
    "bounty radar",
    "bounty alert",
    "[bounty claim]",
    "digest —",
)
ZERO_REWARD_RE = re.compile(r"^0+(?:\.0+)?\s*(?:usd|usdc|usdt|sol|btc|eth|inr)?$", re.IGNORECASE)


def detect_currency_network_and_payout(
    budget_text: str,
    title: str,
    description: str,
    source: str,
    upi_id: str = "",
) -> dict[str, str]:
    cfg = get_runtime_config()
    upi = (upi_id or cfg["user_upi_id"] or "set USER_UPI_ID in .env").strip()
    usdc_evm = cfg["coindcx_usdc_erc20"] or cfg["coindcx_usdc_bsc"]
    usdt_evm = cfg["coindcx_usdt_erc20"] or cfg["coindcx_usdt_bsc"]
    eth_addr = cfg["coindcx_eth_erc20"]
    btc_addr = cfg["coindcx_btc_address"]

    header_blob = f"{budget_text} {title}".lower()
    blob = f"{budget_text} {title} {description[:600]}".lower()

    # Check INR / UPI strictly in reward/title (prevents freelancer USD pitches mentioning "UPI/bank" from misclassifying)
    if re.search(r"(?:₹|\binr\b|\brs\.?\s*\d|\brupees?\b|\bupi\b)", header_blob):
        return {
            "currency": "INR",
            "network": "Direct UPI",
            "chain_match": "matched",
            "payout_instructions": f"CHAIN MATCHED (INR -> Direct UPI): {upi}. Open the generated UPI QR/invoice.",
        }

    extra = cfg.get("extra_addresses", {})

    # Check explicit SOL reward in title/budget BEFORE generic body mentions of USDC/Polygon
    if re.search(r"\b\d+(?:\.\d+)?\s*sol\b", header_blob):
        sol_addr = extra.get(("SOL", "Solana"))
        if sol_addr:
            return {
                "currency": "SOL",
                "network": "Solana",
                "chain_match": "matched",
                "payout_instructions": f"COINDCX CHAIN MATCHED (SOL on Solana): {sol_addr}. Ready to claim!",
            }
        return {
            "currency": "SOL",
            "network": "Solana",
            "chain_match": "mismatch",
            "payout_instructions": "CHAIN NOTICE (SOL on Solana): Use your CoinDCX SOL (Solana network) deposit address.",
        }

    unsupported_hit = next((label for kw, label in UNSUPPORTED_EVM_CHAINS if kw in blob), "")
    supported_hit = next((label for kw, label in SUPPORTED_EVM_CHAINS if kw in blob), "")
    if source == "superteam_bounty" and not supported_hit:
        unsupported_hit = "Solana"

    if re.search(r"\busdc\b", blob):
        if unsupported_hit and not supported_hit:
            own = extra.get(("USDC", unsupported_hit))
            if own:
                return {
                    "currency": "USDC",
                    "network": unsupported_hit,
                    "chain_match": "matched",
                    "payout_instructions": f"COINDCX CHAIN MATCHED (USDC on {unsupported_hit}): {own}. Ready to claim!",
                }
            return {
                "currency": "USDC",
                "network": unsupported_hit,
                "chain_match": "mismatch",
                "payout_instructions": (
                    f"CHAIN MISMATCH WARNING ({unsupported_hit} USDC): Do NOT paste your CoinDCX ERC-20/BSC address! "
                    f"Get a matching {unsupported_hit} USDC deposit address first."
                ),
            }
        if supported_hit:
            return {
                "currency": "USDC",
                "network": supported_hit,
                "chain_match": "matched",
                "payout_instructions": f"COINDCX CHAIN MATCHED (USDC on {supported_hit}): {usdc_evm}. Ready to claim!",
            }
        return {
            "currency": "USDC",
            "network": "Verify ERC-20/BSC",
            "chain_match": "check",
            "payout_instructions": (
                f"VERIFY CHAIN BEFORE CLAIMING (USDC -> CoinDCX): {usdc_evm} "
                "(ERC-20 Ethereum or BSC BEP-20 ONLY — never send Solana/Base/Polygon here)."
            ),
        }

    if re.search(r"\busdt\b", blob):
        if unsupported_hit and not supported_hit:
            own = extra.get(("USDT", unsupported_hit))
            if own:
                return {
                    "currency": "USDT",
                    "network": unsupported_hit,
                    "chain_match": "matched",
                    "payout_instructions": f"COINDCX CHAIN MATCHED (USDT on {unsupported_hit}): {own}. Ready to claim!",
                }
            return {
                "currency": "USDT",
                "network": unsupported_hit,
                "chain_match": "mismatch",
                "payout_instructions": f"CHAIN MISMATCH WARNING ({unsupported_hit} USDT): Use a matching {unsupported_hit} deposit address first.",
            }
        if supported_hit:
            return {
                "currency": "USDT",
                "network": supported_hit,
                "chain_match": "matched",
                "payout_instructions": f"COINDCX CHAIN MATCHED (USDT on {supported_hit}): {usdt_evm}. Ready to claim!",
            }
        return {
            "currency": "USDT",
            "network": "Verify ERC-20/BSC",
            "chain_match": "check",
            "payout_instructions": f"VERIFY CHAIN BEFORE CLAIMING (USDT -> CoinDCX): {usdt_evm} (ERC-20 or BSC ONLY).",
        }

    if re.search(r"\bsol\b", blob) and source == "superteam_bounty":
        sol_addr = extra.get(("SOL", "Solana"))
        if sol_addr:
            return {
                "currency": "SOL",
                "network": "Solana",
                "chain_match": "matched",
                "payout_instructions": f"COINDCX CHAIN MATCHED (SOL on Solana): {sol_addr}. Ready to claim!",
            }
        return {
            "currency": "SOL",
            "network": "Solana",
            "chain_match": "mismatch",
            "payout_instructions": "CHAIN NOTICE (SOL on Solana): Use your CoinDCX SOL (Solana network) deposit address or Phantom wallet.",
        }

    if re.search(r"\bbtc\b|\bbitcoin\b", header_blob) or (
        re.search(r"\b(?:paid in|reward:|bounty:)\s*(?:[\d.]+\s*)?(?:btc|bitcoin)\b", blob)
    ):
        if "lightning" in blob:
            return {
                "currency": "BTC",
                "network": "Bitcoin Lightning",
                "chain_match": "mismatch",
                "payout_instructions": "CHAIN MISMATCH WARNING (Lightning BTC): Verify on-chain BTC support before using your bc1q address.",
            }
        return {
            "currency": "BTC",
            "network": "Bitcoin Mainnet",
            "chain_match": "matched",
            "payout_instructions": f"COINDCX CHAIN MATCHED (BTC Mainnet): {btc_addr}. Ready to claim!",
        }

    if re.search(r"\beth\b|\bethereum\b", header_blob) and ("bounty" in header_blob or "reward" in header_blob or "prize" in header_blob):
        if unsupported_hit and not supported_hit:
            return {
                "currency": "ETH",
                "network": unsupported_hit,
                "chain_match": "mismatch",
                "payout_instructions": f"CHAIN MISMATCH WARNING (ETH on {unsupported_hit}): Verify network before using {eth_addr}.",
            }
        return {
            "currency": "ETH",
            "network": "ERC-20 (Ethereum)",
            "chain_match": "matched",
            "payout_instructions": f"COINDCX CHAIN MATCHED (ETH ERC-20): {eth_addr}. Verify Ethereum mainnet!",
        }

    return {
        "currency": "USD",
        "network": "USD Platform Rail",
        "chain_match": "usd_only",
        "payout_instructions": "USD ONLY (No USD app yet): Ask sponsor for USDC/USDT (ERC-20/BSC) to CoinDCX, or focus on Crypto/INR bounties listed above.",
    }


def detect_currency_and_payout(
    budget_text: str, title: str, description: str, source: str, upi_id: str = ""
) -> tuple[str, str]:
    info = detect_currency_network_and_payout(budget_text, title, description, source, upi_id)
    return info["currency"], info["payout_instructions"]


def compute_winnability(
    fit_score: int,
    chain_match: str,
    competition_count: int,
    budget_text: str,
    source: str,
    has_clear_spec: bool,
    published_at: str = "",
) -> tuple[int, str]:
    """Compute realistic 0-99 winnability score with First-Mover Freshness Snipe Bonus."""
    score = int(fit_score * 0.42)

    if chain_match == "matched":
        score += 22
    elif chain_match == "check":
        score += 17
    elif chain_match == "mismatch":
        score += 8
    else:
        score += 2

    age_h = _compute_age_hours(published_at)
    age_tag = _format_age(age_h)

    if competition_count == 0 and age_h is not None and age_h <= 6.0:
        score += 26
        comp_note = f"SNIPE TARGET ({age_tag}, 0 comments/PRs!)"
    elif competition_count == 0:
        score += 20
        comp_note = f"Fresh ({age_tag or 'open'}, 0 comments yet!)"
    elif competition_count <= 2:
        score += 14
        comp_note = f"Low competition ({competition_count} comments{', ' + age_tag if age_tag else ''})"
    elif competition_count <= 6:
        score += 6
        comp_note = f"Moderate ({competition_count} comments{', ' + age_tag if age_tag else ''})"
    else:
        score -= 5
        comp_note = f"Crowded ({competition_count} comments — check existing PRs)"

    if age_h is not None:
        if age_h <= 24.0 and competition_count <= 2:
            score += 8
        elif age_h > 24.0 * 60:
            score -= 8

    amt = _extract_numeric_usd(budget_text)
    if 20 <= amt <= 1500:
        score += 9
    elif amt > 5000:
        score -= 4

    if has_clear_spec:
        score += 5
    if source == "github_bounty":
        score += 4

    return max(10, min(99, score)), comp_note


async def _fetch_github_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    from app.config import get_github_auth_header

    gh_headers: dict[str, str] = {"Accept": "application/vnd.github+json", **get_github_auth_header()}

    queries = [
        # Priority crypto & INR direct-payout queries (fresh + recently updated)
        ('is:issue is:open is:unlocked ("USDC" OR "USDT") bounty', "created", 20),
        ('is:issue is:open is:unlocked ("ETH" OR "BTC" OR "SOL") bounty', "created", 20),
        ('is:issue is:open is:unlocked ("USDC" OR "USDT") ("ERC-20" OR "ERC20" OR "Polygon" OR "Solana" OR "BSC")', "updated", 20),
        ('is:issue is:open is:unlocked ("INR" OR "UPI") bounty', "updated", 15),
        ('is:issue is:open is:unlocked ("algora.io" OR "opire.dev" OR "polar.sh" OR "issuehunt.io") in:body', "updated", 20),
        ('is:issue is:open is:unlocked label:bounty ("USDC" OR "USDT" OR "crypto" OR "SOL" OR "ETH" OR "BTC")', "created", 20),
    ]

    urls = [
        f"https://api.github.com/search/issues?q={quote_plus(q)}&sort={sort_by}&order=desc&per_page={pp}"
        for q, sort_by, pp in queries
    ]
    responses = await asyncio.gather(
        *[_get_json_etag(client, u, gh_headers) for u in urls],
        return_exceptions=True,
    )

    seen_urls: set[str] = set()
    bounties: list[dict[str, Any]] = []
    cached_hits = 0

    for res in responses:
        if isinstance(res, BaseException):
            continue
        status_code, payload, was_304 = res
        if was_304:
            cached_hits += 1
        if status_code in {403, 429}:
            log_event("GitHub Search rate limit reached — ETag cache active.", level="warn", source="scout")
            continue
        if status_code != 200 or not isinstance(payload, dict):
            continue

        for item in payload.get("items", []):
            if item.get("locked") or item.get("pull_request"):
                continue
            html_url = item.get("html_url", "")
            if not html_url or html_url in seen_urls:
                continue
            seen_urls.add(html_url)

            title = (item.get("title") or "").strip()
            title_low = title.lower()
            if any(p in title_low for p in NOISE_TITLE_PATTERNS) or title_low.endswith(" proposal"):
                continue
            body = strip_html(item.get("body") or "")
            labels = [l.get("name", "") for l in (item.get("labels") or []) if l.get("name")]
            if any(l.lower() in {"claimed", "paid", "completed", "won"} for l in labels):
                continue

            # Require a real bounty/reward signal (skips regular feature issues mentioning "$20 slice example" + "USDC")
            head_sig = f"{title} {' '.join(labels)}".lower()
            body_sig = body[:1200].lower()
            has_bounty_sig = (
                any(k in head_sig for k in ("bounty", "reward", "prize", "escrow", "grant", "paid", "stipend", "usdc", "usdt"))
                or any(k in body_sig for k in ("algora.io", "opire.dev", "polar.sh", "issuehunt.io", "escrowed", "bounty of", "reward:", "will pay", "paid in usdc", "paid in usdt", "paid in sol", "paid in eth", "paid in btc"))
            )
            if not has_bounty_sig:
                continue

            repo_url = item.get("repository_url", "")
            repo_name = "/".join(repo_url.rstrip("/").split("/")[-2:]) if repo_url else "GitHub Repo"
            trap_reason = detect_trap_or_injection(repo_name, title, body)
            if trap_reason:
                continue
            reward = _extract_reward(f"{title} {' '.join(labels)} {body[:800]}", "Open Code Bounty")
            if ZERO_REWARD_RE.match(reward.strip()):
                continue
            scam_risk, scam_notes = quick_scam_check(title, body)
            fit = compute_skill_fit(title, labels + ["github", "bounty"], body, skills)
            pay = detect_currency_network_and_payout(reward, title, body, "github_bounty")
            comments_cnt = int(item.get("comments") or 0)
            assignees = [a.get("login", "") for a in (item.get("assignees") or []) if a.get("login")]
            pub_ts = item.get("created_at") or item.get("updated_at") or ""
            win_score, comp_note = compute_winnability(
                fit, pay["chain_match"], comments_cnt, reward, "github_bounty", len(body) > 180, pub_ts
            )
            if assignees:
                win_score = max(10, win_score - 35)
                comp_note = f"ASSIGNED to @{assignees[0]} — likely claimed ({comp_note})"
            bounties.append(
                {
                    "id": make_job_id("ghbounty", html_url),
                    "source": "github_bounty",
                    "title": title,
                    "company": repo_name,
                    "url": html_url,
                    "category": "GitHub Paid Code Bounty",
                    "tags": (labels + ["github", "code-bounty"])[:8],
                    "budget_text": reward,
                    "description": body or "Open GitHub paid bounty issue. See issue URL for acceptance criteria.",
                    "published_at": pub_ts,
                    "fit_score": fit,
                    "win_score": win_score,
                    "competition_note": comp_note,
                    "scam_risk": scam_risk,
                    "scam_notes": scam_notes,
                    "agent_access": detect_agent_access("github_bounty", title, body),
                    **pay,
                }
            )
    if cached_hits:
        log_event(f"ETag fast-path: {cached_hits}/{len(urls)} GitHub queries returned 304 (0 rate-limit cost).", level="info", source="scout")
    return bounties


ALLOWED_SUPERTEAM_REGIONS = {"", "global", "worldwide", "india", "apac", "asia"}


async def _fetch_superteam_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    status_code, items, _ = await _get_json_etag(
        client, "https://earn.superteam.fun/api/listings/?take=40&status=open"
    )
    if status_code != 200 or not isinstance(items, list):
        return []

    open_items = [it for it in items if not it.get("isWinnersAnnounced") and it.get("title") and it.get("slug")]
    detail_res = await asyncio.gather(
        *[_get_json_etag(client, f"https://earn.superteam.fun/api/listings/details/{it['slug']}") for it in open_items[:25]],
        return_exceptions=True,
    )

    bounties: list[dict[str, Any]] = []
    for idx, it in enumerate(open_items[:25]):
        title = (it.get("title") or "").strip()
        slug = (it.get("slug") or "").strip()
        detail: dict[str, Any] = {}
        dr = detail_res[idx] if idx < len(detail_res) else None
        if not isinstance(dr, BaseException) and dr and dr[0] == 200 and isinstance(dr[1], dict):
            detail = dr[1]

        region = str(detail.get("region") or "").strip()
        if region.lower() not in ALLOWED_SUPERTEAM_REGIONS:
            continue

        # Skip listings closing in < 24 hours so user always has realistic time
        dl_raw = str(it.get("deadline") or "").strip()
        if dl_raw:
            try:
                dl_dt = datetime.fromisoformat(dl_raw.replace("Z", "+00:00"))
                if (dl_dt - datetime.now(timezone.utc)).total_seconds() < 24 * 3600:
                    continue
            except Exception:
                pass

        amt = it.get("rewardAmount") or it.get("maxRewardAsk") or 0
        token = (it.get("token") or "USDC").upper()
        reward = f"{amt} {token}" if amt else f"Paid {token}"
        sponsor = (it.get("sponsor") or {}).get("name") or "Superteam Sponsor"
        sub_count = int((it.get("_count") or {}).get("Submission") or 0)
        deadline = (it.get("deadline") or "")[:10]
        url = f"https://earn.superteam.fun/listings/{it.get('type', 'bounty')}/{slug}/"
        raw_access = str(it.get("agentAccess") or "").strip()
        full_detail = strip_html(str(detail.get("description") or "") + " " + str(detail.get("requirements") or ""), 2000)
        fd_low = full_detail.lower()
        needs_personal_proof = any(
            p in fd_low
            for p in ("metlex pnl", "dated screenshots of your position", "strategy you used or created", "proof of your trade", "tx hash of your swap")
        )
        desc = (
            f"Open Crypto Bounty on Superteam Earn hosted by {sponsor}.\n"
            f"Region: {region or 'Global'} | Reward: {reward} | Deadline: {deadline or 'Open'} | Existing Submissions: {sub_count}.\n"
            f"Category: {it.get('type', 'bounty')} | Agent Access: {raw_access or 'standard'}.\n"
            + ("NOTE: Requires REAL personal trading/PnL proof screenshots.\n" if needs_personal_proof else "")
            + (f"\nRequirements/Details:\n{full_detail}" if full_detail else "")
        )
        fit = compute_skill_fit(title, [token, "crypto", "writing", "coding"], desc, skills)
        pay = detect_currency_network_and_payout(reward, title, desc, "superteam_bounty")
        win_score, comp_note = compute_winnability(fit, pay["chain_match"], sub_count, reward, "superteam_bounty", True)
        bounties.append(
            {
                "id": make_job_id("superteam", str(it.get("id") or slug)),
                "source": "superteam_bounty",
                "title": title,
                "company": sponsor,
                "url": url,
                "category": "Superteam Crypto Bounty",
                "tags": [token.lower(), "superteam", "crypto-bounty"],
                "budget_text": reward,
                "description": desc,
                "published_at": deadline,
                "fit_score": fit,
                "win_score": win_score,
                "competition_note": comp_note,
                "scam_risk": "low",
                "scam_notes": "",
                "agent_access": "HUMAN_ONLY" if needs_personal_proof else detect_agent_access("superteam_bounty", title, desc, raw_access),
                **pay,
            }
        )
    return bounties


async def _fetch_authorized_bug_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    bounties: list[dict[str, Any]] = []
    h1_res, bc_res = await asyncio.gather(
        _get_json_etag(client, "https://raw.githubusercontent.com/arkadiyt/bounty-targets-data/main/data/hackerone_data.json"),
        _get_json_etag(client, "https://raw.githubusercontent.com/arkadiyt/bounty-targets-data/main/data/bugcrowd_data.json"),
        return_exceptions=True,
    )

    if not isinstance(h1_res, BaseException) and h1_res[0] == 200 and isinstance(h1_res[1], list):
        paid = [p for p in h1_res[1] if isinstance(p, dict) and p.get("offers_bounties") and p.get("submission_state") == "open"]
        for prog in paid[:15]:
            name = (prog.get("name") or prog.get("handle") or "Program").strip()
            prog_url = prog.get("url") or f"https://hackerone.com/{prog.get('handle', '')}"
            eligible = [t for t in ((prog.get("targets") or {}).get("in_scope") or []) if t.get("eligible_for_bounty")]
            if not eligible:
                continue
            assets = "\n".join(f"- {t.get('asset_identifier', '')} ({t.get('asset_type', '')})" for t in eligible[:8])
            desc = f"Official Authorized HackerOne Paid Bug Bounty: {name}.\nIn-Scope Paid Assets ({len(eligible)}):\n{assets}"
            fit = compute_skill_fit(name, ["security", "web", "api"], desc, skills)
            pay = detect_currency_network_and_payout("USD Paid Bug Bounty", name, desc, "bug_bounty")
            win_score, comp_note = compute_winnability(fit, pay["chain_match"], 5, "USD Bug Bounty", "bug_bounty", True)
            bounties.append(
                {
                    "id": make_job_id("h1bounty", prog.get("handle") or prog_url),
                    "source": "bug_bounty",
                    "title": f"HackerOne Bug Bounty: {name} ({len(eligible)} targets)",
                    "company": "HackerOne Authorized",
                    "url": prog_url,
                    "category": "Authorized Bug Bounty",
                    "tags": ["hackerone", "bug-bounty"],
                    "budget_text": "USD Bug Bounty",
                    "description": desc,
                    "published_at": "",
                    "fit_score": fit,
                    "win_score": win_score,
                    "competition_note": comp_note,
                    "scam_risk": "low",
                    "scam_notes": "",
                    **pay,
                }
            )

    if not isinstance(bc_res, BaseException) and bc_res[0] == 200 and isinstance(bc_res[1], list):
        paid_bc = [p for p in bc_res[1] if isinstance(p, dict) and (p.get("max_payout") or 0) > 0]
        for prog in paid_bc[:12]:
            name = (prog.get("name") or "Bugcrowd Program").strip()
            prog_url = prog.get("url") or ""
            max_pay = prog.get("max_payout") or 0
            in_scope = (prog.get("targets") or {}).get("in_scope") or []
            assets = "\n".join(f"- {t.get('target', '')} ({t.get('type', '')})" for t in in_scope[:8])
            desc = f"Official Authorized Bugcrowd Paid Bug Bounty: {name} (Up to ${max_pay:,}).\nIn-Scope Assets:\n{assets}"
            fit = compute_skill_fit(name, ["security", "web", "api"], desc, skills)
            pay = detect_currency_network_and_payout(f"Up to ${max_pay:,} USD", name, desc, "bug_bounty")
            win_score, comp_note = compute_winnability(fit, pay["chain_match"], 5, f"${max_pay}", "bug_bounty", True)
            bounties.append(
                {
                    "id": make_job_id("bcbounty", prog_url or name),
                    "source": "bug_bounty",
                    "title": f"Bugcrowd Bug Bounty: {name}",
                    "company": "Bugcrowd Authorized",
                    "url": prog_url,
                    "category": "Authorized Bug Bounty",
                    "tags": ["bugcrowd", "bug-bounty"],
                    "budget_text": f"Up to ${max_pay:,} USD",
                    "description": desc,
                    "published_at": "",
                    "fit_score": fit,
                    "win_score": win_score,
                    "competition_note": comp_note,
                    "scam_risk": "low",
                    "scam_notes": "",
                    **pay,
                }
            )
    return bounties


async def _fetch_devpost_challenges(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    status_code, payload, _ = await _get_json_etag(
        client, "https://devpost.com/api/hackathons?status[]=open&challenge_type[]=online&per_page=15"
    )
    if status_code != 200 or not isinstance(payload, dict):
        return []
    bounties: list[dict[str, Any]] = []
    for hk in payload.get("hackathons", []):
        title = strip_html(hk.get("title") or "").strip()
        if not title:
            continue
        link = hk.get("url") or ""
        prize = strip_html(hk.get("prize_amount") or "Cash Prizes")
        dates = strip_html(hk.get("submission_period_dates") or "")
        themes = [t.get("name", "") for t in (hk.get("themes") or []) if t.get("name")]
        org = hk.get("organization_name") or "Devpost"
        desc = f"Online Cash Challenge by {org}. Prize Pool: {prize} | Window: {dates} | Themes: {', '.join(themes) or 'AI / Web'}."
        fit = compute_skill_fit(title, themes + ["challenge", "ai", "web"], desc, skills)
        pay = detect_currency_network_and_payout(prize, title, desc, "devpost_challenge")
        win_score, comp_note = compute_winnability(fit, pay["chain_match"], 4, prize, "devpost_challenge", True)
        bounties.append(
            {
                "id": make_job_id("devpost", str(hk.get("id") or link)),
                "source": "devpost_challenge",
                "title": title,
                "company": org,
                "url": link,
                "category": "Online Cash Challenge",
                "tags": (themes + ["devpost", "cash-prize"])[:8],
                "budget_text": f"Prize: {prize}",
                "description": desc,
                "published_at": dates,
                "fit_score": fit,
                "win_score": win_score,
                "competition_note": comp_note,
                "scam_risk": "low",
                "scam_notes": "",
                **pay,
            }
        )
    return bounties


async def _fetch_custom_rss(client: httpx.AsyncClient, name: str, url: str, skills: list[str]) -> list[dict[str, Any]]:
    from app.config import is_safe_public_http_url

    ok, err = is_safe_public_http_url(url, allow_loopback=False)
    if not ok:
        raise ValueError(f"Unsafe RSS feed URL blocked: {err}")
    resp = await client.get(url, follow_redirects=False)
    if resp.status_code in {301, 302, 303, 307, 308}:
        raise ValueError("RSS feed redirect blocked (supply final HTTPS URL).")
    resp.raise_for_status()
    raw_xml = resp.text[:2_000_000]
    if "<!doctype" in raw_xml.lower() or "<!entity" in raw_xml.lower():
        raise ValueError("Blocked XML containing DOCTYPE/ENTITY declaration.")
    root = ET.fromstring(raw_xml)
    items = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    out: list[dict[str, Any]] = []
    for item in items[:15]:
        title = (item.findtext("title") or item.findtext("{http://www.w3.org/2005/Atom}title") or "Bounty").strip()
        link = item.findtext("link") or ""
        if not link:
            le = item.find("{http://www.w3.org/2005/Atom}link")
            if le is not None:
                link = le.attrib.get("href", "")
        raw_desc = (
            item.findtext("description")
            or item.findtext("{http://www.w3.org/2005/Atom}summary")
            or item.findtext("{http://www.w3.org/2005/Atom}content")
            or ""
        )
        desc = strip_html(raw_desc)
        reward = _extract_reward(f"{title} {desc[:500]}", "See Bounty")
        scam_risk, scam_notes = quick_scam_check(title, desc)
        fit = compute_skill_fit(title, [name], desc, skills)
        pay = detect_currency_network_and_payout(reward, title, desc, f"rss:{name}")
        win_score, comp_note = compute_winnability(fit, pay["chain_match"], 1, reward, "rss", len(desc) > 100)
        out.append(
            {
                "id": make_job_id("rss", link or f"{name}:{title}"),
                "source": f"rss:{name}",
                "title": title,
                "company": name,
                "url": link.strip(),
                "category": "Custom Bounty Feed",
                "tags": ["rss", "bounty"],
                "budget_text": reward,
                "description": desc,
                "published_at": "",
                "fit_score": fit,
                "win_score": win_score,
                "competition_note": comp_note,
                "scam_risk": scam_risk,
                "scam_notes": scam_notes,
                **pay,
            }
        )
    return out


async def run_bounty_scan(sources: list[str] | None = None) -> dict[str, Any]:
    """Parallel Scout 3.0: runs ALL public bounty feeds concurrently with HTTP ETag caching."""
    started = time.perf_counter()
    cfg = get_runtime_config()
    skills = cfg["user_skills"]
    selected = set(
        sources
        or ["github_bounty", "superteam_bounty", "bug_bounty", "devpost_challenge", "obscura_bounties", "rss"]
    )

    fetched_total = 0
    newly_added = 0
    new_ids: list[str] = []
    source_stats: dict[str, Any] = {}

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(connect=6.0, read=10.0, write=6.0, pool=6.0),
        follow_redirects=True,
        headers={"User-Agent": "EarnBountyScout/3.0 (Public Bounty Reader)"},
    ) as client:
        tasks: list[tuple[str, Any]] = []
        if "github_bounty" in selected:
            tasks.append(("github_bounty", _fetch_github_bounties(client, skills)))
        if "superteam_bounty" in selected:
            tasks.append(("superteam_bounty", _fetch_superteam_bounties(client, skills)))
        if "bug_bounty" in selected:
            tasks.append(("bug_bounty", _fetch_authorized_bug_bounties(client, skills)))
        if "devpost_challenge" in selected:
            tasks.append(("devpost_challenge", _fetch_devpost_challenges(client, skills)))
        if "obscura_bounties" in selected:
            from app.browser_scout import fetch_obscura_bounties

            tasks.append(("obscura_bounties", fetch_obscura_bounties(skills)))
        if "rss" in selected:
            for feed in list_custom_feeds():
                if feed.get("enabled"):
                    tasks.append((f"rss:{feed['name']}", _fetch_custom_rss(client, feed["name"], feed["url"], skills)))

        results = await asyncio.gather(*(coro for _, coro in tasks), return_exceptions=True)

        for (name, _), outcome in zip(tasks, results):
            if isinstance(outcome, BaseException):
                source_stats[name] = {"fetched": 0, "added": 0, "ok": False, "error": str(outcome)[:140]}
                continue
            items = outcome
            added_here = 0
            for bounty in items:
                # Strict Crypto & INR only: skip USD-only listings (user has no USD payout rail)
                if bounty.get("chain_match") not in {"matched", "check"} or str(bounty.get("currency") or "").upper() == "USD":
                    continue
                if upsert_discovered_job(bounty):
                    added_here += 1
                    new_ids.append(bounty["id"])
            fetched_total += len(items)
            newly_added += added_here
            source_stats[name] = {"fetched": len(items), "added": added_here, "ok": True}

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    log_event(
        f"Parallel Scout 3.0 completed in {elapsed_ms}ms: {fetched_total} live bounties checked, {newly_added} new.",
        level="success" if newly_added else "info",
        source="scout",
    )
    return {
        "fetched_total": fetched_total,
        "newly_added": newly_added,
        "new_ids": new_ids,
        "elapsed_ms": elapsed_ms,
        "sources": source_stats,
    }
