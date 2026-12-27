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
    ("broken auth", "Authentication"),
    ("oauth", "OAuth"),
    ("csrf", "CSRF"),
    ("graphql", "GraphQL"),
    ("rce", "Code Execution"),
    ("command injection", "Command Injection"),
    ("path traversal", "Path Traversal"),
    ("information disclosure", "Information Disclosure"),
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
    return await call_hexbrain_mcp("hexbrain_plan_tests", {"description": feature_desc[:500]})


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


async def find_cves(technology: str) -> Any:
    return await call_hexbrain_mcp("hexbrain_find_cves", {"technology": technology.strip()[:120]})


def infer_hexbrain_topic(title: str, description: str) -> str:
    blob = f"{title} {description[:800]}".lower()
    for kw, topic in TOPIC_MAP:
        if kw in blob:
            return topic
    return "Access Control"


async def build_hexbrain_context_for_bounty(bounty: dict[str, Any]) -> str:
    """
    Fetch concise defensive/reference intel from HexBrain AI for authorized bug-bounty
    and security-audit bounties only (program history + playbook summary).
    """
    if not is_hexbrain_configured():
        return ""
    title = str(bounty.get("title") or "")
    desc = str(bounty.get("description") or "")
    topic = infer_hexbrain_topic(title, desc)
    bits: list[str] = []

    # 1. Testing playbook summary (read-only REST)
    try:
        pb = await get_testing_playbook(topic)
        if isinstance(pb, dict):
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

    # 2. Program history for HackerOne/Bugcrowd authorized scopes
    if bounty.get("source") == "bug_bounty":
        prog_name = re.sub(r"^(?:HackerOne|Bugcrowd|Immunefi Crypto)\s+Bug\s+Bounty:\s*", "", title, flags=re.IGNORECASE)
        prog_name = re.sub(r"\s*\(\d+\s+targets?\)\s*$", "", prog_name).strip()
        if prog_name:
            try:
                hist = await get_program_history(prog_name)
                if isinstance(hist, dict) and hist.get("total_reports"):
                    bits.append(f"Program History [{prog_name}]: {str(hist)[:700]}")
            except Exception:
                pass

    return "\n".join(bits)[:2000]
