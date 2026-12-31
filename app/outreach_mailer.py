from __future__ import annotations

import asyncio
import email
import imaplib
import re
import smtplib
import ssl
import time
from email.header import decode_header
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from typing import Any

from app.config import get_runtime_config, redact_secrets
from app.db import (
    count_daily_actions,
    get_freelance_lead,
    has_recorded_action,
    list_freelance_leads,
    log_event,
    record_daily_action,
    update_freelance_lead,
    utc_now,
)
from app.demo_publisher import (
    find_personal_identity_leaks,
    publish_demo_publicly,
    scrub_personal_identity,
)


def is_outreach_mailbox_ready(cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
    c = cfg or get_runtime_config()
    sender = (c.get("outreach_from_email") or "").strip()
    personal = (c.get("user_gmail_address") or "").strip()
    smtp_pass = (c.get("outreach_smtp_pass") or "").strip()
    if not sender:
        return False, "Set a dedicated separate OUTREACH_FROM_EMAIL (NOT your personal Gmail) in Engine B -> Outreach Setup."
    if personal and sender.lower() == personal.lower():
        return False, "Blocked: OUTREACH_FROM_EMAIL matches your personal Gmail! Use a separate outreach mailbox to keep your identity private."
    if not smtp_pass:
        return False, "Set OUTREACH_SMTP_PASS (App Password for your separate outreach mailbox) to enable autonomous sending & reply tracking."
    return True, ""


def build_anonymous_email_content(lead: dict[str, Any], cfg: dict[str, Any] | None = None) -> tuple[str, str]:
    """
    Build a 100% anonymous, zero-personal-identity outreach email containing ONLY the concise pitch,
    studio brand sign-off, and live read-only public demo link (NEVER personal name, personal email, or GitHub URL).
    """
    c = cfg or get_runtime_config()
    brand = str(c.get("outreach_brand_name") or "DevCraft Studio").strip()
    raw_subj = str(lead.get("pitch_subject") or f"Working prototype for {lead.get('company') or 'your project'}")
    raw_body = str(lead.get("pitch_text") or "").strip()
    subj = scrub_personal_identity(raw_subj, c)[:120]
    body = scrub_personal_identity(raw_body, c)

    pub_url = str(lead.get("public_demo_url") or "").strip()
    if pub_url.startswith("https://") and pub_url not in body:
        body = f"{body}\n\nInteractive read-only preview: {pub_url}"

    if brand.lower() not in body.lower():
        body = f"{body}\n\nBest,\n{brand}"
    else:
        if not re.search(r"(?:best|regards|thanks)[,\s]*$", body.splitlines()[-1] if body else "", re.I):
            body = f"{body}\n\nBest,\n{brand}"

    # Final hard privacy assertion: never allow personal identity or localhost links out!
    body = re.sub(r"https?://(?:127\.0\.0\.1|localhost)(?::\d+)?[^\s]*", "", body, flags=re.IGNORECASE).strip()
    leaks = find_personal_identity_leaks(f"{subj}\n{body}", c)
    if leaks:
        raise ValueError(f"Privacy shield blocked outbound email (personal identity detected: {', '.join(leaks[:3])})")
    return subj, body


def _send_smtp_sync(
    host: str,
    port: int,
    user: str,
    password: str,
    from_name: str,
    from_email: str,
    to_email: str,
    subject: str,
    body: str,
) -> str:
    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_email))
    msg["To"] = to_email
    msg["Subject"] = subject
    msg["Reply-To"] = from_email
    domain = from_email.split("@", 1)[-1] if "@" in from_email else "outreach.local"
    msg_id = make_msgid(domain=domain)
    msg["Message-ID"] = msg_id
    msg.set_content(body, charset="utf-8")

    context = ssl.create_default_context()
    if int(port) == 465:
        with smtplib.SMTP_SSL(host, int(port), timeout=20, context=context) as server:
            server.login(user, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, int(port), timeout=20) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(user, password)
            server.send_message(msg)
    return msg_id


async def send_outreach_email(lead_id: str, force: bool = False) -> dict[str, Any]:
    """
    Autonomously send a 100% anonymous outreach email from your separate dedicated mailbox (SMTP),
    embedding the read-only public demo link and recording full sent metadata for reply tracking!
    """
    cfg = get_runtime_config()
    ready, err = is_outreach_mailbox_ready(cfg)
    if not ready:
        raise ValueError(err)

    lead = get_freelance_lead(lead_id)
    if not lead:
        raise ValueError("Lead not found")

    to_email = str(lead.get("contact_email") or "").strip()
    if not to_email or "@" not in to_email:
        raise ValueError("This lead does not have a direct contact email address.")

    if not force:
        if lead.get("sent_at") or has_recorded_action("outreach_email", to_email.lower()):
            return {"sent": False, "reason": f"Already emailed {to_email} (duplicate blocked)."}
        cap = int(cfg.get("outreach_daily_email_cap") or 5)
        used = count_daily_actions("outreach_email")
        if used >= cap:
            return {"sent": False, "reason": f"Daily outreach email cap reached ({used}/{cap})."}

    # Try publishing public read-only demo right before sending if configured & not published yet
    if lead.get("public_slug") and not lead.get("public_demo_url"):
        pub = await publish_demo_publicly(str(lead["public_slug"]))
        if pub.get("public_url"):
            lead = update_freelance_lead(lead_id, {"public_demo_url": pub["public_url"]}) or lead

    subject, body = build_anonymous_email_content(lead, cfg)
    brand = str(cfg.get("outreach_brand_name") or "DevCraft Studio").strip()
    from_email = str(cfg["outreach_from_email"]).strip()
    smtp_host = str(cfg.get("outreach_smtp_host") or "smtp.gmail.com").strip()
    smtp_port = int(cfg.get("outreach_smtp_port") or 587)
    smtp_user = str(cfg.get("outreach_smtp_user") or from_email).strip()
    smtp_pass = str(cfg.get("outreach_smtp_pass") or "").strip()

    try:
        msg_id = await asyncio.to_thread(
            _send_smtp_sync,
            smtp_host,
            smtp_port,
            smtp_user,
            smtp_pass,
            brand,
            from_email,
            to_email,
            subject,
            body,
        )
    except Exception as exc:
        raise RuntimeError(f"SMTP send failed: {redact_secrets(str(exc)[:200])}") from exc

    now = utc_now()
    record_daily_action("outreach_email", to_email.lower(), f"{lead['company']} ({subject[:40]})")
    updated = update_freelance_lead(
        lead_id,
        {
            "status": "pitched",
            "sent_from_email": from_email,
            "sent_message_id": msg_id,
            "sent_subject": subject,
            "sent_body": body,
            "sent_at": now,
        },
    )
    log_event(
        f"Outreach email SENT anonymously from {from_email} to {to_email} ({lead['company']})!",
        level="success",
        source="outreach",
    )
    return {"sent": True, "lead": updated, "message_id": msg_id, "from": from_email, "to": to_email}


def _decode_mime_header(raw: str) -> str:
    if not raw:
        return ""
    parts = decode_header(raw)
    out: list[str] = []
    for val, enc in parts:
        if isinstance(val, bytes):
            out.append(val.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(str(val))
    return "".join(out).strip()


def _extract_plain_body(msg: email.message.Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = str(part.get("Content-Disposition") or "").lower()
            if ctype == "text/plain" and "attachment" not in disp:
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or "utf-8", errors="replace").strip()
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            if ctype == "text/html":
                payload = part.get_payload(decode=True)
                if payload:
                    txt = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                    return re.sub(r"<[^>]+>", " ", txt).strip()
        return ""
    payload = msg.get_payload(decode=True)
    if not payload:
        return str(msg.get_payload() or "").strip()
    return payload.decode(msg.get_content_charset() or "utf-8", errors="replace").strip()


def _fetch_imap_messages_sync(host: str, port: int, user: str, password: str, max_msgs: int = 40) -> list[dict[str, str]]:
    """Read recent inbox messages over TLS IMAP (strictly read-only — never marks, moves, or deletes mail)."""
    ctx = ssl.create_default_context()
    items: list[dict[str, str]] = []
    with imaplib.IMAP4_SSL(host, int(port), ssl_context=ctx) as imap:
        imap.login(user, password)
        typ, _ = imap.select("INBOX", readonly=True)
        if typ != "OK":
            return []
        typ, data = imap.search(None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return []
        seq_nums = data[0].split()[-max_msgs:]
        for num in reversed(seq_nums):
            ftyp, fdata = imap.fetch(num, "(RFC822)")
            if ftyp != "OK" or not fdata:
                continue
            raw_bytes = b""
            for part in fdata:
                if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                    raw_bytes = bytes(part[1])
                    break
            if not raw_bytes:
                continue
            msg = email.message_from_bytes(raw_bytes)
            from_addr = parseaddr(str(msg.get("From") or ""))[1].strip().lower()
            subj = _decode_mime_header(str(msg.get("Subject") or ""))[:180]
            in_reply_to = str(msg.get("In-Reply-To") or "").strip()
            refs = str(msg.get("References") or "").strip()
            msg_date = str(msg.get("Date") or "").strip()[:40]
            body = re.sub(r"\s+", " ", _extract_plain_body(msg))[:1400]
            items.append(
                {
                    "from": from_addr,
                    "subject": subj,
                    "in_reply_to": in_reply_to,
                    "references": refs,
                    "date": msg_date,
                    "body": body,
                }
            )
    return items


async def sync_outreach_replies() -> dict[str, Any]:
    """
    Poll your separate outreach mailbox over read-only TLS IMAP, match client replies to sent leads,
    record exact reply text, and trigger green `CLIENT REPLIED!` alerts in the dashboard!
    """
    cfg = get_runtime_config()
    ready, err = is_outreach_mailbox_ready(cfg)
    if not ready:
        return {"checked": False, "new_replies": 0, "reason": err}

    from_email = str(cfg["outreach_from_email"]).strip().lower()
    imap_host = str(cfg.get("outreach_imap_host") or "imap.gmail.com").strip()
    imap_port = int(cfg.get("outreach_imap_port") or 993)
    imap_user = str(cfg.get("outreach_imap_user") or cfg.get("outreach_smtp_user") or from_email).strip()
    imap_pass = str(cfg.get("outreach_imap_pass") or cfg.get("outreach_smtp_pass") or "").strip()

    sent_leads = [
        ld for ld in list_freelance_leads(status="all", limit=120)
        if ld.get("sent_at") or ld.get("status") in {"pitched", "replied", "won"}
    ]
    if not sent_leads:
        return {"checked": True, "messages_scanned": 0, "new_replies": 0}

    try:
        inbox = await asyncio.to_thread(_fetch_imap_messages_sync, imap_host, imap_port, imap_user, imap_pass, 40)
    except Exception as exc:
        msg = redact_secrets(str(exc)[:180])
        log_event(f"Outreach IMAP reply sync error: {msg}", level="warn", source="outreach")
        return {"checked": False, "new_replies": 0, "error": msg}

    new_replies = 0
    for ld in sent_leads:
        target_email = str(ld.get("contact_email") or "").strip().lower()
        target_dom = target_email.split("@", 1)[-1] if "@" in target_email else ""
        sent_mid = str(ld.get("sent_message_id") or "").strip()
        sent_subj = str(ld.get("sent_subject") or ld.get("pitch_subject") or "").strip().lower()

        matched_msgs: list[dict[str, str]] = []
        for m in inbox:
            mf = m["from"]
            if not mf or mf == from_email or "mailer-daemon" in mf or "postmaster" in mf:
                continue
            by_id = bool(sent_mid and (sent_mid in m["in_reply_to"] or sent_mid in m["references"]))
            by_sender = bool(target_email and mf == target_email)
            by_dom_subj = bool(
                target_dom
                and target_dom not in {"gmail.com", "protonmail.com", "icloud.com", "yahoo.com", "outlook.com"}
                and mf.endswith(f"@{target_dom}")
                and sent_subj
                and sent_subj[:22] in m["subject"].lower()
            )
            if by_id or by_sender or by_dom_subj:
                matched_msgs.append(m)

        if matched_msgs:
            latest = matched_msgs[0]
            prev_cnt = int(ld.get("reply_count") or 0)
            if len(matched_msgs) > prev_cnt or not ld.get("reply_snippet"):
                update_freelance_lead(
                    ld["id"],
                    {
                        "status": "replied" if ld.get("status") not in {"won", "paid"} else ld["status"],
                        "reply_count": len(matched_msgs),
                        "reply_from": latest["from"],
                        "reply_subject": latest["subject"],
                        "reply_snippet": latest["body"][:1200],
                        "reply_received_at": latest["date"] or utc_now(),
                    },
                )
                if len(matched_msgs) > prev_cnt:
                    new_replies += 1
                    log_event(
                        f"CLIENT REPLIED! {ld['company']} ({latest['from']}): '{latest['body'][:90]}'",
                        level="success",
                        source="outreach",
                    )

    return {"checked": True, "messages_scanned": len(inbox), "new_replies": new_replies, "checked_at": time.strftime("%H:%M:%S")}


async def auto_send_ready_outreach(max_count: int = 2) -> dict[str, Any]:
    """Autonomously send ready anonymous emails (up to daily cap) when Outreach Auto-Send is ON and separate mailbox is configured."""
    cfg = get_runtime_config()
    ready, err = is_outreach_mailbox_ready(cfg)
    if not ready:
        return {"sent": 0, "skipped_reason": err}

    candidates = [
        ld for ld in list_freelance_leads(status="pitch_ready", limit=20)
        if str(ld.get("contact_email") or "").strip() and not ld.get("sent_at")
    ][:max_count]

    sent = 0
    for ld in candidates:
        try:
            res = await send_outreach_email(ld["id"], force=False)
            if res.get("sent"):
                sent += 1
                await asyncio.sleep(2.0)
        except Exception as exc:
            log_event(f"Outreach auto-send skipped for '{ld['company']}': {redact_secrets(str(exc)[:140])}", level="warn", source="outreach")
    return {"sent": sent}
