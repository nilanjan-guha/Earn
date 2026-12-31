from __future__ import annotations

import asyncio
import hashlib
import html
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.config import get_runtime_config
from app.db import list_custom_feeds, log_event, upsert_discovered_job
from app.prices import estimate_bounty_inr, fetch_live_inr_rates

HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
REWARD_RE = re.compile(
    r"(\$\s?[\d,]+(?:\.\d{1,2})?(?:\s?(?:USD|USDC|USDT|USDG))?|₹\s?[\d,]+(?:\.\d{1,2})?|\d+(?:,\d+)*(?:\.\d+)?\s?(?:USD|USDC|USDT|USDG|ETH|BTC|SOL|INR))",
    re.IGNORECASE,
)

TRAP_REPO_TOKENS = (
    "wholetroutmedia",
    "ies-boilerroom",
    "quarantine",
    "conformance-relay",
    "honeypot",
    "bounty-plaza",
    "floky-board",
    "bounty-board",
    "bx1-dev",
    "relayhop",
    "claudeearnself",
    "bountyscout",
    "bounty-scout",
    "bounty-bot",
    "alfrexo95",
    "floky-board",
    "directcode2",
    "selfhosted-bounty",
    "bot-trap",
    "agent-trap",
    "prompt-injection",
    "zcode-pr",
    "payout-skip-index",
    "agenticgigs",
    "chatmcp/mcpso",
    "cmd_and_ctrl",
    "flop-evidence-scout",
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
    "fresh issue inbox",
    "submit your mcp",
    "bot roll-up queue",
    "source watch:",
    "invite code",
    "backlog: what is not finished",
    "lane=agent rows",
    "correction request:",
    "payout record",
    "missing payout",
    "did not receive payout",
    "not yet received",
    "grant payout record",
    "what's the status",
    "whats the status",
    "safe-harbor clarification",
    "bounty scope",
    "bounty program is",
    "opire lane",
    "grade c)",
    "grade b)",
    "grade a)",
    "bounties paid",
    "实战",
    "教程",
    "扫荡",
    "简报",
    "how to earn",
    "register for",
    "hackathon",
    "giveaway",
    "we are hiring",
    "hiring:",
    "looking for developer",
)
GIANT_UNMERGEABLE_MONOREPOS = (
    "react/react",
    "facebook/react",
    "microg/gmscore",
    "azerothcore/",
    "chromium/",
    "llvm/",
    "kubernetes/",
    "godotengine/",
    "torvalds/linux",
)
MANUAL_REGISTRATION_PATTERNS = (
    "fill out this form",
    "register on ",
    "registration required",
    "docs.google.com/forms",
    "forms.gle/",
    "typeform.com/",
    "lu.ma/",
    "unstop.com/",
    "devfolio.co/",
    "dorahacks.io/",
)


def is_giant_monorepo(repo_slug: str) -> bool:
    rl = (repo_slug or "").strip().lower()
    return any(g in rl for g in GIANT_UNMERGEABLE_MONOREPOS)


def requires_manual_registration(title: str, body: str) -> bool:
    blob = f"{title}\n{body[:1500]}".lower()
    return any(p in blob for p in MANUAL_REGISTRATION_PATTERNS)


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
    if source in {"superteam_bounty", "superteam_grant"} and not supported_hit:
        unsupported_hit = "Solana"

    if re.search(r"\busdg\b", blob):
        sol_usdc = extra.get(("USDC", "Solana")) or extra.get(("SOL", "Solana"))
        if sol_usdc:
            return {
                "currency": "USDG",
                "network": "Solana",
                "chain_match": "matched",
                "payout_instructions": f"SOLANA WALLET READY (USDG on Solana): {sol_usdc} (Verify CoinDCX/Solana USDG support or swap to USDC on Solana).",
            }
        return {
            "currency": "USDG",
            "network": "Solana",
            "chain_match": "check",
            "payout_instructions": "VERIFY SOLANA WALLET (USDG on Solana): Receive to Solana address, swap USDG -> USDC/SOL if needed for CoinDCX INR.",
        }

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

    if re.search(r"\beth\b|\bethereum\b", header_blob) and ("bounty" in header_blob or "reward" in header_blob or "prize" in header_blob or source == "poidh_bounty"):
        if unsupported_hit and not supported_hit:
            own_l2 = extra.get(("USDC", unsupported_hit)) or extra.get(("USDT", unsupported_hit))
            if own_l2 and unsupported_hit in {"Base", "Arbitrum"}:
                return {
                    "currency": "ETH",
                    "network": unsupported_hit,
                    "chain_match": "matched",
                    "payout_instructions": f"RABBY/L2 WALLET MATCHED (ETH on {unsupported_hit}): {own_l2}. Ready to claim!",
                }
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

    if source in {"bountyhub_bounty", "algora_bounty", "opire_bounty"} or (
        source == "github_bounty"
        and any(k in blob for k in ("bountyhub.dev", "algora.io", "opire.dev", "polar.sh", "issuehunt.io", "stripe", "paypal"))
    ) or (source == "github_bounty" and re.search(r"\$\s*\d+", header_blob)):
        rail = (cfg.get("usd_payout_rail") or "stripe_connect").strip()
        rail_label = "PayPal India → Bank INR" if rail == "paypal_india" else "Stripe Connect → Indian Bank INR"
        return {
            "currency": "USD",
            "network": rail_label,
            "chain_match": "usd_inr_rail",
            "payout_instructions": (
                f"USD → INR AUTO-SETTLEMENT ({rail_label}): Balance stays safely in BountyHub/platform escrow until you "
                "connect your Indian bank via Stripe Connect / PayPal India — auto-converts USD → INR directly to your bank (no USD account needed)."
            ),
        }

    return {
        "currency": "USD",
        "network": "USD Platform Rail",
        "chain_match": "usd_only",
        "payout_instructions": "USD Bounty: Connect Stripe Connect or PayPal India (auto-converts USD → INR to Indian bank), or ask sponsor for USDC to CoinDCX.",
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
    elif chain_match == "usd_inr_rail":
        score += 20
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
    if 10 <= amt <= 500:
        # High-win sweet spot: real $10-$500 code bounties merge fast with fewer competitors!
        score += 14
    elif 500 < amt <= 1500:
        score += 8
    elif amt > 5000:
        score -= 8

    if has_clear_spec:
        score += 5
    if source in {"bountyhub_bounty", "algora_bounty", "opire_bounty", "github_bounty"}:
        # Auto-submittable end-to-end GitHub code bounties ALWAYS outrank manual portal events!
        score += 14 if amt > 0 else 6
    elif source == "superteam_grant":
        score -= 8

    return max(10, min(99, score)), comp_note


_gh_scan_cycle: int = 0


async def _fetch_github_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    global _gh_scan_cycle
    from app.config import get_github_auth_header
    from app.db import get_autopilot_setting, set_autopilot_setting

    if _gh_scan_cycle == 0:
        try:
            _gh_scan_cycle = int(get_autopilot_setting("gh_scan_cycle", "0") or 0)
        except (TypeError, ValueError):
            _gh_scan_cycle = 0

    gh_headers: dict[str, str] = {"Accept": "application/vnd.github+json", **get_github_auth_header()}

    # Core high-ROI ZERO-COMPETITION code-PR queries (excludes `Bounty Proposal` noise right at GitHub API level!)
    core_queries = [
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:bounty USDC -"bounty proposal"', "created", 20),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "bounty" "merge" "usdc" -"bounty proposal"', "created", 20),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:bounty language:typescript -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:bounty language:python -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked "opire.dev" in:body', "updated", 15),
    ]
    rotating_queries = [
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "usdc" "pull request" "bounty" -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "bounty" "stripe" "pr" -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "bounty" "merge" "sol" -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:"bounty-open"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:"💰 bounty" -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:bounty label:bug -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:bounty label:"good first issue" -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "bounty" "usdc" in:title -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "bounty" "usd" in:title -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "reward" "usdc" in:body -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "paid bounty" in:body -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:bounty language:go -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:bounty language:rust -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:bounty language:javascript -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee label:bounty language:solidity -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "SOL" bounty -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked "INR" bounty -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked "issuehunt.io" in:body', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee USDT bounty -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee Base USDC bounty -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee Arbitrum USDC bounty -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee Polygon USDC bounty -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "ETH" bounty -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee "BTC" bounty -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked "UPI" bounty -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee escrowed USDC -"bounty proposal"', "created", 15),
        ('is:issue is:open is:unlocked "bountyhub.dev" in:body', "updated", 15),
        ('is:issue is:open is:unlocked "polar.sh" in:body bounty -"bounty proposal"', "updated", 15),
        ('is:issue is:open is:unlocked comments:0..4 no:assignee Solana bounty -"bounty proposal"', "created", 15),
    ]
    gh_page = (_gh_scan_cycle % 3) + 1
    rot_start = (_gh_scan_cycle * 4) % len(rotating_queries)
    _gh_scan_cycle += 1
    try:
        set_autopilot_setting("gh_scan_cycle", str(_gh_scan_cycle))
    except Exception:
        pass
    picked_rot = [rotating_queries[(rot_start + i) % len(rotating_queries)] for i in range(4)]
    queries = core_queries + picked_rot

    urls = [
        f"https://api.github.com/search/issues?q={quote_plus(q)}&sort={sort_by}&order=desc&per_page={pp}&page={gh_page}"
        for q, sort_by, pp in queries
    ]
    # Stagger into mini-batches of 3 with brief pacing to avoid GitHub secondary abuse rate limits
    responses: list[Any] = []
    for i in range(0, len(urls), 3):
        batch = urls[i : i + 3]
        batch_res = await asyncio.gather(*[_get_json_etag(client, u, gh_headers) for u in batch], return_exceptions=True)
        responses.extend(batch_res)
        if i + 3 < len(urls):
            await asyncio.sleep(0.45)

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
            if requires_manual_registration(title, body):
                continue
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
            if comments_cnt >= 12:
                continue
            assignees = [a.get("login", "") for a in (item.get("assignees") or []) if a.get("login")]
            if assignees:
                continue
            pub_ts = item.get("created_at") or item.get("updated_at") or ""
            win_score, comp_note = compute_winnability(
                fit, pay["chain_match"], comments_cnt, reward, "github_bounty", len(body) > 180, pub_ts
            )
            if is_giant_monorepo(repo_name):
                win_score = max(15, win_score - 45)
                comp_note = f"Giant monorepo (low fast-merge odds) · {comp_note}"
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


BOUNTYHUB_NSFW_BLOCK = ("splurt", "vore", "genital", "lewd", "nsfw", "porn", "hentai", "erotic")
FAST_WIN_LANGS = {"typescript", "javascript", "python", "go", "rust", "solidity"}


async def _fetch_bountyhub_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """
    Official BountyHub Live REST API (https://api.bountyhub.dev/api/bounties).
    Fetches real Stripe-escrowed open GitHub bounties, skips NSFW/solved/claimed/frozen items,
    and boosts fast-win TypeScript/Python/JS/Go bounties!
    """
    bounties: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for pg in range(1, 6):
        status_code, payload, _ = await _get_json_etag(
            client, f"https://api.bountyhub.dev/api/bounties?page={pg}&limit=50"
        )
        if status_code != 200 or not isinstance(payload, dict):
            break
        items = payload.get("data") or []
        for it in items:
            if not isinstance(it, dict):
                continue
            if str(it.get("issueState") or "").lower() != "open":
                continue
            if it.get("solved") or it.get("claimed") or it.get("retracted") or it.get("isFrozen"):
                continue
            html_url = str(it.get("htmlURL") or "").strip()
            title = str(it.get("title") or "").strip()
            repo_slug = str(it.get("repositoryFullName") or "").strip()
            if not html_url or not title or html_url in seen_urls:
                continue
            nsfw_blob = f"{title} {repo_slug}".lower()
            if any(w in nsfw_blob for w in BOUNTYHUB_NSFW_BLOCK):
                continue
            if any(p in title.lower() for p in NOISE_TITLE_PATTERNS):
                continue
            if detect_trap_or_injection(repo_slug, title, str(it.get("body") or "")):
                continue
            try:
                usd_amt = float(it.get("totalAmount") or it.get("amount") or 0)
            except (TypeError, ValueError):
                usd_amt = 0.0
            if usd_amt <= 0:
                continue
            seen_urls.add(html_url)

            bh_id = str(it.get("id") or "").strip()
            bh_claim_url = f"https://www.bountyhub.dev/en/bounty/view/{bh_id}" if bh_id else "https://www.bountyhub.dev/en/bounties"
            lang = str(it.get("language") or "").strip()
            raw_body = strip_html(str(it.get("body") or "") + "\n" + str(it.get("additionalDescription") or ""), 2400)
            reward_str = f"${usd_amt:g} USD"
            desc = (
                f"Stripe-Escrowed BountyHub GitHub Bounty on {repo_slug} (Language: {lang or 'Multi'}).\n"
                f"Escrowed Reward: ${usd_amt:,.2f} USD (auto-converts to INR via Stripe Connect to Indian bank).\n"
                f"Claim Portal: {bh_claim_url}\n\n{raw_body}"
            )
            fit = compute_skill_fit(title, [lang.lower(), "bountyhub", "github", "escrowed"] if lang else ["bountyhub", "github"], desc, skills)
            pay = detect_currency_network_and_payout(reward_str, title, desc, "bountyhub_bounty")
            win_score, comp_note = compute_winnability(fit, pay["chain_match"], 0 if not it.get("assignee") else 4, reward_str, "bountyhub_bounty", len(raw_body) > 100, str(it.get("createdAt") or ""))
            # Fast-win language adjustment: boost TS/JS/Py/Go/Rust, strongly demote giant unmergeable monorepos
            if is_giant_monorepo(repo_slug):
                win_score = max(15, win_score - 45)
                comp_note = f"Giant monorepo (low fast-merge odds) · {comp_note}"
            elif lang.lower() in FAST_WIN_LANGS and 10 <= usd_amt <= 500:
                win_score = min(99, win_score + 10)
            elif lang.lower() in {"c++", "c", "java", "dm"} or usd_amt > 2000:
                win_score = max(25, win_score - 15)
            bounties.append(
                {
                    "id": make_job_id("ghbounty", html_url),
                    "source": "bountyhub_bounty",
                    "title": title,
                    "company": repo_slug or "BountyHub Repo",
                    "url": html_url,
                    "category": f"BountyHub Escrowed ({lang or 'Code'})",
                    "tags": ([lang.lower()] if lang else []) + ["bountyhub", "escrowed", "usd-to-inr"],
                    "budget_text": reward_str,
                    "description": desc,
                    "published_at": str(it.get("createdAt") or ""),
                    "fit_score": fit,
                    "win_score": win_score,
                    "competition_note": f"BountyHub Escrowed ({lang or 'Code'}) · {comp_note}",
                    "scam_risk": "low",
                    "scam_notes": "",
                    "agent_access": detect_agent_access("github_bounty", title, desc),
                    "legit_status": "LEGIT_ESCROWED",
                    "legit_reason": f"Escrowed on BountyHub (${usd_amt:,.2f} USD → INR via Stripe Connect).",
                    "action_url": bh_claim_url,
                    **pay,
                }
            )
        if not payload.get("hasNextPage"):
            break
    return bounties


ALGORA_USD_LABEL_RE = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*(k)?", re.IGNORECASE)


async def _fetch_algora_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """
    Dedicated Algora Escrowed GitHub Bounty Scanner:
    Queries live open GitHub issues carrying Algora's `💎 Bounty` badge or `algora.io` `/attempt` marker.
    Claims work 100% natively on GitHub via `/attempt #<num>` + `/claim #<num>` in PR body!
    """
    from app.config import get_github_auth_header

    gh_headers: dict[str, str] = {"Accept": "application/vnd.github+json", **get_github_auth_header()}
    queries = [
        ('is:issue is:open is:unlocked label:"💎 Bounty" comments:0..8 no:assignee', "updated"),
        ('is:issue is:open is:unlocked "algora.io" comments:0..6 no:assignee', "updated"),
        ('is:issue is:open is:unlocked "algora.io" "/attempt" no:assignee', "created"),
    ]
    bounties: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for idx, (q, sort_by) in enumerate(queries):
        if idx > 0:
            await asyncio.sleep(0.45)
        u = f"https://api.github.com/search/issues?q={quote_plus(q)}&sort={sort_by}&order=desc&per_page=20"
        status_code, payload, _ = await _get_json_etag(client, u, gh_headers)
        if status_code != 200 or not isinstance(payload, dict):
            continue
        for item in payload.get("items") or []:
            if not isinstance(item, dict) or item.get("pull_request"):
                continue
            html_url = str(item.get("html_url") or "").strip()
            title = str(item.get("title") or "").strip()
            if not html_url or not title or html_url in seen_urls:
                continue
            if item.get("assignees"):
                continue
            labels = [str(lb.get("name") or "") for lb in (item.get("labels") or []) if isinstance(lb, dict)]
            if any("rewarded" in lb.lower() or "claimed" in lb.lower() or "completed" in lb.lower() for lb in labels):
                continue
            repo_url = str(item.get("repository_url") or "")
            repo_slug = "/".join(repo_url.rstrip("/").split("/")[-2:]) if repo_url else "Algora Repo"
            raw_body = strip_html(str(item.get("body") or ""), 2400)
            if detect_trap_or_injection(repo_slug, title, raw_body):
                continue
            if any(p in title.lower() for p in NOISE_TITLE_PATTERNS):
                continue
            if any(w in f"{title} {repo_slug}".lower() for w in BOUNTYHUB_NSFW_BLOCK):
                continue

            # Extract USD reward from labels (e.g. "$50", "$100"), then title, then body
            usd_amt = 0.0
            for source_txt in [*labels, title, raw_body[:600]]:
                m = ALGORA_USD_LABEL_RE.search(source_txt or "")
                if m:
                    try:
                        val = float(m.group(1).replace(",", ""))
                        if m.group(2):
                            val *= 1000.0
                        if val >= 10:
                            usd_amt = val
                            break
                    except ValueError:
                        pass
            if usd_amt <= 0:
                continue

            seen_urls.add(html_url)
            comments = int(item.get("comments") or 0)
            if comments >= 20:
                continue
            reward_str = f"${usd_amt:g} USD"
            desc = (
                f"Algora Escrowed GitHub Bounty on {repo_slug}.\n"
                f"Escrowed Reward: ${usd_amt:,.2f} USD (auto-claims via `/claim #{item.get('number')}` in PR body; "
                f"payout settles via Algora / Stripe to Indian bank).\n\n{raw_body}"
            )
            fit = compute_skill_fit(title, [lb.lower() for lb in labels[:4]] + ["algora", "github", "escrowed"], desc, skills)
            pay = detect_currency_network_and_payout(reward_str, title, desc, "algora_bounty")
            win_score, comp_note = compute_winnability(
                fit, pay["chain_match"], comments, reward_str, "algora_bounty", len(raw_body) > 100, str(item.get("created_at") or "")
            )
            if 25 <= usd_amt <= 1000:
                win_score = min(99, win_score + 8)
            bounties.append(
                {
                    "id": make_job_id("ghbounty", html_url),
                    "source": "algora_bounty",
                    "title": title,
                    "company": repo_slug,
                    "url": html_url,
                    "category": "Algora Escrowed Bounty",
                    "tags": [lb.lower() for lb in labels[:3] if lb] + ["algora", "escrowed", "usd-to-inr"],
                    "budget_text": reward_str,
                    "description": desc,
                    "published_at": str(item.get("created_at") or ""),
                    "fit_score": fit,
                    "win_score": win_score,
                    "competition_note": f"Algora Escrowed · {comp_note}",
                    "scam_risk": "low",
                    "scam_notes": "",
                    "agent_access": detect_agent_access("github_bounty", title, desc),
                    "legit_status": "LEGIT_ESCROWED",
                    "legit_reason": f"Escrowed on Algora (${usd_amt:,.2f} USD — claims automatically via `/claim` in PR).",
                    "action_url": "https://console.algora.io/bounties",
                    **pay,
                }
            )
    return bounties


async def _fetch_opire_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """Direct public JSON API from Opire (https://api.opire.dev/rewards) for escrowed GitHub bounties."""
    status_code, items, _ = await _get_json_etag(client, "https://api.opire.dev/rewards")
    if status_code != 200 or not isinstance(items, list):
        return []

    bounties: list[dict[str, Any]] = []
    for it in items[:120]:
        if not isinstance(it, dict):
            continue
        url = str(it.get("url") or "").strip()
        title = str(it.get("title") or "").strip()
        if not url or not title:
            continue
        proj = it.get("project") or {}
        proj_url = str(proj.get("url") or "")
        repo_slug = "/".join(proj_url.rstrip("/").split("/")[-2:]) if "github.com/" in proj_url else "Opire Repo"
        if detect_trap_or_injection(repo_slug, title, ""):
            continue

        price = it.get("pendingPrice") or {}
        raw_val = float(price.get("value") or 0)
        unit = str(price.get("unit") or "USD_CENT").upper()
        usd_amt = round(raw_val / 100.0, 2) if "CENT" in unit else raw_val
        if usd_amt <= 0:
            continue

        langs = [str(x) for x in (it.get("programmingLanguages") or []) if x]
        claimers = len(it.get("claimerUsers") or [])
        trying = len(it.get("tryingUsers") or [])
        comp = max(claimers, trying)
        created_ms = it.get("createdAt")
        pub_ts = ""
        if isinstance(created_ms, (int, float)) and created_ms > 1_000_000_000:
            ts_sec = created_ms / 1000.0 if created_ms > 1e11 else created_ms
            try:
                pub_ts = datetime.fromtimestamp(ts_sec, tz=timezone.utc).isoformat(timespec="seconds")
            except Exception:
                pub_ts = ""

        # Detect crypto-native vs general Opire escrowed GitHub bounty
        blob = f"{title} {repo_slug} {' '.join(langs)}".lower()
        is_crypto_hint = any(k in blob for k in ("usdc", "usdt", "sol", "eth", "btc", "x402", "solana", "web3", "crypto", "wallet", "defi", "chain", "erc", "evm"))
        reward_str = f"{usd_amt:g} USDC" if is_crypto_hint else f"${usd_amt:g} USDC/Opire"
        desc = (
            f"Escrowed Opire GitHub Bounty on {repo_slug}.\n"
            f"Escrowed Reward: ${usd_amt:,.2f} (via Opire.dev) | Languages: {', '.join(langs) or 'Open'} | "
            f"Claimers: {claimers}, Trying: {trying}.\n"
            f"Issue URL: {url}\n"
            "Comment `/try` on GitHub to signal work and reference `Closes #<issue>` in your PR."
        )
        fit = compute_skill_fit(title, langs + ["opire", "github", "bounty"], desc, skills)
        pay = detect_currency_network_and_payout(reward_str, title, desc, "opire_bounty")
        if pay["chain_match"] == "usd_only":
            pay = {
                "currency": "USDC",
                "network": "Verify Opire / Crypto Payout",
                "chain_match": "check",
                "payout_instructions": "Escrowed on Opire.dev — verify crypto/USDC or payout rail on issue before heavy work.",
            }
        win_score, comp_note = compute_winnability(fit, pay["chain_match"], comp, reward_str, "github_bounty", True, pub_ts)
        bounties.append(
            {
                "id": make_job_id("ghbounty", url),
                "source": "opire_bounty",
                "title": title,
                "company": repo_slug,
                "url": url,
                "category": "Opire Escrowed GitHub Bounty",
                "tags": (langs + ["opire", "escrowed", "github"])[:8],
                "budget_text": reward_str,
                "description": desc,
                "published_at": pub_ts,
                "fit_score": fit,
                "win_score": win_score,
                "competition_note": comp_note,
                "scam_risk": "low",
                "scam_notes": "",
                "agent_access": detect_agent_access("github_bounty", title, desc),
                **pay,
            }
        )
    return bounties


DISALLOWED_GRANT_REGION_WORDS = (
    "touching grass", "vietnam", "uk", "united kingdom", "germany", "france", "spain", "italy",
    "nigeria", "kenya", "brazil", "mexico", "turkey", "japan", "korea", "poland", "balkans",
    "indonesia", "malaysia", "philippines", "canada", "africa", "latam", "europe", "uae", "dubai",
    "singapore", "australia", "kazakhstan", "thailand", "usa", "united states", "pakistan",
    "bangladesh", "nepal", "argentina", "colombia", "peru", "chile", "israel", "ireland",
    "netherlands", "switzerland", "sweden", "austria", "belgium", "portugal", "greece",
    "romania", "czech", "taiwan", "hong kong", "new zealand", "south africa", "egypt", "ghana",
    "uganda", "ethiopia", "morocco", "ukraine", "russia", "china", "mexico", "venezuela",
)


async def _fetch_superteam_grants(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """Fetch open Global & India developer/builder crypto grants from Superteam Earn (blocks non-India country chapters & IRL funds)."""
    status_code, items, _ = await _get_json_etag(client, "https://earn.superteam.fun/api/grants/?take=50")
    if status_code != 200 or not isinstance(items, list):
        return []

    bounties: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        slug = str(it.get("slug") or "").strip()
        if not title or not slug:
            continue
        sponsor = str(((it.get("sponsor") or {}).get("name")) or "Superteam Sponsor").strip()
        region_blob = f"{title} {sponsor} {slug}".lower()
        is_india = "india" in region_blob
        # Reject ALL local IRL funds and non-India regional Superteam chapters
        if "touching grass" in region_blob:
            continue
        if not is_india and any(re.search(rf"\b{re.escape(w)}\b", region_blob) for w in DISALLOWED_GRANT_REGION_WORDS):
            continue
        if not is_india and sponsor.lower().startswith("superteam ") and sponsor.lower() not in {"superteam", "superteam global", "superteam earn", "superteam foundation"}:
            continue
        max_rew = float(it.get("maxReward") or it.get("minReward") or 0)
        if max_rew <= 0:
            continue
        token = str(it.get("token") or "USDC").upper().strip()
        reward = f"{max_rew:g} {token}"
        apps = int(it.get("totalApplications") or 0)
        url = f"https://earn.superteam.fun/grants/{slug}/"
        desc = (
            f"Open Crypto Micro-Grant on Superteam Earn hosted by {sponsor}.\n"
            f"Reward: up to {reward} | Applications: {apps} | Verified Sponsor: {bool((it.get('sponsor') or {}).get('isVerified'))}.\n"
            "Submit a concise technical build proposal + working prototype/repo on Superteam Earn to receive Solana crypto payout."
        )
        fit = compute_skill_fit(title, [token.lower(), "grant", "solana", "ai", "crypto"], desc, skills)
        pay = detect_currency_network_and_payout(reward, title, desc, "superteam_grant")
        win_score, comp_note = compute_winnability(fit, pay["chain_match"], min(apps, 8), reward, "superteam_grant", True)
        bounties.append(
            {
                "id": make_job_id("stgrant", slug),
                "source": "superteam_grant",
                "title": f"[Grant] {title}",
                "company": sponsor,
                "url": url,
                "category": "Superteam Crypto Grant",
                "tags": [token.lower(), "superteam", "grant", "india" if is_india else "global"],
                "budget_text": reward,
                "description": desc,
                "published_at": "",
                "fit_score": fit,
                "win_score": win_score,
                "competition_note": comp_note,
                "scam_risk": "low",
                "scam_notes": "",
                "agent_access": "AGENT_ALLOWED" if "agent" in title.lower() else "CHECK_RULES",
                **pay,
            }
        )
    return bounties


UNSTOP_TECH_KEYWORDS = (
    "hack", "code", "coding", "dev", "tech", "ai", "ml", "cyber", "ctf", "security",
    "software", "web", "app", "data", "cloud", "blockchain", "web3", "python", "java",
    "algo", "dsa", "bug", "audit", "build", "innovat", "iot", "robot", "quant", "fintech",
    "agent", "llm", "open source", "api", "full stack", "backend", "frontend",
)
UNSTOP_NON_TECH_BLOCK = (
    "bhagavad gita", "gita gauntlet", "mela quiz", "pawstar", "photography", "lens of change",
    "fashion", "dance", "singing", "poetry", "reel making", "meme", "cricket", "football",
    "esports", "bgmi", "valorant", "free fire", "painting", "sketch", "poster making",
    "debate", "mun ", "model united nations", "bollywood", "trivia", "treasure hunt",
)


async def _fetch_unstop_inr_challenges(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """
    Fetch real, live ONLINE Indian INR cash-prize TECH hackathons & coding competitions from Unstop's public API.
    Strictly filters for online-only tech/coding/AI/security events with verified INR cash prizes >= ₹1,000.
    """
    urls = [
        f"https://unstop.com/api/public/opportunity/search-result?opportunity={opp}&per_page=25&oppstatus=open&region=online&page={pg}"
        for opp in ("hackathons", "competitions")
        for pg in (1, 2)
    ]
    responses = await asyncio.gather(*[_get_json_etag(client, u) for u in urls], return_exceptions=True)

    seen_ids: set[str] = set()
    bounties: list[dict[str, Any]] = []
    for res in responses:
        if isinstance(res, BaseException) or res[0] != 200 or not isinstance(res[1], dict):
            continue
        items = ((res[1].get("data") or {}).get("data")) or []
        for it in items:
            if not isinstance(it, dict):
                continue
            oid = str(it.get("id") or "")
            if not oid or oid in seen_ids:
                continue
            if str(it.get("region") or "").lower() != "online":
                continue
            prizes = it.get("prizes") or []
            cash_inr = 0.0
            prize_lines: list[str] = []
            for p in prizes:
                if not isinstance(p, dict):
                    continue
                if str(p.get("currencyCode") or "").upper() != "INR":
                    continue
                if str(p.get("prize_type") or "").lower() not in {"cash", ""}:
                    continue
                try:
                    c_amt = float(p.get("cash") or 0)
                except (TypeError, ValueError):
                    c_amt = 0.0
                if c_amt > 0:
                    cash_inr += c_amt
                    prize_lines.append(f"{p.get('rank') or 'Prize'}: ₹{int(c_amt):,}")
            if cash_inr < 1000:
                continue
            title = strip_html(str(it.get("title") or "")).strip()
            pub_path = str(it.get("public_url") or "").lstrip("/")
            if not title or not pub_path:
                continue
            subtype = str(it.get("subtype") or "").lower()
            opp_type = str(it.get("type") or "").lower()
            tech_blob = f"{title} {pub_path} {subtype} {opp_type}".lower()
            if any(b in tech_blob for b in UNSTOP_NON_TECH_BLOCK):
                continue
            if opp_type != "hackathons" and not any(k in tech_blob for k in UNSTOP_TECH_KEYWORDS):
                continue
            seen_ids.add(oid)
            url = f"https://unstop.com/{pub_path}"
            org = str(((it.get("organisation") or {}).get("name")) or "Unstop India").strip()
            elig_tags = [str(f.get("name") or "") for f in (it.get("filters") or []) if isinstance(f, dict) and f.get("name")]
            deadline = str(it.get("end_date") or "")[:10]
            reward_str = f"₹{int(cash_inr):,} INR"
            desc = (
                f"Verified Online India INR Cash Challenge on Unstop by {org}.\n"
                f"Total Cash Prize Pool: {reward_str} | Deadline: {deadline or 'Open'} | Mode: 100% Online.\n"
                f"Eligibility: {', '.join(elig_tags[:5]) or 'Open'} | Prizes: {' · '.join(prize_lines[:4])}.\n"
                "Direct INR bank/UPI settlement upon winning."
            )
            fit = compute_skill_fit(title, ["india", "inr", "coding", "hackathon", "ai", "web"] + elig_tags, desc, skills)
            pay = detect_currency_network_and_payout(reward_str, title, desc, "unstop_inr")
            win_score, comp_note = compute_winnability(fit, "matched", 3, reward_str, "unstop_inr", True)
            bounties.append(
                {
                    "id": make_job_id("unstop", oid),
                    "source": "unstop_inr",
                    "title": title,
                    "company": org,
                    "url": url,
                    "category": "Unstop Online INR Cash Challenge",
                    "tags": ["inr", "india", "online", "unstop"] + [t.lower()[:20] for t in elig_tags[:3]],
                    "budget_text": reward_str,
                    "description": desc,
                    "published_at": deadline,
                    "fit_score": fit,
                    "win_score": win_score,
                    "competition_note": f"Online INR Cash ({len(prize_lines)} prize tiers, ends {deadline or 'soon'})",
                    "scam_risk": "low",
                    "scam_notes": "",
                    "agent_access": "CHECK_RULES",
                    "estimated_inr": round(cash_inr, 2),
                    **pay,
                }
            )
    return bounties


POIDH_CHAIN_MAP = {
    8453: ("base", "Base", "ETH"),
    42161: ("arbitrum", "Arbitrum", "ETH"),
}


async def _fetch_poidh_onchain_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """
    Fetch live on-chain smart-contract escrowed ETH bounties from POIDH (https://poidh.xyz) on Base & Arbitrum.
    Filters out tiny (<$15) or canceled listings so only real worthwhile on-chain bounties enter the queue.
    """
    from urllib.parse import quote as _quote
    import json as _json

    inp = _quote(_json.dumps({"json": {"status": "open", "limit": 35}}))
    url_api = f"https://poidh.xyz/api/trpc/bounties.fetchAll?input={inp}"
    status_code, payload, _ = await _get_json_etag(client, url_api)
    if status_code != 200 or not isinstance(payload, dict):
        return []

    items = (((payload.get("result") or {}).get("data") or {}).get("json") or {}).get("items") or []
    cfg = get_runtime_config()
    extra = cfg.get("extra_addresses") or {}
    evm_default = cfg["coindcx_eth_erc20"] or cfg["coindcx_usdc_erc20"] or cfg["coindcx_usdc_bsc"]

    bounties: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if not it.get("inProgress") or it.get("isCanceled"):
            continue
        chain_id = int(it.get("chainId") or 0)
        if chain_id not in POIDH_CHAIN_MAP:
            continue
        usd_est = float(it.get("amountSort") or 0.0)
        if usd_est < 15.0:
            continue
        try:
            eth_amt = round(int(str(it.get("amount") or "0")) / 1e18, 5)
        except ValueError:
            continue
        if eth_amt <= 0:
            continue

        slug_chain, net_label, sym = POIDH_CHAIN_MAP[chain_id]
        onchain_id = it.get("onChainId") or it.get("id")
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        raw_desc = strip_html(str(it.get("description") or ""), 2000)
        url = f"https://poidh.xyz/{slug_chain}/bounty/{onchain_id}"
        reward_str = f"{eth_amt:g} {sym}"
        addr = extra.get(("USDC", net_label)) or evm_default
        desc = (
            f"On-Chain Smart-Contract Escrowed Crypto Bounty on POIDH ({net_label}).\n"
            f"Escrowed On-Chain: {reward_str} (~${usd_est:,.2f}) | Chain: {net_label} (chainId {chain_id}).\n"
            f"Details:\n{raw_desc}"
        )
        fit = compute_skill_fit(title, ["crypto", "ai", "agent", "eth", slug_chain], desc, skills)
        win_score, comp_note = compute_winnability(fit, "matched", 2 if it.get("hasClaims") else 0, reward_str, "poidh_bounty", len(raw_desc) > 40)
        bounties.append(
            {
                "id": make_job_id("poidh", f"{chain_id}:{onchain_id}"),
                "source": "poidh_bounty",
                "title": title,
                "company": f"POIDH On-Chain ({net_label})",
                "url": url,
                "category": f"POIDH On-Chain Escrowed ({net_label})",
                "tags": ["poidh", "onchain-escrow", slug_chain, "eth"],
                "budget_text": reward_str,
                "description": desc,
                "published_at": "",
                "fit_score": fit,
                "win_score": win_score,
                "competition_note": f"Smart-Contract Escrowed ({net_label}) · {comp_note}",
                "scam_risk": "low",
                "scam_notes": "",
                "currency": sym,
                "network": net_label,
                "chain_match": "matched" if addr else "check",
                "payout_instructions": f"ON-CHAIN ESCROW ({sym} on {net_label}): Verify wallet receives {net_label} {sym} ({addr or 'set EVM/Base/Arb address in Settings'}).",
                "agent_access": "AGENT_ALLOWED" if "agent" in title.lower() else "CHECK_RULES",
                "legit_status": "LEGIT_ESCROWED",
                "legit_reason": f"Locked on-chain in POIDH {net_label} escrow contract ({reward_str}).",
            }
        )
    return bounties


async def _fetch_devfolio_online_hackathons(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """
    Fetch real, live ONLINE India INR & Web3 hackathons from Devfolio's public API.
    Filters strictly for online-only hackathons (skips campus/offline finales).
    """
    status_code, payload, _ = await _get_json_etag(
        client, "https://api.devfolio.co/api/hackathons?filter=application_open&page=1&limit=40"
    )
    if status_code != 200 or not isinstance(payload, dict):
        return []

    bounties: list[dict[str, Any]] = []
    for h in (payload.get("result") or []):
        if not isinstance(h, dict) or not h.get("is_online"):
            continue
        name = str(h.get("name") or "").strip()
        slug = str(h.get("slug") or "").strip()
        if not name or not slug:
            continue
        raw_desc = strip_html(str(h.get("desc") or h.get("tagline") or ""), 2400)
        low = f"{name} {raw_desc}".lower()
        # Skip events whose phase 2 / finale is offline on-campus
        if any(k in low for k in ("offline finale", "offline hackathon", "on-campus finale", "in-person finale")):
            continue
        reward_str = _extract_reward(f"{name} {raw_desc}", "INR / Crypto Prizes")
        pay = detect_currency_network_and_payout(reward_str, name, raw_desc, "devfolio_online")
        # Devfolio India online events default to INR / Direct UPI if reward mentions ₹/INR or is India-based
        if pay["chain_match"] == "usd_only":
            if any(k in low for k in ("india", "₹", "inr", "rs.", "rupees", "ghaziabad", "bengaluru", "delhi", "mumbai", "hyderabad")):
                pay = detect_currency_network_and_payout("₹10,000 INR", f"{name} INR", raw_desc, "devfolio_online")
                if reward_str == "INR / Crypto Prizes":
                    reward_str = "INR Cash Prizes"
            elif any(k in low for k in ("web3", "solana", "ethereum", "polygon", "base", "usdc", "crypto", "blockchain")):
                pay = {
                    "currency": "USDC",
                    "network": "Verify ERC-20/Polygon/Solana",
                    "chain_match": "check",
                    "payout_instructions": "Web3 Devfolio Hackathon — confirm exact USDC/crypto payout network on Devfolio.",
                }
            else:
                continue

        url = f"https://{slug}.devfolio.co/"
        ends = str(h.get("ends_at") or "")[:10]
        themes = [str(t.get("name") or "") for t in (h.get("themes") or []) if isinstance(t, dict) and t.get("name")]
        desc = (
            f"Live Online Devfolio Hackathon: {name}.\n"
            f"Ends: {ends or 'Open'} | Themes: {', '.join(themes[:4]) or 'Open Innovation'} | Mode: Online.\n\n"
            f"{raw_desc[:1600]}"
        )
        fit = compute_skill_fit(name, ["devfolio", "online", "hackathon"] + themes, desc, skills)
        win_score, comp_note = compute_winnability(fit, pay["chain_match"], 3, reward_str, "devfolio_online", True)
        bounties.append(
            {
                "id": make_job_id("devfolio", slug),
                "source": "devfolio_online",
                "title": name,
                "company": "Devfolio Online",
                "url": url,
                "category": "Devfolio Online Hackathon",
                "tags": ["devfolio", "online", pay["currency"].lower()] + [t.lower()[:18] for t in themes[:3]],
                "budget_text": reward_str,
                "description": desc,
                "published_at": ends,
                "fit_score": fit,
                "win_score": win_score,
                "competition_note": f"Online Devfolio (ends {ends or 'open'})",
                "scam_risk": "low",
                "scam_notes": "",
                "agent_access": "CHECK_RULES",
                **pay,
            }
        )
    return bounties


async def _fetch_immunefi_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """Official Immunefi public JSON API (https://immunefi.com/public-api/bounties.json) for live Web3 crypto bug bounties."""
    status_code, items, _ = await _get_json_etag(client, "https://immunefi.com/public-api/bounties.json")
    if status_code != 200 or not isinstance(items, list):
        return []

    active = [
        x for x in items
        if isinstance(x, dict)
        and not x.get("isPaused")
        and float(x.get("maxBounty") or 0) > 0
        and str(x.get("slug") or "").strip()
    ]
    # Prefer programs with a public GitHub org/repo + recent updates so code can be audited locally
    active.sort(
        key=lambda x: (1 if x.get("githubUrl") else 0, str(x.get("updatedDate") or "")),
        reverse=True,
    )

    bounties: list[dict[str, Any]] = []
    for prog in active[:25]:
        name = str(prog.get("project") or prog.get("slug") or "Immunefi Program").strip()
        slug = str(prog.get("slug") or "").strip()
        max_b = float(prog.get("maxBounty") or 0)
        raw_tok = str(prog.get("rewardsToken") or "USDC").upper().strip()
        token = raw_tok if raw_tok in {"USDC", "USDT", "ETH", "BTC", "SOL"} else "USDC"
        ecosystems = [str(e) for e in (prog.get("ecosystem") or []) if e]
        gh_url = str(prog.get("githubUrl") or "").strip()
        kyc_req = bool(prog.get("kyc"))
        url = f"https://immunefi.com/bug-bounty/{slug}/"
        reward_str = f"Up to {int(max_b):,} {token}"
        desc = (
            f"Official Authorized Immunefi Web3 Bug Bounty: {name}.\n"
            f"Max Payout: {reward_str} | Ecosystem: {', '.join(ecosystems[:4]) or 'Multi-chain'} | KYC: {'Required' if kyc_req else 'Not required'}.\n"
            + (f"Public GitHub: {gh_url}\n" if gh_url else "")
            + "Responsible security disclosure only — submit verified PoC inside Immunefi portal."
        )
        fit = compute_skill_fit(name, ["security", "web3", "smart-contract", token.lower()] + ecosystems, desc, skills)
        pay = detect_currency_network_and_payout(reward_str, f"{name} {' '.join(ecosystems)}", desc, "immunefi_bounty")
        if pay["chain_match"] == "usd_only":
            pay = {
                "currency": token,
                "network": "Verify ERC-20/BSC/Polygon",
                "chain_match": "check",
                "payout_instructions": f"Immunefi pays in {token} (verify exact chain inside Immunefi portal).",
            }
        win_score, comp_note = compute_winnability(fit, pay["chain_match"], 4, reward_str, "bug_bounty", bool(gh_url), str(prog.get("updatedDate") or ""))
        bounties.append(
            {
                "id": make_job_id("immunefi", slug),
                "source": "immunefi_bounty",
                "title": f"Immunefi Crypto Bounty: {name}",
                "company": "Immunefi Authorized",
                "url": url,
                "category": "Immunefi Web3 Bug Bounty",
                "tags": ["immunefi", "web3", token.lower()] + [e.lower()[:16] for e in ecosystems[:3]],
                "budget_text": reward_str,
                "description": desc,
                "published_at": str(prog.get("updatedDate") or "")[:10],
                "fit_score": fit,
                "win_score": win_score,
                "competition_note": f"{'Public GitHub · ' if gh_url else ''}{'KYC' if kyc_req else 'No KYC'} · {comp_note}",
                "scam_risk": "low",
                "scam_notes": "",
                "agent_access": "HUMAN_ONLY",
                **pay,
            }
        )
    return bounties


async def _fetch_cantina_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """Official Cantina live crypto bug bounties API (https://cantina.xyz/api/v0/bounties)."""
    status_code, items, _ = await _get_json_etag(client, "https://cantina.xyz/api/v0/bounties")
    if status_code != 200 or not isinstance(items, list):
        return []

    live = [
        x for x in items
        if isinstance(x, dict)
        and str(x.get("status") or "").lower() in {"live", "active", "open"}
        and float(x.get("totalRewardPot") or 0) > 0
    ]
    live.sort(key=lambda x: str(x.get("createdAt") or ""), reverse=True)

    bounties: list[dict[str, Any]] = []
    for item in live[:20]:
        name = str(item.get("name") or "Cantina Bounty").strip()
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        pot = float(item.get("totalRewardPot") or 0)
        cur = str(item.get("currencyCode") or "USDC").upper().strip()
        if cur not in {"USDC", "USDT", "ETH", "BTC", "SOL"}:
            cur = "USDC"
        kyc_req = bool(item.get("kycRequired"))
        reward_str = f"Up to {int(pot):,} {cur}"
        desc = (
            f"Official Live Cantina Web3 Crypto Bug Bounty: {name}.\n"
            f"Max Reward Pot: {reward_str} | KYC: {'Required' if kyc_req else 'Not required'} | Total Findings: {int(item.get('totalFindings') or 0)}.\n"
            "Authorized security disclosure via Cantina portal."
        )
        fit = compute_skill_fit(name, ["security", "web3", "cantina", cur.lower()], desc, skills)
        pay = detect_currency_network_and_payout(reward_str, name, desc, "cantina_bounty")
        if pay["chain_match"] == "usd_only":
            pay = {
                "currency": cur,
                "network": "Verify ERC-20/BSC",
                "chain_match": "check",
                "payout_instructions": f"Cantina pays in {cur} (confirm exact EVM/ERC-20 network in Cantina).",
            }
        win_score, comp_note = compute_winnability(fit, pay["chain_match"], 4, reward_str, "bug_bounty", True, str(item.get("createdAt") or ""))
        bounties.append(
            {
                "id": make_job_id("cantina", str(item.get("id") or url)),
                "source": "cantina_bounty",
                "title": f"Cantina Crypto Bounty: {name}",
                "company": "Cantina Authorized",
                "url": url,
                "category": "Cantina Web3 Bug Bounty",
                "tags": ["cantina", "web3", cur.lower()],
                "budget_text": reward_str,
                "description": desc,
                "published_at": str(item.get("createdAt") or "")[:10],
                "fit_score": fit,
                "win_score": win_score,
                "competition_note": f"{'KYC' if kyc_req else 'No KYC'} · {comp_note}",
                "scam_risk": "low",
                "scam_notes": "",
                "agent_access": "HUMAN_ONLY",
                **pay,
            }
        )
    return bounties


async def _fetch_sherlock_contests(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """Official Sherlock live audit contests API (https://audits.sherlock.xyz/api/contests) — active/upcoming ONLY."""
    status_code, payload, _ = await _get_json_etag(client, "https://audits.sherlock.xyz/api/contests")
    if status_code != 200 or not isinstance(payload, dict):
        return []

    bounties: list[dict[str, Any]] = []
    for it in (payload.get("items") or []):
        if not isinstance(it, dict):
            continue
        st = str(it.get("status") or "").upper()
        if st not in {"RUNNING", "ACTIVE", "CREATED", "UPCOMING", "OPEN"}:
            continue
        cid = it.get("id")
        title = str(it.get("title") or f"Sherlock Contest #{cid}").strip()
        pool = float(it.get("prize_pool") or 0)
        if pool <= 0:
            continue
        tok = str(it.get("token") or "USDC").upper().strip()
        url = f"https://audits.sherlock.xyz/contests/{cid}"
        reward_str = f"{int(pool):,} {tok}"
        desc = (
            f"Live Sherlock Web3 Audit Contest: {title} ({st}).\n"
            f"Prize Pool: {reward_str} | {strip_html(str(it.get('short_description') or ''), 800)}"
        )
        fit = compute_skill_fit(title, ["security", "web3", "sherlock", tok.lower()], desc, skills)
        pay = detect_currency_network_and_payout(reward_str, title, desc, "sherlock_contest")
        win_score, comp_note = compute_winnability(fit, pay["chain_match"], 3, reward_str, "bug_bounty", True)
        bounties.append(
            {
                "id": make_job_id("sherlock", str(cid)),
                "source": "sherlock_contest",
                "title": f"Sherlock Live Contest: {title}",
                "company": "Sherlock Audits",
                "url": url,
                "category": "Sherlock Live Crypto Contest",
                "tags": ["sherlock", "audit", tok.lower()],
                "budget_text": reward_str,
                "description": desc,
                "published_at": "",
                "fit_score": fit,
                "win_score": win_score,
                "competition_note": f"{st} · {comp_note}",
                "scam_risk": "low",
                "scam_notes": "",
                "agent_access": "HUMAN_ONLY",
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


async def run_bounty_scan(
    sources: list[str] | None = None,
    include_manual_portals: bool = False,
) -> dict[str, Any]:
    """
    Parallel Autonomous Code-Only Bounty Sniper:
    - By default (include_manual_portals=False), scans ONLY 100% autonomous GitHub Code-to-PR sources
      (BountyHub Escrowed, Opire Escrowed, GitHub Crypto/INR/USD Code Bounties, custom RSS) — ZERO registration hackathons!
    """
    started = time.perf_counter()
    cfg = get_runtime_config()
    skills = cfg["user_skills"]
    default_sources = (
        [
            "bountyhub_bounty",
            "algora_bounty",
            "opire_bounty",
            "github_bounty",
            "rss",
            "poidh_bounty",
            "superteam_bounty",
            "superteam_grant",
            "unstop_inr",
            "devfolio_online",
            "immunefi_bounty",
            "cantina_bounty",
            "sherlock_contest",
            "bug_bounty",
            "devpost_challenge",
            "obscura_bounties",
        ]
        if include_manual_portals
        else [
            "bountyhub_bounty",
            "algora_bounty",
            "opire_bounty",
            "github_bounty",
            "rss",
        ]
    )
    selected = set(sources or default_sources)

    rates_bundle = await fetch_live_inr_rates(force=False)
    rates_inr = rates_bundle.get("rates_inr") or {}

    fetched_total = 0
    newly_added = 0
    new_ids: list[str] = []
    source_stats: dict[str, Any] = {}

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(connect=6.0, read=15.0, write=6.0, pool=6.0),
        follow_redirects=True,
        headers={"User-Agent": "dev-workspace/1.0"},
    ) as client:
        tasks: list[tuple[str, Any]] = []
        if "github_bounty" in selected:
            tasks.append(("github_bounty", _fetch_github_bounties(client, skills)))
        if "bountyhub_bounty" in selected:
            tasks.append(("bountyhub_bounty", _fetch_bountyhub_bounties(client, skills)))
        if "algora_bounty" in selected:
            tasks.append(("algora_bounty", _fetch_algora_bounties(client, skills)))
        if "opire_bounty" in selected:
            tasks.append(("opire_bounty", _fetch_opire_bounties(client, skills)))
        if "poidh_bounty" in selected:
            tasks.append(("poidh_bounty", _fetch_poidh_onchain_bounties(client, skills)))
        if "superteam_bounty" in selected:
            tasks.append(("superteam_bounty", _fetch_superteam_bounties(client, skills)))
        if "superteam_grant" in selected:
            tasks.append(("superteam_grant", _fetch_superteam_grants(client, skills)))
        if "unstop_inr" in selected:
            tasks.append(("unstop_inr", _fetch_unstop_inr_challenges(client, skills)))
        if "devfolio_online" in selected:
            tasks.append(("devfolio_online", _fetch_devfolio_online_hackathons(client, skills)))
        if "immunefi_bounty" in selected:
            tasks.append(("immunefi_bounty", _fetch_immunefi_bounties(client, skills)))
        if "cantina_bounty" in selected:
            tasks.append(("cantina_bounty", _fetch_cantina_bounties(client, skills)))
        if "sherlock_contest" in selected:
            tasks.append(("sherlock_contest", _fetch_sherlock_contests(client, skills)))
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

        for (name, _), outcome in zip(tasks, results, strict=False):
            if isinstance(outcome, BaseException):
                source_stats[name] = {"fetched": 0, "added": 0, "ok": False, "error": str(outcome)[:140]}
                continue
            items = outcome
            added_here = 0
            for bounty in items:
                # Allow Crypto, INR, AND verified USD->INR escrowed rails (BountyHub, Opire, Algora, Polar, IssueHunt, GitHub $ bounties)
                if bounty.get("chain_match") not in {"matched", "check", "usd_inr_rail"}:
                    continue
                if not float(bounty.get("estimated_inr") or 0):
                    bounty["estimated_inr"] = estimate_bounty_inr(
                        str(bounty.get("budget_text") or ""),
                        str(bounty.get("currency") or ""),
                        rates_inr,
                        title_fallback=str(bounty.get("title") or ""),
                    )
                if upsert_discovered_job(bounty):
                    added_here += 1
                    new_ids.append(bounty["id"])
            fetched_total += len(items)
            newly_added += added_here
            source_stats[name] = {"fetched": len(items), "added": added_here, "ok": True}

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    log_event(
        f"Parallel Scout 5.0 completed in {elapsed_ms}ms across {len(tasks)} sources: {fetched_total} live bounties checked, {newly_added} new.",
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
