from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.config import BASE_DIR
from app.db import log_event

GH_ISSUE_URL_RE = re.compile(r"https?://github\.com/([a-zA-Z0-9._\-]+)/([a-zA-Z0-9._\-]+)/issues/(\d+)")
IMMUNEFI_PROG_RE = re.compile(r"(?:https?://immunefi\.com)?/bug-bounty/([a-zA-Z0-9._\-]+)/?")

# Public, non-gated, JS-rendered crypto bounty boards (standard non-stealth Obscura reader only; no anti-bot/CAPTCHA bypass)
PUBLIC_BOUNTY_BOARDS = [
    ("Opire", "https://app.opire.dev/home", "github_bounty"),
    ("Immunefi Crypto", "https://immunefi.com/bug-bounty/", "bug_bounty"),
]


def find_obscura_binary() -> Path | None:
    """Locate the standard non-stealth Obscura binary (local tools/obscura/ or PATH)."""
    local_dir = BASE_DIR / "tools" / "obscura"
    if local_dir.is_dir():
        for exe in local_dir.rglob("obscura.exe"):
            if exe.is_file():
                return exe
        for exe in local_dir.rglob("obscura"):
            if exe.is_file():
                return exe
    found = shutil.which("obscura")
    return Path(found) if found else None


def is_obscura_available() -> bool:
    return find_obscura_binary() is not None


def _run_obscura_dump_links_sync(exe: Path, url: str, timeout_sec: int = 20) -> str:
    """Run standard non-stealth `obscura fetch <url> --dump links` safely (stripped env, https only)."""
    if not url.startswith("https://"):
        return ""
    safe_env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOME"}
    }
    safe_env["PYTHONIOENCODING"] = "utf-8"
    res = subprocess.run(
        [str(exe), "fetch", url, "--dump", "links", "--wait", "3", "--timeout", str(max(8, timeout_sec - 4))],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        env=safe_env,
        cwd=str(exe.parent),
    )
    if res.returncode != 0:
        return ""
    return (res.stdout or "").strip()


async def fetch_obscura_bounties(skills: list[str]) -> list[dict[str, Any]]:
    """
    Use local standard non-stealth Obscura (if installed) to discover public crypto bounty links
    on JS-rendered boards (Opire, Immunefi, HackenProof). Silently returns [] if unavailable.
    """
    exe = find_obscura_binary()
    if not exe:
        return []

    from app.scanner import (
        compute_skill_fit,
        compute_winnability,
        detect_agent_access,
        detect_trap_or_injection,
        make_job_id,
    )

    seen: set[str] = set()
    out: list[dict[str, Any]] = []

    for board_name, board_url, src_type in PUBLIC_BOUNTY_BOARDS:
        try:
            raw = await asyncio.to_thread(_run_obscura_dump_links_sync, exe, board_url, 20)
        except Exception:
            continue
        if not raw:
            continue

        if src_type == "github_bounty":
            for m in GH_ISSUE_URL_RE.finditer(raw):
                issue_url = m.group(0)
                if issue_url in seen:
                    continue
                seen.add(issue_url)
                repo_slug = f"{m.group(1)}/{m.group(2)}"
                if detect_trap_or_injection(repo_slug, issue_url, ""):
                    continue
                title = f"{repo_slug} #{m.group(3)} ({board_name} Crypto Bounty)"
                fit = compute_skill_fit(title, ["opire", "github", "crypto"], title, skills)
                win_score, comp_note = compute_winnability(fit, "check", 1, "USDC/Crypto", "github_bounty", False, "")
                out.append(
                    {
                        "id": make_job_id("ghbounty", issue_url),
                        "source": "github_bounty",
                        "title": title,
                        "company": repo_slug,
                        "url": issue_url,
                        "category": f"{board_name} (Obscura)",
                        "tags": ["obscura", "opire", "crypto"],
                        "budget_text": "Crypto Bounty",
                        "description": f"Discovered via Obscura headless reader on {board_name}. Verify reward/chain on GitHub.",
                        "published_at": "",
                        "fit_score": fit,
                        "win_score": win_score,
                        "competition_note": comp_note,
                        "scam_risk": "low",
                        "scam_notes": "",
                        "currency": "USDC",
                        "network": "Verify ERC-20/BSC/Polygon",
                        "chain_match": "check",
                        "payout_instructions": "VERIFY CHAIN & ESCROW on issue page before claiming.",
                        "agent_access": detect_agent_access("github_bounty", title, ""),
                    }
                )
        else:
            regex = IMMUNEFI_PROG_RE
            added_board = 0
            for m in regex.finditer(raw):
                slug = m.group(1).strip().strip("/")
                if not slug or slug in {"information", "resources", "scope", "bounties", "programs", "explore"}:
                    continue
                prog_url = f"https://immunefi.com/bug-bounty/{slug}/"
                if prog_url in seen:
                    continue
                seen.add(prog_url)
                name = slug.replace("-", " ").title()
                title = f"{board_name} Bug Bounty: {name}"
                desc = f"Authorized Web3/Crypto Bug Bounty on {board_name} ({prog_url}). Typically pays in USDC/ETH/native token."
                fit = compute_skill_fit(title, ["security", "web3", "usdc", "eth"], desc, skills)
                win_score, comp_note = compute_winnability(fit, "check", 5, "USDC/ETH Bug Bounty", "bug_bounty", True, "")
                out.append(
                    {
                        "id": make_job_id("web3sec", prog_url),
                        "source": "bug_bounty",
                        "title": title,
                        "company": board_name,
                        "url": prog_url,
                        "category": f"{board_name} (Obscura)",
                        "tags": ["obscura", "web3-security", "usdc", "eth"],
                        "budget_text": "USDC / ETH Bounty",
                        "description": desc,
                        "published_at": "",
                        "fit_score": fit,
                        "win_score": win_score,
                        "competition_note": comp_note,
                        "scam_risk": "low",
                        "scam_notes": "",
                        "currency": "USDC",
                        "network": "Verify ERC-20/BSC/Polygon",
                        "chain_match": "check",
                        "payout_instructions": "VERIFY CHAIN & KYC on program page (authorized human security disclosure only).",
                        "agent_access": "HUMAN_ONLY",
                    }
                )
                added_board += 1
                if added_board >= 15:
                    break

    if out:
        log_event(
            f"Obscura JS Scout discovered {len(out)} public crypto bounty link(s) across Opire/Immunefi/HackenProof.",
            level="success",
            source="obscura",
        )
    return out
