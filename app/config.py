from __future__ import annotations

import ipaddress
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import dotenv_values, load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"
DELIVERABLES_DIR = BASE_DIR / "deliverables"
DELIVERABLES_DIR.mkdir(parents=True, exist_ok=True)
PRODUCTS_DIR = BASE_DIR / "products"
PRODUCTS_DIR.mkdir(parents=True, exist_ok=True)
AGENTS_DIR = BASE_DIR / "agents"
AGENTS_DIR.mkdir(parents=True, exist_ok=True)

UPI_REGEX = re.compile(r"^[a-zA-Z0-9._\-]{2,256}@[a-zA-Z0-9.\-]{2,64}$")

ALLOWED_ENV_KEYS = {
    "ABLITERATION_API_KEY",
    "ABLITERATION_API_URL",
    "ABLITERATION_BASE_URL",
    "ABLITERATION_MODEL",
    "ABLITERATION_REASONING_EFFORT",
    "GEMINI_API_KEY",
    "GEMINI_API_KEY_BACKUP",
    "GEMINI_MODEL",
    "OPENROUTER_API_KEY",
    "OPENROUTER_MODEL",
    "FREELLMAPI_URL",
    "FREELLMAPI_API_KEY",
    "FREELLMAPI_MODEL",
    "CLOUDFLARE_ACCOUNT_ID",
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_AI_MODEL",
    "DEVTO_API_KEY",
    "GITHUB_TOKEN",
    "HEXBRAIN_API_KEY",
    "HEXBRAIN_API_URL",
    "HEXBRAIN_MCP_URL",
    "MUAPI_API_KEY",
    "TELEGRAM_API_ID",
    "TELEGRAM_API_HASH",
    "USER_UPI_ID",
    "USER_PAYEE_NAME",
    "USER_GMAIL_ADDRESS",
    "OUTREACH_BRAND_NAME",
    "OUTREACH_FROM_EMAIL",
    "OUTREACH_SMTP_HOST",
    "OUTREACH_SMTP_PORT",
    "OUTREACH_SMTP_USER",
    "OUTREACH_SMTP_PASS",
    "OUTREACH_IMAP_HOST",
    "OUTREACH_IMAP_PORT",
    "OUTREACH_IMAP_USER",
    "OUTREACH_IMAP_PASS",
    "OUTREACH_DAILY_EMAIL_CAP",
    "NETLIFY_AUTH_TOKEN",
    "NETLIFY_SITE_ID",
    "CLOUDFLARE_PAGES_TOKEN",
    "CLOUDFLARE_PAGES_PROJECT",
    "DEMO_PUBLIC_BASE_URL",
    "GUMROAD_MCP_URL",
    "GUMROAD_ACCESS_TOKEN",
    "GUMROAD_REFRESH_TOKEN",
    "GUMROAD_CLIENT_ID",
    "GUMROAD_CLIENT_SECRET",
    "USD_PAYOUT_RAIL",
    "COINDCX_USDC_BSC",
    "COINDCX_USDC_ERC20",
    "COINDCX_USDT_ERC20",
    "COINDCX_USDT_BSC",
    "COINDCX_ETH_ERC20",
    "COINDCX_BTC_ADDRESS",
    "COINDCX_USDC_SOLANA",
    "COINDCX_SOL_ADDRESS",
    "COINDCX_USDC_POLYGON",
    "COINDCX_USDT_POLYGON",
    "COINDCX_USDT_TRC20",
    "COINDCX_USDC_BASE",
    "COINDCX_USDC_ARBITRUM",
    "COINDCX_USDT_ARBITRUM",
    "USER_SKILLS",
    "AUTO_SCAN_INTERVAL_SEC",
    "MANUAL_BUDGET_CAP_INR",
}


def reload_env() -> dict[str, str]:
    if ENV_PATH.exists():
        load_dotenv(ENV_PATH, override=True)
        raw = dotenv_values(ENV_PATH)
        return {k: (v or "") for k, v in raw.items() if k}
    return {}


def mask_secret(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if len(value) <= 10:
        return "*" * len(value)
    return f"{value[:6]}...{value[-4:]}"


_gh_tok_cache: tuple[float, str] = (0.0, "")


def get_github_auth_header() -> dict[str, str]:
    """Return Bearer header from GITHUB_TOKEN env or local authenticated `gh` CLI (in-memory only, never logged)."""
    import subprocess
    import time

    global _gh_tok_cache
    env_tok = (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    if env_tok:
        return {"Authorization": f"Bearer {env_tok}"}
    now = time.time()
    if _gh_tok_cache[1] and (now - _gh_tok_cache[0]) < 1800:
        return {"Authorization": f"Bearer {_gh_tok_cache[1]}"}
    if (now - _gh_tok_cache[0]) < 120:
        return {}
    try:
        r = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
        )
        tok = (r.stdout or "").strip() if r.returncode == 0 else ""
        _gh_tok_cache = (now, tok)
        if tok:
            return {"Authorization": f"Bearer {tok}"}
    except Exception:
        _gh_tok_cache = (now, "")
    return {}


def validate_upi_id(upi_id: str) -> tuple[bool, str]:
    upi_id = (upi_id or "").strip()
    if not upi_id:
        return True, ""
    if not UPI_REGEX.match(upi_id):
        return False, "UPI ID should look like name@bank (receive-only UPI handle, never a PIN or password)."
    return True, ""


def is_safe_public_http_url(url: str, allow_loopback: bool = False) -> tuple[bool, str]:
    """Validate URL scheme/host against SSRF (blocks metadata IPs, private LAN, embedded creds, non-http)."""
    raw = (url or "").strip()
    try:
        parsed = urlparse(raw)
    except Exception:
        return False, "Invalid URL format."
    if parsed.scheme not in {"http", "https"}:
        return False, "URL must use http:// or https://."
    if parsed.username or parsed.password:
        return False, "URL must not contain embedded credentials."
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "URL is missing a hostname."
    if host in {"metadata.google.internal", "metadata.goog"}:
        return False, "Blocked cloud metadata hostname."
    is_loopback_name = host in {"localhost", "127.0.0.1", "::1"}
    if is_loopback_name:
        return (True, "") if allow_loopback else (False, "Blocked loopback URL (SSRF protection).")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback and allow_loopback:
            return True, ""
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False, "Blocked private/internal IP address (SSRF protection)."
    except ValueError:
        pass
    if not allow_loopback and parsed.scheme != "https":
        return False, "Public external URLs must use https://."
    return True, ""


_REDACT_PATTERNS = re.compile(
    r"(?:sk-or-v1-[A-Za-z0-9_\-]{12,}|ak_[A-Za-z0-9_\-]{12,}|cfut_[A-Za-z0-9_\-]{12,}"
    r"|sk_[A-Za-z0-9_\-]{16,}|AQ\.Ab8[A-Za-z0-9_\-]{16,}|AIza[0-9A-Za-z_\-]{20,}"
    r"|ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|freellmapi-[A-Za-z0-9]{16,}"
    r"|Bearer\s+[A-Za-z0-9._\-]{16,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----)"
)


def redact_secrets(text: str) -> str:
    """Mask known API key patterns, Bearer headers, and live .env / env secret values before logging or returning errors."""
    if not text:
        return ""
    out = _REDACT_PATTERNS.sub("[REDACTED]", str(text))
    file_env = dotenv_values(ENV_PATH) if ENV_PATH.exists() else {}
    for k in (
        "ABLITERATION_API_KEY", "GEMINI_API_KEY", "GEMINI_API_KEY_BACKUP", "OPENROUTER_API_KEY",
        "CLOUDFLARE_API_TOKEN", "FREELLMAPI_API_KEY", "DEVTO_API_KEY", "HEXBRAIN_API_KEY",
        "MUAPI_API_KEY", "TELEGRAM_API_HASH", "GITHUB_TOKEN", "GH_TOKEN",
        "GUMROAD_ACCESS_TOKEN", "GUMROAD_REFRESH_TOKEN", "GUMROAD_CLIENT_SECRET",
        "OUTREACH_SMTP_PASS", "OUTREACH_IMAP_PASS", "NETLIFY_AUTH_TOKEN", "CLOUDFLARE_PAGES_TOKEN",
    ):
        for val in ((file_env.get(k) or "").strip(), (os.getenv(k) or "").strip()):
            if val and len(val) >= 12 and val in out:
                out = out.replace(val, "[REDACTED]")
    return out


def get_runtime_config() -> dict[str, Any]:
    env = reload_env()

    def _get(k: str, default: str = "") -> str:
        return (env.get(k) or os.getenv(k) or default).strip()

    skills_raw = _get(
        "USER_SKILLS",
        "python,typescript,javascript,react,nextjs,nodejs,go,rust,solidity,web development,automation,ai,copywriting",
    )
    skills = [s.strip() for s in skills_raw.split(",") if s.strip()]
    try:
        interval = max(30, int(_get("AUTO_SCAN_INTERVAL_SEC", "300") or 300))
    except ValueError:
        interval = 300
    try:
        budget_cap = max(0.0, float(_get("MANUAL_BUDGET_CAP_INR", "1000") or 1000))
    except ValueError:
        budget_cap = 1000.0

    return {
        "abliteration_api_key": _get("ABLITERATION_API_KEY"),
        "abliteration_api_url": _get(
            "ABLITERATION_API_URL", "https://api.abliteration.ai/v1/chat/completions"
        ),
        "abliteration_base_url": _get(
            "ABLITERATION_BASE_URL", "https://api.abliteration.ai/v1"
        ).rstrip("/"),
        "abliteration_model": _get("ABLITERATION_MODEL", "arlen-1") or "arlen-1",
        "abliteration_reasoning_effort": _get("ABLITERATION_REASONING_EFFORT", "low") or "low",
        "gemini_api_key": _get("GEMINI_API_KEY"),
        "gemini_api_key_backup": _get("GEMINI_API_KEY_BACKUP"),
        "gemini_model": _get("GEMINI_MODEL", "gemini-helium") or "gemini-helium",
        "openrouter_api_key": _get("OPENROUTER_API_KEY"),
        "openrouter_model": _get("OPENROUTER_MODEL", "openrouter/free") or "openrouter/free",
        "freellmapi_url": _get("FREELLMAPI_URL", "http://127.0.0.1:3001/v1").rstrip("/"),
        "freellmapi_api_key": _get("FREELLMAPI_API_KEY"),
        "freellmapi_model": _get("FREELLMAPI_MODEL", "default") or "default",
        "cloudflare_account_id": _get("CLOUDFLARE_ACCOUNT_ID"),
        "cloudflare_api_token": _get("CLOUDFLARE_API_TOKEN"),
        "cloudflare_ai_model": _get(
            "CLOUDFLARE_AI_MODEL", "@cf/meta/llama-3.1-8b-instruct"
        )
        or "@cf/meta/llama-3.1-8b-instruct",
        "devto_api_key": _get("DEVTO_API_KEY"),
        "hexbrain_api_key": _get("HEXBRAIN_API_KEY"),
        "hexbrain_api_url": _get("HEXBRAIN_API_URL", "https://hexbrainai.com/api/v1").rstrip("/"),
        "hexbrain_mcp_url": _get("HEXBRAIN_MCP_URL", "https://hexbrainai.com/api/mcp").rstrip("/"),
        "muapi_api_key": _get("MUAPI_API_KEY"),
        "telegram_api_id": _get("TELEGRAM_API_ID"),
        "telegram_api_hash": _get("TELEGRAM_API_HASH"),
        "user_upi_id": _get("USER_UPI_ID"),
        "user_payee_name": _get("USER_PAYEE_NAME"),
        "user_gmail_address": _get("USER_GMAIL_ADDRESS"),
        "outreach_brand_name": _get("OUTREACH_BRAND_NAME", "DevCraft Studio") or "DevCraft Studio",
        "outreach_from_email": _get("OUTREACH_FROM_EMAIL"),
        "outreach_smtp_host": _get("OUTREACH_SMTP_HOST", "smtp.gmail.com") or "smtp.gmail.com",
        "outreach_smtp_port": int(_get("OUTREACH_SMTP_PORT", "587") or 587),
        "outreach_smtp_user": _get("OUTREACH_SMTP_USER") or _get("OUTREACH_FROM_EMAIL"),
        "outreach_smtp_pass": _get("OUTREACH_SMTP_PASS"),
        "outreach_imap_host": _get("OUTREACH_IMAP_HOST", "imap.gmail.com") or "imap.gmail.com",
        "outreach_imap_port": int(_get("OUTREACH_IMAP_PORT", "993") or 993),
        "outreach_imap_user": _get("OUTREACH_IMAP_USER") or _get("OUTREACH_SMTP_USER") or _get("OUTREACH_FROM_EMAIL"),
        "outreach_imap_pass": _get("OUTREACH_IMAP_PASS") or _get("OUTREACH_SMTP_PASS"),
        "outreach_daily_email_cap": max(1, min(30, int(_get("OUTREACH_DAILY_EMAIL_CAP", "5") or 5))),
        "netlify_auth_token": _get("NETLIFY_AUTH_TOKEN"),
        "netlify_site_id": _get("NETLIFY_SITE_ID"),
        "cloudflare_pages_token": _get("CLOUDFLARE_PAGES_TOKEN"),
        "cloudflare_pages_project": _get("CLOUDFLARE_PAGES_PROJECT"),
        "demo_public_base_url": _get("DEMO_PUBLIC_BASE_URL").rstrip("/"),
        "gumroad_mcp_url": _get("GUMROAD_MCP_URL", "https://gumroad.com/antigravity/v1/mcp") or "https://gumroad.com/antigravity/v1/mcp",
        "gumroad_access_token": _get("GUMROAD_ACCESS_TOKEN"),
        "gumroad_refresh_token": _get("GUMROAD_REFRESH_TOKEN"),
        "gumroad_client_id": _get("GUMROAD_CLIENT_ID"),
        "gumroad_client_secret": _get("GUMROAD_CLIENT_SECRET"),
        "usd_payout_rail": _get("USD_PAYOUT_RAIL", "stripe_connect") or "stripe_connect",
        "coindcx_usdc_bsc": _get("COINDCX_USDC_BSC"),
        "coindcx_usdc_erc20": _get("COINDCX_USDC_ERC20"),
        "coindcx_usdt_erc20": _get("COINDCX_USDT_ERC20"),
        "coindcx_usdt_bsc": _get("COINDCX_USDT_BSC"),
        "coindcx_eth_erc20": _get("COINDCX_ETH_ERC20"),
        "coindcx_btc_address": _get("COINDCX_BTC_ADDRESS"),
        "extra_addresses": {
            (cur, net): addr
            for (cur, net, addr) in [
                ("USDC", "Solana", _get("COINDCX_USDC_SOLANA")),
                ("SOL", "Solana", _get("COINDCX_SOL_ADDRESS")),
                ("USDC", "Polygon", _get("COINDCX_USDC_POLYGON")),
                ("USDT", "Polygon", _get("COINDCX_USDT_POLYGON")),
                ("USDT", "TRON TRC-20", _get("COINDCX_USDT_TRC20")),
                ("USDC", "Base", _get("COINDCX_USDC_BASE")),
                ("USDC", "Arbitrum", _get("COINDCX_USDC_ARBITRUM")),
                ("USDT", "Arbitrum", _get("COINDCX_USDT_ARBITRUM")),
            ]
            if addr
        },
        "user_skills": skills,
        "user_skills_csv": ", ".join(skills),
        "auto_scan_interval_sec": interval,
        "manual_budget_cap_inr": budget_cap,
    }


def get_public_config() -> dict[str, Any]:
    cfg = get_runtime_config()
    return {
        "abliteration_configured": bool(cfg["abliteration_api_key"]),
        "abliteration_key_preview": mask_secret(cfg["abliteration_api_key"]),
        "abliteration_model": cfg["abliteration_model"],
        "abliteration_reasoning_effort": cfg["abliteration_reasoning_effort"],
        "gemini_configured": bool(cfg["gemini_api_key"] or cfg["gemini_api_key_backup"]),
        "gemini_key_count": int(bool(cfg["gemini_api_key"])) + int(bool(cfg["gemini_api_key_backup"])),
        "gemini_key_preview": mask_secret(cfg["gemini_api_key"]),
        "gemini_model": cfg["gemini_model"],
        "openrouter_configured": bool(cfg["openrouter_api_key"]),
        "openrouter_key_preview": mask_secret(cfg["openrouter_api_key"]),
        "openrouter_model": cfg["openrouter_model"],
        "cloudflare_configured": bool(cfg["cloudflare_account_id"] and cfg["cloudflare_api_token"]),
        "cloudflare_ai_model": cfg["cloudflare_ai_model"],
        "freellmapi_configured": bool(cfg["freellmapi_url"]),
        "freellmapi_url": cfg["freellmapi_url"],
        "freellmapi_model": cfg["freellmapi_model"],
        "devto_configured": bool(cfg["devto_api_key"]),
        "hexbrain_configured": bool(cfg["hexbrain_api_key"]),
        "telegram_configured": bool(cfg["telegram_api_id"] and cfg["telegram_api_hash"]),
        "user_upi_id": cfg["user_upi_id"],
        "user_payee_name": cfg["user_payee_name"],
        "user_gmail_address": cfg["user_gmail_address"],
        "outreach_brand_name": cfg["outreach_brand_name"],
        "outreach_from_email": cfg["outreach_from_email"],
        "outreach_smtp_host": cfg["outreach_smtp_host"],
        "outreach_smtp_port": cfg["outreach_smtp_port"],
        "outreach_imap_host": cfg["outreach_imap_host"],
        "outreach_imap_port": cfg["outreach_imap_port"],
        "outreach_daily_email_cap": cfg["outreach_daily_email_cap"],
        "outreach_mailbox_configured": bool(
            cfg["outreach_from_email"]
            and cfg["outreach_smtp_pass"]
            and cfg["outreach_from_email"].lower() != (cfg["user_gmail_address"] or "").lower()
        ),
        "public_demo_host_configured": bool(
            cfg["netlify_auth_token"]
            or (cfg["cloudflare_pages_token"] and cfg["cloudflare_pages_project"])
            or cfg["demo_public_base_url"]
        ),
        "public_demo_provider": (
            "Netlify CDN" if cfg["netlify_auth_token"]
            else ("Cloudflare Pages" if (cfg["cloudflare_pages_token"] and cfg["cloudflare_pages_project"])
                  else ("Custom HTTPS" if cfg["demo_public_base_url"] else "Local Preview Only"))
        ),
        "demo_public_base_url": cfg["demo_public_base_url"],
        "netlify_site_id": cfg["netlify_site_id"],
        "cloudflare_pages_project": cfg["cloudflare_pages_project"],
        "gumroad_mcp_url": cfg["gumroad_mcp_url"],
        "gumroad_connected": bool(cfg["gumroad_access_token"]),
        "gumroad_token_preview": mask_secret(cfg["gumroad_access_token"]),
        "usd_payout_rail": cfg["usd_payout_rail"],
        "coindcx_usdc_bsc": cfg["coindcx_usdc_bsc"],
        "coindcx_usdc_erc20": cfg["coindcx_usdc_erc20"],
        "coindcx_usdt_erc20": cfg["coindcx_usdt_erc20"],
        "coindcx_usdt_bsc": cfg["coindcx_usdt_bsc"],
        "coindcx_eth_erc20": cfg["coindcx_eth_erc20"],
        "coindcx_btc_address": cfg["coindcx_btc_address"],
        "coindcx_usdc_solana": cfg["extra_addresses"].get(("USDC", "Solana"), ""),
        "coindcx_sol_address": cfg["extra_addresses"].get(("SOL", "Solana"), ""),
        "coindcx_usdc_polygon": cfg["extra_addresses"].get(("USDC", "Polygon"), ""),
        "coindcx_usdt_polygon": cfg["extra_addresses"].get(("USDT", "Polygon"), ""),
        "coindcx_usdt_trc20": cfg["extra_addresses"].get(("USDT", "TRON TRC-20"), ""),
        "coindcx_usdc_base": cfg["extra_addresses"].get(("USDC", "Base"), ""),
        "coindcx_usdc_arbitrum": cfg["extra_addresses"].get(("USDC", "Arbitrum"), ""),
        "coindcx_usdt_arbitrum": cfg["extra_addresses"].get(("USDT", "Arbitrum"), ""),
        "github_token_configured": bool(get_github_auth_header()),
        "coindcx_configured": bool(
            cfg["coindcx_usdc_erc20"] or cfg["coindcx_usdc_bsc"] or cfg["coindcx_btc_address"]
        ),
        "extra_networks": [f"{cur} ({net})" for (cur, net) in cfg["extra_addresses"].keys()],
        "user_skills": cfg["user_skills"],
        "user_skills_csv": cfg["user_skills_csv"],
        "auto_scan_interval_sec": cfg["auto_scan_interval_sec"],
        "manual_budget_cap_inr": cfg["manual_budget_cap_inr"],
    }


def update_env_values(updates: dict[str, str]) -> dict[str, Any]:
    filtered: dict[str, str] = {}
    for key, val in updates.items():
        if key not in ALLOWED_ENV_KEYS:
            continue
        clean_val = str(val).replace("\r", "").replace("\n", "").strip()
        if key == "USER_UPI_ID":
            ok, err = validate_upi_id(clean_val)
            if not ok:
                raise ValueError(err)
        elif key in {"USER_GMAIL_ADDRESS", "OUTREACH_FROM_EMAIL"} and clean_val:
            if not re.fullmatch(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", clean_val):
                raise ValueError(f"{key} must be a valid email address.")
        elif key == "DEMO_PUBLIC_BASE_URL" and clean_val:
            ok, err = is_safe_public_http_url(clean_val, allow_loopback=False)
            if not ok:
                raise ValueError(f"{key}: {err}")
        elif key in {"ABLITERATION_API_URL", "ABLITERATION_BASE_URL", "HEXBRAIN_API_URL", "HEXBRAIN_MCP_URL", "GUMROAD_MCP_URL"} and clean_val:
            ok, err = is_safe_public_http_url(clean_val, allow_loopback=False)
            if not ok:
                raise ValueError(f"{key}: {err}")
            if key == "GUMROAD_MCP_URL":
                host = (urlparse(clean_val).hostname or "").lower().rstrip(".")
                if host not in {"gumroad.com", "api.gumroad.com", "app.gumroad.com"}:
                    raise ValueError("GUMROAD_MCP_URL must point to official gumroad.com domain.")
        elif key == "FREELLMAPI_URL" and clean_val:
            ok, err = is_safe_public_http_url(clean_val, allow_loopback=True)
            if not ok:
                raise ValueError(f"{key}: {err}")
        filtered[key] = clean_val

    existing_lines: list[str] = []
    if ENV_PATH.exists():
        existing_lines = ENV_PATH.read_text(encoding="utf-8").splitlines()

    seen: set[str] = set()
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in filtered:
                new_lines.append(f"{k}={filtered[k]}")
                seen.add(k)
                continue
        new_lines.append(line)

    for k, v in filtered.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")

    ENV_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    reload_env()
    return get_public_config()
