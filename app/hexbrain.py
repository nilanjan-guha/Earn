from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

from app.config import get_runtime_config

# Strictly allow-list read-only defensive / intelligence tools for authorized bug-bounty auditing
SAFE_MCP_TOOLS = {
    "hexbrain_list_classes",
    "hexbrain_search_reports",
    "hexbrain_get_testing_playbook",
    "hexbrain_get_program_history",
    "hexbrain_plan_tests",
    "hexbrain_find_cves",
}

TOPIC_MAP = [
    ("ssrf", "SSRF"),
    ("server-side request", "SSRF"),
    ("xss", "XSS"),
    ("cross-site scripting", "XSS"),
    ("sql injection", "SQL Injection"),
    ("sqli", "SQL Injection"),
    ("idor", "Access Control"),
    ("access control", "Access Control"),
    ("authorization", "Access Control"),
    ("permission", "Access Control"),
    ("broken auth", "Authentication"),
    ("oauth", "OAuth"),
    ("jwt", "Authentication"),
    ("signature", "Cryptographic Issues"),
    ("replay", "Cryptographic Issues"),
    ("escrow", "Business Logic"),
    ("swap", "Business Logic"),
    ("fee", "Business Logic"),
    ("rounding", "Business Logic"),
    ("precision", "Business Logic"),
    ("budget", "Resource Consumption"),
    ("compute", "Resource Consumption"),
    ("dos", "Resource Consumption"),
    ("rate limit", "Resource Consumption"),
    ("race", "Race Conditions"),
    ("double spend", "Race Conditions"),
    ("csrf", "CSRF"),
    ("graphql", "GraphQL"),
    ("webhook", "SSRF"),
    ("rce", "Code Execution"),
    ("command injection", "Command Injection"),
    ("path traversal", "Path Traversal"),
    ("information disclosure", "Information Disclosure"),
    ("smart contract", "Business Logic"),
    ("solana", "Business Logic"),
]

# Core defensive learning curriculum synced read-only from HexBrain (no exploit payloads)
LEARNING_TOPICS = [
    "SSRF",
    "Access Control",
    "Authentication",
    "XSS",
    "SQL Injection",
    "CSRF",
    "Information Disclosure",
    "OAuth",
    "GraphQL",
    "Path Traversal",
    "Command Injection",
    "Code Execution",
]

_cache: dict[str, tuple[float, Any]] = {}
CACHE_TTL_SEC = 600.0


def _cache_get(key: str) -> Any | None:
    hit = _cache.get(key)
    if hit and (time.time() - hit[0]) < CACHE_TTL_SEC:
        return hit[1]
    return None


def _cache_set(key: str, val: Any) -> Any:
    _cache[key] = (time.time(), val)
    return val


def is_hexbrain_configured() -> bool:
    return bool(get_runtime_config().get("hexbrain_api_key"))


async def call_hexbrain_rest(endpoint: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = get_runtime_config()
    key = cfg.get("hexbrain_api_key") or ""
    if not key:
        raise RuntimeError("HEXBRAIN_API_KEY is not configured in .env")
    clean_ep = endpoint.lstrip("/")
    if not re.fullmatch(r"[a-zA-Z0-9_/\-]+", clean_ep):
        raise ValueError("Invalid HexBrain endpoint")
    ck = f"rest:{clean_ep}:{json.dumps(params or {}, sort_keys=True)}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    url = f"{cfg['hexbrain_api_url']}/{clean_ep}"
    timeout = httpx.Timeout(connect=6.0, read=15.0, write=6.0, pool=6.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(
            url,
            params={k: v for k, v in (params or {}).items() if v not in (None, "")},
            headers={"Authorization": f"Bearer {key}", "User-Agent": "EarnAgent/1.0"},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"HexBrain REST HTTP {resp.status_code}: {resp.text[:180]}")
        return _cache_set(ck, resp.json())


async def call_hexbrain_mcp(tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
    if tool_name not in SAFE_MCP_TOOLS:
        raise ValueError(f"Tool '{tool_name}' is not in the safe read-only HexBrain allow-list.")
    cfg = get_runtime_config()
    key = cfg.get("hexbrain_api_key") or ""
    if not key:
        raise RuntimeError("HEXBRAIN_API_KEY is not configured in .env")
    ck = f"mcp:{tool_name}:{json.dumps(arguments or {}, sort_keys=True)}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    timeout = httpx.Timeout(connect=6.0, read=15.0, write=6.0, pool=6.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            cfg["hexbrain_mcp_url"],
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "User-Agent": "EarnAgent/1.0",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments or {}},
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"HexBrain MCP HTTP {resp.status_code}: {resp.text[:180]}")
        data = resp.json()
        if data.get("error"):
            raise RuntimeError(f"HexBrain MCP error: {str(data['error'])[:180]}")
        result = data.get("result") or {}
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and content[0].get("text"):
            txt = content[0]["text"]
            try:
                parsed = json.loads(txt)
            except Exception:
                parsed = {"text": txt}
            return _cache_set(ck, parsed)
        return _cache_set(ck, result)


async def get_vulnerability_classes() -> Any:
    return await call_hexbrain_mcp("hexbrain_list_classes", {})


async def get_testing_playbook(topic: str) -> dict[str, Any]:
    return await call_hexbrain_rest("get_testing_playbook", {"topic": topic.strip()})


async def get_program_history(program: str) -> Any:
    return await call_hexbrain_mcp("hexbrain_get_program_history", {"program": program.strip()})


async def plan_authorized_tests(feature_desc: str) -> Any:
    return await call_hexbrain_mcp("hexbrain_plan_tests", {"feature": feature_desc[:500]})


async def search_disclosed_reports(
    query: str = "", topic: str = "", program: str = "", min_severity: str = ""
) -> Any:
    args: dict[str, Any] = {}
    if query:
        args["query"] = query[:160]
    if topic:
        args["topic"] = topic[:80]
    if program:
        args["program"] = program[:80]
    if min_severity in {"low", "medium", "high", "critical"}:
        args["min_severity"] = min_severity
    return await call_hexbrain_mcp("hexbrain_search_reports", args)


async def find_cves(technologies: str | list[str]) -> Any:
    if isinstance(technologies, str):
        tech_list = [t.strip()[:60] for t in re.split(r"[,;\s]+", technologies) if t.strip()][:6]
    else:
        tech_list = [str(t).strip()[:60] for t in technologies if str(t).strip()][:6]
    if not tech_list:
        return {"text": "No technologies provided."}
    return await call_hexbrain_mcp("hexbrain_find_cves", {"technologies": tech_list})


def extract_repo_tech_tokens(snippets: str) -> list[str]:
    """Extract common package/framework hints from repo snippets for defensive CVE lookups."""
    low = (snippets or "").lower()
    known = [
        "express", "next", "nextjs", "react", "fastapi", "django", "flask", "axios",
        "lodash", "jsonwebtoken", "postgres", "redis", "nginx", "graphql", "apollo",
        "anchor", "solana", "ethers", "web3", "openai", "langchain",
    ]
    found = [t for t in known if re.search(rf"\b{re.escape(t)}\b", low)]
    return found[:4]


def infer_hexbrain_topic(title: str, description: str) -> str:
    blob = f"{title} {description[:800]}".lower()
    for kw, topic in TOPIC_MAP:
        if kw in blob:
            return topic
    return "Access Control"


async def sync_hexbrain_knowledge(limit: int = 2) -> dict[str, int]:
    """
    Continuously distill read-only defensive lessons from HexBrain's 15,316 disclosed reports
    into local SQLite knowledge_base so EVERY future agent improves automatically (0 LLM cost).
    """
    from app.db import list_knowledge_entries, log_event, upsert_knowledge_entry

    if not is_hexbrain_configured():
        return {"synced": 0, "total_learned": 0}
    existing = {e["id"]: e for e in list_knowledge_entries(limit=50)}
    missing = [t for t in LEARNING_TOPICS if f"hexbrain:{t.lower().replace(' ', '_')}" not in existing]
    targets = missing[:limit] if missing else LEARNING_TOPICS[:limit]
    synced = 0
    for topic in targets:
        try:
            pb = await get_testing_playbook(topic)
            if not isinstance(pb, dict) or not pb.get("total_reports"):
                continue
            count = int(pb.get("total_reports") or 0)
            chained = [
                f"{x.get('vuln_class')} ({x.get('reports_mentioning_both')})"
                for x in (pb.get("often_chained_with") or [])[:4]
                if isinstance(x, dict) and x.get("vuln_class")
            ]
            ex_titles = [
                str(e.get("title") or "")[:95]
                for e in (pb.get("examples") or [])[:3]
                if isinstance(e, dict) and e.get("title")
            ]
            summary = f"{pb.get('topic', topic)}: {count} disclosed reports." + (
                f" Commonly chained with: {', '.join(chained)}." if chained else ""
            )
            lesson = (
                "Validate inputs/auth & add edge-case tests covering real disclosed patterns: " + " | ".join(ex_titles)
                if ex_titles
                else f"Enforce strict defense-in-depth checks for {topic}."
            )
            eid = f"hexbrain:{topic.lower().replace(' ', '_')}"
            upsert_knowledge_entry(eid, "hexbrain", str(pb.get("topic") or topic), summary, lesson, count)
            synced += 1
        except Exception:
            continue
    total_now = len(list_knowledge_entries(limit=50))
    if synced:
        log_event(
            f"HexBrain Knowledge Sync learned {synced} defensive playbook(s) ({total_now}/{len(LEARNING_TOPICS)} core classes cached).",
            level="info",
            source="hexbrain",
        )
    return {"synced": synced, "total_learned": total_now}


async def build_hexbrain_context_for_bounty(bounty: dict[str, Any], repo_snippets: str = "") -> str:
    """
    Fetch concise read-only defensive intel from HexBrain AI + local distilled knowledge_base
    (testing playbook, feature risk checklist, similar disclosed high-severity reports, dependency CVEs).
    """
    from app.db import get_knowledge_for_topic

    title = str(bounty.get("title") or "")
    desc = str(bounty.get("description") or "")
    topic = infer_hexbrain_topic(title, desc)
    bits: list[str] = []

    # 0. Fast zero-latency local distilled knowledge_base lesson first
    cached_kb = get_knowledge_for_topic(topic)
    if cached_kb:
        bits.append(f"Cached Lesson [{cached_kb['topic']}]: {cached_kb['summary']} {cached_kb['lesson']}")

    if not is_hexbrain_configured():
        return "\n".join(bits)[:2400]

    # 1. Live playbook summary if not already cached
    if not cached_kb:
        try:
            pb = await get_testing_playbook(topic)
            if isinstance(pb, dict) and pb.get("total_reports"):
                chained = ", ".join(
                    f"{x.get('vuln_class')} ({x.get('reports_mentioning_both')})"
                    for x in (pb.get("often_chained_with") or [])[:4]
                    if isinstance(x, dict)
                )
                ex_titles = [
                    str(e.get("title") or "")[:90]
                    for e in (pb.get("examples") or [])[:4]
                    if isinstance(e, dict) and e.get("title")
                ]
                bits.append(
                    f"HexBrain Playbook [{pb.get('topic', topic)}]: {pb.get('total_reports', 0)} disclosed reports."
                    + (f" Often paired with: {chained}." if chained else "")
                    + (f" Reference cases: {' | '.join(ex_titles)}" if ex_titles else "")
                )
        except Exception:
            pass

    # 2. Feature-level defensive edge-case plan (fixed schema: feature=...)
    try:
        feat_desc = f"{title}. {desc[:220]}".strip()
        plan = await plan_authorized_tests(feat_desc)
        if isinstance(plan, dict) and plan.get("text"):
            txt = str(plan["text"]).strip()
            if "feature is required" not in txt.lower():
                bits.append(f"Defensive Edge-Case Checklist:\n{txt[:650]}")
    except Exception:
        pass

    # 3. Similar high-severity disclosed reports for crypto/DeFi/API tasks
    kw_blob = f"{title} {desc[:250]}".lower()
    search_q = next(
        (q for k, q in [
            ("compute", "resource consumption"),
            ("budget", "resource consumption"),
            ("smart contract", "smart contract"),
            ("solana", "wallet"),
            ("webhook", "webhook"),
            ("oauth", "oauth"),
            ("graphql", "graphql"),
            ("escrow", "race condition"),
        ] if k in kw_blob),
        "",
    )
    if search_q:
        try:
            rep = await search_disclosed_reports(query=search_q, min_severity="high")
            if isinstance(rep, dict) and rep.get("text"):
                bits.append(f"Similar Disclosed Issues:\n{str(rep['text'])[:500]}")
        except Exception:
            pass

    # 4. Dependency CVE check for cloned repos
    tech_tokens = extract_repo_tech_tokens(repo_snippets)
    if tech_tokens:
        try:
            cves = await find_cves(tech_tokens)
            if isinstance(cves, dict) and cves.get("text") and "no " not in str(cves["text"]).lower()[:20]:
                bits.append(f"Stack CVE Awareness ({', '.join(tech_tokens)}):\n{str(cves['text'])[:420]}")
        except Exception:
            pass

    # 5. Program history for HackerOne/Bugcrowd authorized scopes
    if bounty.get("source") == "bug_bounty":
        prog_name = re.sub(r"^(?:HackerOne|Bugcrowd|Immunefi Crypto)\s+Bug\s+Bounty:\s*", "", title, flags=re.IGNORECASE)
        prog_name = re.sub(r"\s*\(\d+\s+targets?\)\s*$", "", prog_name).strip()
        if prog_name:
            try:
                hist = await get_program_history(prog_name)
                if isinstance(hist, dict) and hist.get("total_reports"):
                    bits.append(f"Program History [{prog_name}]: {str(hist)[:600]}")
            except Exception:
                pass

    return "\n".join(bits)[:2600]
