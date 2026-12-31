from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app import agent, ai_router, db, prices, scanner


def test_price_conversion_and_bounty_estimation():
    sample_rates = {"BTC": 4800000.0, "ETH": 150000.0, "SOL": 6000.0, "USDC": 97.5, "USDT": 97.8, "INR": 1.0}
    assert prices.convert_to_inr(10.0, "USDC", sample_rates) == 975.0
    assert prices.convert_to_inr(0.25, "SOL", sample_rates) == 1500.0
    assert prices.convert_to_inr(5000.0, "INR", sample_rates) == 5000.0
    assert prices.convert_to_inr(0.0, "BTC", sample_rates) == 0.0

    assert prices.estimate_bounty_inr("₹17,000 INR", "INR", sample_rates) == 17000.0
    assert prices.estimate_bounty_inr("25 USDC", "USDC", sample_rates) == 2437.5
    assert prices.estimate_bounty_inr("0.25 SOL", "SOL", sample_rates) == 1500.0
    assert prices.estimate_bounty_inr("$100", "USDC", sample_rates) == 9750.0
    assert prices.estimate_bounty_inr("Open Code Bounty", "USDC", sample_rates) == 0.0


def test_scanner_trap_shield_and_currency_detection():
    assert scanner.detect_trap_or_injection("inchang-ing/zcode-PR", "Fresh issue inbox", "") != ""
    assert scanner.detect_trap_or_injection("WholeTroutMedia/quarantine", "Escrow test", "") != ""
    assert scanner.detect_trap_or_injection("org/real-repo", "Fix parser bug", "Clean description") == ""

    inr_pay = scanner.detect_currency_network_and_payout("₹15,000 INR", "Online Hackathon", "", "unstop_inr")
    assert inr_pay["currency"] == "INR"
    assert inr_pay["chain_match"] == "matched"

    usdg_pay = scanner.detect_currency_network_and_payout("200 USDG", "Agentic Grant", "", "superteam_grant")
    assert usdg_pay["currency"] == "USDG"
    assert usdg_pay["network"] == "Solana"
    assert usdg_pay["chain_match"] in {"matched", "check"}


def test_ai_router_frontier_plans_and_cooldowns():
    from app.config import get_runtime_config

    cfg = get_runtime_config()
    coding_plan = ai_router._build_route_plan("coding", "auto", "", cfg)
    assert coding_plan[0] == ("gemini", "gemini-3.5-flash-lite")
    assert ("gemini", "gemini-3.1-flash-lite") in coding_plan
    assert ("gemini", "gemini-4-helium") in coding_plan
    assert ("openrouter", "z-ai/glm-5.3:free") in coding_plan

    writing_plan = ai_router._build_route_plan("writing", "auto", "", cfg)
    assert writing_plan[0] == ("gemini", "gemini-3.5-flash")

    ai_router._record_model_health("testprov", "testmod", False, "HTTP 402 insufficient_credits")
    assert ai_router.is_model_in_cooldown("testprov", "testmod") is True
    ai_router._record_model_health("testprov", "testmod", True)
    assert ai_router.is_model_in_cooldown("testprov", "testmod") is False


def test_agent_json_parser_and_safe_test_gates():
    assert agent._parse_json_response('```json\n{"merge_readiness_score": 91, "verdict": "Clean"}\n```')["merge_readiness_score"] == 91
    assert agent._parse_json_response("{'merge_readiness_score': 88, 'verdict': 'Good'}")["merge_readiness_score"] == 88

    safe_py = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): self.assertEqual(1+1, 2)\n"
    unsafe_py = "import os\nos.system('whoami')\n"
    assert agent._is_safe_stdlib_py_test(safe_py) is True
    assert agent._is_safe_stdlib_py_test(unsafe_py) is False

    safe_js = "import test from 'node:test';\nimport assert from 'node:assert/strict';\ntest('ok', () => assert.equal(1+1, 2));\n"
    unsafe_js = "import test from 'node:test';\nimport { execSync } from 'node:child_process';\n"
    assert agent._is_safe_stdlib_js_test(safe_js) is True
    assert agent._is_safe_stdlib_js_test(unsafe_js) is False


def test_db_persistence_and_verified_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_earn.db")
    db.init_db()

    db.set_autopilot_setting("auto_submit_pr_enabled", "1")
    db.set_autopilot_setting("daily_pr_cap", "7")
    assert db.get_autopilot_setting("auto_submit_pr_enabled") == "1"
    assert db.get_autopilot_setting("daily_pr_cap") == "7"

    assert db.count_daily_actions("auto_pr_submit") == 0
    assert db.has_recorded_action("auto_pr_submit", "bounty_1") is False
    db.record_daily_action("auto_pr_submit", "bounty_1", "https://github.com/a/b/pull/1")
    assert db.count_daily_actions("auto_pr_submit") == 1
    assert db.has_recorded_action("auto_pr_submit", "bounty_1") is True

    db.add_ledger_entry(
        entry_type="client_earning",
        amount_inr=2450.0,
        note="VERIFIED ON-CHAIN: +25 USDC",
        verification_source="onchain_verified",
        currency="USDC",
        crypto_amount=25.0,
        network="solana",
        inr_rate=98.0,
    )
    db.add_ledger_entry(
        entry_type="client_earning",
        amount_inr=5000.0,
        note="UPI Confirmed: Unstop Winner",
        verification_source="manual_upi_confirmed",
        currency="INR",
    )
    summary = db.get_ledger_summary(1000.0)
    assert summary["verified_onchain_earnings_inr"] == 2450.0
    assert summary["verified_upi_earnings_inr"] == 5000.0
    assert summary["total_earnings_inr"] == 7450.0


def test_auto_submit_pr_10_gates_enforce_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_gates.db")
    db.init_db()
    db.upsert_discovered_job(
        {
            "id": "gh_test_1",
            "source": "github_bounty",
            "title": "Fix bug (50 USDC)",
            "company": "org/repo",
            "url": "https://github.com/org/repo/issues/1",
            "budget_text": "50 USDC",
            "description": "Real bounty",
            "currency": "USDC",
            "network": "ERC-20",
            "chain_match": "matched",
            "agent_access": "AGENT_ALLOWED",
        }
    )
    db.create_spawned_agent(
        {
            "id": "agent_test1",
            "bounty_id": "gh_test_1",
            "bounty_title": "Fix bug (50 USDC)",
            "agent_name": "Test Agent",
            "specialty": "coding",
            "status": "completed",
            "repo_cloned": True,
            "syntax_ok": True,
            "review_score": 72,
            "files_created": ["solution.patch"],
        }
    )

    # Gate 4: Score 72 < 85 MUST be held
    res_low = asyncio.run(agent.auto_submit_pr_if_eligible("agent_test1", daily_cap=5, min_score=85))
    assert res_low["submitted"] is False
    assert "below auto-submit threshold" in res_low["reason"]

    # Raise score to 92, but mark NO_AI_POLICY -> Gate 6 MUST block
    db.update_spawned_agent("agent_test1", {"review_score": 92})
    db.update_job("gh_test_1", {"agent_access": "NO_AI_POLICY"})
    res_pol = asyncio.run(agent.auto_submit_pr_if_eligible("agent_test1", daily_cap=5, min_score=85))
    assert res_pol["submitted"] is False
    assert "Maintainer policy" in res_pol["reason"]

    # Allow agent access, but live legit returns FAKE_OR_MIRROR -> Gate 7 MUST block
    db.update_job("gh_test_1", {"agent_access": "AGENT_ALLOWED"})
    with patch("app.legit_agent.verify_bounty_legitimacy", new=AsyncMock(return_value={"legit_status": "FAKE_OR_MIRROR", "legit_reason": "trap"})):
        res_fake = asyncio.run(agent.auto_submit_pr_if_eligible("agent_test1", daily_cap=5, min_score=85))
    assert res_fake["submitted"] is False
    assert "FAKE_OR_MIRROR" in res_fake["reason"]


def test_fastapi_routes_and_security_headers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_api.db")
    db.init_db()
    from app import main as app_main

    client = TestClient(app_main.app, raise_server_exceptions=False)
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["ok"] is True
    assert r_health.headers.get("x-frame-options") == "DENY"
    assert "script-src 'self'" in (r_health.headers.get("content-security-policy") or "")

    # Cross-origin CSRF protection
    r_csrf = client.post("/api/autopilot/config", json={"daily_pr_cap": 4}, headers={"Origin": "https://evil.example"})
    assert r_csrf.status_code == 403

    # Valid local autopilot config update
    r_cfg = client.post("/api/autopilot/config", json={"auto_submit_pr_enabled": True, "daily_pr_cap": 6, "min_auto_pr_score": 86})
    assert r_cfg.status_code == 200
    assert r_cfg.json()["daily_pr_cap"] == 6
    assert r_cfg.json()["min_auto_pr_score"] == 86

    # State payload includes verified earnings pipeline
    r_state = client.get("/api/state")
    assert r_state.status_code == 200
    body = r_state.json()
    assert "earnings_pipeline" in body
    assert "submitted_prs" in body
    assert "prices" in body
    assert body["scanner"]["daily_pr_cap"] == 6


def test_merged_pr_auto_claim_respects_no_public_wallet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_claim.db")
    db.init_db()
    db.upsert_discovered_job(
        {
            "id": "gh_priv_1",
            "source": "github_bounty",
            "title": "Fix issue (50 USDC)",
            "company": "org/repo",
            "url": "https://github.com/org/repo/issues/9",
            "budget_text": "50 USDC",
            "description": "No public wallet addresses — claim privately.",
            "currency": "USDC",
            "network": "ERC-20",
            "chain_match": "matched",
        }
    )
    res = asyncio.run(agent.auto_claim_merged_pr_payout("gh_priv_1", "https://github.com/org/repo/pull/10"))
    assert res["claimed"] is False
    assert "forbids public wallet" in res["reason"]


def test_auto_maintain_open_pr_respects_policy_and_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_maint.db")
    db.init_db()
    db.upsert_discovered_job(
        {
            "id": "gh_m1",
            "source": "github_bounty",
            "title": "Fix bug",
            "company": "org/repo",
            "url": "https://github.com/org/repo/issues/2",
            "budget_text": "20 USDC",
            "description": "desc",
            "currency": "USDC",
            "network": "ERC-20",
            "chain_match": "matched",
            "agent_access": "NO_AI_POLICY",
        }
    )
    db.create_spawned_agent(
        {
            "id": "agent_m1",
            "bounty_id": "gh_m1",
            "bounty_title": "Fix bug",
            "agent_name": "Test",
            "specialty": "coding",
            "status": "completed",
            "pr_compare_url": "https://github.com/org/repo/pull/5",
        }
    )
    res_pol = asyncio.run(agent.auto_maintain_open_pr("agent_m1", "https://github.com/org/repo/pull/5"))
    assert res_pol["fixed"] is False
    assert "Maintainer policy" in res_pol["reason"]

    db.update_job("gh_m1", {"agent_access": "AGENT_ALLOWED"})
    db.record_daily_action("auto_pr_fix", "agent_m1:fix2", "done")
    res_cap = asyncio.run(agent.auto_maintain_open_pr("agent_m1", "https://github.com/org/repo/pull/5"))
    assert res_cap["fixed"] is False
    assert "max 2" in res_cap["reason"]


def test_local_import_verifier_and_conflict_marker_guard(tmp_path: Path):
    repo_dir = tmp_path / "repo"
    sol_dir = tmp_path / "sol"
    (repo_dir / "src").mkdir(parents=True)
    (sol_dir / "src").mkdir(parents=True)
    (repo_dir / "src" / "helper.ts").write_text("export const ok = 1;\n", encoding="utf-8")
    (repo_dir / "src" / "utils.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")

    # Good TS import (including .js -> .ts ESM mapping) passes; bad import fails
    good_ts = "import { ok } from './helper.js';\nexport const x = ok;\n"
    bad_ts = "import { nope } from './does_not_exist.js';\nexport const x = nope;\n"
    assert agent._verify_js_ts_relative_imports(good_ts, "src/index.ts", sol_dir, repo_dir) == []
    assert len(agent._verify_js_ts_relative_imports(bad_ts, "src/index.ts", sol_dir, repo_dir)) == 1

    # Good Python relative import passes; bad fails
    good_py = "from .utils import add\n"
    bad_py = "from .ghost_module import x\n"
    assert agent._verify_py_relative_imports(good_py, "src/main.py", sol_dir, repo_dir) == []
    assert len(agent._verify_py_relative_imports(bad_py, "src/main.py", sol_dir, repo_dir)) == 1

    # Conflict markers caught by verifier
    bad_file = sol_dir / "src" / "broken.py"
    bad_file.write_text("<<<<<<< HEAD\nx = 1\n=======\nx = 2\n>>>>>>> main\n", encoding="utf-8")
    ok, _rep, errs = agent._verify_generated_files_sync(sol_dir, ["src/broken.py"], repo_dir)
    assert ok is False
    assert any("conflict markers" in e.lower() for e in errs)


def test_human_action_dismiss_and_rebase_nudge_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_actions.db")
    db.init_db()
    from app import main as app_main

    client = TestClient(app_main.app, raise_server_exceptions=False)
    r = client.post("/api/actions/dismiss", json={"action_key": "cla:bounty_123"})
    assert r.status_code == 200
    assert "cla:bounty_123" in db.list_dismissed_actions()

    # Rebase & nudge guards respect NO_AI_POLICY and once-per-PR cap
    db.upsert_discovered_job(
        {
            "id": "gh_rb1",
            "source": "github_bounty",
            "title": "Fix bug",
            "company": "org/repo",
            "url": "https://github.com/org/repo/issues/7",
            "budget_text": "30 USDC",
            "description": "desc",
            "currency": "USDC",
            "network": "ERC-20",
            "chain_match": "matched",
            "agent_access": "NO_AI_POLICY",
        }
    )
    db.create_spawned_agent(
        {
            "id": "agent_rb1",
            "bounty_id": "gh_rb1",
            "bounty_title": "Fix bug",
            "agent_name": "Test",
            "specialty": "coding",
            "status": "completed",
            "pr_compare_url": "https://github.com/org/repo/pull/8",
        }
    )
    rb_res = asyncio.run(agent.auto_rebase_conflicting_pr("agent_rb1", "https://github.com/org/repo/pull/8"))
    assert rb_res["rebased"] is False
    assert "Maintainer policy" in rb_res["reason"]

    nd_res = asyncio.run(agent.auto_nudge_stale_pr("gh_rb1", "https://github.com/org/repo/pull/8"))
    assert nd_res["nudged"] is False
    assert "Maintainer policy" in nd_res["reason"]


def test_bountyhub_usd_inr_rail_and_nsfw_filtering():
    bh_pay = scanner.detect_currency_network_and_payout(
        "$100 USD", "Fix OAuth redirect", "Escrowed via BountyHub Stripe", "bountyhub_bounty"
    )
    assert bh_pay["currency"] == "USD"
    assert bh_pay["chain_match"] == "usd_inr_rail"
    assert "INR" in bh_pay["payout_instructions"]

    gh_usd_pay = scanner.detect_currency_network_and_payout(
        "$75", "Fix TypeScript parser", "Paid bounty via Stripe", "github_bounty"
    )
    assert gh_usd_pay["chain_match"] == "usd_inr_rail"

    # Mock BountyHub API payload: 1 clean TS bounty + 1 NSFW bounty + 1 solved bounty
    mock_payload = {
        "hasNextPage": False,
        "data": [
            {
                "id": "bh_clean_1",
                "issueState": "open",
                "solved": False,
                "claimed": False,
                "retracted": False,
                "isFrozen": False,
                "htmlURL": "https://github.com/acme/clean-ts/issues/12",
                "title": "Fix JWT refresh race condition",
                "repositoryFullName": "acme/clean-ts",
                "totalAmount": 50,
                "language": "TypeScript",
                "body": "Detailed reproducible issue with clear expected behavior and unit test instructions.",
                "createdAt": "2026-12-29T10:00:00Z",
            },
            {
                "id": "bh_nsfw_2",
                "issueState": "open",
                "solved": False,
                "claimed": False,
                "htmlURL": "https://github.com/SPLURT-Station/SPLURT-Station-13/issues/99",
                "title": "NSFW content",
                "repositoryFullName": "SPLURT-Station/SPLURT-Station-13",
                "totalAmount": 200,
                "language": "DM",
                "body": "Filtered NSFW repo",
            },
            {
                "id": "bh_solved_3",
                "issueState": "open",
                "solved": True,
                "claimed": True,
                "htmlURL": "https://github.com/acme/done/issues/1",
                "title": "Already solved",
                "repositoryFullName": "acme/done",
                "totalAmount": 100,
                "language": "Python",
                "body": "Done",
            },
        ],
    }

    with patch("app.scanner._get_json_etag", new=AsyncMock(return_value=(200, mock_payload, {}))):
        results = asyncio.run(scanner._fetch_bountyhub_bounties(None, ["typescript", "python"]))  # type: ignore[arg-type]

    assert len(results) == 1
    item = results[0]
    assert item["source"] == "bountyhub_bounty"
    assert item["chain_match"] == "usd_inr_rail"
    assert item["legit_status"] == "LEGIT_ESCROWED"
    assert item["action_url"] == "https://www.bountyhub.dev/en/bounty/view/bh_clean_1"
    assert item["win_score"] >= 70


def test_bountyhub_gate5_and_claim_action_in_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_bh.db")
    db.init_db()
    from app import main as app_main

    db.upsert_discovered_job(
        {
            "id": "ghbounty_bh_1",
            "source": "bountyhub_bounty",
            "title": "Fix TypeScript bug ($50 USD)",
            "company": "acme/clean-ts",
            "url": "https://github.com/acme/clean-ts/issues/12",
            "budget_text": "$50 USD",
            "description": "Stripe-escrowed BountyHub issue",
            "currency": "USD",
            "network": "USD -> INR (Stripe Connect)",
            "chain_match": "usd_inr_rail",
            "estimated_inr": 4800.0,
            "agent_access": "AGENT_ALLOWED",
            "legit_status": "LEGIT_ESCROWED",
            "action_url": "https://www.bountyhub.dev/en/bounty/view?id=bh_clean_1",
        }
    )
    # Verify purge_usd_only_bounties does NOT delete BountyHub bounties
    assert db.purge_usd_only_bounties() == 0
    assert db.get_job("ghbounty_bh_1") is not None

    db.create_spawned_agent(
        {
            "id": "agent_bh_1",
            "bounty_id": "ghbounty_bh_1",
            "bounty_title": "Fix TypeScript bug ($50 USD)",
            "agent_name": "BH Agent",
            "specialty": "coding",
            "status": "completed",
            "repo_cloned": True,
            "syntax_ok": True,
            "review_score": 92,
            "files_created": ["solution.patch", "src/fix.ts"],
        }
    )

    # Gate 5 MUST allow usd_inr_rail (should reach Gate 7 legit check, not reject at Gate 5!)
    with patch(
        "app.legit_agent.verify_bounty_legitimacy",
        new=AsyncMock(return_value={"legit_status": "CROWDED", "legit_reason": "test stop after gate 5"}),
    ):
        res_gate = asyncio.run(agent.auto_submit_pr_if_eligible("agent_bh_1", daily_cap=10, min_score=85))
    assert "Payout chain" not in res_gate["reason"]
    assert "CROWDED" in res_gate["reason"]

    # Mark submitted with PR URL -> /api/state must surface blinking CLAIM BOUNTYHUB card with pr_url_copy & action_url
    db.update_spawned_agent("agent_bh_1", {"pr_compare_url": "https://github.com/acme/clean-ts/pull/42"})
    db.update_job("ghbounty_bh_1", {"status": "submitted"})
    client = TestClient(app_main.app, raise_server_exceptions=False)
    r = client.get("/api/state")
    assert r.status_code == 200
    body = r.json()
    assert body["counts"]["bountyhub_bounty"] == 1
    assert body["counts"]["usd_inr_bounties"] == 1
    bh_actions = [a for a in body["needs_your_click"] if a["kind"] == "CLAIM BOUNTYHUB"]
    assert len(bh_actions) == 1
    assert bh_actions[0]["pr_url_copy"] == "https://github.com/acme/clean-ts/pull/42"
    assert bh_actions[0]["url"] == "https://www.bountyhub.dev/en/bounty/view/bh_clean_1"


def test_algora_scanner_and_auto_claim_pr_body():
    mock_gh = {
        "items": [
            {
                "html_url": "https://github.com/acme/ai-sdk/issues/42",
                "repository_url": "https://api.github.com/repos/acme/ai-sdk",
                "number": 42,
                "title": "Add streaming retry support",
                "body": "Algora escrowed bounty — use /attempt #42 to start.",
                "labels": [{"name": "💎 Bounty"}, {"name": "$150"}],
                "assignees": [],
                "comments": 1,
                "created_at": "2026-12-29T12:00:00Z",
            }
        ]
    }
    with patch("app.scanner._get_json_etag", new=AsyncMock(return_value=(200, mock_gh, {}))):
        items = asyncio.run(scanner._fetch_algora_bounties(None, ["typescript", "python"]))  # type: ignore[arg-type]
    assert len(items) == 1
    it = items[0]
    assert it["source"] == "algora_bounty"
    assert it["legit_status"] == "LEGIT_ESCROWED"
    assert it["budget_text"] == "$150 USD"

    _title, body = agent._build_natural_pr_body(
        {"issue_number": "42", "bounty_title": it["title"], "plan_summary": "Added retry support."},
        it,
        {},
        "M src/retry.ts",
    )
    assert "Closes #42" in body
    assert "/claim #42" in body


def test_unlimited_mode_stop_resume_and_post_click_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_resume_click.db")
    db.init_db()
    from app import main as app_main

    # 1. Stop & Resume: working job interrupted by shutdown recovers with resume_priority=1
    db.upsert_discovered_job(
        {
            "id": "gh_working_1",
            "source": "bountyhub_bounty",
            "title": "Interrupted TS fix ($40 USD)",
            "company": "acme/repo",
            "url": "https://github.com/acme/repo/issues/5",
            "budget_text": "$40 USD",
            "description": "Escrowed",
            "currency": "USD",
            "chain_match": "usd_inr_rail",
            "estimated_inr": 3900.0,
            "agent_access": "AGENT_ALLOWED",
            "legit_status": "LEGIT_ESCROWED",
            "action_url": "https://www.bountyhub.dev/en/bounty/view?id=bh_5",
        }
    )
    db.update_job("gh_working_1", {"status": "working"})
    rec_jobs, _rec_ag = db.recover_stale_jobs_and_agents()
    assert rec_jobs == 1
    recovered = db.get_job("gh_working_1")
    assert recovered["status"] == "discovered"
    assert int(recovered["resume_priority"]) == 1

    # 2. Unlimited Mode (daily_pr_cap = 0): never hits Gate 1 even after 15 PRs today
    for i in range(15):
        db.record_daily_action("auto_pr_submit", f"other_{i}", f"https://github.com/a/b/pull/{i}")
    db.create_spawned_agent(
        {
            "id": "agent_unlim",
            "bounty_id": "gh_working_1",
            "bounty_title": "Interrupted TS fix ($40 USD)",
            "agent_name": "Agent",
            "specialty": "coding",
            "status": "completed",
            "repo_cloned": True,
            "syntax_ok": True,
            "review_score": 93,
            "files_created": ["solution.patch"],
        }
    )
    with patch(
        "app.legit_agent.verify_bounty_legitimacy",
        new=AsyncMock(return_value={"legit_status": "CROWDED", "legit_reason": "stop after gate 1"}),
    ):
        res_u = asyncio.run(agent.auto_submit_pr_if_eligible("agent_unlim", daily_cap=0, min_score=85))
    assert "cap reached" not in res_u["reason"].lower()
    assert "CROWDED" in res_u["reason"]

    # 3. Post-click tracking: clicking Done on CLAIM BOUNTYHUB stops blinking & enters tracked_progress!
    db.update_spawned_agent("agent_unlim", {"pr_compare_url": "https://github.com/acme/repo/pull/99"})
    db.update_job("gh_working_1", {"status": "submitted"})
    client = TestClient(app_main.app, raise_server_exceptions=False)

    r_cfg = client.post("/api/autopilot/config", json={"daily_pr_cap": 0})
    assert r_cfg.status_code == 200
    assert r_cfg.json()["daily_pr_cap"] == 0

    r_click = client.post(
        "/api/actions/dismiss",
        json={"action_key": "bh_claim:gh_working_1", "bounty_id": "gh_working_1", "kind": "CLAIM BOUNTYHUB"},
    )
    assert r_click.status_code == 200
    assert r_click.json()["tracked_stage"] == "bountyhub_claimed"

    r_st = client.get("/api/state")
    assert r_st.status_code == 200
    st = r_st.json()
    assert st["scanner"]["unlimited_mode"] is True
    assert not [a for a in st["needs_your_click"] if a["action_key"] == "bh_claim:gh_working_1"]
    prog = [p for p in st["tracked_progress"] if p["bounty_id"] == "gh_working_1"]
    assert len(prog) == 1
    assert prog[0]["step_index"] == 3
    assert prog[0]["human_click_status"] == "bountyhub_claimed"
    assert "BountyHub Claim Linked" in prog[0]["live_detail"]


def test_code_only_sniper_purges_hackathons_and_blocks_monorepos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_sniper.db")
    db.init_db()

    # Insert 1 manual hackathon, 1 non-coding blog/question, 1 real escrowed Opire code bounty
    db.upsert_discovered_job(
        {
            "id": "unstop_hack_1",
            "source": "unstop_inr",
            "title": "Register for Online Hackathon",
            "company": "Unstop",
            "url": "https://unstop.com/hackathons/1",
            "budget_text": "₹50,000 INR",
            "currency": "INR",
            "chain_match": "matched",
            "estimated_inr": 50000.0,
        }
    )
    db.upsert_discovered_job(
        {
            "id": "gh_blog_1",
            "source": "github_bounty",
            "title": "Bounty scope + safe-harbor clarification before testing",
            "company": "fwmu/rat-sdk",
            "url": "https://github.com/fwmu/rat-sdk/issues/1",
            "budget_text": "$500",
            "currency": "USD",
            "chain_match": "usd_inr_rail",
            "estimated_inr": 48000.0,
        }
    )
    db.upsert_discovered_job(
        {
            "id": "opire_real_1",
            "source": "opire_bounty",
            "title": "Implement pre-pay check for x402 endpoint",
            "company": "agent402-dev/agent402-toolkit",
            "url": "https://github.com/agent402-dev/agent402-toolkit/issues/9",
            "budget_text": "100 USDC",
            "currency": "USDC",
            "chain_match": "matched",
            "estimated_inr": 9800.0,
            "legit_status": "LEGIT_ESCROWED",
        }
    )

    removed = db.purge_manual_portal_and_hackathon_jobs()
    assert removed == 2
    assert db.get_job("unstop_hack_1") is None
    assert db.get_job("gh_blog_1") is None
    assert db.get_job("opire_real_1") is not None

    assert scanner.is_giant_monorepo("microg/GmsCore") is True
    assert scanner.is_giant_monorepo("react/react") is True
    assert scanner.is_giant_monorepo("agent402-dev/agent402-toolkit") is False
    assert scanner.requires_manual_registration("Apply", "Please fill out this form at docs.google.com/forms/123") is True
    assert scanner.requires_manual_registration("Fix parser bug", "Open a PR fixing parse_url()") is False


def test_ruff_fatal_verifier_and_fuzzy_indentation_replace(tmp_path: Path):
    sol_dir = tmp_path / "sol"
    sol_dir.mkdir(parents=True)
    # Undefined variable must be caught by `python -m ruff check --select E9,F63,F7,F82`
    bad_py = sol_dir / "broken_ref.py"
    bad_py.write_text("def compute(x):\n    return x + undefined_magic_var\n", encoding="utf-8")
    ok, _rep, errs = agent._verify_generated_files_sync(sol_dir, ["broken_ref.py"], None)
    assert ok is False
    assert any("ruff" in e.lower() or "undefined_magic_var" in e for e in errs)

    # Indentation-tolerant unique fuzzy replace must apply cleanly
    src = "def greet():\n    x = 1\n    return x + 1\n"
    out = agent._replace_unique_fuzzy(src, "  x = 1\n  return x + 1", "    x = 2\n    return x + 10")
    assert out is not None
    assert "return x + 10" in out


def test_auto_cleanup_finished_forks_safety_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_fork_clean.db")
    db.init_db()

    db.upsert_discovered_job(
        {
            "id": "gh_closed_1",
            "source": "github_bounty",
            "title": "Old closed bounty",
            "company": "org/old-repo",
            "url": "https://github.com/org/old-repo/issues/1",
            "budget_text": "20 USDC",
            "currency": "USDC",
            "chain_match": "matched",
        }
    )
    db.update_job("gh_closed_1", {"status": "closed_upstream", "pr_review_status": "CLOSED"})

    class _FakeResp:
        def __init__(self, code: int, data: dict):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url: str):
            if url.endswith("/user"):
                return _FakeResp(200, {"login": "nilanjan-guha"})
            if "/search/issues?" in url:
                return _FakeResp(200, {"total_count": 0})
            if url.endswith("/repos/nilanjan-guha/old-repo"):
                return _FakeResp(200, {"fork": True, "parent": {"full_name": "org/old-repo"}})
            return _FakeResp(404, {})

    class _FakeRun:
        returncode = 0
        stdout = "Deleted"
        stderr = ""

    with patch("app.config.get_github_auth_header", return_value={"Authorization": "Bearer test"}), \
         patch("app.agent.httpx.AsyncClient", _FakeClient), \
         patch("app.agent._find_existing_fork_name_sync", return_value="old-repo"), \
         patch("app.agent._run_utf8", return_value=_FakeRun()) as mock_del:
        res = asyncio.run(agent.auto_cleanup_finished_forks(max_deletes=2))

    assert res["deleted"] == 1
    assert mock_del.called
    assert db.has_recorded_action("auto_fork_delete", "org/old-repo") is True


def test_multiformat_rescue_parser_and_failed_diagnostics_auto_heal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_heal.db")
    db.init_db()
    from app import main as app_main

    # 1. Rescue parser recovers Markdown `### File: src/app.py` when strict ===FILE:=== omitted
    sol_dir = tmp_path / "sol"
    repo_dir = tmp_path / "repo"
    sol_dir.mkdir()
    repo_dir.mkdir()
    md_out = "Here is the fix:\n\n### File: src/helper.py\n```python\ndef double(x: int) -> int:\n    return x * 2\n```\n"
    sol_files, repo_files, errs = agent._apply_file_blocks(md_out, sol_dir, repo_dir, True)
    assert "src/helper.py" in sol_files
    assert "src/helper.py" in repo_files
    assert errs == []

    # 2. Failed diagnostics & /api/bounties/auto-heal-all
    db.upsert_discovered_job(
        {
            "id": "gh_fail_1",
            "source": "opire_bounty",
            "title": "Fix retry loop (50 USDC)",
            "company": "acme/sdk",
            "url": "https://github.com/acme/sdk/issues/10",
            "budget_text": "50 USDC",
            "currency": "USDC",
            "chain_match": "matched",
            "estimated_inr": 4800.0,
            "legit_status": "LEGIT_ESCROWED",
        }
    )
    db.update_job("gh_fail_1", {"status": "failed", "retry_count": 2})
    db.create_spawned_agent(
        {
            "id": "agent_fail1",
            "bounty_id": "gh_fail_1",
            "bounty_title": "Fix retry loop (50 USDC)",
            "agent_name": "Test",
            "specialty": "coding",
            "status": "failed",
            "error_text": "Model produced no repo file edits (Critic 0/100)",
        }
    )

    client = TestClient(app_main.app, raise_server_exceptions=False)
    r_st = client.get("/api/state")
    assert r_st.status_code == 200
    f_list = r_st.json()["failed_diagnostics"]
    assert len(f_list) == 1
    assert f_list[0]["category"] == "Format / Truncated"
    assert f_list[0]["can_auto_heal"] is True

    with patch("app.main._run_autopilot_solve_batch", new=AsyncMock(return_value=0)):
        r_heal = client.post("/api/bounties/auto-heal-all")
    assert r_heal.status_code == 200
    assert r_heal.json()["requeued"] == 1
    re_job = db.get_job("gh_fail_1")
    assert re_job["status"] == "discovered"
    assert int(re_job["retry_count"]) == 0
    assert int(re_job["resume_priority"]) == 1


def test_three_revenue_engines_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_3engines.db")
    db.init_db()
    from app import freelance, main as app_main, products

    # Engine C: IndiaBill Pro v1.0 auto-packaged ZIP, live HTML preview, Gumroad listing, blinking PUBLISH PRODUCT
    prods = products.ensure_default_products()
    assert any(p["id"] == "prod_indiabill_pro" for p in prods)

    client = TestClient(app_main.app, raise_server_exceptions=False)
    r_prev = client.get("/api/products/prod_indiabill_pro/preview")
    assert r_prev.status_code == 200
    assert "IndiaBill" in r_prev.text and "upi://pay" in r_prev.text

    r_zip = client.get("/api/products/prod_indiabill_pro/zip")
    assert r_zip.status_code == 200
    assert r_zip.content[:2] == b"PK"

    r_list = client.get("/api/products/prod_indiabill_pro/listing")
    assert r_list.status_code == 200
    assert "₹299" in r_list.text

    # Engine B: Manual lead -> mocked AI pitch + live working HTML demo -> blinking SEND PITCH -> Sent -> Paid!
    lead = freelance.add_manual_client_lead(
        title="Build Python FastAPI invoice scraper",
        description="Need a Python FastAPI service with React dashboard. Budget ₹15,000.",
        company="MumbaiTech",
        contact_email="founder@mumbaitech.example",
        budget_text="₹15,000",
    )
    fake_ai = AsyncMock(
        side_effect=[
            {"text": '{"subject": "Prototype for MumbaiTech", "pitch": "Hi — built a quick working FastAPI demo for your scraper.", "demo_summary": "Live FastAPI dashboard preview"}'},
            {"text": "```html\n<!DOCTYPE html><html><body><h1>Live Demo</h1></body></html>\n```"},
        ]
    )
    with patch("app.freelance.generate_ai_response", new=fake_ai):
        ready_lead = asyncio.run(freelance.build_pitch_and_demo_for_lead(lead["id"]))
    assert ready_lead["status"] == "pitch_ready"
    assert Path(ready_lead["demo_path"]).is_file()

    r_demo = client.get(f"/api/freelance/{lead['id']}/demo")
    assert r_demo.status_code == 200
    assert "Live Demo" in r_demo.text

    # Unified /api/state surfaces blinking SEND PITCH when SMTP mailbox ready + GUMROAD MCP (or manual PUBLISH PRODUCT when disconnected)
    with (
        patch("app.main.is_outreach_mailbox_ready", return_value=(True, "ok")),
        patch("app.main.get_cached_gumroad_state", return_value={"connected": False, "mcp_ready": False, "products": [], "sales": []}),
    ):
        r_state = client.get("/api/state")
    assert r_state.status_code == 200
    st = r_state.json()
    assert "escrow_only_mode" in st["scanner"]
    kinds = {a["kind"] for a in st["needs_your_click"]}
    assert "SEND PITCH" in kinds
    assert "PUBLISH PRODUCT" in kinds

    # Recording a verified product sale logs real INR into ledger_entries!
    r_sale = client.post("/api/products/prod_indiabill_pro/sale", json={"amount_inr": 299, "note": "First Gumroad buyer"})
    assert r_sale.status_code == 200
    assert r_sale.json()["product"]["sales_count"] == 1
    assert db.get_ledger_summary(1000.0)["total_earnings_inr"] == 299.0


def test_zero_footprint_and_security_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_sec_fp.db")
    db.init_db()
    from app import freelance, products
    from app.main import app

    # 1. Human branch naming (zero "bounty-" or random agent hash when issue number present)
    branch = agent._build_natural_branch_name(
        {"issue_number": "215", "bounty_title": "[Bounty] Put live Discord events on community page ($50)"},
        "agent_ca582b40",
    )
    assert branch.startswith("fix/215-")
    assert "bounty" not in branch.lower()
    assert "2b40" not in branch

    # 2. Natural PR body (no repeated boilerplate, no internal tool words)
    title, body = agent._build_natural_pr_body(
        {"issue_number": "215", "bounty_title": "[Bounty] Discord events ($50)", "plan_summary": "Syncs Discord events into static JSON."},
        {"source": "github_bounty", "title": "Discord events", "description": ""},
        {},
        "M src/events.js\nA tests/events.test.js",
    )
    assert "Closes #215" in body
    assert "Syntax and static security checks pass locally" not in body
    assert "Ready for maintainer review and feedback" not in body
    assert "bounty" not in title.lower()

    # 3. Footprint & local-path leak blocker
    assert agent.scan_content_for_security_issues("path = r'C:\\Nagarro\\MyCreations\\Earn\\earn_agent.db'")
    assert agent.scan_content_for_security_issues("# Generated by AI via EarnAutoPR")
    assert agent.scan_content_for_security_issues("def add(a: int, b: int) -> int:\n    return a + b\n") == []

    # 4. Standalone HTML sanitizer strips external scripts, iframes, and local API probes
    dirty = (
        '<!DOCTYPE html><html><head><script src="https://evil.cdn/x.js"></script></head>'
        '<body><iframe src="https://x.com"></iframe><script>fetch("http://127.0.0.1:8000/api/settings")</script></body></html>'
    )
    clean = freelance._sanitize_standalone_html(dirty)
    assert "evil.cdn" not in clean
    assert "<iframe" not in clean.lower()
    assert "127.0.0.1:8000" not in clean

    # 5. CSP sandbox isolation & strict ID validation on demo + product routes
    products.ensure_default_products()
    client = TestClient(app)
    r_prev = client.get("/api/products/prod_indiabill_pro/preview")
    assert r_prev.status_code == 200
    assert "connect-src 'none'" in r_prev.headers.get("content-security-policy", "")
    assert "camera=()" in r_prev.headers.get("permissions-policy", "")
    assert "Nilanjan Guha" not in r_prev.text  # Personal name removed from commercial buyer template!
    assert "escHtml(" in r_prev.text  # XSS guard present

    assert client.get("/api/freelance/bad..id/demo").status_code == 400
    assert client.get("/api/products/bad..id/zip").status_code == 400

    # 6. Anonymous Outreach Gmail Compose strictly uses separate mailbox + public demo link (NEVER personal Gmail or GitHub!)
    gurl = freelance.build_gmail_compose_url(
        "founder@startup.io",
        "Quick prototype for Startup",
        "Built a small working demo for your Postgres RLS setup.",
        sender_gmail="studio.outreach@example.com",
        brand_name="DevCraft Studio",
        public_demo_url="https://devcraft-demos.netlify.app/d_abc1234567.html",
    )
    assert gurl.startswith("https://mail.google.com/mail/?")
    assert "authuser=studio.outreach%40example.com" in gurl
    assert "view=cm" in gurl and "fs=1" in gurl
    assert "to=founder%40startup.io" in gurl
    assert "devcraft-demos.netlify.app" in gurl
    assert "github.com" not in gurl.lower()
    assert "nilanjan" not in gurl.lower()


def test_gumroad_mcp_oauth_security_and_indiabill_sale_readiness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import zipfile
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_gumroad_sale.db")
    db.init_db()
    from app import config, gumroad_mcp, products
    from app.main import app

    # 1. Gumroad MCP URL validation blocks SSRF / non-Gumroad token exfiltration hosts
    assert gumroad_mcp.validate_gumroad_mcp_url("https://gumroad.com/antigravity/v1/mcp")[0] is True
    assert gumroad_mcp.validate_gumroad_mcp_url("https://evil.example.com/antigravity/v1/mcp")[0] is False
    assert gumroad_mcp.validate_gumroad_mcp_url("http://127.0.0.1:8000/mcp")[0] is False

    # 2. OAuth callback strictly rejects forged / missing CSRF state (HTTP 400)
    client = TestClient(app)
    r_bad_cb = client.get("/api/gumroad/oauth/callback?code=fake123&state=forged_state")
    assert r_bad_cb.status_code == 400

    # 3. Verify Gumroad MCP sync + deduplicated verified sales ledger + ZERO raw token leak in /api/state
    fake_tok = "gumroad_secret_token_xyz987654321"
    monkeypatch.setenv("GUMROAD_ACCESS_TOKEN", fake_tok)
    cfg = config.get_runtime_config()
    cfg["gumroad_access_token"] = fake_tok
    assert fake_tok not in config.redact_secrets(f"Bearer {fake_tok}")
    assert agent.scan_content_for_security_issues(f"token = '{fake_tok}'", cfg=cfg)

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict, ct: str = "application/json", sid: str = ""):
            self.status_code = status_code
            self._payload = payload
            self.text = __import__("json").dumps(payload)
            self.headers = {"content-type": ct}
            if sid:
                self.headers["Mcp-Session-Id"] = sid
        def json(self):
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None, headers=None, **kw):
            m = (json or {}).get("method")
            if m == "initialize":
                return _FakeResp(200, {"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "Gumroad Antigravity MCP"}}}, sid="sess_1")
            if m == "notifications/initialized":
                return _FakeResp(202, {})
            if m == "tools/list":
                return _FakeResp(200, {"jsonrpc": "2.0", "id": 2, "result": {"tools": [
                    {"name": "list_products", "description": "List Gumroad products"},
                    {"name": "list_sales", "description": "List Gumroad sales"},
                    {"name": "get_user", "description": "Get profile"},
                ]}})
            if m == "tools/call":
                tname = (json or {}).get("params", {}).get("name")
                if tname == "get_user":
                    return _FakeResp(200, {"jsonrpc": "2.0", "id": 3, "result": {"structuredContent": {"name": "Creator", "email": "creator@example.com"}}})
                if tname == "list_products":
                    return _FakeResp(200, {"jsonrpc": "2.0", "id": 4, "result": {"structuredContent": {"products": [
                        {"id": "gp1", "name": "IndiaBill Pro v1.0", "price": 900, "formatted_price": "$9", "sales_count": 1, "sales_usd_cents": 900, "published": True, "short_url": "https://gumroad.com/l/indiabill"}
                    ]}}})
                if tname == "list_sales":
                    return _FakeResp(200, {"jsonrpc": "2.0", "id": 5, "result": {"structuredContent": {"sales": [
                        {"id": "sale_unique_001", "product_name": "IndiaBill Pro v1.0", "price": 900, "currency": "USD", "formatted_total_price": "$9.00", "created_at": "2026-12-31T14:00:00Z"}
                    ]}}})
            return _FakeResp(200, {"jsonrpc": "2.0", "result": {}})
        async def get(self, url, headers=None, **kw):
            return _FakeResp(200, {"payouts": [{"id": "po1", "amount": "9.00", "currency": "USD", "status": "payable", "created_at": "2026-12-31"}]})

    products.ensure_default_products()
    with patch("app.gumroad_mcp.get_runtime_config", return_value=cfg), patch("app.gumroad_mcp.httpx.AsyncClient", _FakeAsyncClient):
        s1 = asyncio.run(gumroad_mcp.sync_gumroad_store())
        s2 = asyncio.run(gumroad_mcp.sync_gumroad_store())  # Second sync MUST NOT double-count!

    assert s1["mcp_ready"] is True
    assert len(s1["mcp_tools"]) == 3
    assert s1["total_sales_count"] == 1
    assert s1["total_revenue_usd"] == 9.0
    assert s1["total_revenue_inr"] > 0
    # Ledger recorded the verified Gumroad sale EXACTLY ONCE (not twice!)
    ledger_sum = db.get_ledger_summary(1000.0)
    assert len(ledger_sum["entries"]) == 1
    assert ledger_sum["entries"][0]["verification_source"] == "gumroad_verified"
    assert s2["total_sales_count"] == 1

    # /api/state exposes gumroad snapshot and NEVER leaks raw access token
    r_state = client.get("/api/state")
    assert r_state.status_code == 200
    assert fake_tok not in r_state.text
    assert "gumroad" in r_state.json()

    # 4. Commercial Buyer ZIP Audit for IndiaBill Pro v1.0: ZERO personal/secret/bot leaks, 100% offline!
    prods = products.ensure_default_products()
    ib = next(p for p in prods if p["id"] == "prod_indiabill_pro")
    zp = Path(ib["bundle_zip_path"])
    assert zp.is_file() and zp.stat().st_size > 5000
    forbidden_buyer_strings = (
        "nilanjan",
        "nilanjanguha",
        "0xa1dac538",
        "C:\\Nagarro",
        "earn_agent.db",
        "EarnAutopilot",
        "EarnBounty",
        "Generated by AI",
        "cdn.jsdelivr.net",
        "cdnjs.cloudflare.com",
        "tailwindcss",
    )
    with zipfile.ZipFile(zp, "r") as zf:
        names = set(zf.namelist())
        assert {"app.html", "README_BUYER.txt"}.issubset(names)
        for fname in names:
            body = zf.read(fname).decode("utf-8", errors="ignore")
            low = body.lower()
            for bad in forbidden_buyer_strings:
                assert bad.lower() not in low, f"Leaked '{bad}' inside buyer ZIP file {fname}!"
            assert agent.scan_content_for_security_issues(body) == []
        app_body = zf.read("app.html").decode("utf-8")
        assert "escHtml(" in app_body and "safeCsvCell(" in app_body and "renderToCanvas" in app_body


def test_production_readiness_pkce_oauth_draft_and_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from urllib.parse import parse_qs, urlparse
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_prod_ready.db")
    db.init_db()
    from app import gumroad_mcp, products
    from app.main import app

    # 1. SQLite WAL + busy_timeout production safety verified
    with db.get_conn() as conn:
        jm = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        bt = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
    assert jm == "wal" and bt >= 10000

    # 2. Full OAuth 2.0 PKCE S256 start -> callback -> single-use state replay rejection
    saved_env: dict[str, str] = {}

    def _fake_update_env(upd: dict[str, str]):
        saved_env.update(upd)
        return {}

    class _OAuthResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.text = __import__("json").dumps(payload)
            self.headers = {"content-type": "application/json"}
        def json(self):
            return self._payload

    class _OAuthClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, **kw):
            if "oauth-protected-resource" in url:
                return _OAuthResp(200, {"authorization_servers": ["https://gumroad.com"]})
            if "oauth-authorization-server" in url:
                return _OAuthResp(200, {
                    "authorization_endpoint": "https://gumroad.com/muse/v1/oauth2/authorize",
                    "token_endpoint": "https://gumroad.com/muse/v1/oauth2/token",
                    "registration_endpoint": "https://gumroad.com/muse/v1/oauth2/register",
                })
            return _OAuthResp(200, {})
        async def post(self, url, json=None, data=None, **kw):
            if url.endswith("/register"):
                return _OAuthResp(201, {"client_id": "cid_test_pkce"})
            if url.endswith("/token"):
                assert (data or {}).get("code_verifier")
                return _OAuthResp(200, {"access_token": "tok_live_pkce_123456", "refresh_token": "rtok_live_123456"})
            m = (json or {}).get("method")
            if m == "initialize":
                return _OAuthResp(200, {"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "Gumroad MCP"}}})
            if m == "tools/list":
                return _OAuthResp(200, {"jsonrpc": "2.0", "id": 2, "result": {"tools": [
                    {"name": "create_product", "description": "Create draft", "inputSchema": {"properties": {"name": {}, "description": {}, "price": {}}}}
                ]}})
            if m == "tools/call":
                return _OAuthResp(200, {"jsonrpc": "2.0", "id": 3, "result": {"structuredContent": {"id": "draft_99", "published": False}}})
            return _OAuthResp(200, {})

    cfg_stub = {
        "gumroad_mcp_url": "https://gumroad.com/antigravity/v1/mcp",
        "gumroad_client_id": "",
        "gumroad_client_secret": "",
        "gumroad_access_token": "",
        "gumroad_refresh_token": "",
    }
    products.ensure_default_products()
    with (
        patch("app.gumroad_mcp.get_runtime_config", side_effect=lambda: {**cfg_stub, "gumroad_access_token": saved_env.get("GUMROAD_ACCESS_TOKEN", "")}),
        patch("app.gumroad_mcp.update_env_values", side_effect=_fake_update_env),
        patch("app.gumroad_mcp.httpx.AsyncClient", _OAuthClient),
    ):
        started = asyncio.run(gumroad_mcp.start_gumroad_oauth())
        qs = parse_qs(urlparse(started["authorize_url"]).query)
        assert qs["code_challenge_method"] == ["S256"]
        assert qs["client_id"] == ["cid_test_pkce"]
        st_tok = qs["state"][0]

        done = asyncio.run(gumroad_mcp.complete_gumroad_oauth("auth_code_ok", st_tok))
        assert done["connected"] is True
        assert saved_env["GUMROAD_ACCESS_TOKEN"] == "tok_live_pkce_123456"

        # Replaying the exact same state MUST raise ValueError (CSRF / replay protection!)
        with pytest.raises(ValueError):
            asyncio.run(gumroad_mcp.complete_gumroad_oauth("auth_code_ok", st_tok))

        # MCP Draft Creation works cleanly
        draft_res = asyncio.run(gumroad_mcp.push_product_draft_via_mcp("prod_indiabill_pro"))
        assert draft_res["created"] is True
        assert draft_res["tool"] == "create_product"

    # 3. Smoke-verify every core production route & security headers
    client = TestClient(app)
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    hdata = r_health.json()
    assert hdata["ok"] is True and hdata["db_ok"] is True and hdata["products_ready"] >= 1

    for route in (
        "/",
        "/static/app.js",
        "/static/styles.css",
        "/api/state",
        "/api/products",
        "/api/products/prod_indiabill_pro/preview",
        "/api/products/prod_indiabill_pro/zip",
        "/api/products/prod_indiabill_pro/listing",
        "/api/products/prod_indiabill_pro/launch-posts",
    ):
        resp = client.get(route)
        assert resp.status_code == 200, f"Route {route} failed with {resp.status_code}"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert "camera=()" in resp.headers.get("permissions-policy", "")
        assert resp.headers.get("content-security-policy")


def test_anonymous_outreach_privacy_shield_readonly_demo_smtp_and_imap_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_anon_outreach.db")
    db.init_db()
    from app import demo_publisher, freelance, outreach_mailer
    from app.main import app

    monkeypatch.setattr(demo_publisher, "PUBLIC_DEMOS_DIR", tmp_path / "public_demos")
    demo_publisher.PUBLIC_DEMOS_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(freelance, "DEMOS_DIR", tmp_path / "demos")
    freelance.DEMOS_DIR.mkdir(parents=True, exist_ok=True)

    cfg = {
        "user_payee_name": "Nilanjan Guha",
        "user_gmail_address": "nilanjanguha8@gmail.com",
        "user_upi_id": "test@okicici",
        "outreach_brand_name": "DevCraft Studio",
        "outreach_from_email": "ops@devcraftstudio.dev",
        "outreach_smtp_host": "smtp.example.com",
        "outreach_smtp_port": 587,
        "outreach_smtp_user": "ops@devcraftstudio.dev",
        "outreach_smtp_pass": "super_secret_app_pass_1234",
        "outreach_imap_host": "imap.example.com",
        "outreach_imap_port": 993,
        "outreach_imap_user": "ops@devcraftstudio.dev",
        "outreach_imap_pass": "super_secret_app_pass_1234",
        "outreach_daily_email_cap": 5,
        "netlify_auth_token": "",
        "cloudflare_pages_token": "",
        "cloudflare_pages_project": "",
        "demo_public_base_url": "",
    }

    # 1. Privacy shield strictly blocks using personal Gmail as outreach sender
    bad_cfg = {**cfg, "outreach_from_email": "nilanjanguha8@gmail.com"}
    ok_bad, reason_bad = outreach_mailer.is_outreach_mailbox_ready(bad_cfg)
    assert ok_bad is False and "personal Gmail" in reason_bad

    # 2. Identity scrubber removes personal name, email, and GitHub URL from text & read-only HTML demo
    leaky_html = (
        "<!DOCTYPE html><html><body><h1>Demo by Nilanjan Guha</h1>"
        "<p>See https://github.com/nilanjan-guha or mail nilanjanguha8@gmail.com</p>"
        "<script src='https://evil.cdn/x.js'></script></body></html>"
    )
    slug = "d_0123456789"
    ro_path = demo_publisher.save_readonly_demo_file(slug, leaky_html, "Client Showcase", cfg=cfg)
    ro_txt = ro_path.read_text(encoding="utf-8")
    assert "READ-ONLY PREVIEW" in ro_txt
    assert "DevCraft Studio" in ro_txt
    assert demo_publisher.find_personal_identity_leaks(ro_txt, cfg=cfg) == []
    assert "evil.cdn" not in ro_txt

    # /p/<slug> serves locked-down opaque sandboxed read-only preview
    client = TestClient(app)
    with patch("app.main.PUBLIC_DEMOS_DIR", demo_publisher.PUBLIC_DEMOS_DIR):
        r_pub = client.get(f"/p/{slug}")
    assert r_pub.status_code == 200
    csp = r_pub.headers.get("content-security-policy", "")
    assert "sandbox allow-scripts" in csp and "connect-src 'none'" in csp

    # 3. Anonymous SMTP send + duplicate block + IMAP reply sync + blinking CLIENT REPLIED card
    lead = freelance.add_manual_client_lead(
        title="Build Postgres RLS Dashboard",
        description="Need an async backend specialist.",
        company="AcmeLabs",
        contact_email="founder@acmelabs.io",
        budget_text="$1,500",
    )
    db.update_freelance_lead(
        lead["id"],
        {
            "status": "pitch_ready",
            "pitch_subject": "Interactive RLS prototype for AcmeLabs",
            "pitch_text": "We built a read-only prototype demonstrating multi-tenant RLS isolation for your flow.",
            "public_slug": slug,
            "public_demo_url": f"https://devcraft-demos.netlify.app/{slug}.html",
        },
    )

    sent_payloads: list[tuple] = []

    def _fake_smtp(host, port, user, pwd, from_name, from_email, to_email, subj, body):
        sent_payloads.append((from_name, from_email, to_email, subj, body))
        return "<msg-test-001@devcraftstudio.dev>"

    with (
        patch("app.outreach_mailer.get_runtime_config", return_value=cfg),
        patch("app.outreach_mailer._send_smtp_sync", side_effect=_fake_smtp),
    ):
        res1 = asyncio.run(outreach_mailer.send_outreach_email(lead["id"]))
        res2 = asyncio.run(outreach_mailer.send_outreach_email(lead["id"]))  # Duplicate blocked!

    assert res1["sent"] is True
    assert res2["sent"] is False
    assert len(sent_payloads) == 1
    fname, femail, temail, ssubj, sbody = sent_payloads[0]
    assert fname == "DevCraft Studio"
    assert femail == "ops@devcraftstudio.dev"
    assert temail == "founder@acmelabs.io"
    assert f"https://devcraft-demos.netlify.app/{slug}.html" in sbody
    assert demo_publisher.find_personal_identity_leaks(f"{ssubj}\n{sbody}", cfg=cfg) == []

    # 4. Simulated IMAP client reply matches sent lead & surfaces CLIENT REPLIED + exact stats
    fake_inbox = [
        {
            "from": "founder@acmelabs.io",
            "subject": "Re: Interactive RLS prototype for AcmeLabs",
            "in_reply_to": "<msg-test-001@devcraftstudio.dev>",
            "references": "<msg-test-001@devcraftstudio.dev>",
            "date": "Thu, 31 Dec 2026 19:40:00 +0000",
            "body": "Love the read-only demo! Can we hop on a quick call tomorrow?",
        }
    ]
    with (
        patch("app.outreach_mailer.get_runtime_config", return_value=cfg),
        patch("app.outreach_mailer._fetch_imap_messages_sync", return_value=fake_inbox),
    ):
        rep_res = asyncio.run(outreach_mailer.sync_outreach_replies())

    assert rep_res["checked"] is True and rep_res["new_replies"] == 1
    stats = db.get_outreach_stats()
    assert stats["mails_sent"] == 1 and stats["total_replies"] == 1 and stats["leads_replied"] == 1

    st = client.get("/api/state").json()
    assert st["outreach_stats"]["mails_sent"] == 1
    assert st["outreach_stats"]["total_replies"] == 1
    assert any(a["kind"] == "CLIENT REPLIED" for a in st["needs_your_click"])


def test_demo_productizer_whitelabel_and_storefront(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_productizer.db")
    db.init_db()
    from app import demo_publisher, freelance, productizer, products
    from app.main import app

    monkeypatch.setattr(productizer, "PRODUCTS_DIR", tmp_path / "products")
    productizer.PRODUCTS_DIR.mkdir(parents=True, exist_ok=True)

    # 1. White-label removes read-only preview bar, third-party employer brand, personal identity & external CDN
    dirty_demo = (
        '<!DOCTYPE html><html><head><title>GitLab Prototype</title>'
        '<script src="https://evil.cdn/x.js"></script></head><body>'
        '<div id="__ro_preview_bar">READ-ONLY PREVIEW</div>'
        '<script>(function(){document.addEventListener("submit",function(e){e.preventDefault();},true);})();</script>'
        '<h1>GitLab Workflow Runner by Nilanjan Guha (https://github.com/nilanjan-guha)</h1>'
        '<script>function runSim(x){ return x + 1; }</script>'
        + ("<!-- rich interactive ui -->\n" * 200)
        + "</body></html>"
    )
    cleaned = productizer.white_label_demo_html(dirty_demo, "FlowState Studio — Offline Workflow Simulator", company_to_strip="GitLab")
    assert "READ-ONLY PREVIEW" not in cleaned
    assert "GitLab" not in cleaned
    assert "evil.cdn" not in cleaned
    assert demo_publisher.find_personal_identity_leaks(cleaned) == []
    js_ok, _ = productizer._verify_html_js_syntax(cleaned)
    assert js_ok is True

    # 2. Productize lead demo packages clean buyer ZIP + registers in digital_products
    demo_file = tmp_path / "demo.html"
    demo_file.write_text(dirty_demo, encoding="utf-8")
    lead = freelance.add_manual_client_lead(title="Workflow Engine", description="Build state machine", company="GitLab")
    db.update_freelance_lead(lead["id"], {"demo_path": str(demo_file), "demo_summary": "State machine visualizer"})

    fake_ai = AsyncMock(return_value={"text": '{"name":"FlowState Studio — Offline State Machine","tagline":"Simulate workflows offline.","price_usd":7,"price_inr":249,"tags":["workflow","offline"],"description":"Great offline workflow simulator.","launch_post":"Check out FlowState Studio!"}'})
    with patch("app.productizer.generate_ai_response", new=fake_ai):
        res = asyncio.run(productizer.productize_lead_demo(lead["id"], push_gumroad_draft=False))
    prod = res["product"]
    assert prod["name"].startswith("FlowState Studio")
    assert Path(prod["bundle_zip_path"]).is_file()
    assert Path(prod["preview_file"]).is_file()

    # 3. Unified Storefront /store lists products with Gumroad + UPI buttons & strict CSP
    products.ensure_default_products()
    client = TestClient(app)
    r_store = client.get("/store")
    assert r_store.status_code == 200
    assert "FlowState Studio" in r_store.text
    assert "script-src 'none'" in r_store.headers.get("content-security-policy", "")


def test_bountyhub_url_repair_and_gumroad_mcp_banner_automation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_bh_mcp.db")
    db.init_db()
    from app import main as app_main, products

    # 1. Legacy BountyHub query-param URL (/en/bounty/view?id=X) gets repaired automatically to /en/bounty/view/X
    db.upsert_discovered_job(
        {
            "id": "gh_bh_fix",
            "source": "bountyhub_bounty",
            "title": "Fix Soroban macro",
            "company": "acme/soroban",
            "url": "https://github.com/acme/soroban/issues/2",
            "budget_text": "$10 USD",
            "description": "Claim Portal: https://www.bountyhub.dev/en/bounty/view?id=8c7d03d0-e82d-49a7-93c1-3ddc756c7cbb",
            "action_url": "https://www.bountyhub.dev/en/bounty/view?id=8c7d03d0-e82d-49a7-93c1-3ddc756c7cbb",
        }
    )
    db.init_db()
    fixed = db.get_job("gh_bh_fix")
    assert fixed["action_url"] == "https://www.bountyhub.dev/en/bounty/view/8c7d03d0-e82d-49a7-93c1-3ddc756c7cbb"
    assert "/en/bounty/view/8c7d03d0-e82d-49a7-93c1-3ddc756c7cbb" in fixed["description"]

    # 2. When Gumroad MCP is connected, /api/state NEVER emits manual 'Upload on Gumroad' cards — only MCP Publish All!
    products.ensure_default_products()
    with patch("app.main.get_cached_gumroad_state", return_value={"connected": True, "mcp_ready": True, "products": [], "sales": []}):
        client = TestClient(app_main.app)
        st = client.get("/api/state").json()
    actions = st["needs_your_click"]
    assert not [a for a in actions if a.get("kind") == "PUBLISH PRODUCT"]
    mcp_cards = [a for a in actions if a.get("mcp_publish_all")]
    assert len(mcp_cards) == 1
    assert mcp_cards[0]["kind"] == "GUMROAD MCP"
    assert not mcp_cards[0].get("product_id")

















