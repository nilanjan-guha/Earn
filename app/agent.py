from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import qrcode

from app.ai_router import generate_ai_response
from app.config import AGENTS_DIR, DELIVERABLES_DIR, get_runtime_config
from app.db import (
    add_ledger_entry,
    create_spawned_agent,
    get_job,
    log_event,
    update_job,
    update_spawned_agent,
)

JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")
FILE_BLOCK_RE = re.compile(r"===FILE:\s*([^\r\n=]+?)\s*===\r?\n([\s\S]*?)===END_FILE===", re.MULTILINE)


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
    img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def generate_invoice_html(
    job: dict[str, Any],
    amount_inr: float = 0.0,
    custom_note: str = "",
) -> Path:
    cfg = get_runtime_config()
    upi_id = cfg["user_upi_id"]
    payee_name = cfg["user_payee_name"] or "Independent Developer"
    note = custom_note or f"Bounty: {job.get('title', 'Bounty Deliverable')[:45]}"
    upi_uri = build_upi_uri(upi_id, payee_name, amount_inr, note) if upi_id else ""

    qr_img_tag = "<p style='color:#b45309;'>Set USER_UPI_ID in .env to embed a scannable UPI QR code.</p>"
    if upi_uri:
        png_bytes = generate_upi_qr_png(upi_uri)
        b64 = base64.b64encode(png_bytes).decode("ascii")
        qr_img_tag = (
            f"<img src='data:image/png;base64,{b64}' alt='UPI QR Code' "
            f"style='width:210px;height:210px;border:1px solid #e2e8f0;border-radius:12px;padding:8px;background:#fff;' />"
        )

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
  .card {{ max-width: 720px; margin: 0 auto; background: #fff; border: 1px solid #e2e8f0; border-radius: 16px; padding: 32px; box-shadow: 0 10px 30px rgba(15,23,42,.06); }}
  .top {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 1px solid #e2e8f0; padding-bottom: 20px; margin-bottom: 24px; }}
  h1 {{ margin: 0 0 6px 0; font-size: 24px; }}
  .muted {{ color: #64748b; font-size: 14px; }}
  .pill {{ display: inline-block; background: #ecfdf5; color: #047857; font-weight: 600; padding: 6px 12px; border-radius: 999px; font-size: 13px; }}
  table {{ width: 100%; border-collapse: collapse; margin: 20px 0; }}
  th, td {{ text-align: left; padding: 12px; border-bottom: 1px solid #e2e8f0; }}
  th {{ color: #475569; font-size: 13px; text-transform: uppercase; }}
  .pay-box {{ display: flex; gap: 24px; align-items: center; background: #f1f5f9; border-radius: 12px; padding: 20px; margin-top: 24px; flex-wrap: wrap; }}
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
          <th style="text-align:right;">Amount (INR)</th>
        </tr>
      </thead>
      <tbody>
        <tr>
          <td>
            <strong>{html.escape(job.get('title', ''))}</strong><br />
            <span class="muted">{html.escape(note)}</span>
          </td>
          <td>{html.escape(job.get('company') or job.get('source', 'Direct'))}</td>
          <td style="text-align:right;font-weight:700;font-size:16px;">{amount_display}</td>
        </tr>
      </tbody>
    </table>
    <div class="pay-box">
      <div>{qr_img_tag}</div>
      <div style="flex:1;min-width:240px;">
        <div style="font-weight:700;font-size:16px;margin-bottom:4px;">Pay Directly via UPI</div>
        <div class="muted">Scan with GPay, PhonePe, Paytm, or BHIM, or pay to this UPI ID:</div>
        <div class="upi-id">{html.escape(upi_id or 'NOT SET IN .env')}</div>
        <div class="muted" style="margin-top:6px;">Payee Name: {html.escape(payee_name)}</div>
        {f"<a class='btn no-print' href='{html.escape(upi_uri)}'>Open UPI App</a>" if upi_uri else ""}
      </div>
    </div>
  </div>
</body>
</html>
"""
    inv_path.write_text(doc, encoding="utf-8")
    update_job(
        job["id"],
        {
            "invoice_amount_inr": float(amount_inr),
            "invoice_path": str(inv_path),
        },
    )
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
    if not cleaned or ".." in cleaned.split("/"):
        return None
    cleaned = re.sub(r"[^a-zA-Z0-9._/\-]", "_", cleaned)
    parts = [p for p in cleaned.split("/") if p and p not in {".", ".."}]
    if not parts:
        return None
    return Path(*parts[:4])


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

    prompt = extra_prompt or (
        f"Refine and verify the solution for bounty: {{SPEC['bounty_title']}} ({{SPEC['bounty_url']}})."
    )
    req = Request(
        api_url,
        headers={{
            "Authorization": f"Bearer {{api_key}}",
            "Content-Type": "application/json",
            "User-Agent": "SpawnedSpecialistAgent/1.0",
        }},
        data=json.dumps({{
            "model": model,
            "reasoning_effort": "low",
            "messages": [
                {{"role": "system", "content": SPEC.get("system_prompt", "")}},
                {{"role": "user", "content": prompt}},
            ],
        }}).encode("utf-8"),
    )
    with urlopen(req, timeout=75) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


if __name__ == "__main__":
    print(f"Running {{SPEC['agent_name']}} for {{SPEC['bounty_title']}}...")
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
    Dynamic Multi-Agent Spawner:
    1. Architect designs a bespoke specialist sub-agent for THIS exact bounty.
    2. Creates a dedicated agent workspace in agents/<agent_id>/ with agent_spec.json & runnable agent_runner.py.
    3. Executes the specialist agent to generate actual runnable solution files inside agents/<agent_id>/solution/.
    4. Packages SUBMISSION_GUIDE.md + UPI settlement invoice + solution_bundle.zip ready for human PR/claim.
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
    solution_dir.mkdir(parents=True, exist_ok=True)

    source = bounty.get("source", "github_bounty")
    default_specialty = (
        "bug_bounty_scope_auditor"
        if source == "bug_bounty"
        else ("challenge_mvp_builder" if source == "devpost_challenge" else "code_bounty_solver")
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
        f"Orchestrator spawning new Specialist Agent [{agent_id}] for: '{bounty['title'][:55]}'",
        level="action",
        source="orchestrator",
    )

    try:
        # Phase 1: Fast Architect Blueprint (Cloudflare AI / Gemini fast triage)
        arch_prompt = (
            f"Design a dedicated specialist AI coding/research agent to solve this paid bounty.\n"
            f"Bounty Source: {source}\n"
            f"Title: {bounty['title']}\n"
            f"Repo/Program: {bounty['company']}\n"
            f"Reward: {bounty['budget_text']}\n"
            f"URL: {bounty['url']}\n"
            f"Brief:\n{bounty['description'][:2000]}\n\n"
            "Output ONLY valid JSON with keys:\n"
            "agent_name (short cool specialist title, e.g. 'Python Async Patch Agent'), "
            "specialty ('code_bounty_solver'|'bug_bounty_scope_auditor'|'challenge_mvp_builder'), "
            "system_prompt (concise expert system instruction for this specialist agent), "
            "plan_summary (2 sentences explaining the solution architecture), "
            "payout_channel (exact legal payout path for this platform, e.g. 'GitHub PR + Algora/Polar/USDC claim' or 'HackerOne official report submission' or 'Devpost prize submission')."
        )
        arch_res = await generate_ai_response(
            prompt=arch_prompt,
            system_instruction="You are a Multi-Agent Architect. Output strictly valid JSON only.",
            task_mode="fast_triage",
            temperature=0.2,
        )
        arch_json = _parse_json_response(arch_res["text"])

        agent_name = str(arch_json.get("agent_name") or f"Bounty Solver {short_hash.upper()}").strip()[:64]
        specialty = str(arch_json.get("specialty") or default_specialty).strip()
        spec_system_prompt = str(
            arch_json.get("system_prompt")
            or "You are an elite software engineer and bounty solver creating complete, clean, working code files."
        ).strip()
        plan_summary = str(arch_json.get("plan_summary") or "Autonomous specialist solution generated.").strip()
        payout_channel = str(
            arch_json.get("payout_channel")
            or (
                "Submit verified responsible-disclosure report on HackerOne"
                if source == "bug_bounty"
                else ("Submit working project on Devpost" if source == "devpost_challenge" else "Open Pull Request on GitHub & claim bounty via repo reward link")
            )
        ).strip()

        spec_data = {
            "agent_id": agent_id,
            "agent_name": agent_name,
            "specialty": specialty,
            "bounty_id": bounty_id,
            "bounty_title": bounty["title"],
            "bounty_url": bounty["url"],
            "reward": bounty["budget_text"],
            "system_prompt": spec_system_prompt,
            "plan_summary": plan_summary,
            "payout_channel": payout_channel,
            "user_upi_id": cfg["user_upi_id"],
            "user_payee_name": cfg["user_payee_name"],
            "architect_route": arch_res["route"],
        }
        (agent_dir / "agent_spec.json").write_text(json.dumps(spec_data, indent=2), encoding="utf-8")
        _write_agent_runner_script(agent_dir, spec_data)

        update_spawned_agent(
            agent_id,
            {
                "agent_name": agent_name,
                "specialty": specialty,
                "status": "coding",
                "summary": plan_summary,
                "payout_guide": payout_channel,
            },
        )
        log_event(
            f"Spawned '{agent_name}' in agents/{agent_id}/ — now writing real solution code...",
            level="info",
            source=agent_id,
        )

        # Phase 2: Specialist Agent Generates Real Code Files + Submission Guide
        if source == "bug_bounty":
            solver_instruction = (
                f"{spec_system_prompt}\n"
                "IMPORTANT SAFETY RULE: This is an authorized public HackerOne Bug Bounty program. "
                "ONLY generate passive/authorized scope-review checklists, static code/header/config verification scripts for authorized testing, "
                "and a professional HackerOne responsible-disclosure report template. NEVER generate destructive payloads or unauthorized attacks.\n"
                "Format EVERY deliverable file using exact delimiters:\n"
                "===FILE: filename.ext===\n<file contents>\n===END_FILE===\n"
                "Include at least: scope_checklist.md, passive_recon_helper.py, and hackerone_report_template.md."
            )
        else:
            solver_instruction = (
                f"{spec_system_prompt}\n"
                "Actually SOLVE this bounty/challenge by writing clean, complete, well-structured, runnable code files + tests + PR/submission guide.\n"
                "Format EVERY file using exact delimiters:\n"
                "===FILE: relative/path.ext===\n<complete file code>\n===END_FILE===\n"
                "Include working source code files, a test/verification script, and a PR_OR_SUBMISSION_README.md."
            )

        upi_line = (
            f"User receive-only UPI for direct client settlement (if applicable): {cfg['user_upi_id']} ({cfg['user_payee_name']})"
            if cfg["user_upi_id"]
            else "No USER_UPI_ID set."
        )
        solver_prompt = (
            f"Specialist Agent: {agent_name}\n"
            f"Bounty Title: {bounty['title']}\n"
            f"Repo / Program: {bounty['company']}\n"
            f"Reward: {bounty['budget_text']}\n"
            f"Official URL: {bounty['url']}\n"
            f"Payout Path: {payout_channel}\n"
            f"{upi_line}\n"
            f"Extra User Note: {manual_note or 'Build the complete ready-to-submit solution now.'}\n\n"
            f"Full Problem / Bounty Description:\n{bounty['description'][:3500]}"
        )

        solve_res = await generate_ai_response(
            prompt=solver_prompt,
            system_instruction=solver_instruction,
            task_mode=task_mode,
            provider_override=provider_override,
            model_override=model_override,
            reasoning_effort=reasoning_effort,
            temperature=0.35,
        )

        created_files: list[str] = ["agent_spec.json", "agent_runner.py"]
        matches = FILE_BLOCK_RE.findall(solve_res["text"])
        for raw_rel, content in matches:
            rel = _sanitize_rel_path(raw_rel)
            if not rel:
                continue
            target = solution_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content.strip() + "\n", encoding="utf-8")
            created_files.append(f"solution/{rel.as_posix()}")

        if not matches:
            fallback_file = solution_dir / "SOLUTION.md"
            fallback_file.write_text(solve_res["text"].strip() + "\n", encoding="utf-8")
            created_files.append("solution/SOLUTION.md")

        # Write SUBMISSION_GUIDE.md
        guide_md = (
            f"# {agent_name} — Bounty Solution & Payout Guide\n\n"
            f"- **Bounty:** {bounty['title']}\n"
            f"- **Source / Repo:** {bounty['company']} ({source})\n"
            f"- **Reward:** {bounty['budget_text']}\n"
            f"- **Official Link:** {bounty['url']}\n"
            f"- **AI Solver Route:** {solve_res['route']} ({solve_res['latency_ms']} ms)\n"
            f"- **Payout Channel:** {payout_channel}\n"
            f"- **Your Receive-Only UPI (for direct settlement / payouts):** `{cfg['user_upi_id'] or 'Not set'}` ({cfg['user_payee_name'] or ''})\n\n"
            f"## Solution Summary\n{plan_summary}\n\n"
            f"## Files Generated Inside `agents/{agent_id}/`\n"
            + "\n".join(f"- `{f}`" for f in created_files)
            + "\n\n## Next Step to Claim Reward\n"
            f"1. Review and test the generated code inside `agents/{agent_id}/solution/`.\n"
            f"2. Open {bounty['url'] or 'the bounty page'} and submit your Pull Request / challenge entry / verified report.\n"
            f"3. Once accepted, claim the reward via the platform's official payout rail (or send the generated UPI invoice for direct client bounties to `{cfg['user_upi_id']}`).\n"
        )
        guide_path = agent_dir / "SUBMISSION_GUIDE.md"
        guide_path.write_text(guide_md, encoding="utf-8")
        created_files.append("SUBMISSION_GUIDE.md")

        # Package downloadable ZIP bundle
        zip_path = agent_dir / "solution_bundle.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for rel_str in created_files:
                fp = agent_dir / rel_str
                if fp.exists() and fp.is_file():
                    zf.write(fp, arcname=f"{agent_id}/{rel_str}")

        # Also create printable UPI invoice HTML (useful for direct bounties/clients)
        inv_path = generate_invoice_html(bounty, amount_inr=float(bounty.get("estimated_inr") or 0))

        agent_record = update_spawned_agent(
            agent_id,
            {
                "status": "completed",
                "provider_route": solve_res["route"],
                "zip_path": str(zip_path),
                "files_created": created_files,
                "summary": plan_summary,
                "payout_guide": payout_channel,
            },
        )

        updated_bounty = update_job(
            bounty_id,
            {
                "status": "ready_for_review",
                "ai_summary": plan_summary,
                "route_used": solve_res["route"],
                "model_used": solve_res["model"],
                "proposal_text": guide_md,
                "deliverable_markdown": solve_res["text"],
                "deliverable_path": str(guide_path),
                "invoice_path": str(inv_path),
            },
        )

        log_event(
            f"Specialist Agent '{agent_name}' finished! Created {len(created_files)} files + ZIP in agents/{agent_id}/ via {solve_res['route']}.",
            level="success",
            source=agent_id,
        )
        return {
            "agent": agent_record,
            "bounty": updated_bounty,
            "ai_meta": {
                "architect_route": arch_res["route"],
                "solver_route": solve_res["route"],
                "latency_ms": solve_res["latency_ms"],
                "fallback_note": solve_res["fallback_note"],
            },
        }
    except Exception as exc:
        update_spawned_agent(agent_id, {"status": "failed", "error_text": str(exc)[:300]})
        update_job(bounty_id, {"status": "discovered"})
        log_event(f"Specialist Agent [{agent_id}] error: {exc}", level="error", source=agent_id)
        raise
