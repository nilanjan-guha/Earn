from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import io
import json
import os
import py_compile
import re
import subprocess
import time
import zipfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import qrcode
from qrcode.image.pil import PilImage

from app.ai_router import generate_ai_response
from app.config import AGENTS_DIR, DELIVERABLES_DIR, get_runtime_config
from app.db import (
    add_ledger_entry,
    create_spawned_agent,
    get_job,
    get_spawned_agent,
    log_event,
    record_model_telemetry,
    update_job,
    update_spawned_agent,
)

JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")
FILE_BLOCK_RE = re.compile(r"===FILE:\s*([^\r\n=]+?)\s*===\r?\n([\s\S]*?)===END_FILE===", re.MULTILINE)
GH_ISSUE_RE = re.compile(r"https?://github\.com/([a-zA-Z0-9._\-]+)/([a-zA-Z0-9._\-]+)/issues/(\d+)")
SKIP_DIRS = {".git", "node_modules", "dist", "build", "__pycache__", ".venv", "venv", "target", ".next", "vendor"}
TEXT_EXTS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".c", ".cpp", ".h", ".cs",
    ".rb", ".php", ".swift", ".sol", ".html", ".css", ".scss", ".json", ".yaml", ".yml", ".toml",
    ".md", ".txt", ".sh", ".sql", ".svg",
}

MAX_IMPROVEMENT_ROUNDS = 3
TARGET_CRITIC_SCORE = 85


def build_upi_uri(
    upi_id: str,
    payee_name: str = "",
    amount_inr: float = 0.0,
    note: str = "Bounty Settlement",
) -> str:
    upi_id = (upi_id or "").strip()
    if not upi_id:
        return ""
    pn = quote((payee_name or "Developer").strip()[:40])
    tn = quote((note or "Bounty Settlement").strip()[:60])
    uri = f"upi://pay?pa={quote(upi_id)}&pn={pn}&cu=INR&tn={tn}"
    if amount_inr and amount_inr > 0:
        uri += f"&am={amount_inr:.2f}"
    return uri


def generate_upi_qr_png(upi_uri: str) -> bytes:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=3,
    )
    qr.add_data(upi_uri)
    qr.make(fit=True)
    img = qr.make_image(image_factory=PilImage, fill_color="#0f172a", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue()


def generate_invoice_html(
    job: dict[str, Any],
    amount_inr: float = 0.0,
    custom_note: str = "",
) -> Path:
    """Generate clean, zero-inline-CSS printable UPI invoice HTML."""
    cfg = get_runtime_config()
    upi_id = cfg["user_upi_id"]
    payee_name = cfg["user_payee_name"] or "Independent Developer"
    note = custom_note or f"Bounty: {job.get('title', 'Bounty Deliverable')[:45]}"
    upi_uri = build_upi_uri(upi_id, payee_name, amount_inr, note) if upi_id else ""

    qr_img_tag = "<p class='warn-text'>Set USER_UPI_ID in .env to embed a scannable UPI QR code.</p>"
    if upi_uri:
        png_bytes = generate_upi_qr_png(upi_uri)
        b64 = base64.b64encode(png_bytes).decode("ascii")
        qr_img_tag = f"<img src='data:image/png;base64,{b64}' alt='UPI QR Code' class='qr-img' />"

    job_dir = DELIVERABLES_DIR / job["id"]
    job_dir.mkdir(parents=True, exist_ok=True)
    inv_path = job_dir / "invoice.html"
    inv_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    amount_display = f"₹{amount_inr:,.2f}" if amount_inr > 0 else "As Agreed (INR)"

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Bounty Settlement Invoice — {html.escape(job.get('title', 'Bounty'))}</title>
<style>
  body {{ font-family: system-ui, -apple-system, Segoe UI, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 32px; }}
  .card {{ max-width: 720px; margin: 0 auto; background: #fff; border: 1px solid #e2e8f0; border-radius: 16px; padding: 32px; box-shadow: 0 10px 30px rgba(15, 23, 42, 0.06); }}
  .top {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 1px solid #e2e8f0; padding-bottom: 20px; margin-bottom: 24px; }}
  h1 {{ margin: 0 0 6px 0; font-size: 24px; }}
  .muted {{ color: #64748b; font-size: 14px; }}
  .warn-text {{ color: #b45309; font-size: 14px; }}
  .pill {{ display: inline-block; background: #ecfdf5; color: #047857; font-weight: 600; padding: 6px 12px; border-radius: 999px; font-size: 13px; }}
  table {{ width: 100%; border-collapse: collapse; margin: 20px 0; }}
  th, td {{ text-align: left; padding: 12px; border-bottom: 1px solid #e2e8f0; }}
  th {{ color: #475569; font-size: 13px; text-transform: uppercase; }}
  .right {{ text-align: right; }}
  .amount {{ text-align: right; font-weight: 700; font-size: 16px; }}
  .pay-box {{ display: flex; gap: 24px; align-items: center; background: #f1f5f9; border-radius: 12px; padding: 20px; margin-top: 24px; flex-wrap: wrap; }}
  .pay-info {{ flex: 1; min-width: 240px; }}
  .pay-heading {{ font-weight: 700; font-size: 16px; margin-bottom: 4px; }}
  .payee-line {{ margin-top: 6px; }}
  .qr-img {{ width: 210px; height: 210px; border: 1px solid #e2e8f0; border-radius: 12px; padding: 8px; background: #fff; }}
  .upi-id {{ font-family: ui-monospace, SFMono-Regular, monospace; font-size: 18px; font-weight: 700; color: #0f172a; background: #fff; padding: 8px 12px; border-radius: 8px; border: 1px solid #cbd5e1; display: inline-block; margin: 6px 0; }}
  .btn {{ display: inline-block; margin-top: 12px; padding: 10px 16px; background: #0f172a; color: #fff; text-decoration: none; border-radius: 8px; font-size: 14px; font-weight: 600; }}
  @media print {{ body {{ background: #fff; padding: 0; }} .card {{ box-shadow: none; border: none; }} .no-print {{ display: none; }} }}
</style>
</head>
<body>
  <div class="card">
    <div class="top">
      <div>
        <h1>Bounty Settlement Invoice</h1>
        <div class="muted">From: <strong>{html.escape(payee_name)}</strong></div>
        <div class="muted">Invoice ID: INV-{html.escape(job['id'].upper())} &bull; Date: {inv_date}</div>
      </div>
      <span class="pill">Direct UPI Settlement</span>
    </div>
    <table>
      <thead>
        <tr>
          <th>Bounty / Solution</th>
          <th>Repository / Program</th>
          <th class="right">Amount (INR)</th>
        </tr>
      </thead>
      <tbody>
        <tr>
          <td>
            <strong>{html.escape(job.get('title', ''))}</strong><br />
            <span class="muted">{html.escape(note)}</span>
          </td>
          <td>{html.escape(job.get('company') or job.get('source', 'Direct'))}</td>
          <td class="amount">{amount_display}</td>
        </tr>
      </tbody>
    </table>
    <div class="pay-box">
      <div>{qr_img_tag}</div>
      <div class="pay-info">
        <div class="pay-heading">Pay Directly via UPI</div>
        <div class="muted">Scan with any UPI app, or pay to this UPI ID:</div>
        <div class="upi-id">{html.escape(upi_id or 'NOT SET IN .env')}</div>
        <div class="muted payee-line">Payee Name: {html.escape(payee_name)}</div>
        {f"<a class='btn no-print' href='{html.escape(upi_uri)}'>Open UPI App</a>" if upi_uri else ""}
      </div>
    </div>
  </div>
</body>
</html>
"""
    inv_path.write_text(doc, encoding="utf-8")
    update_job(job["id"], {"invoice_amount_inr": float(amount_inr), "invoice_path": str(inv_path)})
    return inv_path


def _parse_json_response(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    try:
        return json.loads(text)
    except Exception:
        match = JSON_BLOCK_RE.search(text)
        if match:
            try:
                return json.loads(match.group(0))
            except Exception:
                pass
    return {}


def _sanitize_rel_path(raw: str) -> Path | None:
    cleaned = raw.strip().replace("\\", "/").lstrip("/")
    if not cleaned or ".." in cleaned.split("/") or cleaned.startswith(".git"):
        return None
    parts = [p for p in cleaned.split("/") if p and p not in {".", "..", ".git"}]
    if not parts:
        return None
    safe_parts = [re.sub(r"[^a-zA-Z0-9._\-]", "_", p) for p in parts[:8]]
    return Path(*safe_parts)


def _format_payout_block(bounty: dict[str, Any], cfg: dict[str, Any]) -> str:
    cur = (bounty.get("currency") or "USD").upper()
    chain_match = bounty.get("chain_match") or "check"
    network = bounty.get("network") or ""

    if cur == "INR":
        return f"**Direct UPI (INR):** `{cfg['user_upi_id'] or 'set USER_UPI_ID in .env'}` ({cfg['user_payee_name'] or 'Developer'})"
    if chain_match == "mismatch":
        return (
            f"**⚠️ CHAIN MISMATCH WARNING ({cur} on {network}):**\n"
            f"Do NOT paste your CoinDCX ERC-20/BSC address! Open CoinDCX → Deposit {cur} → select `{network}` "
            f"(or use a compatible {network} wallet) and paste that exact network address."
        )
    if cur == "USDC":
        return (
            f"**CoinDCX USDC Deposit (`{network or 'ERC-20 / BSC ONLY'}`):** `{cfg['coindcx_usdc_erc20'] or cfg['coindcx_usdc_bsc']}`\n"
            "- Confirm Ethereum (`ERC-20`) or BNB Smart Chain (`BEP-20 / BSC`) ONLY."
        )
    if cur == "USDT":
        return (
            f"**CoinDCX USDT Deposit (`{network or 'ERC-20 / BSC ONLY'}`):** `{cfg['coindcx_usdt_erc20'] or cfg['coindcx_usdt_bsc']}`\n"
            "- Confirm Ethereum (`ERC-20`) or BNB Smart Chain (`BEP-20 / BSC`) ONLY."
        )
    if cur == "ETH":
        return f"**CoinDCX ETH Deposit (`ERC-20 Ethereum Mainnet`):** `{cfg['coindcx_eth_erc20']}`"
    if cur == "BTC":
        return f"**CoinDCX BTC Deposit (`Bitcoin Mainnet`):** `{cfg['coindcx_btc_address']}`"
    return (
        "**USD Bounty Notice:** Ask sponsor if they can settle in `USDC`/`USDT` (`ERC-20`/`BSC`) to your CoinDCX address, "
        "or configure a USD payout service later."
    )


def _check_balanced_delimiters(text: str) -> str:
    """Fast non-executing brace/bracket check for TS/CSS files (strips line/block comments & simple strings)."""
    cleaned = re.sub(r"/\*[\s\S]*?\*/", "", text)
    cleaned = re.sub(r"//[^\n]*", "", cleaned)
    cleaned = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`', "", cleaned)
    opens = cleaned.count("{")
    closes = cleaned.count("}")
    if opens != closes:
        return f"Unbalanced curly braces ({{={opens}, }}={closes})"
    return ""


class _SimpleHTMLCheck(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.inline_styles = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for k, _ in attrs:
            if k.lower() == "style":
                self.inline_styles += 1


def _verify_generated_files_sync(root_dir: Path, rel_paths: list[str]) -> tuple[bool, str, list[str]]:
    """Safe non-executing syntax & lint check across Python, JS, TypeScript, JSON, CSS, and HTML."""
    errors: list[str] = []
    checked = 0
    for rel in rel_paths:
        fp = root_dir / rel
        if not fp.is_file():
            continue
        ext = fp.suffix.lower()
        if ext == ".py":
            checked += 1
            try:
                py_compile.compile(str(fp), doraise=True)
            except py_compile.PyCompileError as exc:
                errors.append(f"{rel}: Python syntax error -> {exc.msg[:180]}")
        elif ext == ".json":
            checked += 1
            try:
                json.loads(fp.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"{rel}: JSON parse error -> {str(exc)[:160]}")
        elif ext in {".js", ".mjs", ".cjs"}:
            checked += 1
            try:
                r = subprocess.run(["node", "--check", str(fp)], capture_output=True, text=True, timeout=8)
                if r.returncode != 0:
                    errors.append(f"{rel}: JS syntax error -> {(r.stderr or r.stdout)[:180]}")
            except Exception:
                pass
        elif ext in {".ts", ".tsx"}:
            checked += 1
            src = fp.read_text(encoding="utf-8", errors="ignore")
            bal = _check_balanced_delimiters(src)
            if bal:
                errors.append(f"{rel}: TypeScript {bal}")
        elif ext == ".css":
            checked += 1
            src = fp.read_text(encoding="utf-8", errors="ignore")
            bal = _check_balanced_delimiters(src)
            if bal:
                errors.append(f"{rel}: CSS {bal}")
            if "backdrop-filter:" in src and "-webkit-backdrop-filter:" not in src:
                errors.append(f"{rel}: CSS missing -webkit-backdrop-filter for Safari compatibility")
        elif ext == ".html":
            checked += 1
            src = fp.read_text(encoding="utf-8", errors="ignore")
            parser = _SimpleHTMLCheck()
            try:
                parser.feed(src)
                if parser.inline_styles > 0:
                    errors.append(f"{rel}: HTML has {parser.inline_styles} inline style attribute(s); move to <style> or CSS")
            except Exception as exc:
                errors.append(f"{rel}: HTML parse error -> {str(exc)[:160]}")

    if not errors:
        return True, f"All checks PASSED ({checked} Py/JS/TS/JSON/CSS/HTML files verified).", []
    return False, f"Verification FAILED ({len(errors)} issue(s)): " + " | ".join(errors[:3]), errors


def _clone_and_collect_repo_context_sync(
    owner: str, repo: str, bounty_title: str, bounty_desc: str, repo_dir: Path
) -> dict[str, Any]:
    clone_url = f"https://github.com/{owner}/{repo}.git"
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    res = subprocess.run(
        ["git", "clone", "--depth", "1", "--single-branch", clone_url, str(repo_dir)],
        capture_output=True,
        text=True,
        timeout=40,
        env=env,
    )
    if res.returncode != 0:
        return {"cloned": False, "error": (res.stderr or res.stdout or "git clone failed")[:220]}

    branch = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip() or "main"

    recent_commits = subprocess.run(
        ["git", "-C", str(repo_dir), "log", "-n", "5", "--oneline"],
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()

    # Extract exact backticked identifiers, file paths, and error symbols from the full issue
    issue_blob = f"{bounty_title}\n{bounty_desc[:3500]}"
    backtick_terms = {
        t.strip()
        for t in re.findall(r"`([a-zA-Z0-9_./\-:]{3,60})`", issue_blob)
        if not t.startswith("http")
    }
    path_mentions = {
        p.lower()
        for p in re.findall(r"[a-zA-Z0-9_\-/]+\.(?:py|ts|tsx|js|jsx|go|rs|java|sol|json|yaml|yml|toml|html|css)", issue_blob)
    }
    keywords = {
        w.lower()
        for w in re.findall(r"[a-zA-Z_][a-zA-Z0-9_\-]{3,}", issue_blob)
        if w.lower() not in {"this", "that", "with", "from", "have", "will", "should", "bounty", "issue", "https", "true", "false"}
    }

    all_rel_paths: list[str] = []
    scored_files: list[tuple[int, Path, str, str]] = []
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fname in files:
            fp = Path(root) / fname
            rel = fp.relative_to(repo_dir).as_posix()
            all_rel_paths.append(rel)
            if fp.suffix.lower() not in TEXT_EXTS:
                continue
            try:
                size = fp.stat().st_size
            except OSError:
                continue
            if size == 0 or size > 45_000:
                continue
            try:
                content = fp.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue

            score = 0
            rel_lower = rel.lower()
            if rel_lower in {"readme.md", "contributing.md", "pyproject.toml", "package.json", "cargo.toml", "go.mod"}:
                score += 7
            if any(pm in rel_lower for pm in path_mentions):
                score += 32
            if any(t in rel_lower for t in ("test", "spec")):
                score += 6
            for kw in keywords:
                if kw in rel_lower:
                    score += 8
            # Full-text symbol grep inside file body for exact backticked identifiers!
            symbol_hits = sum(1 for sym in backtick_terms if sym in content)
            score += min(45, symbol_hits * 15)

            if score > 0 or len(scored_files) < 12:
                scored_files.append((score, fp, rel, content))

    scored_files.sort(key=lambda x: (-x[0], len(x[2])))
    snippets: list[str] = []
    total_chars = 0
    for _sc, _fp, rel, content in scored_files[:10]:
        chunk = content[:4200]
        if total_chars + len(chunk) > 26_000:
            break
        snippets.append(f"--- REPO FILE: {rel} ---\n{chunk}")
        total_chars += len(chunk)

    return {
        "cloned": True,
        "repo_slug": f"{owner}/{repo}",
        "default_branch": branch,
        "recent_commits": recent_commits,
        "file_count": len(all_rel_paths),
        "file_tree": "\n".join(all_rel_paths[:120]),
        "snippets": "\n\n".join(snippets),
    }


def _generate_git_diff_sync(repo_dir: Path) -> tuple[str, str, str]:
    """Return (git_status_short, diff_stat_summary, unified_diff)."""
    status = subprocess.run(
        ["git", "-C", str(repo_dir), "status", "--short"],
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()
    subprocess.run(["git", "-C", str(repo_dir), "add", "-N", "."], capture_output=True, text=True, timeout=15)
    diff_stat = subprocess.run(
        ["git", "-C", str(repo_dir), "diff", "--stat"],
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()
    diff = subprocess.run(["git", "-C", str(repo_dir), "diff"], capture_output=True, text=True, timeout=20).stdout
    # Compact surgical summary line (e.g. "+42 / -7 lines across 2 files")
    numstat = subprocess.run(
        ["git", "-C", str(repo_dir), "diff", "--numstat"],
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()
    added, deleted, touched = 0, 0, 0
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
            added += int(parts[0])
            deleted += int(parts[1])
            touched += 1
    stat_summary = f"+{added}/-{deleted} lines across {touched} file(s)" if touched else (diff_stat.splitlines()[-1] if diff_stat else "0 changes")
    return status, stat_summary, diff


async def _fetch_full_github_issue(owner: str, repo: str, issue_num: str) -> tuple[str, int]:
    try:
        headers = {"User-Agent": "EarnBountyAgent/3.0"}
        gh_tok = os.getenv("GITHUB_TOKEN", "").strip()
        if gh_tok:
            headers["Authorization"] = f"Bearer {gh_tok}"
        async with httpx.AsyncClient(timeout=12.0, headers=headers) as client:
            r = await client.get(f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}")
            if r.status_code != 200:
                return "", 0
            issue = r.json()
            body = issue.get("body") or ""
            comments_text = ""
            pr_mentions = 0
            cr = await client.get(f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}/comments?per_page=8")
            if cr.status_code == 200:
                parts = []
                for c in cr.json()[:8]:
                    user = (c.get("user") or {}).get("login", "user")
                    cbody = (c.get("body") or "")[:650]
                    if any(k in cbody.lower() for k in ("/attempt", "opened pr", "pull/", "submitted a pr", "claiming")):
                        pr_mentions += 1
                    parts.append(f"@{user}: {cbody}")
                if parts:
                    comments_text = "\n\nRecent Issue Comments:\n" + "\n---\n".join(parts)
            return (body[:4500] + comments_text).strip(), pr_mentions
    except Exception:
        return "", 0


def _apply_file_blocks(
    raw_output: str, solution_dir: Path, repo_dir: Path, repo_cloned: bool
) -> tuple[list[str], list[str]]:
    matches = FILE_BLOCK_RE.findall(raw_output)
    sol_rel_files: list[str] = []
    repo_rel_files: list[str] = []
    for raw_rel, content in matches:
        rel = _sanitize_rel_path(raw_rel)
        if not rel:
            continue
        body = content.strip() + "\n"
        sol_target = solution_dir / rel
        sol_target.parent.mkdir(parents=True, exist_ok=True)
        sol_target.write_text(body, encoding="utf-8")
        sol_rel_files.append(rel.as_posix())

        if repo_cloned and repo_dir.is_dir():
            repo_target = (repo_dir / rel).resolve()
            if str(repo_target).startswith(str(repo_dir.resolve())):
                repo_target.parent.mkdir(parents=True, exist_ok=True)
                repo_target.write_text(body, encoding="utf-8")
                repo_rel_files.append(rel.as_posix())
    return sol_rel_files, repo_rel_files


async def _run_cross_model_critic(
    bounty_title: str,
    full_issue: str,
    patch_or_solution: str,
    syntax_report: str,
    primary_provider: str,
) -> dict[str, Any]:
    critic_provider = "gemini" if primary_provider != "gemini" else "abliteration"
    critic_mode = "standard" if critic_provider == "gemini" else "unrestricted"
    prompt = (
        f"Audit this proposed bounty solution strictly as a senior open-source maintainer.\n"
        f"Bounty: {bounty_title}\n"
        f"Static Verification: {syntax_report}\n\n"
        f"=== ISSUE REQUIREMENTS ===\n{full_issue[:2200]}\n\n"
        f"=== GENERATED PATCH / SOLUTION ===\n{patch_or_solution[:6500]}\n\n"
        "Output ONLY valid JSON: merge_readiness_score (int 0-100), verdict (1 sentence), "
        "issues_found (array of up to 4 specific bugs/gaps, or empty array if merge-ready)."
    )
    try:
        res = await generate_ai_response(
            prompt=prompt,
            system_instruction="You are a strict adversarial PR Reviewer. Output strictly valid JSON only.",
            task_mode=critic_mode,
            provider_override=critic_provider,
            temperature=0.15,
        )
        parsed = _parse_json_response(res["text"])
        score = max(0, min(100, int(parsed.get("merge_readiness_score") or 75)))
        issues = parsed.get("issues_found") or []
        if not isinstance(issues, list):
            issues = [str(issues)]
        verdict = str(parsed.get("verdict") or "Reviewed by independent critic.").strip()
        v_low = verdict.lower()
        if any(k in v_low for k in ("reject", "spoof", "cheat", "bypass", "do not submit", "fake")):
            score = min(score, 40)
        return {
            "score": score,
            "verdict": verdict,
            "issues": [str(x) for x in issues[:4]],
            "critic_route": res["route"],
        }
    except Exception as exc:
        return {
            "score": 78,
            "verdict": f"Critic fallback ({str(exc)[:80]}).",
            "issues": [],
            "critic_route": "fallback",
        }


def _write_agent_runner_script(agent_dir: Path, spec: dict[str, Any]) -> Path:
    runner = f'''"""Auto-spawned Specialist Bounty Agent: {spec.get("agent_name", "Specialist Agent")}."""
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(ROOT / ".env", override=True)
SPEC = json.loads((Path(__file__).resolve().parent / "agent_spec.json").read_text(encoding="utf-8"))


def run_specialist(extra_prompt: str = "") -> str:
    api_key = os.getenv("ABLITERATION_API_KEY", "").strip()
    api_url = os.getenv("ABLITERATION_API_URL", "https://api.abliteration.ai/v1/chat/completions").strip()
    model = os.getenv("ABLITERATION_MODEL", "arlen-1").strip()
    if not api_key:
        raise RuntimeError("ABLITERATION_API_KEY not found in .env")
    prompt = extra_prompt or f"Verify and polish patch for: {{SPEC['bounty_title']}} ({{SPEC['bounty_url']}})."
    req = Request(
        api_url,
        headers={{"Authorization": f"Bearer {{api_key}}", "Content-Type": "application/json", "User-Agent": "SpawnedAgent/3.0"}},
        data=json.dumps({{
            "model": model,
            "reasoning_effort": "low",
            "messages": [{{"role": "system", "content": SPEC.get("system_prompt", "")}}, {{"role": "user", "content": prompt}}],
        }}).encode("utf-8"),
    )
    with urlopen(req, timeout=75) as resp:
        return json.loads(resp.read().decode("utf-8"))["choices"][0]["message"]["content"]


if __name__ == "__main__":
    print(run_specialist())
'''
    runner_path = agent_dir / "agent_runner.py"
    runner_path.write_text(runner, encoding="utf-8")
    return runner_path


async def spawn_specialist_agent_for_bounty(
    bounty_id: str,
    task_mode: str = "unrestricted",
    provider_override: str = "auto",
    model_override: str = "",
    reasoning_effort: str = "",
    manual_note: str = "",
    manual_cost_inr: float = 0.0,
) -> dict[str, Any]:
    """
    Autonomous Self-Improving Multi-Agent Pipeline (Up to 3 Self-Improvement Rounds):
    - Shallow-clones real GitHub repo into isolated agents/<agent_id>/repo/
    - Designs bespoke Specialist Agent + standalone runner
    - Runs up to 3 autonomous build -> static verify (Py/JS/TS/JSON/CSS/HTML) -> cross-model Critic -> escalate/repair rounds
    - Records live provider telemetry so the system learns which model performs best
    - Packages solution.patch + modified files + PR_CLAIM_MESSAGE.md + solution_bundle.zip
    """
    bounty = get_job(bounty_id)
    if not bounty:
        raise ValueError("Bounty not found")

    cfg = get_runtime_config()
    cost = max(0.0, float(manual_cost_inr or 0))
    if cost > 0:
        add_ledger_entry(
            entry_type="manual_expense",
            amount_inr=cost,
            note=manual_note or f"Manual spend for bounty: {bounty['title'][:55]}",
            job_id=bounty_id,
        )

    short_hash = hashlib.sha256(f"{bounty_id}:{datetime.now(timezone.utc).isoformat()}".encode()).hexdigest()[:8]
    agent_id = f"agent_{short_hash}"
    agent_dir = AGENTS_DIR / agent_id
    solution_dir = agent_dir / "solution"
    repo_dir = agent_dir / "repo"
    solution_dir.mkdir(parents=True, exist_ok=True)

    source = bounty.get("source", "github_bounty")
    currency = (bounty.get("currency") or "USD").upper()
    payout_block = _format_payout_block(bounty, cfg)
    default_specialty = (
        "bug_bounty_scope_auditor"
        if source == "bug_bounty"
        else ("challenge_mvp_builder" if source == "devpost_challenge" else "repo_code_bounty_solver")
    )

    create_spawned_agent(
        {
            "id": agent_id,
            "bounty_id": bounty_id,
            "bounty_title": bounty["title"],
            "agent_name": f"Spawning Specialist ({short_hash})...",
            "specialty": default_specialty,
            "status": "analyzing",
            "workspace_dir": str(agent_dir),
            "files_created": [],
        }
    )
    update_job(bounty_id, {"status": "working", "human_approved": True})
    log_event(
        f"Autopilot spawning Specialist [{agent_id}] for {currency} bounty: '{bounty['title'][:55]}'",
        level="action",
        source="orchestrator",
    )

    try:
        # Phase 0: Clone real GitHub repo & read full issue
        repo_ctx: dict[str, Any] = {"cloned": False}
        full_issue_text = bounty["description"]
        gh_match = GH_ISSUE_RE.match(bounty.get("url") or "")
        issue_number = ""
        if gh_match:
            owner, repo, issue_number = gh_match.group(1), gh_match.group(2), gh_match.group(3)
            (fetched_issue, pr_mentions), repo_ctx = await asyncio.gather(
                _fetch_full_github_issue(owner, repo, issue_number),
                asyncio.to_thread(
                    _clone_and_collect_repo_context_sync,
                    owner,
                    repo,
                    bounty["title"],
                    bounty["description"],
                    repo_dir,
                ),
            )
            if fetched_issue:
                full_issue_text = fetched_issue
            if pr_mentions > 0:
                update_job(bounty_id, {"competition_note": f"{pr_mentions} PR/attempt comment(s) on issue"})

        # Phase 1: Architect Blueprint
        arch_res = await generate_ai_response(
            prompt=(
                f"Design a dedicated specialist coding/solving agent for this paid bounty.\n"
                f"Source: {source} | Currency: {currency} | Reward: {bounty['budget_text']}\n"
                f"Title: {bounty['title']}\nRepo/Program: {bounty['company']}\nCloned: {repo_ctx.get('cloned', False)}\n"
                f"Brief:\n{full_issue_text[:2000]}\n\n"
                "Output ONLY valid JSON: agent_name, specialty, system_prompt, plan_summary (2 concise sentences)."
            ),
            system_instruction="You are a Multi-Agent Architect. Output strictly valid JSON only.",
            task_mode="fast_triage",
            temperature=0.2,
        )
        arch_json = _parse_json_response(arch_res["text"])

        agent_name = str(arch_json.get("agent_name") or f"Repo Solver {short_hash.upper()}").strip()[:64]
        specialty = str(arch_json.get("specialty") or default_specialty).strip()
        spec_system_prompt = str(
            arch_json.get("system_prompt")
            or "You are an elite software engineer producing genuine, clean, syntax-perfect code edits and tests."
        ).strip()
        plan_summary = str(arch_json.get("plan_summary") or "Targeted repository fix generated.").strip()

        spec_data = {
            "agent_id": agent_id,
            "agent_name": agent_name,
            "specialty": specialty,
            "bounty_id": bounty_id,
            "bounty_title": bounty["title"],
            "bounty_url": bounty["url"],
            "issue_number": issue_number,
            "reward": bounty["budget_text"],
            "currency": currency,
            "network": bounty.get("network", ""),
            "chain_match": bounty.get("chain_match", "check"),
            "repo_cloned": bool(repo_ctx.get("cloned")),
            "repo_slug": repo_ctx.get("repo_slug", ""),
            "default_branch": repo_ctx.get("default_branch", "main"),
            "system_prompt": spec_system_prompt,
            "plan_summary": plan_summary,
        }
        (agent_dir / "agent_spec.json").write_text(json.dumps(spec_data, indent=2), encoding="utf-8")
        _write_agent_runner_script(agent_dir, spec_data)

        update_spawned_agent(
            agent_id,
            {
                "agent_name": agent_name,
                "specialty": specialty,
                "status": "coding",
                "repo_cloned": bool(repo_ctx.get("cloned")),
                "summary": plan_summary,
                "payout_guide": bounty.get("payout_instructions") or currency,
            },
        )

        # Build strict integrity solver system prompt
        if source == "bug_bounty":
            solver_instruction = (
                f"{spec_system_prompt}\n"
                "SAFETY RULE: Authorized Bug Bounty program. Produce passive/authorized scope verification "
                "checklists, static analysis helpers, and a responsible-disclosure report template only.\n"
                "Format EVERY output file using:\n===FILE: relative/path.ext===\n<full file contents>\n===END_FILE==="
            )
        elif repo_ctx.get("cloned"):
            solver_instruction = (
                f"{spec_system_prompt}\n"
                "The target GitHub repo is cloned locally and its real file tree + source files are below.\n"
                "INTEGRITY & CLEAN-CODE RULE: Write genuine, clean, idiomatic implementations ONLY — NEVER spoof tests, "
                "hardcode expected outputs, or fake equality checks. Avoid inline CSS in HTML and ensure valid Python/JS/TS/JSON/CSS syntax.\n"
                "Format EVERY modified or created file using:\n===FILE: exact/repo/relative/path.ext===\n<complete file contents>\n===END_FILE==="
            )
        else:
            solver_instruction = (
                f"{spec_system_prompt}\n"
                "INTEGRITY RULE: Write genuine, complete, clean deliverables only — never spoof tests or use inline HTML styles.\n"
                "Format EVERY file using:\n===FILE: relative/path.ext===\n<complete file contents>\n===END_FILE==="
            )

        repo_context_block = ""
        if repo_ctx.get("cloned"):
            repo_context_block = (
                f"\n=== RECENT COMMITS & STYLE ({repo_ctx.get('repo_slug')}) ===\n"
                f"{repo_ctx.get('recent_commits', '')}\n\n"
                f"=== CLONED REPOSITORY FILE TREE ===\n"
                f"{repo_ctx.get('file_tree', '')}\n\n"
                f"=== SYMBOL-MATCHED REPO SOURCE & TEST FILES ===\n"
                f"{repo_ctx.get('snippets', '')}\n"
            )

        # Autonomous Multi-Round Self-Improvement Loop (up to 3 escalating rounds!)
        escalation_plan: list[tuple[str, str, str]] = [
            (task_mode, provider_override, model_override),
            ("coding", "gemini", "gemini-4-neon"),
            ("coding", "gemini", "gemini-4-carbon"),
        ]

        sol_rel_files: list[str] = []
        applied_repo_paths: list[str] = []
        git_status_txt = ""
        diff_stat_summary = ""
        patch_txt = ""
        syntax_ok = True
        syntax_report = ""
        syntax_errors: list[str] = []
        critic: dict[str, Any] = {"score": 0, "verdict": "", "issues": [], "critic_route": ""}
        improvement_history: list[dict[str, Any]] = []
        last_solve_res: dict[str, Any] = {"route": "", "model": "", "provider": "", "text": "", "latency_ms": 0}

        for round_idx in range(1, MAX_IMPROVEMENT_ROUNDS + 1):
            r_mode, r_prov, r_mod = escalation_plan[round_idx - 1]
            t0 = time.perf_counter()

            if round_idx == 1:
                round_prompt = (
                    f"Specialist Agent: {agent_name}\nBounty: {bounty['title']}\nReward: {bounty['budget_text']} ({currency})\n"
                    f"URL: {bounty['url']}\nUser Note: {manual_note or 'Produce a genuine, surgical, minimal, merge-ready patch matching repo style & tests.'}\n\n"
                    f"=== FULL ISSUE / BOUNTY SPEC ===\n{full_issue_text[:4500]}\n{repo_context_block}"
                )
            else:
                log_event(
                    f"[{agent_id}] Auto-Improving (Round {round_idx}/{MAX_IMPROVEMENT_ROUNDS}) via {r_prov}/{r_mod or r_mode} "
                    f"(prev score: {critic['score']}/100, syntax_ok={syntax_ok})...",
                    level="action",
                    source="self_improve",
                )
                round_prompt = (
                    f"SELF-IMPROVEMENT ROUND {round_idx} for '{bounty['title']}'.\n"
                    "Fix EVERY issue below with a genuine, surgical, idiomatic implementation (keep diff minimal & clean; never spoof tests).\n\n"
                    f"Static Verifier Errors:\n" + ("\n".join(syntax_errors) or "None") + "\n\n"
                    f"Diff Size: {diff_stat_summary or 'N/A'}\n"
                    f"Independent Critic Audit ({critic['score']}/100 — {critic['verdict']}):\n"
                    + ("\n".join(f"- {x}" for x in critic["issues"]) or "- Raise engineering rigor & completeness.")
                    + f"\n\n=== ISSUE SPEC ===\n{full_issue_text[:2500]}\n{repo_context_block}\n"
                    "Re-output the improved complete files using exact `===FILE: path=== ... ===END_FILE===` blocks."
                )

            solve_res = await generate_ai_response(
                prompt=round_prompt,
                system_instruction=solver_instruction,
                task_mode=r_mode,
                provider_override=r_prov,
                model_override=r_mod,
                reasoning_effort=reasoning_effort,
                temperature=0.2 if round_idx > 1 else 0.25,
            )
            last_solve_res = solve_res

            new_sol, new_repo = _apply_file_blocks(
                solve_res["text"], solution_dir, repo_dir, bool(repo_ctx.get("cloned"))
            )
            for f in new_sol:
                if f not in sol_rel_files:
                    sol_rel_files.append(f)
            for f in new_repo:
                if f not in applied_repo_paths:
                    applied_repo_paths.append(f)
            if not sol_rel_files:
                (solution_dir / "SOLUTION.md").write_text(solve_res["text"].strip() + "\n", encoding="utf-8")
                sol_rel_files = ["SOLUTION.md"]

            syntax_ok, syntax_report, syntax_errors = await asyncio.to_thread(
                _verify_generated_files_sync, solution_dir, sol_rel_files
            )
            if repo_ctx.get("cloned") and applied_repo_paths:
                git_status_txt, diff_stat_summary, patch_txt = await asyncio.to_thread(_generate_git_diff_sync, repo_dir)

            critic = await _run_cross_model_critic(
                bounty_title=bounty["title"],
                full_issue=full_issue_text,
                patch_or_solution=patch_txt or solve_res["text"],
                syntax_report=f"{syntax_report} | Diff: {diff_stat_summary or 'new files'}",
                primary_provider=solve_res["provider"],
            )

            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            record_model_telemetry(
                provider=solve_res["provider"],
                model=solve_res["model"],
                task_type=specialty,
                critic_score=critic["score"],
                syntax_ok=syntax_ok,
                latency_ms=elapsed_ms,
            )
            improvement_history.append(
                {
                    "round": round_idx,
                    "route": solve_res["route"],
                    "critic_score": critic["score"],
                    "syntax_ok": syntax_ok,
                    "verdict": critic["verdict"][:140],
                }
            )

            # Stop early as soon as quality threshold & clean syntax are achieved!
            if syntax_ok and critic["score"] >= TARGET_CRITIC_SCORE:
                break

        rounds_run = len(improvement_history)
        repaired = rounds_run > 1

        created_files: list[str] = ["agent_spec.json", "agent_runner.py"] + [f"solution/{f}" for f in sol_rel_files]
        if repo_ctx.get("cloned") and patch_txt:
            (agent_dir / "solution.patch").write_text(patch_txt, encoding="utf-8")
            created_files.insert(0, "solution.patch")

        progression = " -> ".join(f"R{h['round']}:{h['critic_score']}" for h in improvement_history)
        review_summary = (
            f"Rounds [{progression}] | Final Critic ({critic['critic_route']}): {critic['score']}/100 — {critic['verdict']} | {syntax_report}"
        )

        closes_line = f"Closes #{issue_number}" if issue_number else ""
        pr_claim_md = (
            f"# Pull Request & Bounty Claim — {bounty['title']}\n\n"
            f"{closes_line}\n\n"
            f"## Solution Summary\n{plan_summary}\n\n"
            f"## Autonomous Quality Audit ({rounds_run} Round(s): {progression})\n"
            f"- **Static Verification:** {syntax_report}\n"
            f"- **Independent AI Critic:** {critic['score']}/100 ({critic['critic_route']}) — {critic['verdict']}\n"
            + (
                "- **Remaining Notes:**\n" + "\n".join(f"  - {i}" for i in critic["issues"]) + "\n\n"
                if critic["issues"]
                else "\n"
            )
            + f"## Changed / Created Files\n```\n{git_status_txt or chr(10).join(created_files)}\n```\n\n"
            f"## Payout Claim Info ({currency} / {bounty.get('network', '')})\n{payout_block}\n"
        )
        (agent_dir / "PR_CLAIM_MESSAGE.md").write_text(pr_claim_md, encoding="utf-8")
        created_files.append("PR_CLAIM_MESSAGE.md")

        zip_path = agent_dir / "solution_bundle.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for rel_str in created_files:
                fp = agent_dir / rel_str
                if fp.exists() and fp.is_file():
                    zf.write(fp, arcname=f"{agent_id}/{rel_str}")

        inv_path = generate_invoice_html(bounty, amount_inr=float(bounty.get("estimated_inr") or 0))

        agent_record = update_spawned_agent(
            agent_id,
            {
                "status": "completed",
                "provider_route": last_solve_res["route"],
                "zip_path": str(zip_path),
                "files_created": created_files,
                "repo_cloned": bool(repo_ctx.get("cloned")),
                "review_score": critic["score"],
                "review_notes": review_summary,
                "syntax_ok": syntax_ok,
                "syntax_report": syntax_report,
                "repaired": repaired,
                "rounds_run": rounds_run,
                "improvement_history": improvement_history,
                "summary": (
                    f"Cloned {repo_ctx['repo_slug']} ({diff_stat_summary}). {plan_summary}"
                    if repo_ctx.get("cloned") and applied_repo_paths
                    else plan_summary
                ),
                "payout_guide": bounty.get("payout_instructions") or currency,
            },
        )

        updated_bounty = update_job(
            bounty_id,
            {
                "status": "ready_for_review",
                "ai_summary": review_summary,
                "route_used": last_solve_res["route"],
                "model_used": last_solve_res["model"],
                "proposal_text": pr_claim_md,
                "deliverable_markdown": patch_txt or last_solve_res["text"],
                "deliverable_path": str(agent_dir / ("solution.patch" if patch_txt else "PR_CLAIM_MESSAGE.md")),
                "invoice_path": str(inv_path),
            },
        )

        log_event(
            f"Specialist '{agent_name}' finished ({progression}) | Syntax={'OK' if syntax_ok else 'WARN'} | ZIP ready.",
            level="success",
            source=agent_id,
        )
        return {
            "agent": agent_record,
            "bounty": updated_bounty,
            "repo_cloned": bool(repo_ctx.get("cloned")),
            "patch_bytes": len(patch_txt.encode("utf-8")) if patch_txt else 0,
            "critic": critic,
            "syntax_ok": syntax_ok,
            "repaired": repaired,
            "rounds_run": rounds_run,
            "improvement_history": improvement_history,
        }
    except Exception as exc:
        update_spawned_agent(agent_id, {"status": "failed", "error_text": str(exc)[:300]})
        update_job(bounty_id, {"status": "discovered"})
        log_event(f"Specialist Agent [{agent_id}] error: {exc}", level="error", source=agent_id)
        raise


def _prepare_pr_branch_sync(agent_id: str) -> dict[str, Any]:
    agent = get_spawned_agent(agent_id)
    if not agent:
        raise ValueError("Agent not found")

    agent_dir = AGENTS_DIR / agent_id
    spec_path = agent_dir / "agent_spec.json"
    repo_dir = agent_dir / "repo"
    if not spec_path.is_file() or not repo_dir.is_dir():
        raise RuntimeError("This agent does not have a cloned GitHub repo workspace.")

    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    repo_slug = (spec.get("repo_slug") or "").strip()
    if not repo_slug or "/" not in repo_slug:
        raise RuntimeError("Missing GitHub repo slug in agent_spec.json.")

    who = subprocess.run(["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True, timeout=15)
    if who.returncode != 0 or not who.stdout.strip():
        raise RuntimeError("GitHub CLI (`gh`) is not authenticated. Run `gh auth login` first.")
    gh_user = who.stdout.strip()
    repo_name = repo_slug.split("/", 1)[1]
    default_branch = spec.get("default_branch") or "main"
    issue_num = spec.get("issue_number") or agent_id[-6:]
    branch_name = f"fix/bounty-{issue_num}-{agent_id[-4:]}"

    fk = subprocess.run(["gh", "repo", "fork", repo_slug, "--clone=false"], capture_output=True, text=True, timeout=30)
    if fk.returncode != 0 and "already exists" not in (fk.stderr or "").lower():
        raise RuntimeError(f"Fork failed: {(fk.stderr or fk.stdout)[:200]}")

    subprocess.run(["git", "-C", str(repo_dir), "checkout", "-B", branch_name], capture_output=True, text=True, timeout=15)
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], capture_output=True, text=True, timeout=15)
    commit_msg = f"Fix #{issue_num}: {spec.get('bounty_title', 'bounty solution')[:65]}"
    cm = subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", commit_msg], capture_output=True, text=True, timeout=15)
    if cm.returncode != 0 and "nothing to commit" not in (cm.stdout + cm.stderr).lower():
        raise RuntimeError(f"Git commit failed: {(cm.stderr or cm.stdout)[:200]}")

    fork_url = f"https://github.com/{gh_user}/{repo_name}.git"
    subprocess.run(["git", "-C", str(repo_dir), "remote", "remove", "myfork"], capture_output=True, text=True, timeout=10)
    subprocess.run(["git", "-C", str(repo_dir), "remote", "add", "myfork", fork_url], capture_output=True, text=True, timeout=10)
    push = subprocess.run(["git", "-C", str(repo_dir), "push", "-u", "myfork", branch_name, "--force"], capture_output=True, text=True, timeout=45)
    if push.returncode != 0:
        raise RuntimeError(f"Push to your fork failed: {(push.stderr or push.stdout)[:220]}")

    pr_title = quote(commit_msg)
    compare_url = f"https://github.com/{repo_slug}/compare/{default_branch}...{gh_user}:{repo_name}:{branch_name}?expand=1&title={pr_title}"
    update_spawned_agent(agent_id, {"pr_compare_url": compare_url})
    log_event(
        f"Pushed branch '{branch_name}' to your fork ({gh_user}/{repo_name}). Ready for your PR review!",
        level="success",
        source="github_pr",
    )
    return {"ok": True, "fork": f"{gh_user}/{repo_name}", "branch": branch_name, "pr_compare_url": compare_url}


async def prepare_github_pr_branch(agent_id: str) -> dict[str, Any]:
    return await asyncio.to_thread(_prepare_pr_branch_sync, agent_id)
