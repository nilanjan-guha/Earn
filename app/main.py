from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent import (
    build_upi_uri,
    generate_invoice_html,
    generate_upi_qr_png,
    spawn_specialist_agent_for_bounty,
)
from app.ai_router import check_providers_health, generate_ai_response, list_all_models
from app.config import AGENTS_DIR, BASE_DIR, get_public_config, get_runtime_config, update_env_values
from app.db import (
    add_custom_feed,
    add_ledger_entry,
    delete_custom_feed,
    get_agents_for_bounty,
    get_job,
    get_ledger_summary,
    get_spawned_agent,
    init_db,
    list_custom_feeds,
    list_jobs,
    list_logs,
    list_spawned_agents,
    log_event,
    purge_non_bounty_jobs,
    update_job,
    upsert_discovered_job,
    utc_now,
)
from app.scanner import compute_skill_fit, make_job_id, quick_scam_check, run_bounty_scan

STATIC_DIR = BASE_DIR / "static"


class OrchestratorState:
    def __init__(self) -> None:
        self.auto_scan_enabled: bool = True
        self.auto_spawn_enabled: bool = False
        self.auto_spawned_count: int = 0
        self.auto_spawn_session_cap: int = 5
        self.scanning: bool = False
        self.last_scan_at: str = ""
        self.last_result: dict[str, Any] = {}
        self._task: asyncio.Task[None] | None = None


orch = OrchestratorState()


async def _trigger_bounty_scan(sources: list[str] | None = None) -> dict[str, Any]:
    if orch.scanning:
        return {"status": "already_scanning", "last_result": orch.last_result}
    orch.scanning = True
    try:
        res = await run_bounty_scan(sources=sources)
        orch.last_scan_at = utc_now()
        orch.last_result = res

        # Optional safe Auto-Spawn Specialist Agent for top unsolved GitHub code bounty
        if orch.auto_spawn_enabled and orch.auto_spawned_count < orch.auto_spawn_session_cap:
            candidates = [
                b
                for b in list_jobs(status="discovered", source="github_bounty", limit=20)
                if b.get("scam_risk") != "high" and not get_agents_for_bounty(b["id"])
            ]
            if candidates:
                top = candidates[0]
                orch.auto_spawned_count += 1
                asyncio.create_task(
                    spawn_specialist_agent_for_bounty(
                        bounty_id=top["id"],
                        task_mode="unrestricted",
                        provider_override="auto",
                    )
                )
        return res
    finally:
        orch.scanning = False


async def _background_scout_loop() -> None:
    await asyncio.sleep(1.0)
    while True:
        try:
            if orch.auto_scan_enabled:
                await _trigger_bounty_scan()
        except Exception as exc:
            log_event(f"Scout Agent loop error: {exc}", level="error", source="scout")
        interval = get_runtime_config()["auto_scan_interval_sec"]
        await asyncio.sleep(max(30, interval))


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_db()
    removed = purge_non_bounty_jobs()
    if removed:
        log_event(f"Purged {removed} non-bounty company job listings — pure Bounty Mode active.", level="info", source="system")
    log_event("Multi-Agent Bounty Factory started (Scout Agent + Dynamic Specialist Spawner).", level="info", source="system")
    orch._task = asyncio.create_task(_background_scout_loop())
    try:
        yield
    finally:
        if orch._task:
            orch._task.cancel()


app = FastAPI(title="Earn Multi-Agent Bounty Factory", lifespan=lifespan)


@app.middleware("http")
async def disable_static_cache(request: Request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------- Request Models ----------

class SettingsUpdate(BaseModel):
    ABLITERATION_API_KEY: str | None = None
    ABLITERATION_MODEL: str | None = None
    ABLITERATION_REASONING_EFFORT: str | None = None
    GEMINI_API_KEY: str | None = None
    GEMINI_API_KEY_BACKUP: str | None = None
    GEMINI_MODEL: str | None = None
    OPENROUTER_API_KEY: str | None = None
    OPENROUTER_MODEL: str | None = None
    CLOUDFLARE_ACCOUNT_ID: str | None = None
    CLOUDFLARE_API_TOKEN: str | None = None
    CLOUDFLARE_AI_MODEL: str | None = None
    FREELLMAPI_URL: str | None = None
    FREELLMAPI_API_KEY: str | None = None
    FREELLMAPI_MODEL: str | None = None
    DEVTO_API_KEY: str | None = None
    USER_UPI_ID: str | None = None
    USER_PAYEE_NAME: str | None = None
    USER_SKILLS: str | None = None
    AUTO_SCAN_INTERVAL_SEC: str | None = None
    MANUAL_BUDGET_CAP_INR: str | None = None


class ScanRequest(BaseModel):
    sources: list[str] | None = None


class ToggleBoolRequest(BaseModel):
    enabled: bool


class SpawnAgentRequest(BaseModel):
    task_mode: str = "unrestricted"
    provider_override: str = "auto"
    model_override: str = ""
    reasoning_effort: str = ""
    manual_note: str = ""
    manual_cost_inr: float = 0.0


class CustomBountyRequest(BaseModel):
    title: str = Field(..., min_length=3, max_length=180)
    company: str = ""
    url: str = ""
    budget_text: str = "Paid Bounty"
    description: str = Field(..., min_length=10, max_length=8000)
    estimated_inr: float = 0.0


class JobStatusUpdate(BaseModel):
    status: str
    paid_amount_inr: float | None = None
    note: str = ""


class InvoiceRegenerateRequest(BaseModel):
    amount_inr: float = 0.0
    note: str = ""


class LedgerAddRequest(BaseModel):
    entry_type: str
    amount_inr: float
    note: str = ""
    job_id: str = ""


class CustomFeedRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    url: str = Field(..., min_length=8, max_length=500)


class ChatRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=12000)
    system_instruction: str = ""
    task_mode: str = "unrestricted"
    provider_override: str = "auto"
    model_override: str = ""
    reasoning_effort: str = "low"


# ---------- Core Routes ----------

@app.get("/", response_class=HTMLResponse)
async def index():
    html_file = STATIC_DIR / "index.html"
    if not html_file.exists():
        return HTMLResponse("<h1>UI not found</h1>", status_code=404)
    return FileResponse(html_file)


@app.get("/api/health")
async def health():
    return {"ok": True, "time": utc_now()}


@app.post("/api/server/shutdown")
async def shutdown_server():
    orch.auto_scan_enabled = False
    orch.auto_spawn_enabled = False
    log_event("Server shutdown requested by user.", level="warn", source="system")

    async def _stop_soon() -> None:
        await asyncio.sleep(0.35)
        os.kill(os.getpid(), signal.SIGINT)

    asyncio.create_task(_stop_soon())
    return {"ok": True, "message": "Server stopping cleanly."}


@app.get("/api/state")
async def get_state(status: str = "all", source: str = "all"):
    cfg = get_public_config()
    models = await list_all_models(force_refresh=False)
    bounties = list_jobs(status=status, source=source)
    all_bounties = list_jobs(status="all", source="all", limit=400)
    agents = list_spawned_agents(limit=80)
    counts = {
        "total": len(all_bounties),
        "github_bounty": sum(1 for b in all_bounties if b["source"] == "github_bounty"),
        "bug_bounty": sum(1 for b in all_bounties if b["source"] == "bug_bounty"),
        "devpost_challenge": sum(1 for b in all_bounties if b["source"] == "devpost_challenge"),
        "solved": sum(1 for b in all_bounties if b["status"] in {"ready_for_review", "submitted", "paid"}),
        "paid": sum(1 for b in all_bounties if b["status"] == "paid"),
        "agents_total": len(agents),
        "agents_completed": sum(1 for a in agents if a["status"] == "completed"),
        "agents_active": sum(1 for a in agents if a["status"] in {"spawning", "analyzing", "coding"}),
    }
    return {
        "config": cfg,
        "models": models,
        "scanner": {
            "auto_enabled": orch.auto_scan_enabled,
            "auto_spawn_enabled": orch.auto_spawn_enabled,
            "auto_spawned_count": orch.auto_spawned_count,
            "auto_spawn_cap": orch.auto_spawn_session_cap,
            "scanning": orch.scanning,
            "last_scan_at": orch.last_scan_at,
            "last_result": orch.last_result,
            "interval_sec": cfg["auto_scan_interval_sec"],
        },
        "counts": counts,
        "bounties": bounties,
        "agents": agents,
        "ledger": get_ledger_summary(cfg["manual_budget_cap_inr"]),
        "custom_feeds": list_custom_feeds(),
        "logs": list_logs(80),
    }


@app.get("/api/models")
async def get_models(refresh: bool = False):
    return await list_all_models(force_refresh=refresh)


@app.get("/api/providers/health")
async def providers_health():
    return await check_providers_health()


@app.post("/api/settings")
async def save_settings(payload: SettingsUpdate):
    updates = {
        k: v
        for k, v in payload.model_dump().items()
        if v is not None
        and not ((k.endswith("_API_KEY") or k.endswith("_TOKEN") or k.endswith("_BACKUP")) and v.strip() == "")
    }
    try:
        cfg = update_env_values(updates)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log_event(
        f"Saved settings to .env (UPI: {cfg['user_upi_id'] or 'not set'}, Abliteration: {cfg['abliteration_model']}, Gemini: {cfg['gemini_model']}).",
        level="success",
        source="settings",
    )
    return {"config": cfg}


@app.post("/api/scanner/scan-now")
async def scan_now(payload: ScanRequest | None = None):
    return await _trigger_bounty_scan(sources=payload.sources if payload else None)


@app.post("/api/scanner/toggle")
async def toggle_scanner(payload: ToggleBoolRequest):
    orch.auto_scan_enabled = payload.enabled
    log_event(
        f"Bounty Scout auto-scanner {'ENABLED' if payload.enabled else 'PAUSED'}.",
        level="info",
        source="scout",
    )
    return {"auto_enabled": orch.auto_scan_enabled}


@app.post("/api/agents/auto-spawn/toggle")
async def toggle_auto_spawn(payload: ToggleBoolRequest):
    orch.auto_spawn_enabled = payload.enabled
    if payload.enabled:
        orch.auto_spawned_count = 0
    log_event(
        f"Auto-Spawn Specialist Solver Agents {'ENABLED (safe cap: 5/session)' if payload.enabled else 'OFF'}.",
        level="action" if payload.enabled else "info",
        source="orchestrator",
    )
    return {"auto_spawn_enabled": orch.auto_spawn_enabled}


# ---------- Dynamic Specialist Agent Endpoints ----------

@app.post("/api/agents/spawn/{bounty_id}")
async def spawn_agent_endpoint(bounty_id: str, payload: SpawnAgentRequest):
    try:
        return await spawn_specialist_agent_for_bounty(
            bounty_id=bounty_id,
            task_mode=payload.task_mode,
            provider_override=payload.provider_override,
            model_override=payload.model_override,
            reasoning_effort=payload.reasoning_effort,
            manual_note=payload.manual_note,
            manual_cost_inr=payload.manual_cost_inr,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/agents")
async def get_agents():
    return {"agents": list_spawned_agents(limit=100)}


@app.get("/api/agents/{agent_id}/file", response_class=PlainTextResponse)
async def read_agent_file(agent_id: str, path: str = Query(..., min_length=1)):
    agent = get_spawned_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    base = (AGENTS_DIR / agent_id).resolve()
    target = (base / path).resolve()
    if not str(target).startswith(str(base)) or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return PlainTextResponse(target.read_text(encoding="utf-8", errors="replace"))


@app.get("/api/agents/{agent_id}/zip")
async def download_agent_zip(agent_id: str):
    agent = get_spawned_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    zp = Path(agent.get("zip_path") or "")
    if not zp.is_file():
        raise HTTPException(status_code=404, detail="Solution bundle ZIP not ready yet")
    return FileResponse(str(zp), media_type="application/zip", filename=f"{agent_id}_solution.zip")


# ---------- Bounties, Invoices, UPI, Ledger & Chat ----------

@app.post("/api/bounties/custom")
async def add_custom_bounty(payload: CustomBountyRequest):
    cfg = get_runtime_config()
    scam_risk, scam_notes = quick_scam_check(payload.title, payload.description)
    bid = make_job_id("custom", f"{payload.title}:{utc_now()}")
    fit = compute_skill_fit(payload.title, ["custom", "bounty"], payload.description, cfg["user_skills"])
    upsert_discovered_job(
        {
            "id": bid,
            "source": "custom",
            "title": payload.title.strip(),
            "company": payload.company.strip() or "Direct Bounty",
            "url": payload.url.strip(),
            "category": "Custom Paid Bounty",
            "tags": ["custom", "bounty"],
            "budget_text": payload.budget_text.strip() or "Paid Bounty",
            "description": payload.description.strip(),
            "status": "discovered",
            "fit_score": fit,
            "scam_risk": scam_risk,
            "scam_notes": scam_notes,
        }
    )
    bounty = update_job(bid, {"estimated_inr": max(0.0, float(payload.estimated_inr or 0))})
    log_event(f"Added custom bounty: '{payload.title[:55]}'", level="action", source="user")
    return {"bounty": bounty}


@app.post("/api/bounties/{bounty_id}/status")
async def change_bounty_status(bounty_id: str, payload: JobStatusUpdate):
    bounty = get_job(bounty_id)
    if not bounty:
        raise HTTPException(status_code=404, detail="Bounty not found")
    updates: dict[str, Any] = {"status": payload.status}
    if payload.status == "paid":
        amt = max(0.0, float(payload.paid_amount_inr or bounty.get("invoice_amount_inr") or 0))
        updates["paid_amount_inr"] = amt
        if amt > 0:
            add_ledger_entry(
                entry_type="client_earning",
                amount_inr=amt,
                note=payload.note or f"Bounty payout received: {bounty['title'][:55]}",
                job_id=bounty_id,
            )
            log_event(f"Recorded ₹{amt:,.2f} payout for '{bounty['title'][:50]}'!", level="success", source="upi")
    return {"bounty": update_job(bounty_id, updates)}


@app.get("/api/bounties/{bounty_id}/invoice", response_class=HTMLResponse)
async def view_invoice(bounty_id: str):
    bounty = get_job(bounty_id)
    if not bounty:
        raise HTTPException(status_code=404, detail="Bounty not found")
    path_str = bounty.get("invoice_path") or ""
    if not path_str or not Path(path_str).exists():
        inv_path = generate_invoice_html(bounty, amount_inr=float(bounty.get("invoice_amount_inr") or 0))
    else:
        inv_path = Path(path_str)
    return HTMLResponse(inv_path.read_text(encoding="utf-8"))


@app.post("/api/bounties/{bounty_id}/invoice")
async def regenerate_invoice(bounty_id: str, payload: InvoiceRegenerateRequest):
    bounty = get_job(bounty_id)
    if not bounty:
        raise HTTPException(status_code=404, detail="Bounty not found")
    inv_path = generate_invoice_html(bounty, amount_inr=max(0.0, payload.amount_inr), custom_note=payload.note)
    return {"invoice_url": f"/api/bounties/{bounty_id}/invoice", "invoice_path": str(inv_path)}


@app.get("/api/upi/qr")
async def upi_qr(
    amount: float = Query(default=0.0, ge=0.0),
    note: str = Query(default="Bounty Payout"),
):
    cfg = get_runtime_config()
    if not cfg["user_upi_id"]:
        raise HTTPException(status_code=400, detail="Set USER_UPI_ID in .env first.")
    uri = build_upi_uri(cfg["user_upi_id"], cfg["user_payee_name"], amount, note)
    return Response(content=generate_upi_qr_png(uri), media_type="image/png")


@app.post("/api/ledger")
async def create_ledger_entry(payload: LedgerAddRequest):
    if payload.entry_type not in {"manual_expense", "client_earning"}:
        raise HTTPException(status_code=400, detail="Invalid entry_type")
    if payload.amount_inr <= 0:
        raise HTTPException(status_code=400, detail="Amount must be > 0")
    entry = add_ledger_entry(payload.entry_type, payload.amount_inr, payload.note, payload.job_id)
    cfg = get_public_config()
    return {"entry": entry, "ledger": get_ledger_summary(cfg["manual_budget_cap_inr"])}


@app.post("/api/feeds")
async def create_feed(payload: CustomFeedRequest):
    if not payload.url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Feed URL must start with http:// or https://")
    return {"feed": add_custom_feed(payload.name, payload.url)}


@app.delete("/api/feeds/{feed_id}")
async def remove_feed(feed_id: int):
    delete_custom_feed(feed_id)
    return {"ok": True}


@app.post("/api/chat")
async def chat_endpoint(payload: ChatRequest):
    return await generate_ai_response(
        prompt=payload.prompt,
        system_instruction=payload.system_instruction or "You are an expert bounty solver & multi-agent architect.",
        task_mode=payload.task_mode,
        provider_override=payload.provider_override,
        model_override=payload.model_override,
        reasoning_effort=payload.reasoning_effort,
    )
