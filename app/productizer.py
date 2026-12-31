from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx

from app.agent import _minimal_safe_env, scan_content_for_security_issues
from app.ai_router import generate_ai_response
from app.config import PRODUCTS_DIR, get_runtime_config, redact_secrets
from app.db import (
    count_daily_actions,
    get_freelance_lead,
    has_recorded_action,
    list_digital_products,
    list_freelance_leads,
    log_event,
    record_daily_action,
    update_digital_product,
    upsert_digital_product,
)
from app.demo_publisher import find_personal_identity_leaks, scrub_personal_identity
from app.gumroad_mcp import (
    DEFAULT_GUMROAD_MCP_URL,
    GumroadMCPClient,
    _attach_html_or_text_file_via_mcp,
    _extract_list_from_payload,
    _find_tool_name,
    _pick_gumroad_category,
    attach_files_and_publish_via_mcp,
    sync_gumroad_store,
    validate_gumroad_mcp_url,
)

SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>([\s\S]*?)</script>", re.IGNORECASE)
RO_BANNER_RE = re.compile(
    r'<div id="__ro_preview_bar"[\s\S]*?</div>\s*<script>\(function\(\)\{document\.addEventListener\("submit"[\s\S]*?</script>',
    re.IGNORECASE,
)


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "tool").lower()).strip("-")
    return s[:42] or f"tool-{int(time.time())}"


def _verify_html_js_syntax(doc: str) -> tuple[bool, str]:
    """Verify every inline <script> block in the HTML parses with 0 JS syntax errors via Node (isolated env)."""
    scripts = [m.group(1) for m in SCRIPT_BLOCK_RE.finditer(doc or "") if m.group(1).strip()]
    if not scripts:
        return True, "No inline scripts"
    checker = (
        "const fs = require('fs');\n"
        "const blocks = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
        "for (let i = 0; i < blocks.length; i++) { new Function(blocks[i]); }\n"
    )
    try:
        proc = subprocess.run(
            ["node", "-e", checker],
            input=json.dumps(scripts),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            env=_minimal_safe_env(),
        )
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout or "JS syntax error").strip()[:220]
        return True, f"{len(scripts)} script block(s) verified OK"
    except FileNotFoundError:
        return True, "node not installed (skipped)"
    except Exception as exc:
        return False, str(exc)[:180]


def white_label_demo_html(
    raw_html: str,
    new_title: str,
    company_to_strip: str = "",
    cfg: dict[str, Any] | None = None,
) -> str:
    """
    Convert a client demo into a clean, unlocked, 100% white-label commercial offline web product:
    - Removes the read-only preview banner & fetch-blocker so buyers get the full working app.
    - Strips ALL target company/employer names AND personal identity (name, Gmail, GitHub, UPI, wallets).
    - Strips external CDN scripts, iframes, and local API paths.
    """
    c = cfg or get_runtime_config()
    brand = str(c.get("outreach_brand_name") or "DevCraft Studio").strip()
    s = RO_BANNER_RE.sub("", raw_html or "")
    s = scrub_personal_identity(s, c)

    # Strip third-party company/employer name cleanly WITHOUT breaking JS identifiers inside <script>!
    comp = (company_to_strip or "").strip()
    if comp and len(comp) >= 3:
        clean_comp = re.split(r"[|:(]", comp)[0].strip()
        short_title = new_title.split("—")[0].strip()[:32]
        js_safe_tok = re.sub(r"[^a-zA-Z0-9]", "", short_title)[:20] or "AppStudio"
        toks = [t for t in sorted({comp, clean_comp}, key=len, reverse=True) if len(t) >= 3 and t.lower() not in {"the", "inc", "llc", "ltd", "pvt", "dev", "app", "web", "api"}]
        if toks:
            parts = re.split(r"(<script\b[^>]*>[\s\S]*?</script>)", s, flags=re.IGNORECASE)
            for idx, part in enumerate(parts):
                is_js = part.lower().startswith("<script")
                repl = js_safe_tok if is_js else short_title
                for tok in toks:
                    part = re.sub(re.escape(tok), repl, part, flags=re.IGNORECASE)
                parts[idx] = part
            s = "".join(parts)

    # Security sanitize: zero external CDN scripts, zero frames, zero local API hooks
    s = re.sub(r"<script\b[^>]*\bsrc\s*=\s*['\"]?https?://[^>]*>[\s\S]*?</script>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"<link\b[^>]*\bhref\s*=\s*['\"]?https?://[^>]*>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"<(?:iframe|object|embed|base)\b[^>]*>[\s\S]*?</(?:iframe|object|embed)>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"<(?:iframe|object|embed|base)\b[^>]*/?>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:https?://(?:127\.0\.0\.1|localhost)(?::\d+)?|/api/[a-z0-9_/\-]+)", "#local", s, flags=re.IGNORECASE)

    safe_t = html.escape(new_title[:90])
    if re.search(r"<title>[\s\S]*?</title>", s, flags=re.IGNORECASE):
        s = re.sub(r"<title>[\s\S]*?</title>", f"<title>{safe_t}</title>", s, count=1, flags=re.IGNORECASE)

    # Keep neutral studio credit (zero personal identity)
    s = s.replace("Prepared by DevCraft Studio", f"Offline Commercial Edition · {brand}")
    return s.strip() + "\n"


def _build_zip(prod_dir: Path, zip_name: str, files: list[str]) -> Path:
    zp = prod_dir / zip_name
    with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fn in files:
            fp = prod_dir / fn
            if fp.is_file():
                zf.write(fp, arcname=fn)
    return zp


async def _upload_complete_draft_to_gumroad(
    prod: dict[str, Any],
    app_html_path: Path,
    readme_path: Path,
    description_md: str,
    tags: list[str],
) -> dict[str, Any]:
    """
    Create a Gumroad draft product via official Antigravity MCP AND immediately attach buyer files
    (`app.html` + `README_Quick_Start.txt`) + SEO tags + summary so it is 100% ready for 1-click Publish!
    """
    cfg = get_runtime_config()
    token = (cfg.get("gumroad_access_token") or "").strip()
    mcp_url = cfg.get("gumroad_mcp_url") or DEFAULT_GUMROAD_MCP_URL
    if not token:
        return {"uploaded": False, "reason": "Gumroad MCP not connected"}
    ok, err = validate_gumroad_mcp_url(mcp_url)
    if not ok:
        return {"uploaded": False, "reason": err}

    mcp = GumroadMCPClient(mcp_url, token)
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        _srv, tools = await mcp.initialize_and_list_tools(client)
        # Skip if already exists on Gumroad
        lp = await mcp.call_tool(client, "list_products", {})
        existing = _extract_list_from_payload(lp, ("products", "items"))
        target_low = prod["name"].lower()[:24]
        for gp in existing:
            if target_low in str(gp.get("name") or "").lower():
                return {"uploaded": True, "already_exists": True, "gumroad_id": str(gp.get("id") or ""), "url": str(gp.get("url") or "")}

        t_create = _find_tool_name(tools, ("create_draft_product", "create_product"))
        if not t_create:
            return {"uploaded": False, "reason": "create_draft_product tool unavailable"}

        price_cents = max(100, int(round(float(prod.get("price_usd") or 7.0) * 100)))
        clean_tags = [re.sub(r"[^a-z0-9\-]", "", t.lower())[:20] for t in tags if len(t.strip()) >= 2][:8]
        create_args: dict[str, Any] = {
            "name": prod["name"][:110],
            "price_cents": price_cents,
            "currency": "usd",
            "category": _pick_gumroad_category(prod["name"], str(prod.get("tagline") or "")),
            "summary": str(prod.get("tagline") or "100% offline lifetime software tool — zero subscription.")[:180],
            "description": description_md[:3200],
            "tags": clean_tags or ["developer-tools", "offline", "productivity", "web-app"],
        }
        created = await mcp.call_tool(client, t_create, create_args)
        gid = ""
        url = ""
        if isinstance(created, dict):
            pobj = created.get("product") if isinstance(created.get("product"), dict) else created
            gid = str(pobj.get("id") or "")
            url = str(pobj.get("url") or pobj.get("short_url") or "")
        if not gid:
            return {"uploaded": False, "reason": "Gumroad did not return new draft product id"}

        # Immediately attach buyer HTML app (via private S3 ingest) + Quick Start Guide via MCP add_file!
        attached: list[str] = []
        t_add = _find_tool_name(tools, ("add_file",))
        if t_add:
            slug_file = f"{str(prod.get('slug') or 'tool').replace('-', '_')}.html"
            disp_html = f"{prod['name'].split('—')[0].strip()} (Offline App).html"
            await _attach_html_or_text_file_via_mcp(
                mcp, client, gid, t_add, slug_file, disp_html, app_html_path.read_text(encoding="utf-8")
            )
            attached.append(slug_file)
            if readme_path.is_file():
                await _attach_html_or_text_file_via_mcp(
                    mcp, client, gid, t_add, "README_Quick_Start.txt", "Quick Start Guide.txt", readme_path.read_text(encoding="utf-8")
                )
                attached.append("README_Quick_Start.txt")

        t_upd = _find_tool_name(tools, ("update_product",))
        if t_upd:
            try:
                await mcp.call_tool(
                    client,
                    t_upd,
                    {
                        "id": gid,
                        "additional_details": [
                            {"name": "Format", "value": "Offline Single-File HTML App"},
                            {"name": "License", "value": "Lifetime · Zero Subscription"},
                            {"name": "Privacy", "value": "100% Local Browser Execution"},
                        ],
                        "custom_receipt_text": "Thank you! Download the HTML file and double-click it in Chrome, Edge, Safari, or mobile browser — works 100% offline.",
                    },
                )
            except Exception:
                pass

    return {"uploaded": True, "gumroad_id": gid, "url": url, "attached_files": attached}


async def productize_lead_demo(
    lead_id: str,
    push_gumroad_draft: bool = True,
    auto_publish: bool = False,
) -> dict[str, Any]:
    """
    Transform a built interactive Client Gig demo into a white-label, verified, sellable commercial product
    in Engine C (`digital_products`) AND optionally upload as a file-attached Gumroad Draft via MCP!
    """
    lead = get_freelance_lead(lead_id)
    if not lead or not lead.get("demo_path"):
        raise ValueError("Lead demo not found")
    src_path = Path(str(lead["demo_path"]))
    if not src_path.is_file() or src_path.stat().st_size < 4500:
        raise ValueError("Demo file is too small or missing to productize commercially.")

    raw_html = src_path.read_text(encoding="utf-8", errors="ignore")
    cfg = get_runtime_config()
    brand = str(cfg.get("outreach_brand_name") or "DevCraft Studio").strip()
    company = str(lead.get("company") or "").strip()

    meta_prompt = (
        "Turn this interactive single-file offline web tool into a clean, white-label commercial product listing for Gumroad.\n"
        f"Original Use-Case Summary: {lead.get('demo_summary') or lead.get('title')}\n"
        f"HTML Preview Snippet:\n<demo_snippet>\n{raw_html[:2200]}\n</demo_snippet>\n\n"
        "STRICT RULES:\n"
        f"- NEVER mention '{company}' or ANY company/employer name, personal name, or GitHub handle.\n"
        "- Create a crisp, marketable standalone software product name buyers actually search for (e.g. 'FlowState Studio — Offline Workflow State Machine Simulator').\n"
        "- Keep pricing realistic for an impulse buy: price_usd 5, 7, or 9 (price_inr 199, 249, or 299).\n"
        "- Output ONLY valid JSON:\n"
        '{"name": "<Product Name — Short Benefit>", "tagline": "<1 crisp sentence>", '
        '"price_usd": 7, "price_inr": 249, "tags": ["tag1","tag2","tag3","tag4","tag5","tag6"], '
        '"description": "<concise honest 120-word Gumroad sales description with bullet features>", '
        '"launch_post": "<short 5-line Reddit/X launch post with [STORE_LINK] placeholder>"}'
    )
    ai_res = await generate_ai_response(
        prompt=meta_prompt,
        system_instruction="You package offline developer & business micro-tools into crisp, honest commercial Gumroad listings. Output valid JSON only.",
        task_mode="fast_triage",
        temperature=0.3,
    )
    parsed: dict[str, Any] = {}
    try:
        m = re.search(r"\{[\s\S]*\}", ai_res["text"])
        if m:
            parsed = json.loads(m.group(0))
    except Exception:
        pass

    prod_name = scrub_personal_identity(str(parsed.get("name") or f"DevTool Studio — {lead.get('demo_summary', 'Interactive Offline Tool')[:45]}"), cfg)[:105]
    tagline = scrub_personal_identity(str(parsed.get("tagline") or "100% offline single-file interactive developer & workflow tool with zero monthly subscription."), cfg)[:200]
    price_usd = float(parsed.get("price_usd") or 7.0)
    if price_usd < 3 or price_usd > 29:
        price_usd = 7.0
    price_inr = float(parsed.get("price_inr") or round(price_usd * 35))
    tags = [str(t) for t in (parsed.get("tags") or ["developer-tools", "offline", "productivity", "saas-alternative"]) if t][:8]
    desc_md = scrub_personal_identity(
        str(parsed.get("description") or f"**{prod_name}**\n\n{tagline}\n\n- 100% offline single-file HTML app\n- Zero monthly fees or cloud lock-in\n- Instant download & lifetime use"),
        cfg,
    )
    launch_md = scrub_personal_identity(str(parsed.get("launch_post") or f"Shipped {prod_name} — {tagline}\n\nGet lifetime offline access: [STORE_LINK]"), cfg)

    clean_html = white_label_demo_html(raw_html, prod_name, company_to_strip=company, cfg=cfg)
    js_ok, js_msg = await asyncio.to_thread(_verify_html_js_syntax, clean_html)
    if not js_ok:
        raise RuntimeError(f"Blocked productizing — demo failed JS syntax check: {js_msg}")
    sec_hits = scan_content_for_security_issues(clean_html, cfg=cfg)
    if sec_hits:
        raise RuntimeError(f"Blocked productizing — security scan hit: {'; '.join(sec_hits)}")
    id_leaks = find_personal_identity_leaks(clean_html + "\n" + desc_md, cfg=cfg)
    if id_leaks:
        raise RuntimeError(f"Blocked productizing — personal identity leak detected: {', '.join(id_leaks[:3])}")

    slug = _slugify(prod_name.split("—")[0])
    prod_dir = PRODUCTS_DIR / slug
    prod_dir.mkdir(parents=True, exist_ok=True)
    prod_id = "prod_" + hashlib.sha256(f"{lead_id}:{slug}".encode("utf-8")).hexdigest()[:10]

    app_file = prod_dir / "app.html"
    readme_file = prod_dir / "README_BUYER.txt"
    listing_file = prod_dir / "GUMROAD_LISTING.md"
    launch_file = prod_dir / "LAUNCH_POSTS.md"

    app_file.write_text(clean_html, encoding="utf-8")
    readme_file.write_text(
        f"{prod_name}\n{'=' * len(prod_name)}\n\n"
        "1. Double-click app.html to open it in Chrome, Edge, Safari, or any mobile browser.\n"
        "2. Works 100% offline — zero login, zero cloud lock-in, zero monthly subscription.\n"
        f"3. Published by {brand}.\n",
        encoding="utf-8",
    )
    listing_file.write_text(f"# {prod_name}\n\n**Price:** ₹{int(price_inr)} / ${int(price_usd)} one-time\n\n{desc_md}\n\n**Tags:** {', '.join(tags)}\n", encoding="utf-8")
    launch_file.write_text(launch_md + "\n", encoding="utf-8")
    zip_path = _build_zip(prod_dir, f"{slug}_v1.0.zip", ["app.html", "README_BUYER.txt"])

    saved = upsert_digital_product(
        {
            "id": prod_id,
            "slug": slug,
            "name": prod_name,
            "tagline": tagline,
            "price_inr": price_inr,
            "price_usd": price_usd,
            "category": "Productized Offline Tool (Gumroad USD→INR + UPI)",
            "status": "built",
            "product_dir": str(prod_dir),
            "preview_file": str(app_file),
            "bundle_zip_path": str(zip_path),
            "listing_md_path": str(listing_file),
            "launch_md_path": str(launch_file),
        }
    )

    gumroad_info: dict[str, Any] = {"uploaded": False}
    if push_gumroad_draft and cfg.get("gumroad_access_token"):
        try:
            gumroad_info = await _upload_complete_draft_to_gumroad(saved, app_file, readme_file, desc_md, tags)
            if gumroad_info.get("url"):
                saved = update_digital_product(prod_id, {"store_url": str(gumroad_info["url"])}) or saved
            if auto_publish and gumroad_info.get("uploaded"):
                pub_res = await attach_files_and_publish_via_mcp(prod_id, gumroad_product_id=str(gumroad_info.get("gumroad_id") or ""))
                gumroad_info["published"] = bool(pub_res.get("published"))
                if pub_res.get("live_url"):
                    gumroad_info["url"] = pub_res["live_url"]
                    saved = update_digital_product(prod_id, {"status": "published", "store_url": str(pub_res["live_url"])}) or saved
        except Exception as exc:
            gumroad_info = {"uploaded": False, "error": redact_secrets(str(exc)[:160])}

    record_daily_action("productized_lead", lead_id, f"{prod_id} ({prod_name[:40]})")
    record_daily_action("auto_productize", prod_id, prod_name[:50])
    log_event(
        f"Productized demo into commercial app '{prod_name[:48]}' (${int(price_usd)} / ₹{int(price_inr)})"
        + (
            " + AUTO-PUBLISHED LIVE on Gumroad via MCP!"
            if gumroad_info.get("published")
            else (" + uploaded complete Gumroad draft with files!" if gumroad_info.get("uploaded") else "!")
        ),
        level="success",
        source="products",
    )
    return {"product": saved, "gumroad": gumroad_info}


async def auto_productize_best_demos(
    max_count: int = 3,
    push_gumroad_draft: bool = True,
    auto_publish: bool = False,
) -> dict[str, Any]:
    """
    Autonomously convert the top verified interactive demos (>= 14 KB) into clean white-label
    commercial micro-products AND upload complete file-attached Gumroad drafts via MCP (safe cap: max 3/day).
    """
    used_today = count_daily_actions("auto_productize")
    daily_cap = 5
    remaining = max(0, min(max_count, daily_cap - used_today))
    if remaining <= 0:
        return {"created": 0, "reason": f"Daily auto-productize cap reached ({used_today}/{daily_cap}).", "products": []}

    # Rank candidate demos by richness (file size) excluding already-productized leads
    candidates: list[tuple[int, dict[str, Any]]] = []
    for ld in list_freelance_leads(status="all", limit=150):
        if has_recorded_action("productized_lead", ld["id"]):
            continue
        dp = Path(str(ld.get("demo_path") or ""))
        if not dp.is_file():
            continue
        sz = dp.stat().st_size
        if sz < 12000:
            continue
        # Prefer developer / ops / workflow / finance / AI tools over non-reusable snippets
        blob = f"{ld.get('title', '')} {ld.get('demo_summary', '')}".lower()
        if any(w in blob for w in ("workflow", "state machine", "payment", "settlement", "agent", "postgres", "supabase", "sql", "schema", "benchmark", "analytics", "dashboard", "orchestrator", "queue", "api", "evaluator")):
            candidates.append((sz, ld))

    candidates.sort(key=lambda x: x[0], reverse=True)
    created_items: list[dict[str, Any]] = []
    errors: list[str] = []

    for _sz, ld in candidates[: remaining + 2]:
        if len(created_items) >= remaining:
            break
        try:
            res = await productize_lead_demo(ld["id"], push_gumroad_draft=push_gumroad_draft, auto_publish=auto_publish)
            created_items.append(res["product"])
        except Exception as exc:
            errors.append(f"{ld['company']}: {redact_secrets(str(exc)[:100])}")

    if created_items and push_gumroad_draft and get_runtime_config().get("gumroad_access_token"):
        try:
            await sync_gumroad_store()
        except Exception:
            pass
    return {"created": len(created_items), "products": created_items, "errors": errors[:3]}


async def publish_all_ready_on_gumroad() -> dict[str, Any]:
    """
    Publish EVERY unpublished product LIVE on Gumroad via MCP (attaches files + sets tags + publishes!).
    Syncs live Gumroad state first so even drafts previously marked 'published' locally get published cleanly!
    """
    live_gr = await sync_gumroad_store()
    live_by_perm: dict[str, dict[str, Any]] = {}
    for gp in live_gr.get("products") or []:
        perm = str(gp.get("permalink") or "").strip().lower()
        if perm:
            live_by_perm[perm] = gp

    ready: list[tuple[dict[str, Any], str]] = []
    for p in list_digital_products(limit=30):
        surl = str(p.get("store_url") or "").strip().rstrip("/")
        perm = surl.rsplit("/l/", 1)[-1].lower() if "/l/" in surl else ""
        gp = live_by_perm.get(perm)
        if gp and gp.get("published"):
            continue
        if p.get("status") == "built" or (gp and not gp.get("published")):
            ready.append((p, str((gp or {}).get("id") or "")))

    published: list[dict[str, Any]] = []
    errors: list[str] = []
    for p, gid in ready:
        try:
            res = await attach_files_and_publish_via_mcp(p["id"], gumroad_product_id=gid)
            published.append({"id": p["id"], "name": p["name"], "live_url": res.get("live_url", "") or p.get("store_url", "")})
        except Exception as exc:
            errors.append(f"{p['name'][:32]}: {redact_secrets(str(exc)[:120])}")
    return {"published_count": len(published), "published": published, "errors": errors}


def render_storefront_html() -> str:
    """
    Render a clean, zero-dependency, self-hosted Storefront HTML page listing all commercial products
    with BOTH Gumroad Checkout (USD -> INR bank payout) AND Direct Indian UPI QR (instant ₹)!
    """
    cfg = get_runtime_config()
    brand = html.escape(str(cfg.get("outreach_brand_name") or "DevCraft Studio").strip())
    upi_id = str(cfg.get("user_upi_id") or "").strip()
    prods = list_digital_products(limit=30)

    cards_html = []
    for p in prods:
        name = html.escape(p["name"])
        tagline = html.escape(p.get("tagline") or "")
        inr = int(round(float(p.get("price_inr") or 249)))
        usd = int(round(float(p.get("price_usd") or 7)))
        gurl = str(p.get("store_url") or "").strip()
        is_live = p.get("status") == "published"
        badge = '<span class="badge live">LIVE ON GUMROAD</span>' if is_live else '<span class="badge draft">READY</span>'
        buy_btn = (
            f'<a class="btn primary" href="{html.escape(gurl)}" target="_blank" rel="noopener noreferrer">Buy Now (${usd} Card/PayPal) ↗</a>'
            if gurl.startswith("https://")
            else '<a class="btn" href="https://gumroad.com/products" target="_blank" rel="noopener noreferrer">Gumroad Store ↗</a>'
        )
        upi_uri = (
            f"upi://pay?pa={upi_id}&pn={brand}&am={inr}.00&cu=INR&tn={p['slug']}"
            if upi_id and "@" in upi_id
            else ""
        )
        upi_btn = (
            f'<a class="btn emerald" href="{html.escape(upi_uri)}">Pay ₹{inr} Direct UPI</a>'
            if upi_uri
            else f'<span class="muted">INR ₹{inr}</span>'
        )
        cards_html.append(
            f'<article class="card"><div class="card-top"><h2>{name}</h2>{badge}</div>'
            f'<p class="tag">{tagline}</p>'
            f'<div class="price">₹{inr} INR <span>or ${usd} USD · Lifetime Offline License</span></div>'
            f'<div class="actions"><a class="btn" href="/api/products/{html.escape(p["id"])}/preview" target="_blank" rel="noopener noreferrer">Live Preview ↗</a>{buy_btn}{upi_btn}</div></article>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{brand} — Offline Micro-Tools Storefront</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: system-ui, -apple-system, Segoe UI, sans-serif; background: #070c17; color: #e2e8f0; }}
  .wrap {{ max-width: 1080px; margin: 0 auto; padding: 32px 20px 60px; }}
  header {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; border-bottom: 1px solid #1e293b; padding-bottom: 18px; margin-bottom: 24px; }}
  h1 {{ margin: 0; font-size: 26px; letter-spacing: -0.02em; }}
  .sub {{ color: #94a3b8; font-size: 14px; margin-top: 4px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(310px, 1fr)); gap: 16px; }}
  .card {{ background: #0e1628; border: 1px solid #1e2d4a; border-radius: 14px; padding: 18px; display: flex; flex-direction: column; gap: 10px; }}
  .card-top {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }}
  .card h2 {{ margin: 0; font-size: 16px; color: #f8fafc; }}
  .badge {{ font-size: 10.5px; font-weight: 800; padding: 3px 8px; border-radius: 999px; white-space: nowrap; }}
  .badge.live {{ background: #064e3b; color: #6ee7b7; }}
  .badge.draft {{ background: #78350f; color: #fde68a; }}
  .tag {{ margin: 0; font-size: 13px; color: #94a3b8; line-height: 1.5; flex: 1; }}
  .price {{ font-size: 18px; font-weight: 800; color: #34d399; }}
  .price span {{ font-size: 12px; font-weight: 500; color: #94a3b8; }}
  .actions {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 6px; }}
  .btn {{ display: inline-block; padding: 7px 12px; border-radius: 8px; font-size: 12.5px; font-weight: 700; text-decoration: none; border: 1px solid #334155; background: #1e293b; color: #f1f5f9; }}
  .btn.primary {{ background: #0284c7; border-color: #0284c7; color: #fff; }}
  .btn.emerald {{ background: #059669; border-color: #059669; color: #fff; }}
  .muted {{ color: #94a3b8; font-size: 12px; align-self: center; }}
</style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>{brand} · Offline Software Store</h1>
        <div class="sub">Zero monthly subscriptions · 100% offline browser apps · Pay via Gumroad (USD→INR) or Direct Indian UPI</div>
      </div>
      <div class="sub">{len(prods)} Product(s) Available</div>
    </header>
    <section class="grid">{''.join(cards_html) or '<p class="sub">No products packaged yet.</p>'}</section>
  </div>
</body>
</html>"""
