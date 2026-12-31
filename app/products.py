from __future__ import annotations

import hashlib
import re
import time
import zipfile
from pathlib import Path
from typing import Any

from app.ai_router import generate_ai_response
from app.config import PRODUCTS_DIR, get_runtime_config
from app.db import (
    add_ledger_entry,
    get_digital_product,
    list_digital_products,
    log_event,
    update_digital_product,
    upsert_digital_product,
)


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "product").lower()).strip("-")
    return s[:48] or f"tool-{int(time.time())}"


def _build_product_zip(product_dir: Path, zip_name: str, include_files: list[str]) -> Path:
    zip_path = product_dir / zip_name
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname in include_files:
            fp = product_dir / fname
            if fp.is_file():
                zf.write(fp, arcname=fname)
    return zip_path


def ensure_default_products() -> list[dict[str, Any]]:
    """Package and register our built-in flagship commercial micro-product (IndiaBill Pro v1.0) on startup."""
    prod_dir = PRODUCTS_DIR / "indiabill-upi-kit"
    app_html = prod_dir / "app.html"
    if not app_html.is_file():
        return list_digital_products()

    # Auto-inject user's real UPI ID & Payee Name into buyer preview copy? Keep generic template in ZIP for buyers!
    zip_path = _build_product_zip(prod_dir, "IndiaBill_Pro_v1.0.zip", ["app.html", "README_BUYER.txt"])
    upsert_digital_product(
        {
            "id": "prod_indiabill_pro",
            "slug": "indiabill-upi-kit",
            "name": "IndiaBill Pro v1.0 — Offline GST & UPI QR Invoice Studio",
            "tagline": "Zero-subscription offline Indian GST/Freelance Invoice PDF + Scannable UPI QR + WhatsApp Reminder + ITR CSV Export.",
            "price_inr": 299.0,
            "price_usd": 9.0,
            "category": "Offline Web Tool (Sell on Gumroad / Topmate / Razorpay)",
            "status": "built",
            "product_dir": str(prod_dir),
            "preview_file": str(app_html),
            "bundle_zip_path": str(zip_path),
            "listing_md_path": str(prod_dir / "GUMROAD_LISTING.md"),
            "launch_md_path": str(prod_dir / "LAUNCH_POSTS.md"),
        }
    )
    return list_digital_products()


async def generate_new_micro_product(
    name: str,
    idea: str,
    price_inr: float = 299.0,
    price_usd: float = 9.0,
) -> dict[str, Any]:
    """
    Autonomous Micro-Product Factory:
    Builds a complete, zero-dependency single-file HTML/JS micro-tool + buyer README + Gumroad listing +
    launch posts + downloadable ZIP ready to publish & sell!
    """
    cfg = get_runtime_config()
    payee = cfg["user_payee_name"] or "Nilanjan Guha"
    slug = _slugify(name)
    prod_dir = PRODUCTS_DIR / slug
    prod_dir.mkdir(parents=True, exist_ok=True)
    prod_id = "prod_" + hashlib.sha256(f"{slug}:{time.time()}".encode()).hexdigest()[:10]

    code_prompt = (
        f"Build a commercial-grade, 100% offline, single-file HTML5 + CSS + vanilla JS web micro-tool named '{name}'.\n"
        f"Product Idea & Features: {idea}\n"
        "STRICT REQUIREMENTS:\n"
        "- Zero external CDN scripts/CSS (must work 100% offline when double-clicked).\n"
        "- Clean executive UI, real working logic, localStorage persistence, export/copy functionality, zero broken buttons.\n"
        "- Output ONLY the complete HTML file inside ```html ... ```."
    )
    code_res = await generate_ai_response(
        prompt=code_prompt,
        system_instruction="You build ship-ready commercial single-file HTML/JS micro-products with zero bugs.",
        task_mode="coding",
        temperature=0.25,
    )
    raw = code_res["text"].strip()
    m = re.search(r"```html\s*\r?\n([\s\S]*?)\r?\n```", raw, re.IGNORECASE)
    html_code = m.group(1).strip() if m else raw
    if "<html" not in html_code.lower():
        raise RuntimeError("AI did not return a valid HTML micro-product — please retry.")
    # Security sanitize AI-generated product HTML: strip external CDN scripts, frames, and local API hooks
    html_code = re.sub(r"<script\b[^>]*\bsrc\s*=\s*['\"]?https?://[^>]*>[\s\S]*?</script>", "", html_code, flags=re.IGNORECASE)
    html_code = re.sub(r"<(?:iframe|object|embed|base)\b[^>]*>[\s\S]*?</(?:iframe|object|embed)>", "", html_code, flags=re.IGNORECASE)
    html_code = re.sub(r"<(?:iframe|object|embed|base)\b[^>]*/?>", "", html_code, flags=re.IGNORECASE)
    html_code = re.sub(r"\b(?:https?://(?:127\.0\.0\.1|localhost)(?::\d+)?|/api/[a-z0-9_/\-]+)", "#local-disabled", html_code, flags=re.IGNORECASE)

    app_file = prod_dir / "app.html"
    app_file.write_text(html_code + "\n", encoding="utf-8")

    readme_file = prod_dir / "README_BUYER.txt"
    readme_file.write_text(
        f"{name}\n{'=' * len(name)}\n\n1. Double-click app.html in Chrome, Edge, Safari, or mobile browser.\n"
        f"2. Runs 100% offline with local privacy.\n3. Built by {payee}.\n",
        encoding="utf-8",
    )

    copy_prompt = (
        f"Write crisp, zero-hype Gumroad/Topmate sales listing copy AND 2 short launch posts (Reddit + X) for:\n"
        f"Product: {name} | Price: ₹{int(price_inr)} / ${int(price_usd)} one-time\nIdea: {idea}\n"
        "Separate with `===LAUNCH===` so the first part is the store listing and the second part is the launch posts."
    )
    copy_res = await generate_ai_response(
        prompt=copy_prompt,
        system_instruction="You write concise, honest developer product copy.",
        task_mode="writing",
        temperature=0.35,
    )
    parts = copy_res["text"].split("===LAUNCH===", 1)
    listing_file = prod_dir / "GUMROAD_LISTING.md"
    launch_file = prod_dir / "LAUNCH_POSTS.md"
    listing_file.write_text(parts[0].strip() + "\n", encoding="utf-8")
    launch_file.write_text((parts[1].strip() if len(parts) > 1 else parts[0].strip()) + "\n", encoding="utf-8")

    zip_path = _build_product_zip(prod_dir, f"{slug}_v1.0.zip", ["app.html", "README_BUYER.txt"])
    saved = upsert_digital_product(
        {
            "id": prod_id,
            "slug": slug,
            "name": name.strip()[:120],
            "tagline": idea.strip()[:220],
            "price_inr": float(price_inr),
            "price_usd": float(price_usd),
            "category": "AI-Built Offline Micro-Tool",
            "status": "built",
            "product_dir": str(prod_dir),
            "preview_file": str(app_file),
            "bundle_zip_path": str(zip_path),
            "listing_md_path": str(listing_file),
            "launch_md_path": str(launch_file),
        }
    )
    log_event(f"Built & packaged new digital micro-product: '{name}' ({zip_path.name})!", level="success", source="products")
    return saved


def record_product_sale(product_id: str, amount_inr: float, buyer_note: str = "") -> dict[str, Any]:
    prod = get_digital_product(product_id)
    if not prod:
        raise ValueError("Product not found")
    amt = max(0.0, float(amount_inr))
    if amt <= 0:
        raise ValueError("Sale amount must be > 0")
    new_sales = int(prod.get("sales_count") or 0) + 1
    new_rev = round(float(prod.get("revenue_inr") or 0) + amt, 2)
    updated = update_digital_product(product_id, {"sales_count": new_sales, "revenue_inr": new_rev})
    add_ledger_entry(
        entry_type="client_earning",
        amount_inr=amt,
        note=f"Product Sale ({prod['name'][:36]}): {buyer_note or 'Verified Gumroad/UPI Sale'}",
        verification_source="manual_upi_confirmed",
        currency="INR",
    )
    log_event(f"Recorded verified ₹{amt:,.2f} product sale for '{prod['name'][:40]}'!", level="success", source="products")
    return updated or prod
