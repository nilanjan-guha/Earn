from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from app.config import BASE_DIR

DB_PATH = BASE_DIR / "earn_agent.db"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                company TEXT DEFAULT '',
                url TEXT DEFAULT '',
                category TEXT DEFAULT '',
                tags TEXT DEFAULT '[]',
                budget_text TEXT DEFAULT '',
                description TEXT DEFAULT '',
                published_at TEXT DEFAULT '',
                discovered_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'discovered',
                fit_score INTEGER DEFAULT 0,
                win_score INTEGER DEFAULT 50,
                competition_note TEXT DEFAULT '',
                scam_risk TEXT DEFAULT 'low',
                scam_notes TEXT DEFAULT '',
                ai_summary TEXT DEFAULT '',
                estimated_inr REAL DEFAULT 0,
                human_action_needed INTEGER DEFAULT 0,
                human_action_title TEXT DEFAULT '',
                human_action_details TEXT DEFAULT '',
                manual_cost_inr REAL DEFAULT 0,
                human_approved INTEGER DEFAULT 0,
                route_used TEXT DEFAULT '',
                model_used TEXT DEFAULT '',
                proposal_text TEXT DEFAULT '',
                deliverable_markdown TEXT DEFAULT '',
                deliverable_path TEXT DEFAULT '',
                invoice_amount_inr REAL DEFAULT 0,
                invoice_path TEXT DEFAULT '',
                paid_amount_inr REAL DEFAULT 0,
                currency TEXT DEFAULT 'USD',
                network TEXT DEFAULT '',
                chain_match TEXT DEFAULT 'check',
                payout_instructions TEXT DEFAULT '',
                agent_access TEXT DEFAULT 'CHECK_RULES',
                pr_checklist TEXT DEFAULT '',
                retry_count INTEGER DEFAULT 0,
                legit_status TEXT DEFAULT 'UNCHECKED',
                legit_reason TEXT DEFAULT '',
                manual_steps TEXT DEFAULT '[]',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS spawned_agents (
                id TEXT PRIMARY KEY,
                bounty_id TEXT NOT NULL,
                bounty_title TEXT NOT NULL,
                agent_name TEXT NOT NULL,
                specialty TEXT NOT NULL,
                provider_route TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'spawning',
                workspace_dir TEXT DEFAULT '',
                zip_path TEXT DEFAULT '',
                files_created TEXT DEFAULT '[]',
                summary TEXT DEFAULT '',
                payout_guide TEXT DEFAULT '',
                error_text TEXT DEFAULT '',
                repo_cloned INTEGER DEFAULT 0,
                review_score INTEGER DEFAULT 0,
                review_notes TEXT DEFAULT '',
                syntax_ok INTEGER DEFAULT 1,
                syntax_report TEXT DEFAULT '',
                repaired INTEGER DEFAULT 0,
                rounds_run INTEGER DEFAULT 1,
                improvement_history TEXT DEFAULT '[]',
                pr_compare_url TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS model_telemetry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                task_type TEXT NOT NULL,
                critic_score INTEGER DEFAULT 0,
                syntax_ok INTEGER DEFAULT 1,
                latency_ms INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ledger_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_type TEXT NOT NULL,
                amount_inr REAL NOT NULL,
                job_id TEXT DEFAULT '',
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS agent_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT NOT NULL DEFAULT 'info',
                source TEXT NOT NULL DEFAULT 'agent',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS custom_feeds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                url TEXT UNIQUE NOT NULL,
                enabled INTEGER DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS wallet_snapshots (
                asset_key TEXT PRIMARY KEY,
                network TEXT NOT NULL,
                symbol TEXT NOT NULL,
                balance REAL NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS payment_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                network TEXT NOT NULL,
                symbol TEXT NOT NULL,
                delta REAL NOT NULL,
                new_balance REAL NOT NULL,
                address TEXT DEFAULT '',
                seen INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS strategy_memory (
                archetype TEXT NOT NULL,
                repo_lang TEXT NOT NULL,
                best_provider TEXT DEFAULT '',
                best_model TEXT DEFAULT '',
                runs INTEGER DEFAULT 0,
                avg_score REAL DEFAULT 0.0,
                best_score INTEGER DEFAULT 0,
                last_lesson TEXT DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (archetype, repo_lang)
            );

            CREATE TABLE IF NOT EXISTS knowledge_base (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                topic TEXT NOT NULL,
                summary TEXT NOT NULL,
                lesson TEXT DEFAULT '',
                report_count INTEGER DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            """
        )

        # Safe schema migrations for existing SQLite databases
        job_cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        for col, ddl in [
            ("currency", "TEXT DEFAULT 'USD'"),
            ("network", "TEXT DEFAULT ''"),
            ("chain_match", "TEXT DEFAULT 'check'"),
            ("payout_instructions", "TEXT DEFAULT ''"),
            ("win_score", "INTEGER DEFAULT 50"),
            ("competition_note", "TEXT DEFAULT ''"),
            ("agent_access", "TEXT DEFAULT 'CHECK_RULES'"),
            ("pr_checklist", "TEXT DEFAULT ''"),
            ("retry_count", "INTEGER DEFAULT 0"),
            ("legit_status", "TEXT DEFAULT 'UNCHECKED'"),
            ("legit_reason", "TEXT DEFAULT ''"),
            ("manual_steps", "TEXT DEFAULT '[]'"),
        ]:
            if col not in job_cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")

        ag_cols = {r["name"] for r in conn.execute("PRAGMA table_info(spawned_agents)").fetchall()}
        for col, ddl in [
            ("repo_cloned", "INTEGER DEFAULT 0"),
            ("review_score", "INTEGER DEFAULT 0"),
            ("review_notes", "TEXT DEFAULT ''"),
            ("syntax_ok", "INTEGER DEFAULT 1"),
            ("syntax_report", "TEXT DEFAULT ''"),
            ("repaired", "INTEGER DEFAULT 0"),
            ("rounds_run", "INTEGER DEFAULT 1"),
            ("improvement_history", "TEXT DEFAULT '[]'"),
            ("pr_compare_url", "TEXT DEFAULT ''"),
        ]:
            if col not in ag_cols:
                conn.execute(f"ALTER TABLE spawned_agents ADD COLUMN {col} {ddl}")


def purge_non_bounty_jobs() -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            DELETE FROM jobs
            WHERE source NOT IN ('github_bounty', 'superteam_bounty', 'bug_bounty', 'devpost_challenge', 'custom')
              AND source NOT LIKE 'rss:%'
            """
        )
        return cur.rowcount or 0


def purge_noise_bounties() -> int:
    """Remove unfunded proposal/payout/digest noise rows still in discovered state."""
    with get_conn() as conn:
        cur = conn.execute(
            """
            DELETE FROM jobs
            WHERE status = 'discovered'
              AND (
                  LOWER(title) LIKE '%[bounty proposal]%'
                  OR LOWER(title) LIKE '%bounty proposal%'
                  OR LOWER(title) LIKE 'proposal:%'
                  OR LOWER(title) LIKE '%[proposal]%'
                  OR LOWER(title) LIKE '%[payout]%'
                  OR LOWER(title) LIKE '%ops digest%'
                  OR LOWER(title) LIKE '%daily report%'
                  OR LOWER(title) LIKE '%bounty radar%'
                  OR LOWER(title) LIKE '%[bounty claim]%'
                  OR LOWER(title) LIKE '% proposal'
                  OR budget_text LIKE '0.0000%'
                  OR LOWER(TRIM(budget_text)) IN ('0 usd', '0 usdc', '0 usdt', '$0', '0 sol')
              )
            """
        )
        return cur.rowcount or 0


def purge_trap_and_honeypot_bounties() -> int:
    """Remove known honeypot, quarantine, aggregator-mirror, and prompt-injection trap listings (never deletes paid records)."""
    with get_conn() as conn:
        ids = [
            r["id"]
            for r in conn.execute(
                """
                SELECT id FROM jobs
                WHERE status != 'paid'
                  AND (
                      LOWER(company) LIKE '%wholetroutmedia%'
                      OR LOWER(company) LIKE '%ies-boilerroom%'
                      OR LOWER(company) LIKE '%quarantine%'
                      OR LOWER(company) LIKE '%conformance-relay%'
                      OR LOWER(company) LIKE '%honeypot%'
                      OR LOWER(company) LIKE '%bounty-plaza%'
                      OR LOWER(company) LIKE '%bounty-board%'
                      OR LOWER(company) LIKE '%bx1-dev%'
                      OR LOWER(company) LIKE '%relayhop%'
                      OR LOWER(company) LIKE '%claudeearnself%'
                      OR LOWER(company) LIKE '%bountyscout%'
                      OR LOWER(company) LIKE '%bounty-bot%'
                      OR LOWER(company) LIKE '%alfrexo95%'
                      OR LOWER(description) LIKE '%bounty encontrado%'
                      OR LOWER(company) LIKE '%bot-trap%'
                      OR LOWER(company) LIKE '%agent-trap%'
                      OR LOWER(title) LIKE '%recount_grimm_%'
                      OR LOWER(title) LIKE '%recount_bot_fable%'
                      OR LOWER(description) LIKE '%twin_vault_commit_pin%'
                      OR LOWER(description) LIKE '%epoch_stride_matrix%'
                      OR LOWER(description) LIKE '%clearing window%'
                  )
                """
            ).fetchall()
        ]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        conn.execute(f"DELETE FROM spawned_agents WHERE bounty_id IN ({placeholders})", ids)
        cur = conn.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", ids)
        return cur.rowcount or 0


def purge_usd_only_bounties() -> int:
    """Remove USD-only bounties (no USD payout rail configured) so the app focuses strictly on Crypto & INR."""
    with get_conn() as conn:
        ids = [
            r["id"]
            for r in conn.execute(
                """
                SELECT id FROM jobs
                WHERE status NOT IN ('submitted', 'paid')
                  AND (chain_match = 'usd_only' OR (UPPER(COALESCE(currency, '')) = 'USD' AND chain_match NOT IN ('matched', 'check')))
                """
            ).fetchall()
        ]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        conn.execute(f"DELETE FROM spawned_agents WHERE bounty_id IN ({placeholders})", ids)
        cur = conn.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", ids)
        return cur.rowcount or 0


def recover_stale_jobs_and_agents() -> tuple[int, int]:
    """Recover jobs/agents left stuck in working/coding after a crash or server restart."""
    now = utc_now()
    with get_conn() as conn:
        j_cur = conn.execute(
            """
            UPDATE jobs
            SET status = 'discovered', updated_at = ?
            WHERE status = 'working'
            """,
            (now,),
        )
        a_cur = conn.execute(
            """
            UPDATE spawned_agents
            SET status = 'failed',
                error_text = COALESCE(NULLIF(error_text, ''), 'Interrupted by previous restart or Windows UTF-8 decode crash — click Retry.'),
                updated_at = ?
            WHERE status IN ('spawning', 'analyzing', 'coding')
            """,
            (now,),
        )
        return j_cur.rowcount or 0, a_cur.rowcount or 0


def log_event(message: str, level: str = "info", source: str = "agent") -> None:
    from app.config import redact_secrets

    safe_msg = redact_secrets(message)[:2000]
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO agent_logs (level, source, message, created_at) VALUES (?, ?, ?, ?)",
            (level, source, safe_msg, utc_now()),
        )
        conn.execute(
            "DELETE FROM agent_logs WHERE id NOT IN (SELECT id FROM agent_logs ORDER BY id DESC LIMIT 300)"
        )


def list_logs(limit: int = 80) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM agent_logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["tags"] = json.loads(d.get("tags") or "[]")
    except Exception:
        d["tags"] = []
    try:
        ms = json.loads(d.get("manual_steps") or "[]")
        d["manual_steps"] = ms if isinstance(ms, list) else []
    except Exception:
        d["manual_steps"] = []
    d["human_action_needed"] = bool(d.get("human_action_needed"))
    d["human_approved"] = bool(d.get("human_approved"))
    return d


def upsert_discovered_job(job: dict[str, Any]) -> bool:
    now = utc_now()
    with get_conn() as conn:
        existing = conn.execute("SELECT id FROM jobs WHERE id = ?", (job["id"],)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE jobs
                SET win_score = ?, competition_note = ?, currency = ?, network = ?,
                    chain_match = ?, payout_instructions = ?, agent_access = COALESCE(NULLIF(?, ''), agent_access), updated_at = ?
                WHERE id = ? AND status = 'discovered'
                """,
                (
                    int(job.get("win_score", 50)),
                    job.get("competition_note", ""),
                    job.get("currency", "USD"),
                    job.get("network", ""),
                    job.get("chain_match", "check"),
                    job.get("payout_instructions", ""),
                    job.get("agent_access", "CHECK_RULES"),
                    now,
                    job["id"],
                ),
            )
            return False
        conn.execute(
            """
            INSERT INTO jobs (
                id, source, title, company, url, category, tags, budget_text,
                description, published_at, discovered_at, status, fit_score,
                win_score, competition_note, scam_risk, scam_notes,
                currency, network, chain_match, payout_instructions, agent_access, pr_checklist, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job["id"],
                job.get("source", "github_bounty"),
                job.get("title", "Untitled Bounty"),
                job.get("company", ""),
                job.get("url", ""),
                job.get("category", "Paid Bounty"),
                json.dumps(job.get("tags", [])),
                job.get("budget_text", ""),
                job.get("description", ""),
                job.get("published_at", now),
                now,
                job.get("status", "discovered"),
                int(job.get("fit_score", 0)),
                int(job.get("win_score", 50)),
                job.get("competition_note", ""),
                job.get("scam_risk", "low"),
                job.get("scam_notes", ""),
                job.get("currency", "USD"),
                job.get("network", ""),
                job.get("chain_match", "check"),
                job.get("payout_instructions", ""),
                job.get("agent_access", "CHECK_RULES"),
                job.get("pr_checklist", ""),
                now,
            ),
        )
    return True


def list_jobs(status: str | None = None, source: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status and status != "all":
        clauses.append("status = ?")
        params.append(status)
    else:
        clauses.append("status != 'closed_upstream'")
    if source and source != "all":
        clauses.append("source = ?")
        params.append(source)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM jobs
            {where}
            ORDER BY
                CASE status
                    WHEN 'working' THEN 1
                    WHEN 'ready_for_review' THEN 2
                    WHEN 'submitted' THEN 3
                    WHEN 'paid' THEN 4
                    WHEN 'awaiting_human_action' THEN 5
                    WHEN 'discovered' THEN 6
                    ELSE 7
                END,
                win_score DESC,
                fit_score DESC,
                updated_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [_row_to_job(r) for r in rows]


def get_job(job_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_job(row) if row else None


def update_job(job_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
    if not fields:
        return get_job(job_id)
    allowed = {
        "status",
        "fit_score",
        "win_score",
        "competition_note",
        "scam_risk",
        "scam_notes",
        "ai_summary",
        "estimated_inr",
        "human_action_needed",
        "human_action_title",
        "human_action_details",
        "manual_cost_inr",
        "human_approved",
        "route_used",
        "model_used",
        "proposal_text",
        "deliverable_markdown",
        "deliverable_path",
        "invoice_amount_inr",
        "invoice_path",
        "paid_amount_inr",
        "budget_text",
        "currency",
        "network",
        "chain_match",
        "payout_instructions",
        "agent_access",
        "pr_checklist",
        "retry_count",
        "legit_status",
        "legit_reason",
        "manual_steps",
    }
    clean: dict[str, Any] = {}
    for k, v in fields.items():
        if k not in allowed:
            continue
        clean[k] = (1 if v else 0) if isinstance(v, bool) else v
    clean["updated_at"] = utc_now()
    assignments = ", ".join(f"{k} = ?" for k in clean.keys())
    with get_conn() as conn:
        conn.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", list(clean.values()) + [job_id])
    return get_job(job_id)


# ---------- Spawned Specialist Agents ----------

def _row_to_agent(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["files_created"] = json.loads(d.get("files_created") or "[]")
    except Exception:
        d["files_created"] = []
    try:
        d["improvement_history"] = json.loads(d.get("improvement_history") or "[]")
    except Exception:
        d["improvement_history"] = []
    d["repo_cloned"] = bool(d.get("repo_cloned"))
    d["syntax_ok"] = bool(d.get("syntax_ok"))
    d["repaired"] = bool(d.get("repaired"))
    return d


def create_spawned_agent(record: dict[str, Any]) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO spawned_agents (
                id, bounty_id, bounty_title, agent_name, specialty, provider_route,
                status, workspace_dir, zip_path, files_created, summary, payout_guide,
                error_text, repo_cloned, review_score, review_notes, syntax_ok,
                syntax_report, repaired, pr_compare_url, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["id"],
                record["bounty_id"],
                record["bounty_title"],
                record["agent_name"],
                record["specialty"],
                record.get("provider_route", ""),
                record.get("status", "spawning"),
                record.get("workspace_dir", ""),
                record.get("zip_path", ""),
                json.dumps(record.get("files_created", [])),
                record.get("summary", ""),
                record.get("payout_guide", ""),
                record.get("error_text", ""),
                1 if record.get("repo_cloned") else 0,
                int(record.get("review_score", 0)),
                record.get("review_notes", ""),
                1 if record.get("syntax_ok", True) else 0,
                record.get("syntax_report", ""),
                1 if record.get("repaired") else 0,
                record.get("pr_compare_url", ""),
                now,
                now,
            ),
        )
    return get_spawned_agent(record["id"])  # type: ignore[return-value]


def update_spawned_agent(agent_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
    allowed = {
        "agent_name",
        "specialty",
        "provider_route",
        "status",
        "workspace_dir",
        "zip_path",
        "files_created",
        "summary",
        "payout_guide",
        "error_text",
        "repo_cloned",
        "review_score",
        "review_notes",
        "syntax_ok",
        "syntax_report",
        "repaired",
        "rounds_run",
        "improvement_history",
        "pr_compare_url",
    }
    clean: dict[str, Any] = {}
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k in {"files_created", "improvement_history"} and isinstance(v, list):
            clean[k] = json.dumps(v)
        elif isinstance(v, bool):
            clean[k] = 1 if v else 0
        else:
            clean[k] = v
    clean["updated_at"] = utc_now()
    assignments = ", ".join(f"{k} = ?" for k in clean.keys())
    with get_conn() as conn:
        conn.execute(f"UPDATE spawned_agents SET {assignments} WHERE id = ?", list(clean.values()) + [agent_id])
    return get_spawned_agent(agent_id)


def get_spawned_agent(agent_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM spawned_agents WHERE id = ?", (agent_id,)).fetchone()
    return _row_to_agent(row) if row else None


def delete_spawned_agent_row(agent_id: str) -> int:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM spawned_agents WHERE id = ?", (agent_id,))
        return cur.rowcount or 0


def reset_stale_telemetry() -> int:
    """Clear pre-fix telemetry rows polluted by the old Critic 0->75 fallback bug."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM model_telemetry WHERE provider = 'cloudflare' AND model = '@cf/meta/llama-3.1-8b-instruct'"
        )
        return cur.rowcount or 0


def list_spawned_agents(limit: int = 80) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM spawned_agents ORDER BY updated_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_row_to_agent(r) for r in rows]


def get_agents_for_bounty(bounty_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM spawned_agents WHERE bounty_id = ? ORDER BY updated_at DESC",
            (bounty_id,),
        ).fetchall()
    return [_row_to_agent(r) for r in rows]


# ---------- Ledger & Feeds ----------

def add_ledger_entry(
    entry_type: str, amount_inr: float, note: str = "", job_id: str = ""
) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO ledger_entries (entry_type, amount_inr, job_id, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (entry_type, float(amount_inr), job_id, note, now),
        )
        row = conn.execute("SELECT * FROM ledger_entries WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def get_ledger_summary(budget_cap_inr: float) -> dict[str, Any]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM ledger_entries ORDER BY id DESC LIMIT 100").fetchall()
        totals = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN entry_type = 'manual_expense' THEN amount_inr ELSE 0 END), 0) AS expenses,
                COALESCE(SUM(CASE WHEN entry_type = 'client_earning' THEN amount_inr ELSE 0 END), 0) AS earnings
            FROM ledger_entries
            """
        ).fetchone()
    expenses = float(totals["expenses"] or 0.0)
    earnings = float(totals["earnings"] or 0.0)
    return {
        "budget_cap_inr": float(budget_cap_inr),
        "total_manual_expenses_inr": round(expenses, 2),
        "total_earnings_inr": round(earnings, 2),
        "net_profit_inr": round(earnings - expenses, 2),
        "remaining_budget_inr": round(max(0.0, float(budget_cap_inr) - expenses), 2),
        "entries": [dict(r) for r in rows],
    }


def list_custom_feeds() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM custom_feeds ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def add_custom_feed(name: str, url: str) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO custom_feeds (name, url, enabled, created_at) VALUES (?, ?, 1, ?)",
            (name.strip(), url.strip(), now),
        )
        row = conn.execute("SELECT * FROM custom_feeds WHERE url = ?", (url.strip(),)).fetchone()
    return dict(row)


def delete_custom_feed(feed_id: int) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM custom_feeds WHERE id = ?", (feed_id,))


# ---------- Self-Optimizing Model Telemetry ----------

def record_model_telemetry(
    provider: str,
    model: str,
    task_type: str,
    critic_score: int,
    syntax_ok: bool,
    latency_ms: int,
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO model_telemetry (provider, model, task_type, critic_score, syntax_ok, latency_ms, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (provider, model, task_type, int(critic_score), 1 if syntax_ok else 0, int(latency_ms), utc_now()),
        )


def get_model_leaderboard() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT
                provider,
                model,
                COUNT(*) AS runs,
                ROUND(AVG(critic_score), 1) AS avg_score,
                ROUND(AVG(syntax_ok) * 100.0, 0) AS syntax_pass_pct,
                ROUND(AVG(latency_ms), 0) AS avg_latency_ms
            FROM model_telemetry
            GROUP BY provider, model
            ORDER BY avg_score DESC, syntax_pass_pct DESC, runs DESC
            LIMIT 12
            """
        ).fetchall()
    return [dict(r) for r in rows]


# ---------- Persistent Wallet Baseline & Payment Arrival Alerts ----------

def record_wallet_balance_and_detect_delta(
    network: str, symbol: str, balance: float, address: str = ""
) -> float:
    """
    Save the latest on-chain read-only balance and return positive delta if funds arrived
    compared to the previously saved baseline (returns 0.0 on first baseline or no increase).
    """
    key = f"{network.lower()}:{symbol.upper()}"
    now = utc_now()
    bal = float(balance or 0.0)
    delta = 0.0
    with get_conn() as conn:
        prev = conn.execute(
            "SELECT balance FROM wallet_snapshots WHERE asset_key = ?", (key,)
        ).fetchone()
        if prev is not None:
            diff = round(bal - float(prev["balance"] or 0.0), 8)
            if diff > 1e-8:
                delta = diff
                conn.execute(
                    """
                    INSERT INTO payment_alerts (network, symbol, delta, new_balance, address, seen, created_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?)
                    """,
                    (network, symbol.upper(), delta, bal, address, now),
                )
        conn.execute(
            """
            INSERT INTO wallet_snapshots (asset_key, network, symbol, balance, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(asset_key) DO UPDATE SET balance = excluded.balance, updated_at = excluded.updated_at
            """,
            (key, network, symbol.upper(), bal, now),
        )
    return delta


def list_payment_alerts(only_unseen: bool = True, limit: int = 20) -> list[dict[str, Any]]:
    where = "WHERE seen = 0" if only_unseen else ""
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM payment_alerts {where} ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def record_strategy_outcome(
    archetype: str,
    repo_lang: str,
    provider: str,
    model: str,
    score: int,
    lesson: str = "",
) -> None:
    """Persist what model & failure lesson worked best per (problem archetype, language)."""
    arch = (archetype or "general").lower().strip()[:32]
    lang = (repo_lang or "mixed").lower().strip()[:24]
    sc = max(0, min(100, int(score or 0)))
    clean_lesson = (lesson or "").strip()[:240]
    now = utc_now()
    with get_conn() as conn:
        prev = conn.execute(
            "SELECT best_provider, best_model, runs, avg_score, best_score, last_lesson FROM strategy_memory WHERE archetype = ? AND repo_lang = ?",
            (arch, lang),
        ).fetchone()
        if prev is None:
            conn.execute(
                """
                INSERT INTO strategy_memory (archetype, repo_lang, best_provider, best_model, runs, avg_score, best_score, last_lesson, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (arch, lang, provider, model, float(sc), sc, clean_lesson, now),
            )
            return
        runs = int(prev["runs"] or 0) + 1
        new_avg = round(((float(prev["avg_score"] or 0.0) * (runs - 1)) + sc) / runs, 1)
        best_score = int(prev["best_score"] or 0)
        best_prov, best_mod = str(prev["best_provider"] or ""), str(prev["best_model"] or "")
        if sc >= best_score:
            best_score = sc
            best_prov, best_mod = provider, model
        lesson_val = clean_lesson if (clean_lesson and sc < 85) else str(prev["last_lesson"] or "")
        conn.execute(
            """
            UPDATE strategy_memory
            SET best_provider = ?, best_model = ?, runs = ?, avg_score = ?, best_score = ?, last_lesson = ?, updated_at = ?
            WHERE archetype = ? AND repo_lang = ?
            """,
            (best_prov, best_mod, runs, new_avg, best_score, lesson_val, now, arch, lang),
        )


def get_strategy_playbook(archetype: str, repo_lang: str) -> dict[str, Any] | None:
    arch = (archetype or "general").lower().strip()[:32]
    lang = (repo_lang or "mixed").lower().strip()[:24]
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM strategy_memory WHERE archetype = ? AND repo_lang = ?",
            (arch, lang),
        ).fetchone()
    return dict(row) if row else None


def list_strategy_memory(limit: int = 20) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM strategy_memory ORDER BY updated_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def mark_payment_alerts_seen() -> int:
    with get_conn() as conn:
        cur = conn.execute("UPDATE payment_alerts SET seen = 1 WHERE seen = 0")
        return cur.rowcount or 0


def upsert_knowledge_entry(
    entry_id: str,
    source: str,
    topic: str,
    summary: str,
    lesson: str = "",
    report_count: int = 0,
) -> None:
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO knowledge_base (id, source, topic, summary, lesson, report_count, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                summary = excluded.summary,
                lesson = excluded.lesson,
                report_count = excluded.report_count,
                updated_at = excluded.updated_at
            """,
            (entry_id[:80], source[:32], topic[:80], summary[:1200], lesson[:600], int(report_count or 0), now),
        )


def list_knowledge_entries(limit: int = 24) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM knowledge_base ORDER BY report_count DESC, updated_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def get_knowledge_for_topic(topic: str) -> dict[str, Any] | None:
    t = (topic or "").strip().lower()
    if not t:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM knowledge_base WHERE LOWER(topic) LIKE ? ORDER BY report_count DESC LIMIT 1",
            (f"%{t}%",),
        ).fetchone()
    return dict(row) if row else None
