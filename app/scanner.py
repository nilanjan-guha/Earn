from __future__ import annotations

import hashlib
import html
import re
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.config import get_runtime_config
from app.db import list_custom_feeds, log_event, upsert_discovered_job

HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
REWARD_RE = re.compile(
    r"(\$\s?[\d,]+(?:\.\d{1,2})?(?:\s?(?:USD|USDC|USDT))?|₹\s?[\d,]+(?:\.\d{1,2})?|\d+\s?(?:USD|USDC))",
    re.IGNORECASE,
)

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
            f"Warning: Suspicious upfront-payment wording ({', '.join(hits)}). Real bounties NEVER charge a fee to participate.",
        )
    return ("low", "")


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


async def _fetch_github_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """Scan ONLY open GitHub issues with real paid bounties (Algora, IssueHunt, Polar, diamond Bounty, USD bounties)."""
    queries = [
        'is:issue is:open "algora.io" in:body',
        'is:issue is:open label:bounty',
        'is:issue is:open label:"💎 Bounty"',
        'is:issue is:open bounty USD in:title',
    ]
    seen_urls: set[str] = set()
    bounties: list[dict[str, Any]] = []

    for q in queries:
        url = f"https://api.github.com/search/issues?q={quote_plus(q)}&sort=updated&order=desc&per_page=12"
        resp = await client.get(url, headers={"Accept": "application/vnd.github+json"})
        if resp.status_code != 200:
            continue
        for item in resp.json().get("items", []):
            html_url = item.get("html_url", "")
            if not html_url or html_url in seen_urls:
                continue
            seen_urls.add(html_url)
            title = (item.get("title") or "").strip()
            body = strip_html(item.get("body") or "")
            labels = [l.get("name", "") for l in (item.get("labels") or []) if l.get("name")]
            repo_url = item.get("repository_url", "")
            repo_name = "/".join(repo_url.rstrip("/").split("/")[-2:]) if repo_url else "GitHub Repo"
            reward = _extract_reward(f"{title} {' '.join(labels)} {body[:800]}", "Open Code Bounty")
            scam_risk, scam_notes = quick_scam_check(title, body)
            fit = compute_skill_fit(title, labels + ["github", "bounty"], body, skills)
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
                    "description": body or "Open paid GitHub bounty issue. Inspect the issue link for exact acceptance criteria.",
                    "published_at": item.get("updated_at") or item.get("created_at") or "",
                    "fit_score": fit,
                    "scam_risk": scam_risk,
                    "scam_notes": scam_notes,
                }
            )
    return bounties


async def _fetch_hackerone_bug_bounties(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """Fetch official, authorized paid Bug Bounty programs from HackerOne public scope directory."""
    url = "https://raw.githubusercontent.com/arkadiyt/bounty-targets-data/main/data/hackerone_data.json"
    resp = await client.get(url)
    resp.raise_for_status()
    programs = resp.json()
    bounties: list[dict[str, Any]] = []

    paid_programs = [
        p
        for p in programs
        if isinstance(p, dict)
        and p.get("offers_bounties")
        and p.get("submission_state") == "open"
    ]
    # Pick top 25 active paid programs with clear web/API/source-code scope
    for prog in paid_programs[:25]:
        name = (prog.get("name") or prog.get("handle") or "Bug Bounty Program").strip()
        prog_url = prog.get("url") or f"https://hackerone.com/{prog.get('handle', '')}"
        in_scope = (prog.get("targets") or {}).get("in_scope") or []
        eligible = [t for t in in_scope if t.get("eligible_for_bounty")]
        if not eligible:
            continue
        asset_lines = [
            f"- {t.get('asset_identifier', '')} ({t.get('asset_type', 'ASSET')})"
            for t in eligible[:10]
        ]
        asset_types = list(dict.fromkeys(str(t.get("asset_type") or "") for t in eligible if t.get("asset_type")))
        desc = (
            f"Official Authorized Paid Bug Bounty Program on HackerOne: {name}.\n"
            f"Eligible In-Scope Assets ({len(eligible)} total):\n"
            + "\n".join(asset_lines)
            + "\n\nResponsible Disclosure Only: Test strictly within published scope rules and submit verified reports on HackerOne to claim paid bounties."
        )
        fit = compute_skill_fit(name, asset_types + ["security", "web", "api"], desc, skills)
        bounties.append(
            {
                "id": make_job_id("h1bounty", prog.get("handle") or prog_url),
                "source": "bug_bounty",
                "title": f"Bug Bounty: {name} ({len(eligible)} paid targets)",
                "company": "HackerOne Authorized Program",
                "url": prog_url,
                "category": "Authorized Bug Bounty",
                "tags": (asset_types[:5] + ["hackerone", "bug-bounty"]),
                "budget_text": "Paid Bug Bounty",
                "description": desc,
                "published_at": "",
                "fit_score": max(fit, 62),
                "scam_risk": "low",
                "scam_notes": "",
            }
        )
    return bounties


async def _fetch_devpost_challenges(client: httpx.AsyncClient, skills: list[str]) -> list[dict[str, Any]]:
    """Fetch open online coding/AI cash prize challenges from Devpost."""
    url = "https://devpost.com/api/hackathons?status[]=open&challenge_type[]=online&per_page=18"
    resp = await client.get(url)
    resp.raise_for_status()
    bounties: list[dict[str, Any]] = []

    for hk in resp.json().get("hackathons", []):
        title = strip_html(hk.get("title") or "").strip()
        if not title:
            continue
        link = hk.get("url") or ""
        prize = strip_html(hk.get("prize_amount") or "Cash Prizes")
        dates = strip_html(hk.get("submission_period_dates") or "")
        themes = [t.get("name", "") for t in (hk.get("themes") or []) if t.get("name")]
        org = hk.get("organization_name") or "Devpost"
        desc = (
            f"Online Cash Coding Challenge hosted by {org}.\n"
            f"Prize Pool: {prize} | Submission Window: {dates}.\n"
            f"Themes: {', '.join(themes) or 'AI / Web / Software'}.\n"
            f"Build a working project solving the challenge prompt and submit on Devpost."
        )
        fit = compute_skill_fit(title, themes + ["challenge", "ai", "web"], desc, skills)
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
                "fit_score": max(fit, 58),
                "scam_risk": "low",
                "scam_notes": "",
            }
        )
    return bounties


async def _fetch_custom_rss(
    client: httpx.AsyncClient, name: str, url: str, skills: list[str]
) -> list[dict[str, Any]]:
    resp = await client.get(url)
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    items = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    out: list[dict[str, Any]] = []
    for item in items[:15]:
        title = (
            item.findtext("title")
            or item.findtext("{http://www.w3.org/2005/Atom}title")
            or "Bounty Feed Item"
        ).strip()
        link = item.findtext("link") or ""
        if not link:
            link_el = item.find("{http://www.w3.org/2005/Atom}link")
            if link_el is not None:
                link = link_el.attrib.get("href", "")
        raw_desc = (
            item.findtext("description")
            or item.findtext("{http://www.w3.org/2005/Atom}summary")
            or item.findtext("{http://www.w3.org/2005/Atom}content")
            or ""
        )
        desc = strip_html(raw_desc)
        reward = _extract_reward(f"{title} {desc[:500]}", "See Bounty")
        scam_risk, scam_notes = quick_scam_check(title, desc)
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
                "fit_score": compute_skill_fit(title, [name], desc, skills),
                "scam_risk": scam_risk,
                "scam_notes": scam_notes,
            }
        )
    return out


async def run_bounty_scan(sources: list[str] | None = None) -> dict[str, Any]:
    """Scout Agent: continuously scans ONLY paid bounties, authorized bug bounties, and cash challenges."""
    cfg = get_runtime_config()
    skills = cfg["user_skills"]
    selected = set(sources or ["github_bounty", "bug_bounty", "devpost_challenge", "rss"])

    fetched_total = 0
    newly_added = 0
    new_ids: list[str] = []
    source_stats: dict[str, Any] = {}

    async with httpx.AsyncClient(
        timeout=18.0,
        follow_redirects=True,
        headers={"User-Agent": "EarnBountyScout/1.0 (Public Bounty Reader)"},
    ) as client:
        fetchers: list[tuple[str, Any]] = []
        if "github_bounty" in selected:
            fetchers.append(("github_bounty", _fetch_github_bounties(client, skills)))
        if "bug_bounty" in selected:
            fetchers.append(("bug_bounty", _fetch_hackerone_bug_bounties(client, skills)))
        if "devpost_challenge" in selected:
            fetchers.append(("devpost_challenge", _fetch_devpost_challenges(client, skills)))
        if "rss" in selected:
            for feed in list_custom_feeds():
                if feed.get("enabled"):
                    fetchers.append(
                        (
                            f"rss:{feed['name']}",
                            _fetch_custom_rss(client, feed["name"], feed["url"], skills),
                        )
                    )

        for name, coro in fetchers:
            try:
                items = await coro
                added_here = 0
                for bounty in items:
                    if upsert_discovered_job(bounty):
                        added_here += 1
                        new_ids.append(bounty["id"])
                fetched_total += len(items)
                newly_added += added_here
                source_stats[name] = {"fetched": len(items), "added": added_here, "ok": True}
            except Exception as exc:
                source_stats[name] = {"fetched": 0, "added": 0, "ok": False, "error": str(exc)[:140]}

    log_event(
        f"Scout Agent scan done: {fetched_total} live paid bounties checked, {newly_added} new bounties added.",
        level="success" if newly_added else "info",
        source="scout",
    )
    return {
        "fetched_total": fetched_total,
        "newly_added": newly_added,
        "new_ids": new_ids,
        "sources": source_stats,
    }
