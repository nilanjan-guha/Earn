from __future__ import annotations

import asyncio
import os
import time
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
    cleanup_agent_workspaces,
    close_github_pr,
    generate_invoice_html,
    generate_upi_qr_png,
    prepare_github_pr_branch,
    reaudit_critic_offline_agents,
    remove_agent_workspace,
    spawn_specialist_agent_for_bounty,
    submit_github_pr,
)
from app.ai_router import check_providers_health, generate_ai_response, list_all_models
from app.config import (
    AGENTS_DIR,
    BASE_DIR,
    DELIVERABLES_DIR,
    get_public_config,
    get_runtime_config,
    is_safe_public_http_url,
    redact_secrets,
    update_env_values,
)
from app.db import (
    add_custom_feed,
    add_ledger_entry,
    delete_custom_feed,
    get_agents_for_bounty,
    get_job,
    get_ledger_summary,
    get_model_leaderboard,
    get_spawned_agent,
    init_db,
    list_custom_feeds,
    list_jobs,
    list_knowledge_entries,
    list_logs,
    list_payment_alerts,
    list_spawned_agents,
    list_strategy_memory,
    log_event,
    mark_payment_alerts_seen,
    purge_noise_bounties,
    purge_non_bounty_jobs,
    purge_trap_and_honeypot_bounties,
    purge_usd_only_bounties,
    recover_stale_jobs_and_agents,
    reset_stale_telemetry,
    update_job,
    upsert_discovered_job,
    utc_now,
)
from app.scanner import (
    compute_skill_fit,
    compute_winnability,
    detect_agent_access,
    detect_currency_network_and_payout,
    make_job_id,
    quick_scam_check,
    run_bounty_scan,
)
from app.hexbrain import (
    LEARNING_TOPICS,
    find_cves,
    get_program_history,
    get_testing_playbook,
    get_vulnerability_classes,
    is_hexbrain_configured,
    search_disclosed_reports,
    sync_hexbrain_knowledge,
)
from app.legit_agent import verify_batch_legitimacy, verify_bounty_legitimacy
from app.tracker import fetch_wallet_tracker, get_cached_wallet_tracker, sync_upstream_bounty_statuses

STATIC_DIR = BASE_DIR / "static"


class OrchestratorState:
    def __init__(self) -> None:
        self.auto_scan_enabled: bool = True
        self.auto_spawn_enabled: bool = True
        self.auto_prep_fork_enabled: bool = False  # Safe default OFF: only pushes to USER'S OWN fork when ON
        self.auto_spawned_count: int = 0
        self.auto_spawn_session_cap: int = 20
        self.scanning: bool = False
        self.solving_batch: bool = False
        self.solving_started_at: float = 0.0
        self.last_error: str = ""
        self.last_scan_at: str = ""
        self.last_result: dict[str, Any] = {}
        self._task: asyncio.Task[None] | None = None


orch = OrchestratorState()


def _backfill_bounty_currencies() -> None:
    cfg = get_runtime_config()
    for b in list_jobs(status="all", source="all", limit=400):
        pay = detect_currency_network_and_payout(
            b.get("budget_text", ""),
            b.get("title", ""),
            b.get("description", ""),
            b.get("source", "github_bounty"),
            cfg["user_upi_id"],
        )
        win_score, comp_note = compute_winnability(
            int(b.get("fit_score") or 60),
            pay["chain_match"],
            1,
            b.get("budget_text", ""),
            b.get("source", "github_bounty"),
            len(b.get("description") or "") > 160,
        )
        updates: dict[str, Any] = {}
        if (
            b.get("currency") != pay["currency"]
            or b.get("network") != pay["network"]
            or b.get("chain_match") != pay["chain_match"]
            or b.get("payout_instructions") != pay["payout_instructions"]
        ):
            updates.update(pay)
        if not b.get("competition_note") or int(b.get("win_score") or 0) == 50:
            updates["win_score"] = win_score
            updates["competition_note"] = b.get("competition_note") or comp_note
        if not b.get("agent_access") or b.get("agent_access") == "CHECK_RULES":
            detected_acc = detect_agent_access(
                b.get("source", "github_bounty"),
                b.get("title", ""),
                b.get("description", ""),
            )
            if detected_acc != b.get("agent_access"):
                updates["agent_access"] = detected_acc
        if updates:
            update_job(b["id"], updates)


async def _run_autopilot_solve_batch(max_count: int = 2) -> int:
    if orch.solving_batch and (time.time() - orch.solving_started_at) < 420.0:
        return 0
    orch.solving_batch = True
    orch.solving_started_at = time.time()
    solved = 0
    sem = asyncio.Semaphore(2)
    try:
        def _eligible(b: dict[str, Any]) -> bool:
            if b.get("scam_risk") == "high":
                return False
            if b.get("source") not in {"github_bounty", "superteam_bounty", "devpost_challenge", "custom"}:
                return False
            # Strict Crypto / INR priority: skip USD-only bounties since user has no USD payout account
            if b.get("chain_match") not in {"matched", "check"}:
                return False
            if str(b.get("competition_note") or "").startswith("ASSIGNED to @"):
                return False
            if b.get("agent_access") in {"HUMAN_ONLY", "NO_AI_POLICY"}:
                return False
            if b.get("legit_status") in {"FAKE_OR_MIRROR", "CROWDED"}:
                return False
            comp_low = str(b.get("competition_note") or "").lower()
            reason_low = str(b.get("legit_reason") or "").lower()
            if ("comment & wait" in reason_low or "waiting for activation" in comp_low) and "activated for you" not in comp_low:
                return False
            # Never auto-spawn on >200 MB monorepos or extra Crust slots (one active slot at a time; wait for activation!)
            if "repo_too_large" in comp_low:
                return False
            if "solizardking/crust" in str(b.get("company") or "").lower() and "activated for you" not in comp_low:
                return False
            if int(b.get("retry_count") or 0) >= 2:
                return False
            existing = get_agents_for_bounty(b["id"])
            if any(a["status"] in {"spawning", "analyzing", "coding", "completed"} for a in existing):
                return False
            return True

        candidates = [
            b for b in list_jobs(status="discovered", source="all", limit=200) if _eligible(b)
        ][:max_count]

        async def _solve_one(bounty: dict[str, Any]) -> int:
            async with sem:
                try:
                    # Rotate provider on retry so a failed bounty tries a DIFFERENT model family!
                    prev_prov = str(bounty.get("route_used") or "").lower()
                    retries = int(bounty.get("retry_count") or 0)
                    if retries >= 1:
                        next_prov = "gemini" if "abliteration" in prev_prov or not prev_prov else "abliteration"
                        next_mode = "coding" if next_prov == "gemini" else "unrestricted"
                    else:
                        next_prov = "auto"
                        next_mode = "unrestricted"

                    res = await asyncio.wait_for(
                        spawn_specialist_agent_for_bounty(
                            bounty_id=bounty["id"],
                            task_mode=next_mode,
                            provider_override=next_prov,
                            skip_if_claimed=True,
                        ),
                        timeout=300.0,
                    )
                    if res.get("skipped"):
                        return 0
                    orch.auto_spawned_count += 1
                    orch.last_error = ""
                    # Optional Safe Auto-Prep Fork (pushes ONLY to user's own fork when explicitly enabled AND high score + no anti-AI rule)
                    ag = res.get("agent") or {}
                    fresh_b = get_job(bounty["id"]) or {}
                    if (
                        orch.auto_prep_fork_enabled
                        and ag.get("repo_cloned")
                        and ag.get("syntax_ok")
                        and int(ag.get("review_score") or 0) >= 85
                        and fresh_b.get("agent_access") not in {"HUMAN_ONLY", "NO_AI_POLICY"}
                    ):
                        try:
                            await prepare_github_pr_branch(ag["id"])
                        except Exception as fexc:
                            log_event(f"Auto-Prep Fork skipped for {ag['id']}: {fexc}", level="warn", source="github_pr")
                    return 1
                except Exception as exc:
                    orch.last_error = str(exc)[:200]
                    log_event(
                        f"Autopilot solver skipped '{bounty['title'][:40]}': {exc}",
                        level="warn",
                        source="autopilot",
                    )
                    return 0

        if candidates:
            results = await asyncio.gather(*[_solve_one(b) for b in candidates])
            solved = sum(results)
    finally:
        orch.solving_batch = False
    return solved


async def _trigger_bounty_scan(sources: list[str] | None = None) -> dict[str, Any]:
    if orch.scanning:
        return {"status": "already_scanning", "last_result": orch.last_result}
    orch.scanning = True
    try:
        res = await run_bounty_scan(sources=sources)
        _backfill_bounty_currencies()
        cleanup_agent_workspaces()
        await verify_batch_legitimacy(max_checks=6)
        orch.last_scan_at = utc_now()
        orch.last_result = res

        # Start solving immediately in parallel instead of waiting behind trackers/RPCs!
        if orch.auto_spawn_enabled and orch.auto_spawned_count < orch.auto_spawn_session_cap:
            remaining = orch.auto_spawn_session_cap - orch.auto_spawned_count
            asyncio.create_task(_run_autopilot_solve_batch(max_count=min(remaining, 2)))

        await sync_hexbrain_knowledge(limit=2)
        await reaudit_critic_offline_agents(max_count=2)
        await sync_upstream_bounty_statuses(max_checks=10)
        await fetch_wallet_tracker(force=False)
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
    rec_jobs, rec_agents = recover_stale_jobs_and_agents()
    removed = purge_non_bounty_jobs()
    noise_removed = purge_noise_bounties()
    traps_removed = purge_trap_and_honeypot_bounties()
    usd_removed = purge_usd_only_bounties()
    reset_stale_telemetry()
    cleanup_agent_workspaces()
    _backfill_bounty_currencies()
    if rec_jobs or rec_agents:
        log_event(
            f"Recovered {rec_jobs} stuck bounty job(s) & {rec_agents} interrupted agent(s) from previous run.",
            level="warn",
            source="system",
        )
    if removed or noise_removed or traps_removed or usd_removed:
        log_event(
            f"Shield cleanup: purged {removed} non-bounty, {noise_removed} unfunded/proposal, {traps_removed} honeypot/trap, {usd_removed} USD-only listings.",
            level="info",
            source="shield",
        )
    log_event("Autopilot Bounty Engine started (Find -> Analyze -> Spawn Agent -> Solve -> Ready for Review).", level="info", source="system")
    orch._task = asyncio.create_task(_background_scout_loop())
    try:
        yield
    finally:
        if orch._task:
            orch._task.cancel()


app = FastAPI(title="Earn Multi-Agent Bounty Factory", lifespan=lifespan)


ALLOWED_LOCAL_ORIGINS = {"http://127.0.0.1:8000", "http://localhost:8000"}
ALLOWED_LOCAL_HOSTS = {"127.0.0.1:8000", "localhost:8000", "127.0.0.1", "localhost", "testserver"}
ALLOWED_JOB_STATUSES = {"discovered", "working", "ready_for_review", "submitted", "paid", "failed", "closed_upstream"}
AGENT_ID_RE_STR = r"^agent_[a-zA-Z0-9]+$"


@app.middleware("http")
async def security_and_cache_middleware(request: Request, call_next):
    host = (request.headers.get("host") or "").strip().lower()
    if host and host not in ALLOWED_LOCAL_HOSTS:
        return Response(content='{"detail":"Invalid Host header (DNS rebinding blocked)."}', status_code=403, media_type="application/json")
    origin = (request.headers.get("origin") or "").strip()
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and origin and origin not in ALLOWED_LOCAL_ORIGINS:
        return Response(content='{"detail":"Cross-origin local request blocked."}', status_code=403, media_type="application/json")
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    is_invoice = request.url.path.endswith("/invoice")
    style_src = "'self' 'unsafe-inline'" if is_invoice else "'self'"
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; img-src 'self' data:; style-src {style_src}; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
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
        os._exit(0)

    asyncio.create_task(_stop_soon())
    return {"ok": True, "message": "Server stopping cleanly."}


@app.get("/api/state")
async def get_state(status: str = "all", source: str = "all"):
    cfg = get_public_config()
    models = await list_all_models(force_refresh=False)
    all_bounties = list_jobs(status="all", source="all", limit=500)
    bounties = all_bounties if (status == "all" and source == "all") else list_jobs(status=status, source=source, limit=500)
    agents = list_spawned_agents(limit=80)
    wallet = get_cached_wallet_tracker()
    leaderboard = get_model_leaderboard()
    counts = {
        "total": len(all_bounties),
        "github_bounty": sum(1 for b in all_bounties if b["source"] == "github_bounty"),
        "superteam_bounty": sum(1 for b in all_bounties if b["source"] == "superteam_bounty"),
        "bug_bounty": sum(1 for b in all_bounties if b["source"] == "bug_bounty"),
        "devpost_challenge": sum(1 for b in all_bounties if b["source"] == "devpost_challenge"),
        "solved": sum(1 for b in all_bounties if b["status"] in {"ready_for_review", "submitted", "paid"}),
        "working": sum(1 for b in all_bounties if b["status"] == "working"),
        "matched": sum(1 for b in all_bounties if b.get("chain_match") in {"matched", "check"}),
        "paid": sum(1 for b in all_bounties if b["status"] == "paid"),
        "agents_total": len(agents),
        "agents_completed": sum(1 for a in agents if a["status"] == "completed"),
        "agents_failed": sum(1 for a in agents if a["status"] == "failed"),
        "agents_active": sum(1 for a in agents if a["status"] in {"spawning", "analyzing", "coding"}),
        "tracked_prs": sum(1 for a in agents if "/pull/" in str(a.get("pr_compare_url") or "")),
    }
    from app.browser_scout import is_obscura_available

    return {
        "config": cfg,
        "obscura_installed": is_obscura_available(),
        "models": models,
        "scanner": {
            "auto_enabled": orch.auto_scan_enabled,
            "auto_spawn_enabled": orch.auto_spawn_enabled,
            "auto_prep_fork_enabled": orch.auto_prep_fork_enabled,
            "auto_spawned_count": orch.auto_spawned_count,
            "auto_spawn_cap": orch.auto_spawn_session_cap,
            "scanning": orch.scanning,
            "solving_batch": orch.solving_batch,
            "last_error": orch.last_error,
            "last_scan_at": orch.last_scan_at,
            "last_result": orch.last_result,
            "interval_sec": cfg["auto_scan_interval_sec"],
        },
        "counts": counts,
        "bounties": bounties,
        "agents": agents,
        "wallet_tracker": wallet,
        "payment_alerts": list_payment_alerts(only_unseen=True, limit=20),
        "best_model": leaderboard[0] if leaderboard else None,
        "model_leaderboard": leaderboard,
        "strategy_memory": list_strategy_memory(12),
        "knowledge_base": list_knowledge_entries(24),
        "knowledge_total_core": len(LEARNING_TOPICS),
        "ledger": get_ledger_summary(cfg["manual_budget_cap_inr"]),
        "custom_feeds": list_custom_feeds(),
        "logs": list_logs(80),
    }


@app.post("/api/alerts/dismiss")
async def dismiss_payment_alerts():
    cleared = mark_payment_alerts_seen()
    return {"ok": True, "dismissed": cleared}


@app.get("/api/tracker/wallet")
async def tracker_wallet(force: bool = True):
    return await fetch_wallet_tracker(force=force)


@app.post("/api/tracker/sync")
async def tracker_sync():
    res = await sync_upstream_bounty_statuses(max_checks=12)
    wallet = await fetch_wallet_tracker(force=True)
    return {"upstream": res, "wallet": wallet}


@app.get("/api/models")
async def get_models(refresh: bool = False):
    return await list_all_models(force_refresh=refresh)


@app.get("/api/providers/health")
async def providers_health():
    return await check_providers_health()


@app.get("/api/hexbrain/status")
async def hexbrain_status():
    if not is_hexbrain_configured():
        return {"configured": False, "classes": []}
    try:
        classes = await get_vulnerability_classes()
        return {"configured": True, "classes": classes}
    except Exception as exc:
        return {"configured": True, "error": str(exc)[:160], "classes": []}


@app.get("/api/hexbrain/playbook")
async def hexbrain_playbook(topic: str = Query(default="SSRF", min_length=2, max_length=80)):
    try:
        return await get_testing_playbook(topic)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/hexbrain/program")
async def hexbrain_program(name: str = Query(..., min_length=2, max_length=80)):
    try:
        return await get_program_history(name)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/hexbrain/reports")
async def hexbrain_reports(
    q: str = Query(default=""),
    topic: str = Query(default=""),
    program: str = Query(default=""),
    min_severity: str = Query(default=""),
):
    try:
        return await search_disclosed_reports(query=q, topic=topic, program=program, min_severity=min_severity)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/hexbrain/cves")
async def hexbrain_cves(tech: str = Query(..., min_length=2, max_length=120)):
    try:
        return await find_cves(tech)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/hexbrain/train")
async def hexbrain_train(limit: int = Query(default=4, ge=1, le=12)):
    try:
        return await sync_hexbrain_knowledge(limit=limit)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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
        f"Autopilot Agent Spawner {'ON' if payload.enabled else 'PAUSED'}.",
        level="action" if payload.enabled else "info",
        source="autopilot",
    )
    return {"auto_spawn_enabled": orch.auto_spawn_enabled}


@app.post("/api/agents/auto-fork/toggle")
async def toggle_auto_fork(payload: ToggleBoolRequest):
    orch.auto_prep_fork_enabled = payload.enabled
    log_event(
        f"Auto-Prepare Fork (own fork only, Critic >=85, respects NO_AI_POLICY) {'ON' if payload.enabled else 'OFF'}.",
        level="action" if payload.enabled else "info",
        source="github_pr",
    )
    return {"auto_prep_fork_enabled": orch.auto_prep_fork_enabled}


@app.post("/api/autopilot/run-batch")
async def run_autopilot_batch():
    if orch.solving_batch:
        return {"status": "already_solving", "solved": 0}
    orch.auto_spawn_session_cap += 2
    asyncio.create_task(_run_autopilot_solve_batch(max_count=2))
    return {"status": "started", "batch_size": 2}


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
        raise HTTPException(status_code=404, detail=redact_secrets(str(exc))) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=redact_secrets(str(exc))[:260]) from exc


@app.get("/api/agents")
async def get_agents():
    return {"agents": list_spawned_agents(limit=100)}


def _require_valid_agent_id(agent_id: str) -> str:
    import re as _re

    if not _re.fullmatch(AGENT_ID_RE_STR, str(agent_id or "")):
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent_id


@app.get("/api/agents/{agent_id}/file", response_class=PlainTextResponse)
async def read_agent_file(agent_id: str, path: str = Query(..., min_length=1)):
    _require_valid_agent_id(agent_id)
    agent = get_spawned_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    base = (AGENTS_DIR / agent_id).resolve()
    target = (base / path).resolve()
    if not target.is_relative_to(base) or not target.is_file() or target.is_symlink():
        raise HTTPException(status_code=404, detail="File not found")
    return PlainTextResponse(target.read_text(encoding="utf-8", errors="replace"))


@app.get("/api/agents/{agent_id}/claim-message", response_class=PlainTextResponse)
async def get_agent_claim_message(agent_id: str):
    _require_valid_agent_id(agent_id)
    agent = get_spawned_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    claim_file = (AGENTS_DIR / agent_id / "PR_CLAIM_MESSAGE.md").resolve()
    if not claim_file.is_relative_to(AGENTS_DIR.resolve()) or not claim_file.is_file() or claim_file.is_symlink():
        raise HTTPException(status_code=404, detail="Claim message not ready")
    return PlainTextResponse(claim_file.read_text(encoding="utf-8", errors="replace"))


@app.get("/api/agents/{agent_id}/solution", response_class=PlainTextResponse)
async def get_agent_solution_post(agent_id: str):
    """Return clean ready-to-post content (no ===FILE:/===END_FILE wrappers) for 1-click Copy Post."""
    import re as _re

    _require_valid_agent_id(agent_id)
    agent = get_spawned_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    sol_dir = (AGENTS_DIR / agent_id / "solution").resolve()
    if not sol_dir.is_relative_to(AGENTS_DIR.resolve()) or not sol_dir.is_dir():
        raise HTTPException(status_code=404, detail="Solution post not found")
    candidates = [sol_dir / "POST.md", sol_dir / "SOLUTION.md"]
    candidates.extend(sorted(p for p in sol_dir.rglob("*.md") if p not in candidates)[:3])
    for fp in candidates:
        resolved = fp.resolve()
        if resolved.is_relative_to(sol_dir) and resolved.is_file() and not fp.is_symlink():
            raw = resolved.read_text(encoding="utf-8", errors="replace").strip()
            # Strip any stray wrapper markers from older runs
            cleaned = _re.sub(r"^===FILE:[^\r\n]*\r?\n?", "", raw)
            cleaned = _re.sub(r"\r?\n?===END_FILE(?:===)?\s*$", "", cleaned).strip()
            if cleaned:
                return PlainTextResponse(cleaned)
    raise HTTPException(status_code=404, detail="Ready-to-post draft not found")


@app.get("/api/agents/{agent_id}/zip")
async def download_agent_zip(agent_id: str):
    _require_valid_agent_id(agent_id)
    agent = get_spawned_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    raw_zp = str(agent.get("zip_path") or "").strip()
    if not raw_zp:
        raise HTTPException(status_code=404, detail="Solution bundle ZIP not ready yet")
    zp = Path(raw_zp).resolve()
    if not zp.is_relative_to(AGENTS_DIR.resolve()) or not zp.is_file():
        raise HTTPException(status_code=404, detail="Solution bundle ZIP not ready yet")
    return FileResponse(str(zp), media_type="application/zip", filename=f"{agent_id}_solution.zip")


@app.get("/api/agents/{agent_id}/patch", response_class=PlainTextResponse)
async def view_agent_patch(agent_id: str):
    agent = get_spawned_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    patch_file = (AGENTS_DIR / agent_id / "solution.patch").resolve()
    if patch_file.is_relative_to(AGENTS_DIR.resolve()) and patch_file.is_file():
        txt = patch_file.read_text(encoding="utf-8", errors="replace").strip()
        if txt:
            return PlainTextResponse(txt)
    raise HTTPException(status_code=404, detail="No repo diff generated (solution.patch missing/empty) — do not submit as PR.")


class SubmitPrRequest(BaseModel):
    confirm_reviewed: bool = False


@app.get("/api/x/verify")
async def verify_x_post_live(url: str = Query(..., min_length=15, max_length=240)):
    """Verify a public X/Twitter post URL is live via official publish.x.com oEmbed (no API key or scraping)."""
    import re as _re
    import httpx as _httpx

    clean = str(url or "").strip().split("?", 1)[0].rstrip("/")
    m = _re.fullmatch(r"https://(?:x|twitter)\.com/([a-zA-Z0-9_]{1,30})/status/(\d{1,25})", clean)
    if not m:
        raise HTTPException(
            status_code=400,
            detail="Paste a valid X post URL like https://x.com/FinithicDeocr7/status/1234567890",
        )
    handle, tweet_id = m.group(1), m.group(2)
    canonical = f"https://x.com/{handle}/status/{tweet_id}"
    try:
        async with _httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(
                "https://publish.x.com/oembed",
                params={"url": canonical, "omit_script": "true"},
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach X oEmbed: {str(exc)[:100]}") from exc
    if r.status_code == 200:
        data = r.json()
        return {
            "live": True,
            "url": canonical,
            "tweet_id": tweet_id,
            "author_name": str(data.get("author_name") or handle),
            "author_url": str(data.get("author_url") or f"https://x.com/{handle}"),
        }
    return {
        "live": False,
        "url": canonical,
        "tweet_id": tweet_id,
        "error": "Post not found (check the link or make sure the account/post is public).",
    }


@app.post("/api/agents/{agent_id}/prepare-pr")
async def prepare_pr_endpoint(agent_id: str):
    try:
        return await prepare_github_pr_branch(agent_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/agents/{agent_id}/submit-pr")
async def submit_pr_endpoint(agent_id: str, payload: SubmitPrRequest):
    try:
        return await submit_github_pr(agent_id, confirm_reviewed=payload.confirm_reviewed)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/agents/{agent_id}/close-pr")
async def close_pr_endpoint(agent_id: str):
    try:
        return await close_github_pr(agent_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------- Bounties, Invoices, UPI, Ledger & Chat ----------

@app.post("/api/bounties/custom")
async def add_custom_bounty(payload: CustomBountyRequest):
    if payload.url.strip() and not payload.url.strip().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")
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


@app.post("/api/agents/cleanup")
async def cleanup_agents_endpoint():
    return cleanup_agent_workspaces()


@app.post("/api/bounties/{bounty_id}/verify")
async def verify_bounty_endpoint(bounty_id: str):
    try:
        verdict = await verify_bounty_legitimacy(bounty_id)
        return {"ok": True, "verdict": verdict, "bounty": get_job(bounty_id)}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/bounties/{bounty_id}/status")
async def change_bounty_status(bounty_id: str, payload: JobStatusUpdate):
    if payload.status not in ALLOWED_JOB_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid bounty status value.")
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
        for ag in get_agents_for_bounty(bounty_id):
            remove_agent_workspace(ag["id"], repo_only=False)
    return {"bounty": update_job(bounty_id, updates)}


@app.get("/api/bounties/{bounty_id}/invoice", response_class=HTMLResponse)
async def view_invoice(bounty_id: str):
    bounty = get_job(bounty_id)
    if not bounty:
        raise HTTPException(status_code=404, detail="Bounty not found")
    path_str = str(bounty.get("invoice_path") or "").strip()
    deliv_root = DELIVERABLES_DIR.resolve()
    inv_path: Path | None = None
    if path_str:
        cand = Path(path_str).resolve()
        if cand.is_relative_to(deliv_root) and cand.is_file():
            inv_path = cand
    if inv_path is None:
        inv_path = generate_invoice_html(bounty, amount_inr=float(bounty.get("invoice_amount_inr") or 0))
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
    ok, err = is_safe_public_http_url(payload.url, allow_loopback=False)
    if not ok:
        raise HTTPException(status_code=400, detail=f"Feed URL blocked: {err}")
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
