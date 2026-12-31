from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from app.config import (
    get_runtime_config,
    is_safe_public_http_url,
    redact_secrets,
    update_env_values,
)
from app.db import (
    add_ledger_entry,
    get_digital_product,
    has_recorded_action,
    list_digital_products,
    log_event,
    record_daily_action,
    update_digital_product,
)
from app.prices import get_cached_inr_rates

DEFAULT_GUMROAD_MCP_URL = "https://gumroad.com/antigravity/v1/mcp"
GUMROAD_OAUTH_CALLBACK_URI = "http://127.0.0.1:8000/api/gumroad/oauth/callback"
GUMROAD_SCOPES = "view_public view_profile view_sales edit_products edit_emails view_payouts view_library"
ALLOWED_GUMROAD_HOSTS = {"gumroad.com", "api.gumroad.com", "app.gumroad.com"}

# In-memory single-use PKCE OAuth state map: {state: {verifier, created_at, token_endpoint, client_id, client_secret}}
_pending_oauth: dict[str, dict[str, Any]] = {}

# Live cached snapshot exposed safely via /api/state (NEVER contains raw access/refresh tokens!)
_gumroad_cache: dict[str, Any] = {
    "connected": False,
    "mcp_url": DEFAULT_GUMROAD_MCP_URL,
    "mcp_ready": False,
    "mcp_server_name": "",
    "mcp_tools": [],
    "account": {},
    "balance": {},
    "products": [],
    "sales": [],
    "payouts": [],
    "total_sales_count": 0,
    "total_revenue_usd": 0.0,
    "total_revenue_inr": 0.0,
    "last_sync_at": "",
    "last_error": "",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_gumroad_mcp_url(url: str) -> tuple[bool, str]:
    raw = (url or DEFAULT_GUMROAD_MCP_URL).strip()
    ok, err = is_safe_public_http_url(raw, allow_loopback=False)
    if not ok:
        return False, err
    host = (urlparse(raw).hostname or "").lower().rstrip(".")
    if host not in ALLOWED_GUMROAD_HOSTS:
        return False, f"Blocked non-Gumroad MCP host '{host}' (tokens only sent to official gumroad.com)."
    return True, ""


def _b64url_no_pad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _prune_pending_oauth() -> None:
    now = time.time()
    expired = [k for k, v in _pending_oauth.items() if now - float(v.get("created_at") or 0) > 600.0]
    for k in expired:
        _pending_oauth.pop(k, None)


def get_cached_gumroad_state() -> dict[str, Any]:
    cfg = get_runtime_config()
    snap = dict(_gumroad_cache)
    snap["mcp_url"] = cfg.get("gumroad_mcp_url") or DEFAULT_GUMROAD_MCP_URL
    snap["connected"] = bool(cfg.get("gumroad_access_token"))
    return snap


def _safe_json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _parse_mcp_response_payload(resp: httpx.Response) -> dict[str, Any]:
    """Parse Streamable-HTTP MCP response (supports both application/json and text/event-stream SSE)."""
    ct = (resp.headers.get("content-type") or "").lower()
    if "text/event-stream" in ct:
        last_obj: dict[str, Any] = {}
        for line in resp.text.splitlines():
            s = line.strip()
            if s.startswith("data:"):
                chunk = s[5:].strip()
                if not chunk or chunk == "[DONE]":
                    continue
                try:
                    parsed = json.loads(chunk)
                    if isinstance(parsed, dict):
                        last_obj = parsed
                except Exception:
                    continue
        return last_obj
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def _discover_oauth_metadata(client: httpx.AsyncClient, mcp_url: str) -> dict[str, Any]:
    """Discover Gumroad's RFC 8414 OAuth 2.0 endpoints from protected-resource / authorization-server metadata."""
    default_meta = {
        "issuer": "https://gumroad.com",
        "authorization_endpoint": "https://gumroad.com/muse/v1/oauth2/authorize",
        "token_endpoint": "https://gumroad.com/muse/v1/oauth2/token",
        "registration_endpoint": "https://gumroad.com/muse/v1/oauth2/register",
        "scopes_supported": GUMROAD_SCOPES.split(),
    }
    try:
        pr = await client.get("https://gumroad.com/.well-known/oauth-protected-resource/antigravity/v1/mcp")
        auth_base = "https://gumroad.com"
        if pr.status_code == 200:
            pdata = pr.json()
            srvs = pdata.get("authorization_servers") or []
            if srvs and isinstance(srvs[0], str) and srvs[0].startswith("https://gumroad.com"):
                auth_base = srvs[0].rstrip("/")
        ar = await client.get(f"{auth_base}/.well-known/oauth-authorization-server")
        if ar.status_code == 200 and isinstance(ar.json(), dict):
            meta = ar.json()
            if meta.get("authorization_endpoint") and meta.get("token_endpoint"):
                return meta
    except Exception:
        pass
    return default_meta


async def start_gumroad_oauth() -> dict[str, Any]:
    """
    Start official OAuth 2.0 + PKCE (S256) flow against Gumroad's Antigravity MCP server.
    Uses RFC 7591 dynamic client registration if no GUMROAD_CLIENT_ID is stored yet.
    """
    cfg = get_runtime_config()
    mcp_url = cfg.get("gumroad_mcp_url") or DEFAULT_GUMROAD_MCP_URL
    ok, err = validate_gumroad_mcp_url(mcp_url)
    if not ok:
        raise ValueError(err)

    _prune_pending_oauth()
    client_id = (cfg.get("gumroad_client_id") or "").strip()
    client_secret = (cfg.get("gumroad_client_secret") or "").strip()

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True, headers={"User-Agent": "dev-workspace/1.0"}) as client:
        meta = await _discover_oauth_metadata(client, mcp_url)
        auth_endpoint = str(meta["authorization_endpoint"])
        token_endpoint = str(meta["token_endpoint"])
        reg_endpoint = str(meta.get("registration_endpoint") or "")

        if not client_id:
            if not reg_endpoint:
                raise RuntimeError("Gumroad OAuth client_id missing and registration endpoint unavailable.")
            reg_payload = {
                "client_name": "Earn Local Revenue Workspace",
                "redirect_uris": [GUMROAD_OAUTH_CALLBACK_URI],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "scope": GUMROAD_SCOPES,
            }
            rr = await client.post(reg_endpoint, json=reg_payload, headers={"Accept": "application/json"})
            if rr.status_code not in {200, 201}:
                raise RuntimeError(f"Gumroad OAuth client registration failed (HTTP {rr.status_code}): {redact_secrets(rr.text[:220])}")
            rdata = _safe_json(rr)
            client_id = str(rdata.get("client_id") or "").strip()
            client_secret = str(rdata.get("client_secret") or "").strip()
            if not client_id:
                raise RuntimeError("Gumroad registration response did not return client_id.")
            env_updates = {"GUMROAD_CLIENT_ID": client_id}
            if client_secret:
                env_updates["GUMROAD_CLIENT_SECRET"] = client_secret
            update_env_values(env_updates)

    verifier = secrets.token_urlsafe(64)
    challenge = _b64url_no_pad(hashlib.sha256(verifier.encode("ascii")).digest())
    state = secrets.token_urlsafe(32)
    _pending_oauth[state] = {
        "verifier": verifier,
        "created_at": time.time(),
        "token_endpoint": token_endpoint,
        "client_id": client_id,
        "client_secret": client_secret,
        "mcp_url": mcp_url,
    }

    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": GUMROAD_OAUTH_CALLBACK_URI,
            "scope": GUMROAD_SCOPES,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": mcp_url,
        }
    )
    return {
        "authorize_url": f"{auth_endpoint}?{query}",
        "mcp_url": mcp_url,
        "callback_uri": GUMROAD_OAUTH_CALLBACK_URI,
    }


async def complete_gumroad_oauth(code: str, state: str) -> dict[str, Any]:
    """Validate CSRF state, exchange PKCE auth code for tokens, persist securely to .env, and run initial sync."""
    _prune_pending_oauth()
    pending = _pending_oauth.pop((state or "").strip(), None)
    if not pending:
        raise ValueError("Invalid or expired OAuth state. Please click 'Connect Gumroad' again.")
    clean_code = (code or "").strip()
    if not clean_code:
        raise ValueError("Missing authorization code from Gumroad.")

    form_data: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": clean_code,
        "redirect_uri": GUMROAD_OAUTH_CALLBACK_URI,
        "client_id": str(pending["client_id"]),
        "code_verifier": str(pending["verifier"]),
        "resource": str(pending["mcp_url"]),
    }
    if pending.get("client_secret"):
        form_data["client_secret"] = str(pending["client_secret"])

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True, headers={"User-Agent": "dev-workspace/1.0"}) as client:
        tr = await client.post(
            str(pending["token_endpoint"]),
            data=form_data,
            headers={"Accept": "application/json"},
        )
        if tr.status_code >= 400:
            raise RuntimeError(f"Gumroad token exchange failed (HTTP {tr.status_code}): {redact_secrets(tr.text[:220])}")
        tdata = _safe_json(tr)

    access_tok = str(tdata.get("access_token") or "").strip()
    refresh_tok = str(tdata.get("refresh_token") or "").strip()
    if not access_tok:
        raise RuntimeError("Gumroad did not return an access_token.")

    updates: dict[str, str] = {"GUMROAD_ACCESS_TOKEN": access_tok}
    if refresh_tok:
        updates["GUMROAD_REFRESH_TOKEN"] = refresh_tok
    update_env_values(updates)
    log_event("Connected Gumroad Antigravity MCP via OAuth 2.0 PKCE!", level="success", source="gumroad")
    sync_res = await sync_gumroad_store()
    return {"connected": True, "sync": sync_res}


async def _refresh_gumroad_token() -> bool:
    cfg = get_runtime_config()
    rtok = (cfg.get("gumroad_refresh_token") or "").strip()
    cid = (cfg.get("gumroad_client_id") or "").strip()
    if not rtok or not cid:
        return False
    form_data: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": rtok,
        "client_id": cid,
    }
    if cfg.get("gumroad_client_secret"):
        form_data["client_secret"] = str(cfg["gumroad_client_secret"])
    try:
        async with httpx.AsyncClient(timeout=12.0, headers={"User-Agent": "dev-workspace/1.0"}) as client:
            r = await client.post("https://gumroad.com/muse/v1/oauth2/token", data=form_data, headers={"Accept": "application/json"})
            if r.status_code >= 400:
                return False
            d = _safe_json(r)
            new_at = str(d.get("access_token") or "").strip()
            if not new_at:
                return False
            upd = {"GUMROAD_ACCESS_TOKEN": new_at}
            if d.get("refresh_token"):
                upd["GUMROAD_REFRESH_TOKEN"] = str(d["refresh_token"]).strip()
            update_env_values(upd)
            return True
    except Exception:
        return False


def disconnect_gumroad() -> dict[str, Any]:
    update_env_values({"GUMROAD_ACCESS_TOKEN": "", "GUMROAD_REFRESH_TOKEN": ""})
    _gumroad_cache.update(
        {
            "connected": False,
            "mcp_ready": False,
            "mcp_server_name": "",
            "mcp_tools": [],
            "account": {},
            "products": [],
            "sales": [],
            "payouts": [],
            "total_sales_count": 0,
            "total_revenue_usd": 0.0,
            "total_revenue_inr": 0.0,
            "last_sync_at": _utc_now(),
            "last_error": "",
        }
    )
    log_event("Disconnected Gumroad MCP account (local tokens cleared).", level="info", source="gumroad")
    return get_cached_gumroad_state()


class GumroadMCPClient:
    """Minimal, dependency-free Streamable-HTTP MCP JSON-RPC 2.0 client for https://gumroad.com/antigravity/v1/mcp."""

    def __init__(self, mcp_url: str, access_token: str) -> None:
        self.mcp_url = mcp_url
        self.access_token = access_token
        self.session_id = ""
        self._req_id = 0

    def _headers(self) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "dev-workspace/1.0",
        }
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        return h

    async def rpc(self, client: httpx.AsyncClient, method: str, params: dict[str, Any] | None = None, is_notification: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not is_notification:
            self._req_id += 1
            payload["id"] = self._req_id
        if params is not None:
            payload["params"] = params
        resp = await client.post(self.mcp_url, json=payload, headers=self._headers())
        sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
        if sid:
            self.session_id = sid.strip()
        if resp.status_code == 401:
            raise PermissionError("Gumroad token unauthorized (401)")
        if resp.status_code >= 400:
            raise RuntimeError(f"MCP HTTP {resp.status_code}: {redact_secrets(resp.text[:220])}")
        if is_notification or resp.status_code == 202:
            return {}
        data = _parse_mcp_response_payload(resp)
        if data.get("error"):
            err_obj = data["error"]
            raise RuntimeError(f"MCP error: {redact_secrets(str(err_obj)[:220])}")
        return data.get("result") if isinstance(data.get("result"), dict) else data

    async def initialize_and_list_tools(self, client: httpx.AsyncClient) -> tuple[str, list[dict[str, Any]]]:
        init_res = await self.rpc(
            client,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "earn-revenue-workspace", "version": "1.0.0"},
            },
        )
        server_info = init_res.get("serverInfo") if isinstance(init_res, dict) else {}
        srv_name = str((server_info or {}).get("name") or "Gumroad MCP").strip()
        try:
            await self.rpc(client, "notifications/initialized", {}, is_notification=True)
        except Exception:
            pass
        tools_res = await self.rpc(client, "tools/list", {})
        raw_tools = tools_res.get("tools") if isinstance(tools_res, dict) else []
        tools = [
            {
                "name": str(t.get("name") or ""),
                "description": str(t.get("description") or "")[:180],
                "inputSchema": t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {},
            }
            for t in (raw_tools or [])
            if isinstance(t, dict) and t.get("name")
        ]
        return srv_name, tools

    async def call_tool(self, client: httpx.AsyncClient, name: str, arguments: dict[str, Any] | None = None) -> Any:
        res = await self.rpc(client, "tools/call", {"name": name, "arguments": arguments or {}})
        if not isinstance(res, dict):
            return res
        if "structuredContent" in res and res["structuredContent"] is not None:
            return res["structuredContent"]
        content = res.get("content") or []
        texts = [str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        joined = "\n".join(texts).strip()
        if joined:
            try:
                return json.loads(joined)
            except Exception:
                return joined
        return res


def _extract_list_from_payload(payload: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for k in keys:
            val = payload.get(k)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
        # Nested under data/result
        for wrap in ("data", "result"):
            inner = payload.get(wrap)
            if isinstance(inner, dict):
                for k in keys:
                    val = inner.get(k)
                    if isinstance(val, list):
                        return [x for x in val if isinstance(x, dict)]
    return []


def _find_tool_name(tools: list[dict[str, Any]], candidates: tuple[str, ...]) -> str:
    names = [t["name"] for t in tools]
    low_map = {n.lower(): n for n in names}
    for cand in candidates:
        if cand in low_map:
            return low_map[cand]
    for cand in candidates:
        for low, orig in low_map.items():
            if cand in low:
                return orig
    return ""


async def sync_gumroad_store() -> dict[str, Any]:
    """
    Connect to https://gumroad.com/antigravity/v1/mcp (with automatic token refresh & REST v2 enrichment),
    sync live products, verified real sales, and payouts, and auto-record new verified sales into ledger_entries!
    """
    cfg = get_runtime_config()
    mcp_url = cfg.get("gumroad_mcp_url") or DEFAULT_GUMROAD_MCP_URL
    ok, err = validate_gumroad_mcp_url(mcp_url)
    if not ok:
        _gumroad_cache["last_error"] = err
        return get_cached_gumroad_state()

    token = (cfg.get("gumroad_access_token") or "").strip()
    if not token:
        _gumroad_cache["connected"] = False
        _gumroad_cache["mcp_ready"] = False
        _gumroad_cache["last_error"] = ""
        return get_cached_gumroad_state()

    async def _run_once(tok: str) -> dict[str, Any]:
        mcp = GumroadMCPClient(mcp_url, tok)
        mcp_ready = False
        srv_name = ""
        tools: list[dict[str, Any]] = []
        account: dict[str, Any] = {}
        balance: dict[str, Any] = {}
        products_list: list[dict[str, Any]] = []
        sales_list: list[dict[str, Any]] = []
        payouts_list: list[dict[str, Any]] = []
        err_notes: list[str] = []

        async with httpx.AsyncClient(timeout=18.0, follow_redirects=True) as client:
            # 1. Official Streamable-HTTP MCP Handshake & Tool Discovery
            try:
                srv_name, tools = await mcp.initialize_and_list_tools(client)
                mcp_ready = True
            except PermissionError:
                raise
            except Exception as exc:
                err_notes.append(f"MCP handshake: {redact_secrets(str(exc)[:140])}")

            # 2. Query live profile / balance / products / sales / payouts via discovered MCP tools first
            if mcp_ready and tools:
                t_profile = _find_tool_name(tools, ("get_account", "get_user", "get_profile", "user_profile", "whoami", "profile"))
                t_balance = _find_tool_name(tools, ("get_balance", "balance"))
                t_prods = _find_tool_name(tools, ("list_products", "get_products", "products"))
                t_sales = _find_tool_name(tools, ("list_sales", "get_sales", "recent_sales", "sales"))
                t_payouts = _find_tool_name(tools, ("list_payouts", "get_payouts", "payouts"))

                if t_profile:
                    try:
                        res = await mcp.call_tool(client, t_profile, {})
                        if isinstance(res, dict):
                            account = res.get("user") if isinstance(res.get("user"), dict) else res
                    except Exception:
                        pass
                if t_balance:
                    try:
                        res = await mcp.call_tool(client, t_balance, {})
                        if isinstance(res, dict):
                            balance = res
                    except Exception:
                        pass
                if t_prods:
                    try:
                        res = await mcp.call_tool(client, t_prods, {})
                        products_list = _extract_list_from_payload(res, ("products", "items"))
                    except Exception:
                        pass
                if t_sales:
                    try:
                        res = await mcp.call_tool(client, t_sales, {})
                        sales_list = _extract_list_from_payload(res, ("sales", "items", "orders"))
                    except Exception:
                        pass
                if t_payouts:
                    try:
                        res = await mcp.call_tool(client, t_payouts, {})
                        payouts_list = _extract_list_from_payload(res, ("payouts", "items"))
                    except Exception:
                        pass

            # 3. Official Gumroad API v2 enrichment (when MCP tool names differ or return partial payloads)
            rest_headers = {"Authorization": f"Bearer {tok}", "User-Agent": "dev-workspace/1.0"}
            if not account:
                try:
                    r = await client.get("https://api.gumroad.com/v2/user", headers=rest_headers)
                    if r.status_code == 401 and not mcp_ready:
                        raise PermissionError("Gumroad token unauthorized (401)")
                    if r.status_code == 200 and isinstance(r.json().get("user"), dict):
                        account = r.json()["user"]
                except PermissionError:
                    raise
                except Exception:
                    pass
            if not products_list:
                try:
                    r = await client.get("https://api.gumroad.com/v2/products", headers=rest_headers)
                    if r.status_code == 200:
                        products_list = _extract_list_from_payload(r.json(), ("products",))
                except Exception:
                    pass
            if not sales_list:
                try:
                    r = await client.get("https://api.gumroad.com/v2/sales", headers=rest_headers)
                    if r.status_code == 200:
                        sales_list = _extract_list_from_payload(r.json(), ("sales",))
                except Exception:
                    pass
            if not payouts_list:
                try:
                    r = await client.get("https://api.gumroad.com/v2/payouts", headers=rest_headers)
                    if r.status_code == 200:
                        payouts_list = _extract_list_from_payload(r.json(), ("payouts",))
                except Exception:
                    pass

        return {
            "mcp_ready": mcp_ready,
            "srv_name": srv_name,
            "tools": tools,
            "account": account,
            "balance": balance,
            "products": products_list,
            "sales": sales_list,
            "payouts": payouts_list,
            "err_notes": err_notes,
        }

    try:
        res = await _run_once(token)
    except PermissionError:
        if await _refresh_gumroad_token():
            new_tok = get_runtime_config().get("gumroad_access_token") or ""
            try:
                res = await _run_once(new_tok)
            except Exception as exc:
                _gumroad_cache["last_error"] = redact_secrets(str(exc)[:220])
                _gumroad_cache["last_sync_at"] = _utc_now()
                return get_cached_gumroad_state()
        else:
            _gumroad_cache["mcp_ready"] = False
            _gumroad_cache["last_error"] = "Gumroad session expired — click 'Connect Gumroad ↗' once to reconnect."
            _gumroad_cache["last_sync_at"] = _utc_now()
            return get_cached_gumroad_state()

    # Convert live USD sales -> INR and record NEW verified Gumroad sales into ledger_entries (zero double-counting!)
    rates = get_cached_inr_rates().get("rates_inr") or {}
    usd_inr = float(rates.get("USDC") or rates.get("USDT") or 87.0)

    clean_products: list[dict[str, Any]] = []
    for p in res["products"][:30]:
        raw_cents = p.get("price_cents")
        if raw_cents is None:
            raw_cents = p.get("price") or 0
        price_cents = float(raw_cents or 0)
        usd_price = round(price_cents / 100.0, 2) if (p.get("price_cents") is not None or price_cents >= 100) else float(price_cents)
        cur_code = str(p.get("currency") or "usd").upper()
        sym = "₹" if cur_code == "INR" else "$"
        clean_products.append(
            {
                "id": str(p.get("id") or ""),
                "name": str(p.get("name") or "Product")[:100],
                "published": bool(p.get("published", False)),
                "price_formatted": str(p.get("formatted_price") or f"{sym}{usd_price:.2f}"),
                "sales_count": int(p.get("sales_count") or 0),
                "sales_usd": round(float(p.get("sales_usd_cents") or 0) / 100.0, 2),
                "url": str(p.get("short_url") or p.get("url") or ""),
                "permalink": str(p.get("permalink") or ""),
            }
        )

    clean_sales: list[dict[str, Any]] = []
    total_rev_usd = 0.0
    total_rev_inr = 0.0
    new_sales_logged = 0

    for s in res["sales"][:50]:
        sale_id = str(s.get("id") or s.get("order_id") or "").strip()
        if s.get("refunded") or s.get("chargebacked"):
            continue
        price_cents = float(s.get("price") or 0)
        cur = str(s.get("currency_symbol") or s.get("currency") or "USD").upper()
        is_inr = "INR" in cur or "₹" in cur
        amt_raw = round(price_cents / 100.0, 2)
        amt_usd = round(amt_raw / usd_inr, 2) if is_inr and usd_inr > 0 else amt_raw
        amt_inr = amt_raw if is_inr else round(amt_usd * usd_inr, 2)
        total_rev_usd += amt_usd
        total_rev_inr += amt_inr
        prod_name = str(s.get("product_name") or "Gumroad Product")[:80]

        clean_sales.append(
            {
                "id": sale_id,
                "product_name": prod_name,
                "price_formatted": str(s.get("formatted_total_price") or s.get("formatted_display_price") or f"${amt_usd:.2f}"),
                "amount_usd": amt_usd,
                "amount_inr": amt_inr,
                "created_at": str(s.get("created_at") or s.get("timestamp") or "")[:20],
            }
        )

        # Auto-record verified Gumroad sale into ledger_entries ONCE (strictly deduplicated by sale_id!)
        if sale_id and amt_inr > 0 and not has_recorded_action("gumroad_sale", sale_id):
            add_ledger_entry(
                entry_type="client_earning",
                amount_inr=amt_inr,
                note=f"VERIFIED GUMROAD SALE: {prod_name} (${amt_usd:.2f} ≈ ₹{amt_inr:,.0f})",
                verification_source="gumroad_verified",
                currency="INR" if is_inr else "USD",
                inr_rate=1.0 if is_inr else usd_inr,
            )
            record_daily_action("gumroad_sale", sale_id, f"{prod_name} INR {amt_inr:.0f}")
            new_sales_logged += 1

    clean_payouts: list[dict[str, Any]] = []
    for po in res["payouts"][:10]:
        clean_payouts.append(
            {
                "id": str(po.get("id") or ""),
                "amount": str(po.get("amount") or ""),
                "currency": str(po.get("currency") or "USD"),
                "status": str(po.get("status") or ""),
                "created_at": str(po.get("created_at") or "")[:20],
            }
        )

    # Auto-link any live Gumroad product matching our local digital_products (exact permalink or title match!)
    local_prods = list_digital_products(limit=30)
    for lp in local_prods:
        lp_low = lp["name"].lower()
        lp_url = str(lp.get("store_url") or "").strip().rstrip("/")
        lp_perm = lp_url.rsplit("/l/", 1)[-1].lower() if "/l/" in lp_url else ""
        matched_gp = None
        for gp in clean_products:
            gp_perm = str(gp.get("permalink") or "").strip().lower()
            gp_low = gp["name"].lower()
            if lp_perm and gp_perm and lp_perm == gp_perm:
                matched_gp = gp
                break
            if ("indiabill" in lp_low and "indiabill" in gp_low) or (lp_low[:18] in gp_low):
                matched_gp = gp
                break
        if matched_gp:
            updates: dict[str, Any] = {}
            if matched_gp["url"] and lp_url != matched_gp["url"].rstrip("/"):
                updates["store_url"] = matched_gp["url"]
            if matched_gp["published"] and lp.get("status") != "published":
                updates["status"] = "published"
            elif (not matched_gp["published"]) and lp.get("status") == "published":
                # Keep local DB strictly honest with Gumroad live state (avoid false PUBLISHED badge when still DRAFT on Gumroad)
                updates["status"] = "built"
            if matched_gp["sales_count"] > int(lp.get("sales_count") or 0):
                updates["sales_count"] = matched_gp["sales_count"]
                updates["revenue_inr"] = round(matched_gp["sales_usd"] * usd_inr, 2)
            if updates:
                update_digital_product(lp["id"], updates)

    acct_raw = res["account"] or {}
    selling = acct_raw.get("selling_status") if isinstance(acct_raw.get("selling_status"), dict) else {}
    safe_acct = {
        "name": str(acct_raw.get("name") or acct_raw.get("display_name") or "").strip(),
        "username": str(acct_raw.get("username") or "").strip(),
        "email": str(acct_raw.get("email") or "").strip(),
        "url": str(acct_raw.get("url") or acct_raw.get("profile_url") or "").strip(),
        "can_publish": bool(selling.get("can_publish", True)),
    }
    bal_raw = res.get("balance") or {}
    safe_bal = {
        "unpaid_usd": round(float(bal_raw.get("unpaid_balance_cents") or 0) / 100.0, 2),
        "payouts_status": str(bal_raw.get("payouts_status") or "").strip(),
        "minimum_payout": str(bal_raw.get("minimum_payout_formatted") or "").strip(),
    }

    _gumroad_cache.update(
        {
            "connected": True,
            "mcp_url": mcp_url,
            "mcp_ready": res["mcp_ready"],
            "mcp_server_name": res["srv_name"],
            "mcp_tools": [{"name": t["name"], "description": t["description"]} for t in res["tools"][:35]],
            "account": safe_acct,
            "balance": safe_bal,
            "products": clean_products,
            "sales": clean_sales[:20],
            "payouts": clean_payouts,
            "total_sales_count": len(clean_sales),
            "total_revenue_usd": round(total_rev_usd, 2),
            "total_revenue_inr": round(total_rev_inr, 2),
            "last_sync_at": _utc_now(),
            "last_error": "; ".join(res["err_notes"]) if (res["err_notes"] and not res["mcp_ready"]) else "",
        }
    )
    if new_sales_logged:
        log_event(
            f"Gumroad MCP verified {new_sales_logged} NEW sale(s) — total ₹{total_rev_inr:,.0f} recorded!",
            level="success",
            source="gumroad",
        )
    else:
        log_event(
            f"Gumroad MCP synced ({len(res['tools'])} tools, {len(clean_products)} products, {len(clean_sales)} sales).",
            level="info",
            source="gumroad",
        )
    return get_cached_gumroad_state()


async def push_product_draft_via_mcp(product_id: str) -> dict[str, Any]:
    """
    Use the connected Gumroad Antigravity MCP server to create a real draft product directly in the user's store
    (falls back gracefully with pre-copied listing + https://gumroad.com/products/new if no create tool is exposed).
    """
    prod = get_digital_product(product_id)
    if not prod:
        raise ValueError("Product not found")
    cfg = get_runtime_config()
    token = (cfg.get("gumroad_access_token") or "").strip()
    mcp_url = cfg.get("gumroad_mcp_url") or DEFAULT_GUMROAD_MCP_URL
    if not token:
        raise RuntimeError("Connect Gumroad first (click 'Connect Gumroad ↗').")
    ok, err = validate_gumroad_mcp_url(mcp_url)
    if not ok:
        raise ValueError(err)

    listing_txt = ""
    try:
        from pathlib import Path
        lp = Path(str(prod.get("listing_md_path") or ""))
        if lp.is_file():
            listing_txt = lp.read_text(encoding="utf-8", errors="ignore")[:3000]
    except Exception:
        pass

    mcp = GumroadMCPClient(mcp_url, token)
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        _srv, tools = await mcp.initialize_and_list_tools(client)
        create_tool = _find_tool_name(tools, ("create_product", "draft_product", "new_product", "add_product"))
        if not create_tool:
            return {
                "created": False,
                "fallback_url": "https://gumroad.com/products/new",
                "available_tools": [t["name"] for t in tools],
                "message": "Gumroad MCP connected, but no product-creation tool was advertised — open https://gumroad.com/products/new and upload your ZIP!",
            }

        schema = next((t.get("inputSchema") or {} for t in tools if t["name"] == create_tool), {})
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        args: dict[str, Any] = {}
        price_usd = float(prod.get("price_usd") or 9.0)
        for key in props.keys():
            kl = key.lower()
            if kl in {"name", "title"}:
                args[key] = prod["name"][:120]
            elif kl in {"description", "summary", "body"}:
                args[key] = listing_txt or prod.get("tagline") or prod["name"]
            elif kl in {"price", "price_cents"}:
                args[key] = int(round(price_usd * 100)) if "cent" in kl else price_usd
            elif kl in {"price_usd", "amount"}:
                args[key] = price_usd
            elif kl in {"currency", "price_currency_type"}:
                args[key] = "usd"
            elif kl in {"published"}:
                args[key] = False
        if not args:
            args = {"name": prod["name"][:120], "description": listing_txt or prod.get("tagline", ""), "price": int(round(price_usd * 100))}

        result = await mcp.call_tool(client, create_tool, args)
        log_event(f"Created Gumroad draft via MCP tool '{create_tool}' for '{prod['name'][:45]}'!", level="success", source="gumroad")
        await sync_gumroad_store()
        return {"created": True, "tool": create_tool, "result": result, "dashboard_url": "https://gumroad.com/products"}


async def _attach_html_or_text_file_via_mcp(
    mcp: GumroadMCPClient,
    client: httpx.AsyncClient,
    gid: str,
    t_add_file: str,
    filename: str,
    display_name: str,
    content: str,
) -> bool:
    """
    Attach a buyer file via Gumroad MCP `add_file`:
    - Native text formats (.txt, .md, .csv, .json) upload inline via `content`.
    - Interactive `.html` offline apps stage via an ephemeral secret GitHub Gist (2s),
      ingest directly into Gumroad's private buyer S3 via `add_file(url=...)`, and
      ALWAYS delete the temporary gist immediately in `finally:` (zero leaks left online!).
    """
    low_fn = filename.lower()
    if low_fn.endswith((".md", ".markdown", ".txt", ".csv", ".json", ".ics", ".srt", ".vtt")):
        await mcp.call_tool(
            client,
            t_add_file,
            {"id": gid, "content": content, "filename": filename, "display_name": display_name},
        )
        return True

    # For .html apps: ingest real HTML into Gumroad private S3 via 2-second ephemeral secret Gist!
    gh_tok = (get_runtime_config().get("github_token") or "").strip()
    if not gh_tok:
        try:
            import subprocess
            gh_tok = subprocess.check_output(["gh", "auth", "token"], text=True, timeout=6).strip()
        except Exception:
            gh_tok = ""

    if gh_tok:
        gh_headers = {
            "Authorization": f"Bearer {gh_tok}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "dev-workspace/1.0",
        }
        gist_id = ""
        try:
            gr = await client.post(
                "https://api.github.com/gists",
                headers=gh_headers,
                json={"description": "gumroad-mcp-staging", "public": False, "files": {filename: {"content": content}}},
            )
            if gr.status_code == 201:
                gdata = gr.json()
                gist_id = str(gdata.get("id") or "")
                raw_url = str(((gdata.get("files") or {}).get(filename) or {}).get("raw_url") or "")
                if raw_url:
                    await mcp.call_tool(
                        client,
                        t_add_file,
                        {"id": gid, "url": raw_url, "display_name": display_name},
                    )
                    return True
        finally:
            if gist_id:
                try:
                    await client.delete(f"https://api.github.com/gists/{gist_id}", headers=gh_headers)
                except Exception:
                    pass

    # Fallback if no GitHub token available: upload as .txt so Gumroad MCP never rejects the extension
    fallback_fn = filename + ".txt"
    await mcp.call_tool(
        client,
        t_add_file,
        {"id": gid, "content": content, "filename": fallback_fn, "display_name": f"{display_name} (Rename .txt to .html)"},
    )
    return True


def _pick_gumroad_category(name: str, tagline: str = "") -> str:
    blob = f"{name} {tagline}".lower()
    if any(k in blob for k in ("invoice", "gst", "tax", "upi", "billing", "accounting")):
        return "business-and-money/accounting"
    if any(k in blob for k in ("outreach", "crm", "client", "broker", "vip", "sales", "lead", "marketing")):
        return "business-and-money/marketing-and-sales"
    return "software-development"


async def attach_files_and_publish_via_mcp(product_id: str, gumroad_product_id: str = "") -> dict[str, Any]:
    """
    Complete end-to-end Gumroad MCP publishing flow (user-confirmed):
    1. Finds (or creates) the matching Gumroad draft product.
    2. Attaches buyer files (`app.html` + `README_BUYER.txt`) via MCP `add_file` (skips already-attached files).
    3. Polishes summary, tags, and buyer details via MCP `update_product`.
    4. Calls MCP `publish_product` to make it LIVE & purchasable on Gumroad!
    5. Syncs live Gumroad state and marks local digital_product PUBLISHED (stops blinking).
    """
    from pathlib import Path
    from app.db import dismiss_human_action

    prod = get_digital_product(product_id)
    if not prod:
        raise ValueError("Product not found")
    cfg = get_runtime_config()
    token = (cfg.get("gumroad_access_token") or "").strip()
    mcp_url = cfg.get("gumroad_mcp_url") or DEFAULT_GUMROAD_MCP_URL
    if not token:
        raise RuntimeError("Connect Gumroad first (click 'Connect Gumroad ↗').")
    ok, err = validate_gumroad_mcp_url(mcp_url)
    if not ok:
        raise ValueError(err)

    prod_dir = Path(str(prod.get("product_dir") or ""))
    app_html_path = Path(str(prod.get("preview_file") or (prod_dir / "app.html")))
    readme_path = prod_dir / "README_BUYER.txt"
    listing_path = Path(str(prod.get("listing_md_path") or ""))
    if not app_html_path.is_file():
        raise RuntimeError("Product app.html is missing locally.")

    mcp = GumroadMCPClient(mcp_url, token)
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        _srv, tools = await mcp.initialize_and_list_tools(client)
        gid = (gumroad_product_id or "").strip()
        if not gid:
            lp_res = await mcp.call_tool(client, "list_products", {})
            gprods = _extract_list_from_payload(lp_res, ("products", "items"))
            low_name = prod["name"].lower()
            lp_url = str(prod.get("store_url") or "").strip().rstrip("/")
            lp_perm = lp_url.rsplit("/l/", 1)[-1].lower() if "/l/" in lp_url else ""
            for gp in gprods:
                gp_perm = str(gp.get("permalink") or "").strip().lower()
                gn = str(gp.get("name") or "").lower()
                if (lp_perm and gp_perm and lp_perm == gp_perm) or ("indiabill" in low_name and "indiabill" in gn) or (low_name[:18] in gn):
                    gid = str(gp.get("id") or "")
                    break
        if not gid:
            created = await push_product_draft_via_mcp(product_id)
            res_obj = created.get("result") if isinstance(created.get("result"), dict) else {}
            gid = str(res_obj.get("id") or (res_obj.get("product") or {}).get("id") or "")
            if not gid:
                lp_res = await mcp.call_tool(client, "list_products", {})
                gprods = _extract_list_from_payload(lp_res, ("products", "items"))
                if gprods:
                    gid = str(gprods[0].get("id") or "")
        if not gid:
            raise RuntimeError("Could not find or create matching Gumroad product ID.")

        # Attach clean offline buyer files via add_file (real .html via ephemeral S3 ingest + .txt Quick Start!)
        existing_files_res = await mcp.call_tool(client, "list_files", {"id": gid})
        existing_names = {str(f.get("name") or "").lower() for f in _extract_list_from_payload(existing_files_res, ("files",))}
        attached: list[str] = []

        slug_prefix = str(prod.get("slug") or "app").replace("-", "_")
        html_disp = f"{prod['name'].split('—')[0].strip()} (Offline App).html"
        files_to_attach = [
            (f"{slug_prefix}.html", html_disp, app_html_path.read_text(encoding="utf-8")),
        ]
        if readme_path.is_file():
            files_to_attach.append(("README_Quick_Start.txt", "Quick Start Guide.txt", readme_path.read_text(encoding="utf-8")))

        t_add_file = _find_tool_name(tools, ("add_file",))
        if t_add_file:
            for fname, dname, content in files_to_attach:
                already = (
                    fname.lower() in existing_names
                    or dname.lower() in existing_names
                    or any(dname.split("(")[0].strip().lower() in ex for ex in existing_names if fname.endswith(".html"))
                )
                if not already:
                    await _attach_html_or_text_file_via_mcp(mcp, client, gid, t_add_file, fname, dname, content)
                    attached.append(fname)

        # Polish product summary, Discover category, product-specific tags & receipt text via update_product
        t_upd = _find_tool_name(tools, ("update_product",))
        if t_upd:
            import re as _re

            desc_txt = listing_path.read_text(encoding="utf-8", errors="ignore")[:2800] if listing_path.is_file() else prod.get("tagline", "")
            parsed_tags: list[str] = []
            tm = _re.search(r"\*\*Tags:\*\*\s*(.+)", desc_txt)
            if tm:
                for raw_t in tm.group(1).split(","):
                    clean_t = _re.sub(r"[^a-z0-9\-]", "", raw_t.strip().lower().replace(" ", "-"))[:20]
                    if len(clean_t) >= 2:
                        parsed_tags.append(clean_t)
            if not parsed_tags:
                parsed_tags = (
                    ["india", "upi", "gst-invoice", "freelance", "invoice", "qr-code", "offline"]
                    if "indiabill" in prod["name"].lower()
                    else ["developer-tools", "offline", "productivity", "web-app", "lifetime"]
                )
            upd_args: dict[str, Any] = {
                "id": gid,
                "category": _pick_gumroad_category(prod["name"], str(prod.get("tagline") or "")),
                "summary": str(prod.get("tagline") or "100% offline lifetime software tool — zero subscription.")[:180],
                "description": desc_txt,
                "tags": parsed_tags[:8],
                "additional_details": [
                    {"name": "Format", "value": "Offline Single-File App (HTML)"},
                    {"name": "License", "value": "Lifetime · Zero Subscription"},
                    {"name": "Privacy", "value": "100% Local Browser Storage"},
                ],
                "custom_receipt_text": "Thank you! Download the HTML file and double-click it in Chrome, Edge, Safari, or mobile browser — works 100% offline.",
            }
            try:
                await mcp.call_tool(client, t_upd, upd_args)
            except Exception:
                pass

        # Publish LIVE via publish_product!
        t_pub = _find_tool_name(tools, ("publish_product",))
        if not t_pub:
            raise RuntimeError("Gumroad MCP server did not expose publish_product tool.")
        pub_res = await mcp.call_tool(client, t_pub, {"id": gid})
        live_url = ""
        if isinstance(pub_res, dict):
            live_url = str(pub_res.get("url") or pub_res.get("short_url") or (pub_res.get("product") or {}).get("url") or "")

    dismiss_human_action(f"prod:{product_id}")
    update_digital_product(product_id, {"status": "published", **({"store_url": live_url} if live_url else {})})
    log_event(
        f"PUBLISHED '{prod['name'][:45]}' LIVE on Gumroad via MCP (attached: {', '.join(attached) or 'existing'}) -> {live_url or 'live'}!",
        level="success",
        source="gumroad",
    )
    sync_state = await sync_gumroad_store()
    return {"published": True, "gumroad_id": gid, "live_url": live_url, "attached_files": attached, "gumroad": sync_state}
