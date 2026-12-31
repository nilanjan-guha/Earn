from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent import (
    auto_claim_issue_if_eligible,
    auto_claim_merged_pr_payout,
    auto_cleanup_finished_forks,
    auto_maintain_open_pr,
    auto_nudge_stale_pr,
    auto_rebase_conflicting_pr,
    auto_submit_pr_if_eligible,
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
    PRODUCTS_DIR,
    get_public_config,
    get_runtime_config,
    is_safe_public_http_url,
    redact_secrets,
    update_env_values,
)
from app.db import (
    add_custom_feed,
    add_ledger_entry,
    count_daily_actions,
    delete_custom_feed,
    dismiss_human_action,
    get_agents_for_bounty,
    get_all_autopilot_settings,
    get_digital_product,
    get_freelance_lead,
    get_freelance_lead_by_slug,
    get_job,
    get_ledger_summary,
    get_model_leaderboard,
    get_outreach_stats,
    get_spawned_agent,
    init_db,
    list_custom_feeds,
    list_digital_products,
    list_dismissed_actions,
    list_freelance_leads,
    list_jobs,
    list_knowledge_entries,
    list_logs,
    list_payment_alerts,
    list_spawned_agents,
    list_strategy_memory,
    log_event,
    mark_payment_alerts_seen,
    purge_manual_portal_and_hackathon_jobs,
    purge_noise_bounties,
    purge_non_bounty_jobs,
    purge_non_eligible_grants_and_quizzes,
    purge_trap_and_honeypot_bounties,
    purge_usd_only_bounties,
    recover_stale_jobs_and_agents,
    reset_stale_telemetry,
    set_autopilot_setting,
    update_digital_product,
    update_freelance_lead,
    update_job,
    upsert_discovered_job,
    utc_now,
)
from app.demo_publisher import (
    PUBLIC_DEMOS_DIR,
    SLUG_RE,
    publish_demo_publicly,
    save_readonly_demo_file,
)
from app.freelance import (
    DEMOS_DIR,
    add_manual_client_lead,
    auto_prepare_top_leads,
    build_pitch_and_demo_for_lead,
    scan_freelance_leads,
)
from app.gumroad_mcp import (
    attach_files_and_publish_via_mcp,
    complete_gumroad_oauth,
    disconnect_gumroad,
    get_cached_gumroad_state,
    push_product_draft_via_mcp,
    start_gumroad_oauth,
    sync_gumroad_store,
)
from app.outreach_mailer import (
    auto_send_ready_outreach,
    is_outreach_mailbox_ready,
    send_outreach_email,
    sync_outreach_replies,
)
from app.products import (
    ensure_default_products,
    generate_new_micro_product,
    record_product_sale,
)
from app.productizer import (
    auto_productize_best_demos,
    productize_lead_demo,
    publish_all_ready_on_gumroad,
    render_storefront_html,
)
from app.prices import estimate_bounty_inr, fetch_live_inr_rates, get_cached_inr_rates
from app.scanner import (
    compute_skill_fit,
    compute_winnability,
    detect_agent_access,
    detect_currency_network_and_payout,
    is_giant_monorepo,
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
        self.auto_prep_fork_enabled: bool = True
        self.auto_submit_pr_enabled: bool = True  # 10-gate autonomous PR submission (Critic >=85, legit verified)
        self.auto_claim_comment_enabled: bool = True  # Auto /try & /attempt on eligible escrowed GitHub issues + merged PR payout claims
        self.code_only_mode: bool = True  # Strictly autonomous coding bounties (BountyHub/Opire/GitHub PRs) — ZERO registration hackathons!
        self.escrow_only_mode: bool = True  # Engine A: focus solving/Auto-PR strictly on verified escrowed bounties (Opire/BountyHub/LEGIT_ESCROWED)
        self.outreach_auto_send_enabled: bool = False  # Engine B: autonomous anonymous sending via separate SMTP mailbox (user-toggleable)
        self.auto_publish_gumroad_mcp: bool = True  # Engine C: auto-attach files & publish newly productized apps LIVE on Gumroad via MCP!
        self.daily_pr_cap: int = 0  # 0 = UNLIMITED (no daily limit when running!)
        self.min_auto_pr_score: int = 85
        self.auto_spawned_count: int = 0
        self.auto_spawn_session_cap: int = 0  # 0 = UNLIMITED while running
        self.scanning: bool = False
        self.solving_batch: bool = False
        self.solving_started_at: float = 0.0
        self.last_error: str = ""
        self.last_scan_at: str = ""
        self.resume_summary: str = ""
        self.last_result: dict[str, Any] = {}
        self._task: asyncio.Task[None] | None = None
        self._solver_task: asyncio.Task[None] | None = None

    def load_persisted(self) -> None:
        saved = get_all_autopilot_settings()
        # One-time migration to Unlimited daily run mode (0 = no daily limit)
        if saved.get("v6_unlimited_cap_migrated") != "1":
            set_autopilot_setting("daily_pr_cap", "0")
            set_autopilot_setting("v6_unlimited_cap_migrated", "1")
            saved["daily_pr_cap"] = "0"

        def _b(k: str, default: bool) -> bool:
            if k not in saved:
                return default
            return saved[k].lower() in {"1", "true", "yes", "on"}

        def _i(k: str, default: int, lo: int, hi: int) -> int:
            try:
                return max(lo, min(hi, int(saved.get(k, default))))
            except (TypeError, ValueError):
                return default

        self.auto_scan_enabled = _b("auto_scan_enabled", True)
        self.auto_spawn_enabled = _b("auto_spawn_enabled", True)
        self.auto_prep_fork_enabled = _b("auto_prep_fork_enabled", True)
        self.auto_submit_pr_enabled = _b("auto_submit_pr_enabled", True)
        self.auto_claim_comment_enabled = _b("auto_claim_comment_enabled", True)
        self.code_only_mode = _b("code_only_mode", True)
        self.escrow_only_mode = _b("escrow_only_mode", True)
        self.outreach_auto_send_enabled = _b("outreach_auto_send_enabled", False)
        self.auto_publish_gumroad_mcp = _b("auto_publish_gumroad_mcp", True)
        self.daily_pr_cap = _i("daily_pr_cap", 0, 0, 200)
        self.min_auto_pr_score = _i("min_auto_pr_score", 85, 70, 98)
        self.last_scan_at = str(saved.get("last_scan_at") or "")


orch = OrchestratorState()


def _backfill_bounty_currencies() -> None:
    cfg = get_runtime_config()
    rates_inr = (get_cached_inr_rates().get("rates_inr") or {})
    for b in list_jobs(status="all", source="all", limit=500):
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
        est_inr = estimate_bounty_inr(
            str(b.get("budget_text") or ""),
            str(pay["currency"] or b.get("currency") or ""),
            rates_inr,
            title_fallback=str(b.get("title") or ""),
        )
        if est_inr > 0 and abs(est_inr - float(b.get("estimated_inr") or 0)) > 1.0:
            updates["estimated_inr"] = est_inr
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
            allowed_sources = (
                {"github_bounty", "bountyhub_bounty", "algora_bounty", "opire_bounty", "custom"}
                if orch.code_only_mode
                else {
                    "github_bounty",
                    "bountyhub_bounty",
                    "algora_bounty",
                    "opire_bounty",
                    "poidh_bounty",
                    "superteam_bounty",
                    "superteam_grant",
                    "unstop_inr",
                    "devfolio_online",
                    "devpost_challenge",
                    "custom",
                }
            )
            if b.get("source") not in allowed_sources:
                return False
            # In Code-Only Sniper Mode, skip giant unmergeable monorepos (React/GmsCore/AzerothCore) & unpriced items
            if orch.code_only_mode and is_giant_monorepo(str(b.get("company") or "")):
                return False
            if orch.code_only_mode and float(b.get("estimated_inr") or 0) <= 0:
                return False
            # Engine A Escrow-Only Mode: solve strictly verified escrowed bounties (Opire / BountyHub / Algora / LEGIT_ESCROWED)
            if orch.escrow_only_mode and b.get("source") not in {"bountyhub_bounty", "algora_bounty", "opire_bounty"} and b.get("legit_status") != "LEGIT_ESCROWED":
                return False
            # Allow Crypto, INR, AND escrowed USD->INR rails (BountyHub/Opire/Algora/GitHub)
            if b.get("chain_match") not in {"matched", "check", "usd_inr_rail"}:
                return False
            if str(b.get("competition_note") or "").startswith("ASSIGNED to @"):
                return False
            if b.get("agent_access") in {"HUMAN_ONLY", "NO_AI_POLICY"}:
                return False
            if b.get("legit_status") in {"FAKE_OR_MIRROR", "CROWDED", "UNFUNDED_OR_CLAIM_FIRST"}:
                return False
            comp_low = str(b.get("competition_note") or "").lower()
            reason_low = str(b.get("legit_reason") or "").lower()
            if ("comment & wait" in reason_low or "waiting for activation" in comp_low) and "activated for you" not in comp_low:
                return False
            if "repo_too_large" in comp_low:
                return False
            if "solizardking/crust" in str(b.get("company") or "").lower() and "activated for you" not in comp_low:
                return False
            if int(b.get("retry_count") or 0) >= 3:
                return False
            existing = get_agents_for_bounty(b["id"])
            # Block ONLY if an agent is actively running right now, already has a submitted PR, or already scored >=70!
            # Allows Auto-Upgrader / retries on low-score (<70) bounties to re-solve with a stronger model!
            if any(
                a["status"] in {"spawning", "analyzing", "coding"}
                or "/pull/" in str(a.get("pr_compare_url") or "")
                or (a["status"] == "completed" and int(a.get("review_score") or 0) >= 70)
                for a in existing
            ):
                return False
            return True

        def _priority_key(b: dict[str, Any]) -> tuple[int, int, int, float]:
            src = str(b.get("source") or "")
            lstat = str(b.get("legit_status") or "UNCHECKED")
            est = float(b.get("estimated_inr") or 0.0)
            win = int(b.get("win_score") or 50)
            resume_first = -int(b.get("resume_priority") or 0)
            # Interrupted bounties from stop/restart ALWAYS resume first (-1 < 0), then Tier 0 Auto-PR escrowed bounties!
            if src in {"bountyhub_bounty", "algora_bounty", "opire_bounty", "github_bounty"} and lstat in {"LEGIT_ESCROWED", "LIKELY_LEGIT"} and est > 0:
                tier = 0
            elif src in {"bountyhub_bounty", "algora_bounty", "opire_bounty", "github_bounty"} and est > 0:
                tier = 1
            elif src in {"bountyhub_bounty", "algora_bounty", "opire_bounty", "github_bounty"}:
                tier = 2
            elif src in {"poidh_bounty", "unstop_inr", "superteam_bounty", "devfolio_online"}:
                tier = 3
            else:
                tier = 4
            return (resume_first, tier, -win, -est)

        candidates = sorted(
            [b for b in list_jobs(status="discovered", source="all", limit=300) if _eligible(b)],
            key=_priority_key,
        )[:max_count]

        async def _solve_one(bounty: dict[str, Any], stagger_idx: int = 0) -> int:
            if stagger_idx > 0:
                await asyncio.sleep(stagger_idx * 3.0)
            async with sem:
                try:
                    # Optional Auto-Claim (/attempt or /try) before solving escrowed GitHub issues
                    if orch.auto_claim_comment_enabled and bounty.get("source") in {"github_bounty", "algora_bounty", "opire_bounty"}:
                        try:
                            await auto_claim_issue_if_eligible(bounty["id"], daily_cap=orch.daily_pr_cap)
                        except Exception as cexc:
                            log_event(f"Auto-Claim skipped for {bounty['id']}: {cexc}", level="warn", source="github_pr")

                    # Rotate provider family on retry so a failed bounty tries a DIFFERENT frontier model!
                    prev_prov = str(bounty.get("route_used") or "").lower()
                    retries = int(bounty.get("retry_count") or 0)
                    if retries >= 1:
                        next_prov = "openrouter" if "gemini" in prev_prov or not prev_prov else "gemini"
                        next_mode = "coding"
                    else:
                        next_prov = "auto"
                        next_mode = "coding"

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

                    ag = res.get("agent") or {}
                    fresh_b = get_job(bounty["id"]) or {}
                    score = int(ag.get("review_score") or 0)
                    if ag.get("repo_cloned") and ag.get("syntax_ok") and fresh_b.get("agent_access") not in {"HUMAN_ONLY", "NO_AI_POLICY"}:
                        if orch.auto_submit_pr_enabled and score >= orch.min_auto_pr_score:
                            try:
                                sub_res = await auto_submit_pr_if_eligible(
                                    ag["id"],
                                    daily_cap=orch.daily_pr_cap,
                                    min_score=orch.min_auto_pr_score,
                                )
                                if not sub_res.get("submitted"):
                                    log_event(
                                        f"Auto-PR gate held [{ag['id']}]: {sub_res.get('reason')}",
                                        level="info",
                                        source="github_pr",
                                    )
                            except Exception as sexc:
                                log_event(f"Auto-Submit PR failed for {ag['id']}: {sexc}", level="warn", source="github_pr")
                        elif orch.auto_prep_fork_enabled and score >= 80:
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
            results = await asyncio.gather(*[_solve_one(b, i) for i, b in enumerate(candidates)])
            solved = sum(results)
    finally:
        orch.solving_batch = False
    return solved


async def _autonomous_post_sync_actions(upstream_res: dict[str, Any]) -> None:
    """
    Runs fully autonomously after every scan/sync:
    1. Auto-claims payouts on any newly MERGED PR (respects no-public-wallet & chain safety).
    2. Auto-fixes open PRs that received maintainer CHANGES_REQUESTED or failing code CI.
    3. Sweeps existing ready_for_review verified patches >= min_auto_pr_score through 10-gate Auto-PR.
    4. Upgrades 1 old low-score (<70) legit GitHub bounty per cycle using our new frontier models.
    """
    # 1. Auto-claim payouts on newly merged PRs
    if orch.auto_claim_comment_enabled:
        for item in (upstream_res.get("merged_prs") or [])[:5]:
            try:
                await auto_claim_merged_pr_payout(item["bounty_id"], item["pr_url"])
            except Exception as exc:
                log_event(f"Auto-payout claim skipped for {item.get('pr_url')}: {exc}", level="warn", source="payout")

    # 2. Auto-maintain open PRs with maintainer review feedback or code CI failure
    if orch.auto_submit_pr_enabled:
        for item in (upstream_res.get("prs_to_maintain") or [])[:2]:
            try:
                await auto_maintain_open_pr(item["agent_id"], item["pr_url"])
            except Exception as exc:
                log_event(f"Auto-maintain skipped for {item.get('pr_url')}: {exc}", level="warn", source="github_pr")

        # 2b. Auto-rebase conflicting open PRs back to MERGEABLE
        for item in (upstream_res.get("prs_to_rebase") or [])[:2]:
            try:
                await auto_rebase_conflicting_pr(item["agent_id"], item["pr_url"])
            except Exception as exc:
                log_event(f"Auto-rebase skipped for {item.get('pr_url')}: {exc}", level="warn", source="github_pr")

        # 2c. Polite 1-time follow-up on clean mergeable PRs sitting unreviewed 7+ days
        for item in (upstream_res.get("stale_prs_to_nudge") or [])[:2]:
            try:
                await auto_nudge_stale_pr(item["bounty_id"], item["pr_url"])
            except Exception as exc:
                log_event(f"Stale PR nudge skipped for {item.get('pr_url')}: {exc}", level="info", source="github_pr")

        # 2d. Auto-delete unneeded forks of finished/closed/paid bounties (strictly 0 open PRs & fork-only!)
        try:
            await auto_cleanup_finished_forks(max_deletes=2)
        except Exception as exc:
            log_event(f"Auto-fork cleanup note: {exc}", level="info", source="cleanup")

    # 3. Ready-Patch Sweeper: auto-submit any already-verified ready patch passing all 10 gates
    if orch.auto_submit_pr_enabled:
        ready_jobs = list_jobs(status="ready_for_review", source="all", limit=60)
        for b in ready_jobs:
            if b.get("legit_status") in {"FAKE_OR_MIRROR", "CROWDED"}:
                continue
            ags = [
                a for a in get_agents_for_bounty(b["id"])
                if a.get("status") == "completed"
                and a.get("repo_cloned")
                and a.get("syntax_ok")
                and int(a.get("review_score") or 0) >= orch.min_auto_pr_score
                and "/pull/" not in str(a.get("pr_compare_url") or "")
            ]
            if ags:
                try:
                    await auto_submit_pr_if_eligible(
                        ags[0]["id"],
                        daily_cap=orch.daily_pr_cap,
                        min_score=orch.min_auto_pr_score,
                    )
                except Exception as exc:
                    log_event(f"Ready-patch auto-PR skipped for {ags[0]['id']}: {exc}", level="info", source="github_pr")

    # 4. Low-Score Frontier Upgrader: re-queue 1 weak (<70) legit GitHub bounty per cycle so frontier models upgrade it!
    if orch.auto_spawn_enabled and not orch.solving_batch:
        weak_jobs = list_jobs(status="ready_for_review", source="all", limit=80)
        for b in weak_jobs:
            if b.get("source") not in {"github_bounty", "bountyhub_bounty", "algora_bounty", "opire_bounty"}:
                continue
            if b.get("legit_status") not in {"LEGIT_ESCROWED", "LIKELY_LEGIT"}:
                continue
            if b.get("agent_access") in {"HUMAN_ONLY", "NO_AI_POLICY"}:
                continue
            if int(b.get("retry_count") or 0) >= 2:
                continue
            ags = get_agents_for_bounty(b["id"])
            if not ags:
                continue
            best_score = max(int(a.get("review_score") or 0) for a in ags)
            if best_score < 70 and not any("/pull/" in str(a.get("pr_compare_url") or "") for a in ags):
                update_job(b["id"], {"status": "discovered", "retry_count": int(b.get("retry_count") or 0) + 1})
                log_event(
                    f"Auto-Upgrader queued '{b['title'][:48]}' (prev {best_score}/100) for frontier re-solve.",
                    level="action",
                    source="autopilot",
                )
                break


async def _trigger_bounty_scan(sources: list[str] | None = None) -> dict[str, Any]:
    if orch.scanning:
        return {"status": "already_scanning", "last_result": orch.last_result}
    orch.scanning = True
    try:
        await fetch_live_inr_rates(force=False)
        res = await run_bounty_scan(sources=sources, include_manual_portals=not orch.code_only_mode)
        await asyncio.to_thread(_backfill_bounty_currencies)
        await asyncio.to_thread(cleanup_agent_workspaces)
        await verify_batch_legitimacy(max_checks=15)
        orch.last_scan_at = utc_now()
        set_autopilot_setting("last_scan_at", orch.last_scan_at)
        orch.last_result = res

        # Start solving immediately in parallel (2 staggered workers -> zero RPM bursts!)
        if orch.auto_spawn_enabled:
            asyncio.create_task(_run_autopilot_solve_batch(max_count=2))

        await sync_hexbrain_knowledge(limit=2)
        await reaudit_critic_offline_agents(max_count=2)
        upstream_res = await sync_upstream_bounty_statuses(max_checks=15)
        await _autonomous_post_sync_actions(upstream_res)
        # Engine B: Auto-scan live freelance/client gigs, build anonymous demos, sync IMAP replies & optionally auto-send!
        try:
            await scan_freelance_leads()
            await auto_prepare_top_leads(max_count=1)
            ok_mail, _ = is_outreach_mailbox_ready()
            if ok_mail:
                await sync_outreach_replies()
                if orch.outreach_auto_send_enabled:
                    await auto_send_ready_outreach(max_count=2)
        except Exception as fexc:
            log_event(f"Client Gig Scout note: {fexc}", level="info", source="freelance")
        # Engine C: Auto-sync connected Gumroad Antigravity MCP store, productize 1 top demo/cycle & auto-publish LIVE via MCP!
        try:
            if get_runtime_config().get("gumroad_access_token"):
                await auto_productize_best_demos(
                    max_count=1,
                    push_gumroad_draft=True,
                    auto_publish=orch.auto_publish_gumroad_mcp,
                )
                if orch.auto_publish_gumroad_mcp:
                    await publish_all_ready_on_gumroad()
                else:
                    await sync_gumroad_store()
        except Exception as gexc:
            log_event(f"Gumroad MCP sync note: {gexc}", level="info", source="gumroad")
        await fetch_wallet_tracker(force=False)
        return res
    finally:
        orch.scanning = False


async def _continuous_solver_loop() -> None:
    """
    Nonstop Continuous Code-Sniper Worker Loop:
    - Never sits idle at 0 Solving while work exists or fresh pages remain!
    - Continuously verifies unchecked code bounties -> solves 2 staggered workers -> auto-submits PRs -> repeats in 8s!
    - Whenever the current eligible queue hits 0, immediately triggers a deep-page scan to pull fresh uncontested bounties!
    """
    await asyncio.sleep(6.0)
    empty_cycles = 0
    while True:
        try:
            if orch.auto_spawn_enabled and not orch.solving_batch and not orch.scanning:
                await verify_batch_legitimacy(max_checks=12)
                solved = await _run_autopilot_solve_batch(max_count=2)
                if solved > 0:
                    empty_cycles = 0
                    await _autonomous_post_sync_actions({})
                    await asyncio.sleep(8.0)
                    continue
                # Queue ran dry -> first auto-heal 1 fixable failed/low-score code bounty, then trigger deep-page scan!
                empty_cycles += 1
                healed_one = False
                for fb in list_jobs(status="failed", source="all", limit=60):
                    if fb.get("source") not in {"bountyhub_bounty", "algora_bounty", "opire_bounty", "github_bounty"}:
                        continue
                    if orch.escrow_only_mode and fb.get("source") not in {"bountyhub_bounty", "algora_bounty", "opire_bounty"} and fb.get("legit_status") != "LEGIT_ESCROWED":
                        continue
                    if fb.get("legit_status") in {"FAKE_OR_MIRROR", "CROWDED", "UNFUNDED_OR_CLAIM_FIRST"}:
                        continue
                    if is_giant_monorepo(str(fb.get("company") or "")) or float(fb.get("estimated_inr") or 0) <= 0:
                        continue
                    if "solizardking/crust" in str(fb.get("company") or "").lower():
                        continue
                    if int(fb.get("retry_count") or 0) < 3:
                        update_job(fb["id"], {"status": "discovered", "resume_priority": 1})
                        log_event(f"Auto-Healer requeued failed bounty '{fb['title'][:48]}' for surgical retry.", level="action", source="autopilot")
                        healed_one = True
                        break
                if not healed_one:
                    # Also upgrade 1 low-score (<70) escrowed ready_for_review bounty that hasn't hit 3 retries yet
                    for wb in list_jobs(status="ready_for_review", source="all", limit=60):
                        if wb.get("source") not in {"bountyhub_bounty", "algora_bounty", "opire_bounty"} and wb.get("legit_status") != "LEGIT_ESCROWED":
                            continue
                        if wb.get("legit_status") in {"FAKE_OR_MIRROR", "CROWDED", "UNFUNDED_OR_CLAIM_FIRST"}:
                            continue
                        if is_giant_monorepo(str(wb.get("company") or "")) or float(wb.get("estimated_inr") or 0) <= 0:
                            continue
                        if int(wb.get("retry_count") or 0) >= 3:
                            continue
                        ags = get_agents_for_bounty(wb["id"])
                        if not ags or any("/pull/" in str(a.get("pr_compare_url") or "") for a in ags):
                            continue
                        if max(int(a.get("review_score") or 0) for a in ags) < 70:
                            update_job(wb["id"], {"status": "discovered", "retry_count": int(wb.get("retry_count") or 0) + 1, "resume_priority": 1})
                            log_event(f"Auto-Upgrader queued low-score escrowed bounty '{wb['title'][:48]}' for frontier re-solve.", level="action", source="autopilot")
                            healed_one = True
                            break
                if healed_one:
                    await asyncio.sleep(5.0)
                    continue
                if orch.auto_scan_enabled:
                    log_event(
                        f"Solver queue hit 0 — triggering deep-page scout scan #{empty_cycles} for fresh escrowed bounties...",
                        level="info",
                        source="autopilot",
                    )
                    await _trigger_bounty_scan()
                    # Gentle backoff when all currently open escrowed bounties are already solved so we respect GitHub limits
                    await asyncio.sleep(15.0 if empty_cycles <= 2 else 60.0)
                    continue
        except Exception as exc:
            log_event(f"Continuous solver loop note: {exc}", level="warn", source="autopilot")
        await asyncio.sleep(20.0)


async def _background_scout_loop() -> None:
    await asyncio.sleep(1.5)
    # Immediate startup resume sweep: submit any ready high-score patches finished right before stop/restart!
    try:
        await _autonomous_post_sync_actions({})
    except Exception as exc:
        log_event(f"Startup resume sweep note: {exc}", level="info", source="system")

    while True:
        try:
            if orch.auto_scan_enabled:
                await _trigger_bounty_scan()
            elif orch.auto_spawn_enabled and not orch.solving_batch:
                # Even if scanner is paused, continue solving remaining queued bounties seamlessly!
                asyncio.create_task(_run_autopilot_solve_batch(max_count=3))
        except Exception as exc:
            log_event(f"Scout Agent loop error: {exc}", level="error", source="scout")
        interval = get_runtime_config()["auto_scan_interval_sec"]
        await asyncio.sleep(max(30, interval))


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_db()
    orch.load_persisted()
    rec_jobs, rec_agents = recover_stale_jobs_and_agents()
    removed = purge_non_bounty_jobs()
    noise_removed = purge_noise_bounties()
    traps_removed = purge_trap_and_honeypot_bounties()
    usd_removed = purge_usd_only_bounties()
    elig_removed = purge_non_eligible_grants_and_quizzes()
    portal_removed = purge_manual_portal_and_hackathon_jobs() if orch.code_only_mode else 0
    reset_stale_telemetry()
    cleanup_agent_workspaces()
    _backfill_bounty_currencies()
    ensure_default_products()
    all_now = list_jobs(status="all", source="all", limit=500)
    open_prs_now = sum(1 for a in list_spawned_agents(limit=100) if "/pull/" in str(a.get("pr_compare_url") or ""))
    ready_now = sum(1 for b in all_now if b.get("status") == "ready_for_review")
    tracked_clicks_now = sum(1 for b in all_now if b.get("human_click_status"))
    cap_txt = "Unlimited/day" if orch.daily_pr_cap == 0 else f"{orch.daily_pr_cap}/day"
    mode_txt = "Code-Only Sniper" if orch.code_only_mode else "All Sources"
    orch.resume_summary = (
        f"Resumed checkpoint · {mode_txt} · {rec_jobs} interrupted queued first · {open_prs_now} PRs tracked · "
        f"{ready_now} ready · {tracked_clicks_now} clicked live · {cap_txt}"
    )
    if rec_jobs or rec_agents:
        log_event(
            f"Resume Checkpoint: {rec_jobs} interrupted bounty job(s) prioritized FIRST & {rec_agents} interrupted agent(s) cleaned.",
            level="action",
            source="system",
        )
    if removed or noise_removed or traps_removed or usd_removed or elig_removed or portal_removed:
        log_event(
            f"Shield cleanup: purged {removed} non-bounty, {noise_removed} unfunded, {traps_removed} traps, {usd_removed} USD-only, {elig_removed} non-eligible, {portal_removed} manual hackathons/portals.",
            level="info",
            source="shield",
        )
    log_event(f"Autopilot Engine ready — {orch.resume_summary}", level="success", source="system")
    if get_runtime_config().get("gumroad_access_token"):
        asyncio.create_task(sync_gumroad_store())
    orch._task = asyncio.create_task(_background_scout_loop())
    orch._solver_task = asyncio.create_task(_continuous_solver_loop())
    try:
        yield
    finally:
        if orch._task:
            orch._task.cancel()
        if orch._solver_task:
            orch._solver_task.cancel()


app = FastAPI(title="Earn Multi-Agent Bounty Factory", lifespan=lifespan)


@app.exception_handler(Exception)
async def global_safe_exception_handler(_request: Request, exc: Exception):
    """Never leak raw tracebacks or .env secrets in unexpected 500 error responses."""
    safe_msg = redact_secrets(f"{type(exc).__name__}: {str(exc)[:220]}")
    return JSONResponse(status_code=500, content={"detail": safe_msg})


ALLOWED_LOCAL_ORIGINS = {"http://127.0.0.1:8000", "http://localhost:8000"}
ALLOWED_LOCAL_HOSTS = {"127.0.0.1:8000", "localhost:8000", "127.0.0.1", "localhost", "testserver"}
ALLOWED_JOB_STATUSES = {"discovered", "working", "ready_for_review", "submitted", "paid", "failed", "closed_upstream"}
AGENT_ID_RE_STR = r"^agent_[a-zA-Z0-9]+$"
LEAD_ID_RE = re.compile(r"^lead_[a-f0-9]{10,20}$")
PRODUCT_ID_RE = re.compile(r"^prod_[a-z0-9_]{3,48}$")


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
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"

    path = request.url.path
    if path.endswith("/demo") or path.startswith("/p/"):
        # Untrusted AI-built client demos & public read-only previews run in an opaque sandboxed origin with ZERO local API or network access!
        response.headers["Content-Security-Policy"] = (
            "sandbox allow-scripts allow-forms allow-modals; default-src 'none'; "
            "img-src data: blob:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'"
        )
    elif path.endswith("/preview"):
        # Offline product previews allow localStorage/print/QR canvas, but ZERO fetch/XHR/network access to local API or internet!
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src 'self' data: blob:; style-src 'unsafe-inline'; "
            "script-src 'unsafe-inline'; connect-src 'none'; form-action 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; object-src 'none'"
        )
    elif path.endswith("/invoice") or path == "/store":
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
            "script-src 'none'; connect-src 'none'; frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'none'"
        )
    else:
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'"
        )
    if path == "/" or path.startswith("/static/"):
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
    GITHUB_TOKEN: str | None = None
    HEXBRAIN_API_KEY: str | None = None
    USER_UPI_ID: str | None = None
    USER_PAYEE_NAME: str | None = None
    USER_GMAIL_ADDRESS: str | None = None
    OUTREACH_BRAND_NAME: str | None = None
    OUTREACH_FROM_EMAIL: str | None = None
    OUTREACH_SMTP_HOST: str | None = None
    OUTREACH_SMTP_PORT: str | None = None
    OUTREACH_SMTP_USER: str | None = None
    OUTREACH_SMTP_PASS: str | None = None
    OUTREACH_IMAP_HOST: str | None = None
    OUTREACH_IMAP_PORT: str | None = None
    OUTREACH_IMAP_USER: str | None = None
    OUTREACH_IMAP_PASS: str | None = None
    OUTREACH_DAILY_EMAIL_CAP: str | None = None
    NETLIFY_AUTH_TOKEN: str | None = None
    NETLIFY_SITE_ID: str | None = None
    CLOUDFLARE_PAGES_TOKEN: str | None = None
    CLOUDFLARE_PAGES_PROJECT: str | None = None
    DEMO_PUBLIC_BASE_URL: str | None = None
    GUMROAD_MCP_URL: str | None = None
    GUMROAD_ACCESS_TOKEN: str | None = None
    USD_PAYOUT_RAIL: str | None = None
    COINDCX_USDC_ERC20: str | None = None
    COINDCX_USDC_BSC: str | None = None
    COINDCX_USDT_ERC20: str | None = None
    COINDCX_USDT_BSC: str | None = None
    COINDCX_ETH_ERC20: str | None = None
    COINDCX_BTC_ADDRESS: str | None = None
    COINDCX_USDC_SOLANA: str | None = None
    COINDCX_SOL_ADDRESS: str | None = None
    COINDCX_USDC_POLYGON: str | None = None
    COINDCX_USDT_POLYGON: str | None = None
    COINDCX_USDT_TRC20: str | None = None
    COINDCX_USDC_BASE: str | None = None
    COINDCX_USDC_ARBITRUM: str | None = None
    COINDCX_USDT_ARBITRUM: str | None = None
    USER_SKILLS: str | None = None
    AUTO_SCAN_INTERVAL_SEC: str | None = None
    MANUAL_BUDGET_CAP_INR: str | None = None


class AutopilotConfigUpdate(BaseModel):
    auto_scan_enabled: bool | None = None
    auto_spawn_enabled: bool | None = None
    auto_prep_fork_enabled: bool | None = None
    auto_submit_pr_enabled: bool | None = None
    auto_claim_comment_enabled: bool | None = None
    code_only_mode: bool | None = None
    escrow_only_mode: bool | None = None
    outreach_auto_send_enabled: bool | None = None
    auto_publish_gumroad_mcp: bool | None = None
    daily_pr_cap: int | None = None
    min_auto_pr_score: int | None = None


class FreelanceLeadCreateRequest(BaseModel):
    title: str = Field(..., min_length=3, max_length=160)
    description: str = Field(..., min_length=8, max_length=5000)
    company: str = ""
    url: str = ""
    contact_email: str = ""
    budget_text: str = "₹10,000 / Negotiable"
    estimated_inr: float = 0.0


class FreelanceStatusRequest(BaseModel):
    status: str
    paid_amount_inr: float = 0.0
    note: str = ""


class ProductGenerateRequest(BaseModel):
    name: str = Field(..., min_length=3, max_length=100)
    idea: str = Field(..., min_length=10, max_length=2500)
    price_inr: float = 299.0
    price_usd: float = 9.0


class ProductPublishRequest(BaseModel):
    store_url: str = ""


class ProductSaleRequest(BaseModel):
    amount_inr: float = Field(..., gt=0)
    note: str = ""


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
    db_ok = True
    prods_n = 0
    try:
        prods_n = len(list_digital_products(limit=20))
    except Exception:
        db_ok = False
    return {
        "ok": db_ok,
        "time": utc_now(),
        "db_ok": db_ok,
        "escrow_only_mode": orch.escrow_only_mode,
        "code_only_mode": orch.code_only_mode,
        "products_ready": prods_n,
        "gumroad_connected": bool(get_runtime_config().get("gumroad_access_token")),
    }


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
        "bountyhub_bounty": sum(1 for b in all_bounties if b["source"] == "bountyhub_bounty"),
        "algora_bounty": sum(1 for b in all_bounties if b["source"] == "algora_bounty"),
        "opire_bounty": sum(1 for b in all_bounties if b["source"] == "opire_bounty"),
        "poidh_bounty": sum(1 for b in all_bounties if b["source"] == "poidh_bounty"),
        "superteam_bounty": sum(1 for b in all_bounties if b["source"] == "superteam_bounty"),
        "superteam_grant": sum(1 for b in all_bounties if b["source"] == "superteam_grant"),
        "unstop_inr": sum(1 for b in all_bounties if b["source"] == "unstop_inr"),
        "devfolio_online": sum(1 for b in all_bounties if b["source"] == "devfolio_online"),
        "immunefi_bounty": sum(1 for b in all_bounties if b["source"] == "immunefi_bounty"),
        "cantina_bounty": sum(1 for b in all_bounties if b["source"] == "cantina_bounty"),
        "sherlock_contest": sum(1 for b in all_bounties if b["source"] == "sherlock_contest"),
        "bug_bounty": sum(1 for b in all_bounties if b["source"] in {"bug_bounty", "immunefi_bounty", "cantina_bounty", "sherlock_contest"}),
        "devpost_challenge": sum(1 for b in all_bounties if b["source"] == "devpost_challenge"),
        "solved": sum(1 for b in all_bounties if b["status"] in {"ready_for_review", "submitted", "paid"}),
        "working": sum(1 for b in all_bounties if b["status"] == "working"),
        "matched": sum(1 for b in all_bounties if b.get("chain_match") in {"matched", "check", "usd_inr_rail"}),
        "inr_bounties": sum(1 for b in all_bounties if str(b.get("currency") or "").upper() == "INR"),
        "usd_inr_bounties": sum(1 for b in all_bounties if b.get("chain_match") == "usd_inr_rail"),
        "paid": sum(1 for b in all_bounties if b["status"] == "paid"),
        "agents_total": len(agents),
        "agents_completed": sum(1 for a in agents if a["status"] == "completed"),
        "agents_failed": sum(1 for a in agents if a["status"] == "failed"),
        "agents_active": sum(1 for a in agents if a["status"] in {"spawning", "analyzing", "coding"}),
        "tracked_prs": sum(1 for a in agents if "/pull/" in str(a.get("pr_compare_url") or "")),
    }

    bounty_by_id = {b["id"]: b for b in all_bounties}
    submitted_prs = []
    for ag in agents:
        pr_url = str(ag.get("pr_compare_url") or "")
        if "/pull/" not in pr_url:
            continue
        jb = bounty_by_id.get(ag["bounty_id"]) or {}
        submitted_prs.append(
            {
                "agent_id": ag["id"],
                "bounty_id": ag["bounty_id"],
                "source": jb.get("source") or "",
                "title": jb.get("title") or ag.get("bounty_title") or "",
                "company": jb.get("company") or "",
                "pr_url": pr_url,
                "budget_text": jb.get("budget_text") or "",
                "currency": jb.get("currency") or "",
                "network": jb.get("network") or "",
                "estimated_inr": float(jb.get("estimated_inr") or 0.0),
                "review_score": int(ag.get("review_score") or 0),
                "status": jb.get("status") or "submitted",
                "ci_status": jb.get("pr_ci_status") or "",
                "review_status": jb.get("pr_review_status") or "",
                "action_url": jb.get("action_url") or "",
                "human_click_status": jb.get("human_click_status") or "",
                "human_clicked_at": jb.get("human_clicked_at") or "",
                "human_progress_note": jb.get("human_progress_note") or "",
                "competition_note": jb.get("competition_note") or "",
                "updated_at": jb.get("updated_at") or ag.get("updated_at") or "",
            }
        )

    # Build unified live Post-Click + Submitted Progress Tracker (every clicked item, submitted PR, or portal submission!)
    tracked_progress: list[dict[str, Any]] = []
    seen_prog_ids: set[str] = set()
    ag_by_bounty: dict[str, dict[str, Any]] = {}
    for ag in agents:
        bid = ag.get("bounty_id") or ""
        if bid and (bid not in ag_by_bounty or "/pull/" in str(ag.get("pr_compare_url") or "")):
            ag_by_bounty[bid] = ag

    for b in all_bounties:
        bid = b["id"]
        hclick = str(b.get("human_click_status") or "").strip()
        st = str(b.get("status") or "")
        ag = ag_by_bounty.get(bid) or {}
        pr_url = str(ag.get("pr_compare_url") or "")
        has_pr = "/pull/" in pr_url
        if not (hclick or st in {"submitted", "paid"} or has_pr):
            continue
        if bid in seen_prog_ids:
            continue
        seen_prog_ids.add(bid)

        rev = str(b.get("pr_review_status") or "")
        ci = str(b.get("pr_ci_status") or "")
        prog_note = str(b.get("human_progress_note") or "").strip()
        is_closed = rev == "CLOSED"
        is_merged = rev == "MERGED" or "escrow approved" in prog_note.lower()
        is_paid = st == "paid"

        if is_paid:
            step_idx, stage_label, pct = 5, "PAID & VERIFIED ₹", 100
        elif is_closed:
            step_idx, stage_label, pct = 2, "CLOSED UPSTREAM", 40
        elif is_merged:
            step_idx, stage_label, pct = 4, "MERGED · PAYOUT RELEASING", 85
        elif hclick in {"bountyhub_claimed", "cla_signed", "portal_submitted", "payout_claimed"}:
            step_idx, stage_label, pct = 3, "YOUR CLICK DONE · TRACKING LIVE", 65
        elif has_pr or st == "submitted":
            step_idx, stage_label, pct = 2, "SUBMITTED · TRACKING LIVE", 50
        else:
            step_idx, stage_label, pct = 1, "SOLVED", 25

        live_detail = prog_note or (
            f"PR {ci or 'OPEN'} · {rev or 'AWAITING REVIEW'}"
            if has_pr
            else (str(b.get("competition_note") or "") or "Submitted — tracking payout")
        )
        tracked_progress.append(
            {
                "bounty_id": bid,
                "agent_id": ag.get("id") or "",
                "source": b.get("source") or "",
                "title": b.get("title") or "",
                "company": b.get("company") or "",
                "budget_text": b.get("budget_text") or "",
                "estimated_inr": float(b.get("estimated_inr") or 0.0),
                "status": st,
                "step_index": step_idx,
                "stage_label": stage_label,
                "progress_pct": pct,
                "live_detail": live_detail,
                "human_click_status": hclick,
                "human_clicked_at": b.get("human_clicked_at") or "",
                "pr_url": pr_url if has_pr else "",
                "action_url": b.get("action_url") or "",
                "url": b.get("url") or "",
                "ci_status": ci,
                "review_status": rev,
                "updated_at": b.get("updated_at") or "",
            }
        )
    tracked_progress.sort(key=lambda x: (-int(x["step_index"]), -float(x["estimated_inr"]), str(x["updated_at"])), reverse=False)

    # Build Failure Diagnostics list (failed or low-score < min_auto_pr_score non-submitted code bounties)
    failed_diagnostics: list[dict[str, Any]] = []
    for b in all_bounties:
        st = str(b.get("status") or "")
        if st in {"submitted", "paid", "closed_upstream"}:
            continue
        if b.get("source") not in {"bountyhub_bounty", "opire_bounty", "github_bounty", "custom"}:
            continue
        ag = ag_by_bounty.get(b["id"]) or {}
        score = int(ag.get("review_score") or 0)
        is_failed_job = st == "failed" or (ag and ag.get("status") == "failed")
        is_low_ready = st == "ready_for_review" and score < orch.min_auto_pr_score
        if not (is_failed_job or is_low_ready):
            continue
        err_txt = str(ag.get("error_text") or "").strip()
        syn_rep = str(ag.get("syntax_report") or "").strip()
        rev_notes = str(ag.get("review_notes") or "").strip()
        raw_diag = err_txt or (syn_rep if ag and not ag.get("syntax_ok") else "") or rev_notes or str(b.get("legit_reason") or "Failed previous solve attempt")
        low_d = raw_diag.lower()
        if "no repo file edits" in low_d or "truncated" in low_d:
            cat = "Format / Truncated"
        elif "verification failed" in low_d or "syntax" in low_d or "ruff" in low_d or "inline style" in low_d or "test failed" in low_d:
            cat = "Syntax / Test Fail"
        elif "429" in low_d or "timed out" in low_d or "providers failed" in low_d:
            cat = "AI Quota / Timeout"
        elif "clone" in low_d or "repo_too_large" in low_d:
            cat = "Repo Clone"
        elif b.get("legit_status") in {"FAKE_OR_MIRROR", "CROWDED", "UNFUNDED_OR_CLAIM_FIRST"}:
            cat = str(b.get("legit_status"))
        elif score < orch.min_auto_pr_score:
            cat = f"Critic {score}/100"
        else:
            cat = "Failed"

        can_heal = (
            b.get("legit_status") not in {"FAKE_OR_MIRROR", "CROWDED", "UNFUNDED_OR_CLAIM_FIRST"}
            and b.get("agent_access") not in {"HUMAN_ONLY", "NO_AI_POLICY"}
            and not is_giant_monorepo(str(b.get("company") or ""))
            and float(b.get("estimated_inr") or 0) > 0
        )
        failed_diagnostics.append(
            {
                "bounty_id": b["id"],
                "agent_id": ag.get("id") or "",
                "source": b.get("source") or "",
                "company": b.get("company") or "",
                "title": b.get("title") or "",
                "url": b.get("url") or "",
                "budget_text": b.get("budget_text") or "",
                "estimated_inr": float(b.get("estimated_inr") or 0.0),
                "status": st,
                "legit_status": b.get("legit_status") or "UNCHECKED",
                "review_score": score,
                "retry_count": int(b.get("retry_count") or 0),
                "category": cat,
                "diagnosis": raw_diag[:240],
                "can_auto_heal": can_heal,
                "updated_at": b.get("updated_at") or "",
            }
        )
    failed_diagnostics.sort(key=lambda x: (0 if x["can_auto_heal"] else 1, -float(x["estimated_inr"]), -int(x["review_score"])))
    counts["failed_fixable"] = sum(1 for x in failed_diagnostics if x["can_auto_heal"])

    ledger = get_ledger_summary(cfg["manual_budget_cap_inr"])
    pending_pr_inr = round(
        sum(float(p["estimated_inr"]) for p in submitted_prs if p["status"] == "submitted" and p["review_status"] != "CLOSED"),
        2,
    )
    merged_unpaid_inr = round(
        sum(float(p["estimated_inr"]) for p in submitted_prs if p["review_status"] == "MERGED" and p["status"] != "paid"),
        2,
    )
    ready_inr = round(
        sum(
            float(b.get("estimated_inr") or 0)
            for b in all_bounties
            if b.get("status") == "ready_for_review" and b.get("legit_status") not in {"FAKE_OR_MIRROR", "CROWDED"}
        ),
        2,
    )

    # Compute ONLY genuine human-gated clicks ("human_actions") with exact reason, direct URL & copyable kit!
    dismissed = list_dismissed_actions()
    needs_your_click: list[dict[str, Any]] = []

    # Priority 1: Live on-chain funds sitting in CoinDCX ready to sell -> INR bank
    live_onchain_inr = float(wallet.get("total_onchain_inr") or 0.0)
    if live_onchain_inr >= 100.0:
        akey = f"cashout:{int(live_onchain_inr)}"
        if akey not in dismissed:
            needs_your_click.append(
                {
                    "action_key": akey,
                    "priority": 1,
                    "urgency": "critical",
                    "kind": "CASH OUT",
                    "title": f"Real Crypto Arrived ({live_onchain_inr:,.0f} INR) — Withdraw to Bank",
                    "reason": "Verified crypto balance detected on-chain in your CoinDCX deposit wallet. Sell crypto → INR and withdraw inside CoinDCX (banking withdrawal requires your 2FA/OTP).",
                    "steps": ["Open CoinDCX app", "Sell received crypto to INR", "Withdraw INR to your bank & click Done ✓"],
                    "url": "https://coindcx.com/",
                    "cta": "Open CoinDCX ↗",
                    "inr": live_onchain_inr,
                    "bounty_id": "",
                    "agent_id": "",
                    "has_kit": False,
                }
            )

    # Priority 1-2: Open/Merged PRs needing a real human click (MERGED payout claim OR web CLA signature)
    for p in submitted_prs:
        ci = str(p.get("ci_status") or "")
        rev = str(p.get("review_status") or "")
        act_url = str(p.get("action_url") or "").strip()
        if rev == "MERGED" and p["status"] != "paid":
            akey = f"merged:{p['bounty_id']}"
            if akey not in dismissed:
                needs_your_click.append(
                    {
                        "action_key": akey,
                        "priority": 1,
                        "urgency": "critical",
                        "kind": "CLAIM MONEY",
                        "title": f"PR MERGED — Claim Your Payout ({p['company']})",
                        "reason": "Your PR was merged upstream! Open the claim link to confirm your payout address (auto-claim already posted if allowed; verify private portal/wallet).",
                        "steps": ["Click 'Claim Payout ↗'", "Confirm your exact chain CoinDCX address / UPI", "Click 'Paid ₹' once funds arrive"],
                        "url": act_url or p["pr_url"],
                        "cta": "Claim Payout ↗",
                        "inr": p["estimated_inr"],
                        "bounty_id": p["bounty_id"],
                        "agent_id": p["agent_id"],
                        "has_kit": False,
                    }
                )
        elif ci.startswith("CLA REQUIRED"):
            akey = f"cla:{p['bounty_id']}"
            if akey not in dismissed:
                needs_your_click.append(
                    {
                        "action_key": akey,
                        "priority": 2,
                        "urgency": "high",
                        "kind": "SIGN CLA",
                        "title": f"Sign 1-Time Legal CLA to Unblock Merge ({p['company']})",
                        "reason": f"Your PR is OPEN & MERGEABLE, but GitHub {ci} requires a 1-time legal web CLA signature with your GitHub account before maintainers can merge & pay.",
                        "steps": ["Click 'Sign CLA / Open PR ↗'", "Complete the web CLA form with @nilanjan-guha", "Click 'Done ✓' once CLA turns green"],
                        "url": act_url or p["pr_url"],
                        "cta": "Sign CLA ↗" if act_url else "Open PR & CLA ↗",
                        "inr": p["estimated_inr"],
                        "bounty_id": p["bounty_id"],
                        "agent_id": p["agent_id"],
                        "has_kit": False,
                    }
                )
        elif p.get("source") == "bountyhub_bounty" and p["status"] == "submitted" and rev != "CLOSED":
            akey = f"bh_claim:{p['bounty_id']}"
            if akey not in dismissed:
                fixed_bh_url = (act_url or "https://www.bountyhub.dev/en/bounties").replace(
                    "/en/bounty/view?id=", "/en/bounty/view/"
                )
                needs_your_click.append(
                    {
                        "action_key": akey,
                        "priority": 2,
                        "urgency": "high",
                        "kind": "CLAIM BOUNTYHUB",
                        "title": f"Link Your Live PR on BountyHub ({p['company']})",
                        "reason": f"Autopilot already submitted your GitHub PR! BountyHub has no public MCP/claim API, so paste your PR URL into 'Submit Claim' once to lock {p['budget_text']} (→ INR) escrow.",
                        "steps": ["Click 'Copy PR URL'", "Click 'Open BountyHub ↗' → Submit Claim", "Paste PR URL & click 'Done ✓'"],
                        "url": fixed_bh_url,
                        "cta": "Open BountyHub ↗",
                        "pr_url_copy": p["pr_url"],
                        "inr": p["estimated_inr"],
                        "bounty_id": p["bounty_id"],
                        "agent_id": p["agent_id"],
                        "has_kit": False,
                    }
                )

    # Priority 3: Ready High-Quality Manual-Portal Deliverables (Unstop INR / POIDH / Superteam / Devfolio)
    for b in all_bounties:
        if b.get("status") != "ready_for_review":
            continue
        if b.get("legit_status") in {"FAKE_OR_MIRROR", "CROWDED"}:
            continue
        if b.get("source") in {"superteam_bounty", "unstop_inr", "poidh_bounty", "devfolio_online", "superteam_grant"}:
            ag_match = next(
                (a for a in agents if a["bounty_id"] == b["id"] and a["status"] == "completed" and int(a.get("review_score") or 0) >= 75),
                None,
            )
            if ag_match:
                akey = f"portal:{b['id']}:{ag_match['id']}"
                if akey not in dismissed:
                    src_name = str(b.get("company") or b.get("source") or "Portal")
                    is_social = b.get("source") == "superteam_bounty"
                    needs_your_click.append(
                        {
                            "action_key": akey,
                            "priority": 3,
                            "urgency": "high",
                            "kind": "SUBMIT PORTAL",
                            "title": f"Ready ({ag_match['review_score']}/100): {b['title'][:58]}",
                            "reason": f"Autopilot already built your complete deliverable & paste-ready Submit Kit ({b.get('budget_text', '')}). Only needs your logged-in click on {src_name} to submit.",
                            "steps": [
                                "Click 'Copy Kit' (or 'ZIP')",
                                f"Click 'Open Portal ↗' while logged into {src_name}",
                                "Paste & click Submit, then click 'Done ✓'",
                            ],
                            "url": b.get("url", ""),
                            "cta": "Open Portal ↗",
                            "inr": float(b.get("estimated_inr") or 0.0),
                            "bounty_id": b["id"],
                            "agent_id": ag_match["id"],
                            "has_kit": True,
                            "is_social": is_social,
                        }
                    )

    # Engine B Blinking Actions: Client Replies (Priority 1!) + Ready Anonymous Studio Demos!
    freelance_leads = list_freelance_leads(status="all", limit=60)
    outreach_stats = get_outreach_stats()
    outreach_ready, _ = is_outreach_mailbox_ready()
    brand_name = str(cfg.get("outreach_brand_name") or "DevCraft Studio").strip()
    outreach_sender = str(cfg.get("outreach_from_email") or "").strip()

    for rlead in [l for l in freelance_leads if l.get("status") == "replied"][:4]:
        akey = f"reply:{rlead['id']}:{int(rlead.get('reply_count') or 1)}"
        if akey not in dismissed:
            needs_your_click.append(
                {
                    "action_key": akey,
                    "priority": 1,
                    "urgency": "critical",
                    "kind": "CLIENT REPLIED",
                    "title": f"Client Reply from {rlead['company']} ({rlead.get('reply_from') or rlead.get('contact_email')})",
                    "reason": f"Reply received ({rlead.get('reply_received_at') or 'recent'}): \"{str(rlead.get('reply_snippet') or '')[:180]}\"",
                    "steps": ["Open Engine B -> Outreach tab to read full reply", "Respond from your separate outreach mailbox", "Click 'Done ✓' when handled"],
                    "url": f"https://mail.google.com/mail/?authuser={outreach_sender}" if outreach_sender else "",
                    "cta": "Open Outreach Inbox ↗" if outreach_sender else "",
                    "demo_url": str(rlead.get("public_demo_url") or (f"/p/{rlead['public_slug']}" if rlead.get("public_slug") else "")),
                    "inr": float(rlead.get("estimated_inr") or 0.0),
                    "bounty_id": rlead["id"],
                    "lead_id": rlead["id"],
                    "agent_id": "",
                    "has_kit": False,
                }
            )

    # Only blink individual SEND PITCH cards when separate SMTP outreach mailbox is configured & ready to fire!
    if outreach_ready:
        for lead in [l for l in freelance_leads if l.get("status") == "pitch_ready"][:3]:
            akey = f"pitch:{lead['id']}"
            if akey not in dismissed:
                email = str(lead.get("contact_email") or "").strip()
                pitch_txt = str(lead.get("pitch_text") or "")
                pub_demo = str(lead.get("public_demo_url") or "").strip()
                preview_url = pub_demo or (f"/p/{lead['public_slug']}" if lead.get("public_slug") else (f"/api/freelance/{lead['id']}/demo" if lead.get("demo_path") else ""))
                needs_your_click.append(
                    {
                        "action_key": akey,
                        "priority": 2,
                        "urgency": "high",
                        "kind": "SEND PITCH",
                        "title": f"Anonymous Studio Pitch ({lead['fit_score']}% fit): {lead['company']} — {lead['title'][:44]}",
                        "reason": (
                            f"100% anonymous ({brand_name} — ZERO personal name/GitHub). Ready to send from {outreach_sender} to {email}"
                            + (f" with live read-only demo ({pub_demo})." if pub_demo else ".")
                        ),
                        "steps": ["Click 'Preview as Client ↗'", "Click 'Send Anonymous Mail' (sends via separate SMTP)", "Replies auto-sync via IMAP!"],
                        "url": "" if email else str(lead.get("url") or ""),
                        "cta": "" if email else "Open Client Post ↗",
                        "can_smtp_send": bool(email),
                        "pitch_copy": pitch_txt,
                        "demo_url": preview_url,
                        "inr": float(lead.get("estimated_inr") or 0.0),
                        "bounty_id": lead["id"],
                        "lead_id": lead["id"],
                        "agent_id": "",
                        "has_kit": False,
                    }
                )

    # Engine C Blinking Actions: Fully automated via Gumroad MCP when connected (zero manual ZIP upload!)
    digital_products = list_digital_products(limit=30)
    gumroad_state = get_cached_gumroad_state()
    gumroad_connected = bool(gumroad_state.get("connected"))
    unpublished_prods = [p for p in digital_products if p.get("status") == "built"]
    if gumroad_connected:
        if unpublished_prods:
            akey = f"gumroad_mcp_pub:{len(unpublished_prods)}"
            if akey not in dismissed:
                needs_your_click.append(
                    {
                        "action_key": akey,
                        "priority": 2,
                        "urgency": "high",
                        "kind": "GUMROAD MCP",
                        "title": f"Publish {len(unpublished_prods)} Ready Product(s) LIVE via Gumroad MCP",
                        "reason": "Gumroad MCP already created drafts & attached clean offline buyer files — zero ZIP download or manual Gumroad upload needed!",
                        "steps": ["Click 'Publish All Live via MCP ✓' once — all products go LIVE immediately (USD → INR bank payout)!"],
                        "url": "",
                        "cta": "",
                        "mcp_publish_all": True,
                        "unpublished_count": len(unpublished_prods),
                        "inr": sum(float(p.get("price_inr") or 299.0) for p in unpublished_prods),
                        "bounty_id": "",
                        "agent_id": "",
                        "has_kit": False,
                    }
                )
    else:
        for prod in unpublished_prods[:2]:
            akey = f"prod:{prod['id']}"
            if akey not in dismissed:
                needs_your_click.append(
                    {
                        "action_key": akey,
                        "priority": 3,
                        "urgency": "high",
                        "kind": "PUBLISH PRODUCT",
                        "title": f"Ready to Sell (₹{int(prod['price_inr'])} / ${int(prod['price_usd'])}): {prod['name'][:52]}",
                        "reason": "Connect Gumroad MCP in Engine C for 1-click auto-publish, OR upload this ZIP manually once.",
                        "steps": ["Click '1. Download ZIP'", "Click '2. Copy Listing'", "Click 'Upload on Gumroad ↗' & click 'Done ✓'"],
                        "url": "https://gumroad.com/products/new",
                        "cta": "Upload on Gumroad ↗",
                        "product_id": prod["id"],
                        "inr": float(prod.get("price_inr") or 299.0),
                        "bounty_id": prod["id"],
                        "agent_id": "",
                        "has_kit": False,
                    }
                )

    needs_your_click.sort(key=lambda x: (int(x.get("priority", 9)), -float(x.get("inr") or 0.0)))

    from app.browser_scout import is_obscura_available

    return {
        "config": cfg,
        "obscura_installed": is_obscura_available(),
        "models": models,
        "prices": get_cached_inr_rates(),
        "scanner": {
            "auto_enabled": orch.auto_scan_enabled,
            "auto_spawn_enabled": orch.auto_spawn_enabled,
            "auto_prep_fork_enabled": orch.auto_prep_fork_enabled,
            "auto_submit_pr_enabled": orch.auto_submit_pr_enabled,
            "auto_claim_comment_enabled": orch.auto_claim_comment_enabled,
            "code_only_mode": orch.code_only_mode,
            "escrow_only_mode": orch.escrow_only_mode,
            "outreach_auto_send_enabled": orch.outreach_auto_send_enabled,
            "auto_publish_gumroad_mcp": orch.auto_publish_gumroad_mcp,
            "daily_pr_cap": orch.daily_pr_cap,
            "unlimited_mode": orch.daily_pr_cap == 0,
            "daily_prs_submitted": count_daily_actions("auto_pr_submit"),
            "daily_claims_posted": count_daily_actions("auto_claim"),
            "daily_pr_fixes": count_daily_actions("auto_pr_fix"),
            "daily_pr_rebases": count_daily_actions("auto_pr_rebase"),
            "daily_payout_claims": count_daily_actions("auto_payout_claim"),
            "min_auto_pr_score": orch.min_auto_pr_score,
            "auto_spawned_count": orch.auto_spawned_count,
            "auto_spawn_cap": orch.auto_spawn_session_cap,
            "scanning": orch.scanning,
            "solving_batch": orch.solving_batch,
            "last_error": orch.last_error,
            "last_scan_at": orch.last_scan_at,
            "resume_summary": orch.resume_summary,
            "last_result": orch.last_result,
            "interval_sec": cfg["auto_scan_interval_sec"],
            "base_arb_configured": bool(cfg.get("coindcx_usdc_base") or cfg.get("coindcx_usdc_arbitrum")),
        },
        "counts": counts,
        "bounties": bounties,
        "agents": agents,
        "submitted_prs": submitted_prs,
        "tracked_progress": tracked_progress[:30],
        "failed_diagnostics": failed_diagnostics[:30],
        "freelance_leads": freelance_leads,
        "outreach_stats": outreach_stats,
        "digital_products": digital_products,
        "gumroad": gumroad_state,
        "needs_your_click": needs_your_click[:14],
        "earnings_pipeline": {
            "verified_onchain_live_inr": float(wallet.get("total_onchain_inr") or 0.0),
            "verified_onchain_ledger_inr": float(ledger.get("verified_onchain_earnings_inr") or 0.0),
            "verified_upi_ledger_inr": float(ledger.get("verified_upi_earnings_inr") or 0.0),
            "total_verified_earned_inr": float(ledger.get("total_earnings_inr") or 0.0),
            "merged_ready_to_claim_inr": merged_unpaid_inr,
            "active_prs_pipeline_inr": pending_pr_inr,
            "ready_solutions_pipeline_inr": ready_inr,
            "chains_synced": int(wallet.get("chains_synced") or 0),
            "chains_total": int(wallet.get("chains_total") or 8),
        },
        "wallet_tracker": wallet,
        "payment_alerts": list_payment_alerts(only_unseen=True, limit=20),
        "best_model": leaderboard[0] if leaderboard else None,
        "model_leaderboard": leaderboard,
        "strategy_memory": list_strategy_memory(12),
        "knowledge_base": list_knowledge_entries(24),
        "knowledge_total_core": len(LEARNING_TOPICS),
        "ledger": ledger,
        "custom_feeds": list_custom_feeds(),
        "logs": list_logs(80),
    }


class ActionDismissRequest(BaseModel):
    action_key: str = Field(..., min_length=2, max_length=200)
    bounty_id: str = ""
    agent_id: str = ""
    kind: str = ""
    note: str = ""


@app.post("/api/actions/dismiss")
async def dismiss_action_endpoint(payload: ActionDismissRequest):
    key = payload.action_key.strip()
    now = utc_now()
    dismiss_human_action(key)
    tracked_stage = ""

    # Post-click lifecycle tracking: every click stops blinking AND enters live progress tracking!
    if key.startswith("bh_claim:"):
        bounty_id = payload.bounty_id or key.split(":", 1)[1]
        tracked_stage = "bountyhub_claimed"
        update_job(
            bounty_id,
            {
                "human_click_status": "bountyhub_claimed",
                "human_clicked_at": now,
                "human_progress_note": "BountyHub Claim Linked ✓ — live tracking GitHub PR merge & escrow release!",
            },
        )
        log_event(f"Tracked your click: BountyHub claim linked for {bounty_id} — watching PR merge & payout.", level="success", source="tracker")
    elif key.startswith("cla:"):
        bounty_id = payload.bounty_id or key.split(":", 1)[1]
        tracked_stage = "cla_signed"
        update_job(
            bounty_id,
            {
                "pr_ci_status": "CLA SIGNED · WAITING BOT",
                "human_click_status": "cla_signed",
                "human_clicked_at": now,
                "human_progress_note": "CLA signed ✓ — triggered @cla-bot check, verifying GitHub green check!",
            },
        )
        for ag in get_agents_for_bounty(bounty_id):
            pr_url = str(ag.get("pr_compare_url") or "").strip().rstrip("/")
            if "/pull/" in pr_url:
                from app.db import has_recorded_action, record_daily_action
                from app.agent import _post_pr_comment_sync

                if not has_recorded_action("auto_cla_recheck", bounty_id):
                    try:
                        await asyncio.to_thread(_post_pr_comment_sync, pr_url, "@cla-bot check")
                        record_daily_action("auto_cla_recheck", bounty_id, pr_url)
                        log_event(f"Posted '@cla-bot check' on {pr_url} after you marked CLA Done.", level="info", source="github_pr")
                    except Exception:
                        pass
                break
    elif key.startswith("portal:"):
        parts = key.split(":")
        bounty_id = payload.bounty_id or (parts[1] if len(parts) > 1 else "")
        if bounty_id:
            tracked_stage = "portal_submitted"
            update_job(
                bounty_id,
                {
                    "status": "submitted",
                    "human_click_status": "portal_submitted",
                    "human_clicked_at": now,
                    "human_progress_note": "Submitted on portal ✓ — tracking winner results & INR/Crypto payout!",
                },
            )
            log_event(f"Tracked your click: Portal submission moved to Live Tracked Progress ({bounty_id}).", level="success", source="tracker")
    elif key.startswith("merged:"):
        bounty_id = payload.bounty_id or key.split(":", 1)[1]
        tracked_stage = "payout_claimed"
        update_job(
            bounty_id,
            {
                "human_click_status": "payout_claimed",
                "human_clicked_at": now,
                "human_progress_note": "Payout claim confirmed ✓ — watching CoinDCX on-chain / Indian bank arrival!",
            },
        )
        log_event(f"Tracked your click: Merged PR payout claimed for {bounty_id} — watching wallet/bank.", level="success", source="payout")
    elif key.startswith("cashout:"):
        tracked_stage = "cashout_done"
        set_autopilot_setting("last_cashout_confirmed_at", now)
        log_event("Tracked your click: CoinDCX crypto-to-bank withdrawal confirmed.", level="success", source="payout")
    elif key.startswith("pitch:"):
        lead_id = payload.bounty_id or key.split(":", 1)[1]
        tracked_stage = "pitched"
        update_freelance_lead(lead_id, {"status": "pitched"})
        log_event(f"Tracked your click: Client pitch marked SENT ({lead_id}).", level="success", source="freelance")
    elif key.startswith("prod:"):
        prod_id = payload.bounty_id or key.split(":", 1)[1]
        tracked_stage = "published"
        update_digital_product(prod_id, {"status": "published"})
        log_event(f"Tracked your click: Digital micro-product marked PUBLISHED ({prod_id}).", level="success", source="products")

    return {"ok": True, "action_key": key, "tracked_stage": tracked_stage}


@app.post("/api/alerts/dismiss")
async def dismiss_payment_alerts():
    cleared = mark_payment_alerts_seen()
    return {"ok": True, "dismissed": cleared}


@app.get("/api/tracker/wallet")
async def tracker_wallet(force: bool = True):
    return await fetch_wallet_tracker(force=force)


@app.post("/api/tracker/sync")
async def tracker_sync():
    prices, res, wallet = await asyncio.gather(
        fetch_live_inr_rates(force=True),
        sync_upstream_bounty_statuses(max_checks=10),
        fetch_wallet_tracker(force=True),
    )
    gr = None
    if get_runtime_config().get("gumroad_access_token"):
        try:
            gr = await sync_gumroad_store()
        except Exception:
            gr = get_cached_gumroad_state()
    out_rep = None
    ok_mail, _ = is_outreach_mailbox_ready()
    if ok_mail:
        try:
            out_rep = await sync_outreach_replies()
        except Exception:
            out_rep = {"checked": False, "new_replies": 0}
    await asyncio.to_thread(_backfill_bounty_currencies)
    return {"upstream": res, "wallet": wallet, "prices": prices, "gumroad": gr, "outreach_replies": out_rep}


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
        and not ((k.endswith("_API_KEY") or k.endswith("_TOKEN") or k.endswith("_BACKUP") or k.endswith("_PASS")) and v.strip() == "")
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
    set_autopilot_setting("auto_scan_enabled", "1" if payload.enabled else "0")
    log_event(
        f"Bounty Scout auto-scanner {'ENABLED' if payload.enabled else 'PAUSED'}.",
        level="info",
        source="scout",
    )
    return {"auto_enabled": orch.auto_scan_enabled}


@app.post("/api/agents/auto-spawn/toggle")
async def toggle_auto_spawn(payload: ToggleBoolRequest):
    orch.auto_spawn_enabled = payload.enabled
    set_autopilot_setting("auto_spawn_enabled", "1" if payload.enabled else "0")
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
    set_autopilot_setting("auto_prep_fork_enabled", "1" if payload.enabled else "0")
    log_event(
        f"Auto-Prepare Fork (own fork only, Critic >=80, respects NO_AI_POLICY) {'ON' if payload.enabled else 'OFF'}.",
        level="action" if payload.enabled else "info",
        source="github_pr",
    )
    return {"auto_prep_fork_enabled": orch.auto_prep_fork_enabled}


@app.post("/api/autopilot/config")
async def update_autopilot_config(payload: AutopilotConfigUpdate):
    if payload.auto_scan_enabled is not None:
        orch.auto_scan_enabled = payload.auto_scan_enabled
        set_autopilot_setting("auto_scan_enabled", "1" if payload.auto_scan_enabled else "0")
    if payload.auto_spawn_enabled is not None:
        orch.auto_spawn_enabled = payload.auto_spawn_enabled
        set_autopilot_setting("auto_spawn_enabled", "1" if payload.auto_spawn_enabled else "0")
    if payload.auto_prep_fork_enabled is not None:
        orch.auto_prep_fork_enabled = payload.auto_prep_fork_enabled
        set_autopilot_setting("auto_prep_fork_enabled", "1" if payload.auto_prep_fork_enabled else "0")
    if payload.auto_submit_pr_enabled is not None:
        orch.auto_submit_pr_enabled = payload.auto_submit_pr_enabled
        set_autopilot_setting("auto_submit_pr_enabled", "1" if payload.auto_submit_pr_enabled else "0")
    if payload.auto_claim_comment_enabled is not None:
        orch.auto_claim_comment_enabled = payload.auto_claim_comment_enabled
        set_autopilot_setting("auto_claim_comment_enabled", "1" if payload.auto_claim_comment_enabled else "0")
    if payload.code_only_mode is not None:
        orch.code_only_mode = payload.code_only_mode
        set_autopilot_setting("code_only_mode", "1" if payload.code_only_mode else "0")
        if orch.code_only_mode:
            purge_manual_portal_and_hackathon_jobs()
    if payload.escrow_only_mode is not None:
        orch.escrow_only_mode = payload.escrow_only_mode
        set_autopilot_setting("escrow_only_mode", "1" if payload.escrow_only_mode else "0")
    if payload.outreach_auto_send_enabled is not None:
        orch.outreach_auto_send_enabled = payload.outreach_auto_send_enabled
        set_autopilot_setting("outreach_auto_send_enabled", "1" if payload.outreach_auto_send_enabled else "0")
        if orch.outreach_auto_send_enabled:
            ok_mail, _ = is_outreach_mailbox_ready()
            if ok_mail:
                asyncio.create_task(auto_send_ready_outreach(max_count=2))
    if payload.auto_publish_gumroad_mcp is not None:
        orch.auto_publish_gumroad_mcp = payload.auto_publish_gumroad_mcp
        set_autopilot_setting("auto_publish_gumroad_mcp", "1" if payload.auto_publish_gumroad_mcp else "0")
        if orch.auto_publish_gumroad_mcp and get_runtime_config().get("gumroad_access_token"):
            asyncio.create_task(publish_all_ready_on_gumroad())
    if payload.daily_pr_cap is not None:
        orch.daily_pr_cap = max(0, min(200, int(payload.daily_pr_cap)))
        set_autopilot_setting("daily_pr_cap", str(orch.daily_pr_cap))
    if payload.min_auto_pr_score is not None:
        orch.min_auto_pr_score = max(70, min(98, int(payload.min_auto_pr_score)))
        set_autopilot_setting("min_auto_pr_score", str(orch.min_auto_pr_score))
    cap_txt = "Unlimited" if orch.daily_pr_cap == 0 else f"{orch.daily_pr_cap}/day"
    log_event(
        f"Autopilot config updated: Auto-Submit PR={'ON' if orch.auto_submit_pr_enabled else 'OFF'} "
        f"(min {orch.min_auto_pr_score}/100, cap {cap_txt}), Auto-Claim={'ON' if orch.auto_claim_comment_enabled else 'OFF'}.",
        level="action",
        source="autopilot",
    )
    return {
        "auto_scan_enabled": orch.auto_scan_enabled,
        "auto_spawn_enabled": orch.auto_spawn_enabled,
        "auto_prep_fork_enabled": orch.auto_prep_fork_enabled,
        "auto_submit_pr_enabled": orch.auto_submit_pr_enabled,
        "auto_claim_comment_enabled": orch.auto_claim_comment_enabled,
        "code_only_mode": orch.code_only_mode,
        "escrow_only_mode": orch.escrow_only_mode,
        "outreach_auto_send_enabled": orch.outreach_auto_send_enabled,
        "auto_publish_gumroad_mcp": orch.auto_publish_gumroad_mcp,
        "daily_pr_cap": orch.daily_pr_cap,
        "min_auto_pr_score": orch.min_auto_pr_score,
    }


@app.get("/api/prices")
async def get_live_prices(force: bool = False):
    return await fetch_live_inr_rates(force=force)


@app.post("/api/bounties/{bounty_id}/claim-comment")
async def post_claim_comment_endpoint(bounty_id: str):
    try:
        return await auto_claim_issue_if_eligible(bounty_id, daily_cap=orch.daily_pr_cap)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/agents/{agent_id}/maintain-pr")
async def maintain_pr_endpoint(agent_id: str):
    ag = get_spawned_agent(agent_id)
    if not ag or "/pull/" not in str(ag.get("pr_compare_url") or ""):
        raise HTTPException(status_code=404, detail="Open PR not found for this agent")
    return await auto_maintain_open_pr(agent_id, str(ag["pr_compare_url"]))


@app.post("/api/autopilot/run-batch")
async def run_autopilot_batch():
    if orch.solving_batch:
        return {"status": "already_solving", "solved": 0}
    orch.auto_spawn_session_cap += 3
    asyncio.create_task(_run_autopilot_solve_batch(max_count=2))
    return {"status": "started", "batch_size": 2}


@app.post("/api/bounties/{bounty_id}/auto-heal")
async def auto_heal_bounty_endpoint(bounty_id: str):
    bounty = get_job(bounty_id)
    if not bounty:
        raise HTTPException(status_code=404, detail="Bounty not found")
    ags = get_agents_for_bounty(bounty_id)
    prev_diag = ""
    if ags:
        last = ags[0]
        prev_diag = str(last.get("error_text") or last.get("syntax_report") or last.get("review_notes") or "")[:240]
    update_job(bounty_id, {"status": "discovered", "retry_count": 0, "resume_priority": 1})
    fix_note = (
        f"AUTO-HEAL RETRY: Previous attempt failed/scored low because: {prev_diag}. "
        "Fix that exact root cause cleanly using surgical ===REPLACE:=== edits and full tests."
        if prev_diag
        else "AUTO-HEAL RETRY: Produce a minimal, surgical, test-verified patch."
    )
    log_event(f"Auto-Heal started for '{bounty['title'][:50]}' (prev: {prev_diag[:90] or 'retry'}).", level="action", source="autopilot")
    try:
        res = await spawn_specialist_agent_for_bounty(
            bounty_id=bounty_id,
            task_mode="coding",
            provider_override="auto",
            manual_note=fix_note,
            skip_if_claimed=False,
        )
        ag = res.get("agent") or {}
        if orch.auto_submit_pr_enabled and ag.get("repo_cloned") and ag.get("syntax_ok") and int(ag.get("review_score") or 0) >= orch.min_auto_pr_score:
            await auto_submit_pr_if_eligible(ag["id"], daily_cap=orch.daily_pr_cap, min_score=orch.min_auto_pr_score)
        return {"ok": True, "result": res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/bounties/auto-heal-all")
async def auto_heal_all_endpoint():
    healed_ids: list[str] = []
    for b in list_jobs(status="failed", source="all", limit=80):
        if len(healed_ids) >= 3:
            break
        if b.get("source") not in {"bountyhub_bounty", "algora_bounty", "opire_bounty", "github_bounty"}:
            continue
        if b.get("legit_status") in {"FAKE_OR_MIRROR", "CROWDED", "UNFUNDED_OR_CLAIM_FIRST"}:
            continue
        if is_giant_monorepo(str(b.get("company") or "")) or float(b.get("estimated_inr") or 0) <= 0:
            continue
        update_job(b["id"], {"status": "discovered", "retry_count": 0, "resume_priority": 1})
        healed_ids.append(b["id"])
    if healed_ids and not orch.solving_batch:
        asyncio.create_task(_run_autopilot_solve_batch(max_count=2))
    log_event(f"Auto-Heal All requeued {len(healed_ids)} fixable failed bounty(s) at top priority.", level="action", source="autopilot")
    return {"ok": True, "requeued": len(healed_ids), "bounty_ids": healed_ids}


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


@app.get("/api/agents/{agent_id}/submit-kit", response_class=PlainTextResponse)
async def get_agent_submit_kit(agent_id: str):
    """Return paste-ready Portal Submit Kit (or fallback to solution/claim message) for 1-click Copy Kit."""
    _require_valid_agent_id(agent_id)
    agent = get_spawned_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    base = (AGENTS_DIR / agent_id).resolve()
    for rel in ("PORTAL_SUBMIT_KIT.md", "solution/POST.md", "solution/SOLUTION.md", "PR_CLAIM_MESSAGE.md"):
        fp = (base / rel).resolve()
        if fp.is_relative_to(base) and fp.is_file() and not fp.is_symlink():
            txt = fp.read_text(encoding="utf-8", errors="replace").strip()
            if txt:
                return PlainTextResponse(txt)
    raise HTTPException(status_code=404, detail="Submit kit not ready")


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


# ---------- Engine B: Freelance / Client Gig Scout + Pitch + Demo Routes ----------

@app.post("/api/freelance/scan")
async def freelance_scan_now():
    res = await scan_freelance_leads()
    prepped = await auto_prepare_top_leads(max_count=2)
    return {**res, "pitches_prepared": prepped}


@app.post("/api/freelance/add")
async def freelance_add_manual(payload: FreelanceLeadCreateRequest):
    lead = add_manual_client_lead(
        title=payload.title,
        description=payload.description,
        company=payload.company,
        url=payload.url,
        contact_email=payload.contact_email,
        budget_text=payload.budget_text,
        estimated_inr=payload.estimated_inr,
    )
    try:
        lead = await build_pitch_and_demo_for_lead(lead["id"])
    except Exception as exc:
        log_event(f"Manual lead added; pitch/demo retry needed: {exc}", level="warn", source="freelance")
    return {"ok": True, "lead": lead}


@app.post("/api/freelance/{lead_id}/pitch")
async def freelance_build_pitch(lead_id: str):
    if not LEAD_ID_RE.fullmatch(lead_id):
        raise HTTPException(status_code=400, detail="Invalid lead ID format")
    try:
        lead = await build_pitch_and_demo_for_lead(lead_id)
        return {"ok": True, "lead": lead}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/freelance/{lead_id}/demo", response_class=HTMLResponse)
async def freelance_preview_demo(lead_id: str):
    if not LEAD_ID_RE.fullmatch(lead_id):
        raise HTTPException(status_code=400, detail="Invalid lead ID format")
    lead = get_freelance_lead(lead_id)
    if not lead or not lead.get("demo_path"):
        raise HTTPException(status_code=404, detail="Demo not generated yet")
    cand = Path(str(lead["demo_path"])).resolve()
    if not cand.is_relative_to(DEMOS_DIR.resolve()) or not cand.is_file():
        raise HTTPException(status_code=404, detail="Demo file missing")
    return HTMLResponse(cand.read_text(encoding="utf-8", errors="ignore"))


@app.post("/api/freelance/{lead_id}/status")
async def freelance_update_status(lead_id: str, payload: FreelanceStatusRequest):
    if not LEAD_ID_RE.fullmatch(lead_id):
        raise HTTPException(status_code=400, detail="Invalid lead ID format")
    if payload.status not in {"new", "pitch_ready", "pitched", "replied", "won", "paid", "skipped"}:
        raise HTTPException(status_code=400, detail="Invalid lead status")
    lead = get_freelance_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    updates: dict[str, Any] = {"status": payload.status}
    if payload.status == "paid":
        amt = max(0.0, float(payload.paid_amount_inr or lead.get("estimated_inr") or 0))
        updates["paid_amount_inr"] = amt
        if amt > 0:
            add_ledger_entry(
                entry_type="client_earning",
                amount_inr=amt,
                note=payload.note or f"Client Gig Paid: {lead['company']} — {lead['title'][:45]}",
                verification_source="manual_upi_confirmed",
                currency="INR",
            )
            log_event(f"Recorded verified ₹{amt:,.2f} Client Gig earning ({lead['company']})!", level="success", source="freelance")
    return {"ok": True, "lead": update_freelance_lead(lead_id, updates)}


# ---------- Engine C: Digital Micro-Product Factory Routes ----------

@app.get("/api/products")
async def products_list():
    return {"products": list_digital_products(limit=30)}


@app.post("/api/products/generate")
async def products_generate(payload: ProductGenerateRequest):
    try:
        prod = await generate_new_micro_product(
            name=payload.name,
            idea=payload.idea,
            price_inr=payload.price_inr,
            price_usd=payload.price_usd,
        )
        return {"ok": True, "product": prod}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/products/{product_id}/preview", response_class=HTMLResponse)
async def products_preview(product_id: str):
    if not PRODUCT_ID_RE.fullmatch(product_id):
        raise HTTPException(status_code=400, detail="Invalid product ID format")
    prod = get_digital_product(product_id)
    if not prod or not prod.get("preview_file"):
        raise HTTPException(status_code=404, detail="Product preview not found")
    cand = Path(str(prod["preview_file"])).resolve()
    if not cand.is_relative_to(PRODUCTS_DIR.resolve()) or not cand.is_file():
        raise HTTPException(status_code=404, detail="Product HTML missing")
    return HTMLResponse(cand.read_text(encoding="utf-8", errors="ignore"))


@app.get("/api/products/{product_id}/zip")
async def products_download_zip(product_id: str):
    if not PRODUCT_ID_RE.fullmatch(product_id):
        raise HTTPException(status_code=400, detail="Invalid product ID format")
    prod = get_digital_product(product_id)
    if not prod or not prod.get("bundle_zip_path"):
        raise HTTPException(status_code=404, detail="Product ZIP not found")
    cand = Path(str(prod["bundle_zip_path"])).resolve()
    if not cand.is_relative_to(PRODUCTS_DIR.resolve()) or not cand.is_file():
        raise HTTPException(status_code=404, detail="Product ZIP missing")
    return FileResponse(cand, filename=cand.name, media_type="application/zip")


@app.get("/api/products/{product_id}/listing", response_class=PlainTextResponse)
async def products_get_listing(product_id: str):
    if not PRODUCT_ID_RE.fullmatch(product_id):
        raise HTTPException(status_code=400, detail="Invalid product ID format")
    prod = get_digital_product(product_id)
    if not prod or not prod.get("listing_md_path"):
        raise HTTPException(status_code=404, detail="Listing copy not found")
    cand = Path(str(prod["listing_md_path"])).resolve()
    if not cand.is_relative_to(PRODUCTS_DIR.resolve()) or not cand.is_file():
        raise HTTPException(status_code=404, detail="Listing file missing")
    return PlainTextResponse(cand.read_text(encoding="utf-8", errors="ignore"))


@app.get("/api/products/{product_id}/launch-posts", response_class=PlainTextResponse)
async def products_get_launch_posts(product_id: str):
    if not PRODUCT_ID_RE.fullmatch(product_id):
        raise HTTPException(status_code=400, detail="Invalid product ID format")
    prod = get_digital_product(product_id)
    if not prod or not prod.get("launch_md_path"):
        raise HTTPException(status_code=404, detail="Launch posts not found")
    cand = Path(str(prod["launch_md_path"])).resolve()
    if not cand.is_relative_to(PRODUCTS_DIR.resolve()) or not cand.is_file():
        raise HTTPException(status_code=404, detail="Launch file missing")
    return PlainTextResponse(cand.read_text(encoding="utf-8", errors="ignore"))


@app.post("/api/products/{product_id}/publish")
async def products_mark_published(product_id: str, payload: ProductPublishRequest):
    if not PRODUCT_ID_RE.fullmatch(product_id):
        raise HTTPException(status_code=400, detail="Invalid product ID format")
    prod = get_digital_product(product_id)
    if not prod:
        raise HTTPException(status_code=404, detail="Product not found")
    dismiss_human_action(f"prod:{prod['id']}")
    updated = update_digital_product(prod["id"], {"status": "published", "store_url": payload.store_url.strip()[:300]})
    log_event(f"Product '{prod['name'][:40]}' marked PUBLISHED ({payload.store_url.strip() or 'store live'})!", level="success", source="products")
    return {"ok": True, "product": updated}


@app.post("/api/products/{product_id}/sale")
async def products_log_sale(product_id: str, payload: ProductSaleRequest):
    if not PRODUCT_ID_RE.fullmatch(product_id):
        raise HTTPException(status_code=400, detail="Invalid product ID format")
    try:
        updated = record_product_sale(product_id, payload.amount_inr, payload.note)
        return {"ok": True, "product": updated}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------- Gumroad Antigravity MCP OAuth + Live Store Sync Routes ----------

@app.post("/api/gumroad/oauth/start")
async def gumroad_oauth_start():
    try:
        return await start_gumroad_oauth()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=redact_secrets(str(exc))) from exc


@app.get("/api/gumroad/oauth/callback", response_class=HTMLResponse)
async def gumroad_oauth_callback(
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
):
    if error:
        safe_err = redact_secrets(error)[:180].replace("<", "&lt;")
        return HTMLResponse(
            f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>Gumroad Auth Cancelled</title>"
            f"<link rel='stylesheet' href='/static/styles.css'></head>"
            f"<body><main class='shell'><div class='panel'><h2>Gumroad Connection Cancelled</h2><p>{safe_err}</p>"
            f"<p><a class='btn sm primary' href='http://127.0.0.1:8000/'>Return to Earn Autopilot</a></p></div></main></body></html>",
            status_code=400,
        )
    try:
        res = await complete_gumroad_oauth(code, state)
        sync = res.get("sync") or {}
        tools_n = len(sync.get("mcp_tools") or [])
        prods_n = len(sync.get("products") or [])
        sales_n = int(sync.get("total_sales_count") or 0)
        return HTMLResponse(
            f"<!DOCTYPE html><html><head><meta charset='utf-8'>"
            f"<meta http-equiv='refresh' content='2;url=http://127.0.0.1:8000/'>"
            f"<title>Gumroad Connected</title><link rel='stylesheet' href='/static/styles.css'></head>"
            f"<body><main class='shell'><div class='panel'><h2>Gumroad Antigravity MCP Connected!</h2>"
            f"<p>Synced {tools_n} MCP tool(s) · {prods_n} product(s) · {sales_n} verified sale(s). Redirecting back to dashboard...</p>"
            f"<p><a class='btn sm emerald' href='http://127.0.0.1:8000/'>Open Dashboard Now</a></p></div></main></body></html>"
        )
    except ValueError as exc:
        safe_err = redact_secrets(str(exc))[:180].replace("<", "&lt;")
        return HTMLResponse(
            f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>Gumroad Auth Error</title>"
            f"<link rel='stylesheet' href='/static/styles.css'></head>"
            f"<body><main class='shell'><div class='panel'><h2>OAuth State Verification Failed</h2><p>{safe_err}</p>"
            f"<p><a class='btn sm primary' href='http://127.0.0.1:8000/'>Back to Dashboard</a></p></div></main></body></html>",
            status_code=400,
        )
    except Exception as exc:
        safe_err = redact_secrets(str(exc))[:220].replace("<", "&lt;")
        return HTMLResponse(
            f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>Gumroad Auth Error</title>"
            f"<link rel='stylesheet' href='/static/styles.css'></head>"
            f"<body><main class='shell'><div class='panel'><h2>Gumroad Connection Error</h2><p>{safe_err}</p>"
            f"<p><a class='btn sm primary' href='http://127.0.0.1:8000/'>Back to Dashboard</a></p></div></main></body></html>",
            status_code=400,
        )


@app.post("/api/gumroad/sync")
async def gumroad_sync_now():
    return await sync_gumroad_store()


@app.post("/api/gumroad/disconnect")
async def gumroad_disconnect_now():
    return disconnect_gumroad()


@app.post("/api/gumroad/draft/{product_id}")
async def gumroad_draft_product(product_id: str):
    if not PRODUCT_ID_RE.fullmatch(product_id):
        raise HTTPException(status_code=400, detail="Invalid product ID format")
    try:
        return await push_product_draft_via_mcp(product_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=redact_secrets(str(exc))) from exc


@app.post("/api/gumroad/publish/{product_id}")
async def gumroad_publish_product_now(product_id: str):
    if not PRODUCT_ID_RE.fullmatch(product_id):
        raise HTTPException(status_code=400, detail="Invalid product ID format")
    try:
        return await attach_files_and_publish_via_mcp(product_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=redact_secrets(str(exc))) from exc


@app.post("/api/gumroad/publish-all")
async def gumroad_publish_all_ready():
    try:
        return await publish_all_ready_on_gumroad()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=redact_secrets(str(exc))) from exc


@app.post("/api/products/productize-batch")
async def products_productize_batch(max_count: int = Query(default=3, ge=1, le=5)):
    try:
        return await auto_productize_best_demos(
            max_count=max_count,
            push_gumroad_draft=True,
            auto_publish=orch.auto_publish_gumroad_mcp,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=redact_secrets(str(exc))) from exc


@app.post("/api/products/productize-lead/{lead_id}")
async def products_productize_single_lead(lead_id: str):
    if not LEAD_ID_RE.fullmatch(lead_id):
        raise HTTPException(status_code=400, detail="Invalid lead ID format")
    try:
        return await productize_lead_demo(
            lead_id,
            push_gumroad_draft=True,
            auto_publish=orch.auto_publish_gumroad_mcp,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=redact_secrets(str(exc))) from exc


@app.get("/store", response_class=HTMLResponse)
async def public_storefront():
    return HTMLResponse(render_storefront_html())


# ---------- Anonymous Read-Only Demo Showcase & Separate Outreach Mailer Routes ----------

@app.get("/p/{slug}", response_class=HTMLResponse)
async def public_readonly_demo_view(slug: str):
    """Locked-down, read-only, zero-personal-identity client demo preview (exact view the recipient sees)."""
    if not SLUG_RE.fullmatch(slug):
        raise HTTPException(status_code=404, detail="Demo not found")
    cand = (PUBLIC_DEMOS_DIR / f"{slug}.html").resolve()
    if not cand.is_relative_to(PUBLIC_DEMOS_DIR.resolve()) or not cand.is_file():
        # Lazy-wrap if lead exists with demo_path
        lead = get_freelance_lead_by_slug(slug)
        if not lead or not lead.get("demo_path"):
            raise HTTPException(status_code=404, detail="Demo not found")
        src_p = Path(str(lead["demo_path"])).resolve()
        if not src_p.is_relative_to(DEMOS_DIR.resolve()) or not src_p.is_file():
            raise HTTPException(status_code=404, detail="Demo file missing")
        cand = save_readonly_demo_file(slug, src_p.read_text(encoding="utf-8", errors="ignore"), lead.get("title", "Preview"))
    return HTMLResponse(cand.read_text(encoding="utf-8", errors="ignore"))


@app.post("/api/outreach/send/{lead_id}")
async def outreach_send_now(lead_id: str):
    if not LEAD_ID_RE.fullmatch(lead_id):
        raise HTTPException(status_code=400, detail="Invalid lead ID format")
    try:
        return await send_outreach_email(lead_id, force=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=redact_secrets(str(exc))) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=redact_secrets(str(exc))) from exc


@app.post("/api/outreach/sync-replies")
async def outreach_sync_replies_now():
    return await sync_outreach_replies()


@app.post("/api/outreach/publish-demo/{lead_id}")
async def outreach_publish_demo_now(lead_id: str):
    if not LEAD_ID_RE.fullmatch(lead_id):
        raise HTTPException(status_code=400, detail="Invalid lead ID format")
    lead = get_freelance_lead(lead_id)
    if not lead or not lead.get("demo_path"):
        raise HTTPException(status_code=404, detail="Build demo first")
    src = Path(str(lead["demo_path"])).resolve()
    if not src.is_relative_to(DEMOS_DIR.resolve()) or not src.is_file():
        raise HTTPException(status_code=404, detail="Demo file missing")
    slug = str(lead.get("public_slug") or f"d_{lead_id[-10:]}")
    save_readonly_demo_file(slug, src.read_text(encoding="utf-8", errors="ignore"), f"{lead.get('company', '')} — {lead.get('title', '')[:55]}")
    pub = await publish_demo_publicly(slug)
    update_freelance_lead(lead_id, {"public_slug": slug, "public_demo_url": pub.get("public_url") or ""})
    return {"ok": True, "slug": slug, **pub}
