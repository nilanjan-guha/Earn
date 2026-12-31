from __future__ import annotations

import hashlib
import html
import re
from pathlib import Path
from typing import Any

import httpx

from app.config import DELIVERABLES_DIR, get_runtime_config, redact_secrets, update_env_values
from app.db import log_event

PUBLIC_DEMOS_DIR = DELIVERABLES_DIR / "public_demos"
PUBLIC_DEMOS_DIR.mkdir(parents=True, exist_ok=True)

SLUG_RE = re.compile(r"^d_[a-f0-9]{8,16}$")


def _personal_identity_tokens(cfg: dict[str, Any] | None = None) -> list[str]:
    """Collect all personal identity strings that MUST NEVER appear in anonymous outreach emails or public demos."""
    c = cfg or get_runtime_config()
    tokens: list[str] = []
    raw_name = str(c.get("user_payee_name") or "").strip()
    if raw_name:
        tokens.append(raw_name)
        for part in raw_name.split():
            if len(part) >= 4:
                tokens.append(part)
    for key in ("user_gmail_address", "user_upi_id", "coindcx_usdc_erc20", "coindcx_usdc_base", "coindcx_btc_address"):
        val = str(c.get(key) or "").strip()
        if val and len(val) >= 5:
            tokens.append(val)
    # Hard privacy guard for GitHub personal handle & common personal variants
    for fixed in (
        "github.com/nilanjan-guha",
        "nilanjan-guha",
        "nilanjanguha",
        "nilanjan",
    ):
        tokens.append(fixed)
    # Deduplicate longest first so full strings replace cleanly before substrings
    seen: set[str] = set()
    ordered: list[str] = []
    for t in sorted(tokens, key=len, reverse=True):
        tl = t.lower()
        if tl not in seen and len(tl) >= 4:
            seen.add(tl)
            ordered.append(t)
    return ordered


def find_personal_identity_leaks(text: str, cfg: dict[str, Any] | None = None) -> list[str]:
    """Return any personal identity strings detected in outbound anonymous copy or demo HTML."""
    if not text:
        return []
    low = text.lower()
    hits: list[str] = []
    for tok in _personal_identity_tokens(cfg):
        if tok.lower() in low:
            hits.append(tok)
    if re.search(r"https?://(?:www\.)?github\.com/[a-zA-Z0-9._\-]+", text, flags=re.IGNORECASE):
        hits.append("personal_github_url")
    return hits


def scrub_personal_identity(text: str, cfg: dict[str, Any] | None = None) -> str:
    """Replace any accidental personal name, personal email, personal GitHub URL, or local path with anonymous studio persona."""
    if not text:
        return ""
    c = cfg or get_runtime_config()
    brand = str(c.get("outreach_brand_name") or "DevCraft Studio").strip()
    out = redact_secrets(text)
    out = re.sub(r"\(\s*https?://(?:www\.)?github\.com/[a-zA-Z0-9._\-]+(?:/[a-zA-Z0-9._\-]+)?\s*\)", "", out, flags=re.IGNORECASE)
    out = re.sub(r"https?://(?:www\.)?github\.com/[a-zA-Z0-9._\-]+(?:/[a-zA-Z0-9._\-]+)?", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\bgithub\.com/[a-zA-Z0-9._\-]+\b", "", out, flags=re.IGNORECASE)
    out = re.sub(r"@[a-zA-Z0-9._\-]*nilanjan[a-zA-Z0-9._\-]*", brand, out, flags=re.IGNORECASE)
    for tok in _personal_identity_tokens(c):
        if "@" in tok or "github" in tok.lower():
            out = re.sub(re.escape(tok), "", out, flags=re.IGNORECASE)
        else:
            out = re.sub(rf"\b{re.escape(tok)}\b", brand, out, flags=re.IGNORECASE)
    # Remove dangling phrases left behind after stripping GitHub/personal references (NEVER strip JS '()'!)
    out = re.sub(
        r"(?:You can (?:view|see|check) (?:my|our) work at|Check out (?:my|our) GitHub at|My GitHub is)\s*[.,;:]?\s*",
        "",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(rf"\bI['’]?m\s+{re.escape(brand)}\b", f"We are {brand}", out, flags=re.IGNORECASE)
    if "<html" not in out.lower() and "<script" not in out.lower():
        out = re.sub(r"\s+([.,;:!?])", r"\1", out)
        out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"[A-Za-z]:\\(?:Users|Nagarro)\\[^\s'\"<>]+", "", out, flags=re.IGNORECASE)
    return out.strip()


def wrap_readonly_client_demo(raw_html: str, title: str, cfg: dict[str, Any] | None = None) -> str:
    """
    Produce a locked-down, 100% read-only, zero-identity standalone HTML showcase.
    - Strips external scripts, iframes, local API hooks, and ANY personal identity (name/GitHub/email).
    - Adds a clean non-intrusive Read-Only Showcase banner and disables form network submission / editing persistence.
    """
    c = cfg or get_runtime_config()
    brand = html.escape(str(c.get("outreach_brand_name") or "DevCraft Studio").strip())
    safe_title = html.escape(scrub_personal_identity(title[:90], c))

    s = scrub_personal_identity(raw_html or "", c)
    s = re.sub(r"<script\b[^>]*\bsrc\s*=\s*['\"]?https?://[^>]*>[\s\S]*?</script>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"<link\b[^>]*\bhref\s*=\s*['\"]?https?://[^>]*>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"<(?:iframe|object|embed|base)\b[^>]*>[\s\S]*?</(?:iframe|object|embed)>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"<(?:iframe|object|embed|base)\b[^>]*/?>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:https?://(?:127\.0\.0\.1|localhost)(?::\d+)?|/api/[a-z0-9_/\-]+)", "#preview-only", s, flags=re.IGNORECASE)
    s = re.sub(r"\bcontenteditable\s*=\s*['\"]?true['\"]?", 'contenteditable="false"', s, flags=re.IGNORECASE)

    banner = (
        '<div id="__ro_preview_bar" style="position:sticky;top:0;z-index:99999;background:#0b1120;color:#e2e8f0;'
        'border-bottom:1px solid #1e293b;padding:8px 16px;font:600 12px/1.4 system-ui,-apple-system,sans-serif;'
        'display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">'
        f'<span><span style="display:inline-block;padding:2px 8px;border-radius:999px;background:#064e3b;color:#6ee7b7;'
        f'font-size:11px;margin-right:8px">READ-ONLY PREVIEW</span>{safe_title}</span>'
        f'<span style="color:#94a3b8">Prepared by <strong style="color:#38bdf8">{brand}</strong> · Interactive View-Only Demo</span>'
        "</div>"
        '<script>(function(){document.addEventListener("submit",function(e){e.preventDefault();},true);'
        'try{Object.defineProperty(window,"fetch",{value:function(){return Promise.reject(new Error("Read-only preview"));}});}catch(e){}})();</script>'
    )
    body_m = re.search(r"<body\b[^>]*>", s, flags=re.IGNORECASE)
    if body_m:
        idx = body_m.end()
        return s[:idx] + "\n" + banner + "\n" + s[idx:]
    return f"<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>{safe_title}</title></head><body style='margin:0;background:#0b1120;color:#e2e8f0'>{banner}{s}</body></html>"


def save_readonly_demo_file(slug: str, raw_html: str, title: str, cfg: dict[str, Any] | None = None) -> Path:
    if not SLUG_RE.fullmatch(slug):
        raise ValueError("Invalid public demo slug")
    wrapped = wrap_readonly_client_demo(raw_html, title, cfg)
    out_file = PUBLIC_DEMOS_DIR / f"{slug}.html"
    out_file.write_text(wrapped, encoding="utf-8")
    return out_file


async def _publish_via_netlify(cfg: dict[str, Any], slug: str) -> str:
    """Publish the public_demos directory to an anonymous Netlify static CDN site (100% read-only HTTPS)."""
    tok = (cfg.get("netlify_auth_token") or "").strip()
    if not tok:
        return ""
    site_id = (cfg.get("netlify_site_id") or "").strip()
    headers = {"Authorization": f"Bearer {tok}", "User-Agent": "dev-workspace/1.0"}

    async with httpx.AsyncClient(timeout=25.0, headers=headers) as client:
        site_url = ""
        if not site_id:
            # Create a dedicated anonymous read-only showcase site once
            cr = await client.post("https://api.netlify.com/api/v1/sites", json={})
            if cr.status_code not in {200, 201}:
                raise RuntimeError(f"Netlify site creation failed (HTTP {cr.status_code})")
            sdata = cr.json()
            site_id = str(sdata.get("id") or "").strip()
            site_url = str(sdata.get("ssl_url") or sdata.get("url") or "").rstrip("/")
            if site_id:
                update_env_values({"NETLIFY_SITE_ID": site_id})
        else:
            sr = await client.get(f"https://api.netlify.com/api/v1/sites/{site_id}")
            if sr.status_code == 200:
                sdata = sr.json()
                site_url = str(sdata.get("ssl_url") or sdata.get("url") or "").rstrip("/")

        if not site_id:
            return ""

        # File-digest deploy of all read-only demos in PUBLIC_DEMOS_DIR
        files_map: dict[str, str] = {}
        raw_bytes_map: dict[str, bytes] = {}
        for fp in sorted(PUBLIC_DEMOS_DIR.glob("d_*.html"))[:80]:
            content = fp.read_bytes()
            sha1 = hashlib.sha1(content).hexdigest()
            rel = f"/{fp.name}"
            files_map[rel] = sha1
            raw_bytes_map[sha1] = content

        if f"/{slug}.html" not in files_map:
            return ""

        dr = await client.post(
            f"https://api.netlify.com/api/v1/sites/{site_id}/deploys",
            json={"files": files_map},
        )
        if dr.status_code not in {200, 201}:
            raise RuntimeError(f"Netlify deploy init failed (HTTP {dr.status_code})")
        ddata = dr.json()
        deploy_id = str(ddata.get("id") or "")
        required = set(ddata.get("required") or [])
        site_url = str(ddata.get("ssl_url") or ddata.get("deploy_ssl_url") or site_url).rstrip("/")

        for rel, sha1 in files_map.items():
            if sha1 in required and deploy_id:
                ur = await client.put(
                    f"https://api.netlify.com/api/v1/deploys/{deploy_id}/files{rel}",
                    content=raw_bytes_map[sha1],
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/octet-stream"},
                )
                if ur.status_code >= 400:
                    raise RuntimeError(f"Netlify upload failed for {rel} (HTTP {ur.status_code})")

        return f"{site_url}/{slug}.html" if site_url else ""


async def _publish_via_cloudflare_pages(cfg: dict[str, Any], slug: str) -> str:
    """Publish a single read-only demo bundle to Cloudflare Pages Direct Upload (24/7 static HTTPS)."""
    tok = (cfg.get("cloudflare_pages_token") or "").strip()
    acc = (cfg.get("cloudflare_account_id") or "").strip()
    proj = (cfg.get("cloudflare_pages_project") or "").strip()
    if not (tok and acc and proj):
        return ""
    demo_file = PUBLIC_DEMOS_DIR / f"{slug}.html"
    if not demo_file.is_file():
        return ""
    headers = {"Authorization": f"Bearer {tok}", "User-Agent": "dev-workspace/1.0"}
    async with httpx.AsyncClient(timeout=25.0, headers=headers) as client:
        # Ensure project exists (ignore 409 already exists)
        await client.post(
            f"https://api.cloudflare.com/client/v4/accounts/{acc}/pages/projects",
            json={"name": proj, "production_branch": "main"},
        )
        # Upload via multipart direct upload manifest
        manifest: dict[str, str] = {}
        files_part: list[tuple[str, tuple[str, bytes, str]]] = []
        for fp in sorted(PUBLIC_DEMOS_DIR.glob("d_*.html"))[:50]:
            b = fp.read_bytes()
            h = hashlib.sha256(b).hexdigest()[:32]
            manifest[f"/{fp.name}"] = h
            files_part.append((h, (fp.name, b, "text/html")))
        files_part.append(("manifest", ("manifest.json", __import__("json").dumps(manifest).encode("utf-8"), "application/json")))
        r = await client.post(
            f"https://api.cloudflare.com/client/v4/accounts/{acc}/pages/projects/{proj}/deployments",
            files=files_part,
        )
        if r.status_code in {200, 201}:
            res = (r.json().get("result") or {})
            base = str(res.get("url") or f"https://{proj}.pages.dev").rstrip("/")
            return f"https://{proj}.pages.dev/{slug}.html" if proj else f"{base}/{slug}.html"
        raise RuntimeError(f"Cloudflare Pages deploy HTTP {r.status_code}")


async def publish_demo_publicly(slug: str) -> dict[str, Any]:
    """
    Publish the read-only client demo to a 24/7 anonymous static HTTPS host (Netlify / Cloudflare Pages / Custom Base).
    Never exposes localhost IP or personal GitHub/name!
    """
    cfg = get_runtime_config()
    local_preview_path = f"/p/{slug}"
    if not (PUBLIC_DEMOS_DIR / f"{slug}.html").is_file():
        return {"published": False, "public_url": "", "local_preview_url": local_preview_path, "provider": "none"}

    try:
        if cfg.get("netlify_auth_token"):
            url = await _publish_via_netlify(cfg, slug)
            if url:
                log_event(f"Published read-only anonymous demo on Netlify CDN: {url}", level="success", source="demo_host")
                return {"published": True, "public_url": url, "local_preview_url": local_preview_path, "provider": "Netlify CDN"}
        if cfg.get("cloudflare_pages_token") and cfg.get("cloudflare_pages_project"):
            url = await _publish_via_cloudflare_pages(cfg, slug)
            if url:
                log_event(f"Published read-only anonymous demo on Cloudflare Pages: {url}", level="success", source="demo_host")
                return {"published": True, "public_url": url, "local_preview_url": local_preview_path, "provider": "Cloudflare Pages"}
        if cfg.get("demo_public_base_url"):
            url = f"{cfg['demo_public_base_url'].rstrip('/')}/p/{slug}"
            return {"published": True, "public_url": url, "local_preview_url": local_preview_path, "provider": "Custom HTTPS"}
    except Exception as exc:
        log_event(f"Public demo publish note: {redact_secrets(str(exc)[:180])}", level="warn", source="demo_host")
    return {"published": False, "public_url": "", "local_preview_url": local_preview_path, "provider": "Local Preview Only"}
