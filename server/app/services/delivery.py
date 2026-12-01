"""Outbound traveler notifications: e-mail through Azure Communication Services, Twilio SendGrid or SMTP,
and SMS through Twilio or Fast2SMS.

Only the registered contact travelers (four real addresses and numbers) are ever sent anything; every other
notification in the simulation is recorded but not transmitted. Azure e-mail is also rate limited (the service
allows 5 a minute and 10 an hour), so the window is tracked here and survives restarts through the delivery log.
"""
from __future__ import annotations

import html
import logging
import smtplib
import ssl
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

import httpx

from app.config import settings
from app.core.utils import iso, now, parse_dt
from app.data import db
from app.data import reference as ref

log = logging.getLogger("arro.delivery")
executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="delivery")
_record_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="delivery-record")
TIMEOUT_S = 20
HELP_DESK = "1800 200 4040"
BRAND = "Meridian Airways"

NOT_SENT = ("NOT_CONFIGURED", "SKIPPED", "RATE_LIMITED")


# ---- providers -----------------------------------------------------------------------------------------------
def _sms_provider() -> str | None:
    p = settings.sms_provider
    if p in ("twilio", "fast2sms"):
        return p
    if settings.twilio_account_sid and settings.twilio_auth_token and (settings.twilio_from or settings.twilio_messaging_service_sid):
        return "twilio"
    if settings.fast2sms_api_key:
        return "fast2sms"
    return None


_EMAIL_READY = {
    "azure": lambda: bool(settings.azure_email_connection_string and settings.azure_email_sender),
    "sendgrid": lambda: bool(settings.sendgrid_api_key and settings.sendgrid_from),
    "smtp": lambda: bool(settings.smtp_host and settings.smtp_from),
}
_EMAIL_LABEL = {"azure": "Azure", "sendgrid": "SendGrid", "smtp": "SMTP"}
_EMAIL_DISPLAY = {"azure": "Azure Communication Services", "sendgrid": "SendGrid", "smtp": "SMTP"}


def _email_provider() -> str | None:
    """EMAIL_PROVIDER forces one; otherwise the first configured of Azure, SendGrid and SMTP."""
    if settings.email_provider in _EMAIL_READY:
        return settings.email_provider
    return next((name for name, ready in _EMAIL_READY.items() if ready()), None)


def email_configured() -> bool:
    p = _email_provider()
    return bool(p and _EMAIL_READY[p]())


def sms_configured() -> bool:
    p = _sms_provider()
    if p == "twilio":
        return bool(settings.twilio_account_sid and settings.twilio_auth_token
                    and (settings.twilio_from or settings.twilio_messaging_service_sid))
    return p == "fast2sms" and bool(settings.fast2sms_api_key)


def allowed_recipients() -> set[str]:
    """E-mail goes only to these addresses: the four registered contacts unless EMAIL_ALLOWED_RECIPIENTS overrides."""
    raw = settings.email_allowed_recipients
    if raw:
        return {a.strip().lower() for a in raw.split(",") if a.strip()}
    return {c["email"].lower() for c in ref.CONTACT_PASSENGERS if c.get("email")}


class _Blocked(Exception):
    """Raised when the rate limit stops a send before it is attempted."""


class _SlidingLimit:
    """Per-minute and per-hour send budget. The window is rebuilt from the delivery log on first use because the
    development server restarts on every file change."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stamps: deque[float] = deque()
        self._seeded = False

    def _prepare(self) -> float:
        t = time.time()
        if not self._seeded:
            self._seeded = True
            found = []
            for stamp in db.email_attempt_times(_EMAIL_LABEL["azure"]):
                try:
                    found.append(parse_dt(stamp).timestamp())
                except Exception:  # noqa: BLE001
                    continue
            self._stamps = deque(sorted(s for s in found if s > t - 3600))
        while self._stamps and self._stamps[0] <= t - 3600:
            self._stamps.popleft()
        return t

    def usage(self) -> tuple[int, int]:
        with self._lock:
            t = self._prepare()
            return sum(1 for s in self._stamps if s > t - 60), len(self._stamps)

    def acquire(self) -> str | None:
        """Reserve one send. Returns None when allowed, otherwise the reason it is blocked."""
        with self._lock:
            t = self._prepare()
            minute = [s for s in self._stamps if s > t - 60]
            if len(minute) >= settings.azure_email_per_minute:
                return (f"Azure e-mail limit reached ({settings.azure_email_per_minute} a minute); "
                        f"retry in about {int(minute[0] + 60 - t) + 1} s")
            if len(self._stamps) >= settings.azure_email_per_hour:
                return (f"Azure e-mail limit reached ({settings.azure_email_per_hour} an hour); "
                        f"retry in about {int((self._stamps[0] + 3600 - t) // 60) + 1} min")
            self._stamps.append(t)
            return None


_azure_limit = _SlidingLimit()
_azure_client = None
_azure_lock = threading.Lock()


def status() -> dict:
    p = _email_provider()
    email = {"configured": email_configured(), "provider": _EMAIL_DISPLAY.get(p, "none"),
             "sender": {"azure": settings.azure_email_sender, "sendgrid": settings.sendgrid_from,
                        "smtp": settings.smtp_from}.get(p),
             "recipients": len(allowed_recipients())}
    if p == "azure":
        minute, hour = _azure_limit.usage()
        email["quota"] = {"per_minute": settings.azure_email_per_minute, "per_hour": settings.azure_email_per_hour,
                          "used_minute": minute, "used_hour": hour}
    return {"email": email, "sms": {"configured": sms_configured(), "provider": (_sms_provider() or "none").title()}}


def mask_email(addr: str) -> str:
    user, _, domain = addr.partition("@")
    return f"{user[:3]}{'*' * max(1, len(user) - 3)}@{domain}"


def mask_phone(phone: str) -> str:
    digits = "".join(c for c in phone if c.isdigit())[-10:]
    return f"+91 {digits[:2]}xxxxx{digits[-3:]}" if len(digits) == 10 else phone


def _result(channel: str, to: str, status_: str, detail: str = "", provider: str | None = None) -> dict:
    return {"channel": channel, "to": to, "status": status_, "detail": detail[:240], "provider": provider,
            "at": iso(now())}


# ---- e-mail content ------------------------------------------------------------------------------------------
# Wording per outcome: status chip, headline and what the traveler can do next. Nothing here promises more than
# the notification itself says; the personal details come from the record's own message.
_COPY = {
    "DELAYED": {
        "chip": "Schedule change", "fg": "#92400e", "bg": "#fef3c7", "headline": "Your flight is delayed",
        "steps": ["Check the latest departure time in Manage my trip before you leave for the airport.",
                  "If the delay affects a connecting journey, you can review your options there.",
                  f"Our help desk is available at any hour on {HELP_DESK}."],
    },
    "REBOOKED": {
        "chip": "Rebooked", "fg": "#1e40af", "bg": "#dbeafe", "headline": "You have been rebooked",
        "steps": ["No action is needed: your new flight is already arranged.",
                  "Review the new departure time in Manage my trip.",
                  "If the new flight does not suit you, you can choose another option there."],
    },
    "DIVERTED": {
        "chip": "Diversion update", "fg": "#9a3412", "bg": "#ffedd5", "headline": "Your flight has been diverted",
        "steps": ["A coach transfer to your destination has been arranged.",
                  "Follow announcements at the airport and check Manage my trip for updates.",
                  f"Our help desk is available at any hour on {HELP_DESK}."],
    },
    "UNACCOMMODATED": {
        "chip": "Cancellation", "fg": "#9f1239", "bg": "#ffe4e6", "headline": "Your flight has been cancelled",
        "steps": ["Open Manage my trip to choose a full refund or the next available day.",
                  "Please do not travel to the airport for the cancelled flight.",
                  f"Our help desk is available at any hour on {HELP_DESK}."],
    },
    "CROWD_ADVISORY": {
        "chip": "Airport advisory", "fg": "#115e59", "bg": "#ccfbf1", "headline": "A quicker way through security",
        "steps": ["Use the checkpoint and arrive by the time given above.",
                  "Keep your boarding pass and photo ID ready to speed up screening.",
                  f"Our help desk is available at any hour on {HELP_DESK}."],
    },
}
_DEFAULT_COPY = {"chip": "Notification", "fg": "#334155", "bg": "#e2e8f0", "headline": None,
                 "steps": [f"Our help desk is available at any hour on {HELP_DESK}."]}


def _plain_message(record: dict) -> str:
    """The message without its self-service link: the e-mail has its own button and link line."""
    from app.domain import notifications as nt  # imported here: notifications pulls in the whole data store

    return nt.strip_portal_link(record.get("message") or "")


def compose_email(record: dict, english: str | None = None) -> tuple[str, str, str]:
    """Build (subject, plain text, HTML) for one notification record."""
    copy = _COPY.get(record.get("outcome"), _DEFAULT_COPY)
    headline = copy["headline"] or record["subject"]
    message = _plain_message(record)
    link = record.get("self_service_url")
    trip, new_trip = record.get("trip") or "", record.get("new_trip") or ""
    details = [("Passenger", record["name"]), ("Booking reference", record["pnr"]),
               ("Your flight" if new_trip else "Flight", trip),
               ("New flight", new_trip)]
    details = [(k, v) for k, v in details if v]
    subject = f"{BRAND}: {record['subject']} - Booking {record['pnr']}"

    lines = [headline.upper(), "", message]
    if english:
        lines += ["", f"In English: {english}"]
    lines += ["", "Booking details"] + [f"  {k}: {v}" for k, v in details]
    lines += ["", "What happens next"] + [f"  - {s}" for s in copy["steps"]]
    if link:
        lines += ["", f"Manage your trip: {link}"]
    lines += ["", f"Help desk (24x7): {HELP_DESK}", "",
              f"{BRAND} - Chennai operations control centre. This is an automated message; please do not reply to it."]
    text = "\n".join(lines)

    esc = html.escape
    rows = "".join(
        f'<tr><td style="padding:7px 0;color:#64748b;font-size:13px;width:140px;vertical-align:top">{esc(k)}</td>'
        f'<td style="padding:7px 0;color:#0f172a;font-size:13px;font-weight:600">{esc(v)}</td></tr>'
        for k, v in details)
    steps = "".join(
        f'<tr><td style="padding:5px 12px 5px 0;vertical-align:top;color:#2563eb;font-size:14px;line-height:1.5">&#9679;</td>'
        f'<td style="padding:5px 0;color:#334155;font-size:14px;line-height:1.55">{esc(s)}</td></tr>'
        for s in copy["steps"])
    button = (f'<a href="{esc(link)}" style="display:inline-block;background:#1d4ed8;color:#ffffff;text-decoration:none;'
              f'padding:13px 26px;border-radius:8px;font-weight:600;font-size:14px">Manage my trip</a>') if link else ""
    translated = (f'<p style="margin:16px 0 0;padding:12px 14px;background:#f8fafc;border-radius:8px;color:#475569;'
                  f'font-size:13px;line-height:1.6"><strong>In English:</strong> {esc(english)}</p>') if english else ""
    preview = esc(message[:110])
    html_body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(subject)}</title></head>
<body style="margin:0;padding:0;background:#eef2f7;font-family:'Segoe UI',Helvetica,Arial,sans-serif">
<span style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent">{preview}</span>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef2f7;padding:28px 12px">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:580px;background:#ffffff;border-radius:14px;overflow:hidden;box-shadow:0 2px 10px rgba(15,23,42,.08)">
<tr><td style="background:#0b1f3a;padding:22px 28px">
<div style="font-size:12px;letter-spacing:.14em;text-transform:uppercase;color:#93c5fd;font-weight:600">{BRAND}</div>
<div style="font-size:12px;color:#94a3b8;margin-top:3px">Operations notice</div>
</td></tr>
<tr><td style="padding:28px 28px 8px">
<span style="display:inline-block;background:{copy['bg']};color:{copy['fg']};font-size:12px;font-weight:700;letter-spacing:.04em;padding:5px 12px;border-radius:999px">{esc(copy['chip'])}</span>
<h1 style="margin:14px 0 0;color:#0f172a;font-size:22px;line-height:1.3;font-weight:700">{esc(headline)}</h1>
</td></tr>
<tr><td style="padding:14px 28px 4px">
<p style="margin:0;color:#1e293b;font-size:15px;line-height:1.7">{esc(message)}</p>
{translated}
</td></tr>
<tr><td style="padding:18px 28px 0">
<div style="border:1px solid #e2e8f0;border-radius:10px;padding:6px 18px 8px">
<div style="padding-top:12px;color:#64748b;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase">Booking details</div>
<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="margin-top:4px">{rows}</table>
</div>
</td></tr>
<tr><td style="padding:22px 28px 0">
<div style="color:#64748b;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;margin-bottom:4px">What happens next</div>
<table role="presentation" cellpadding="0" cellspacing="0" width="100%">{steps}</table>
</td></tr>
<tr><td align="left" style="padding:26px 28px 30px">{button}</td></tr>
<tr><td style="padding:18px 28px;background:#f8fafc;border-top:1px solid #e2e8f0;color:#64748b;font-size:12px;line-height:1.6">
<strong style="color:#334155">Need help?</strong> Call our 24x7 help desk on {HELP_DESK}.<br>
This is an automated message from the {BRAND} Chennai operations control centre. Please do not reply to this e-mail.
</td></tr>
</table></td></tr></table></body></html>"""
    return subject, text, html_body


# ---- e-mail providers ----------------------------------------------------------------------------------------
def _send_azure(to: str, subject: str, text: str, html_body: str) -> str:
    global _azure_client
    reason = _azure_limit.acquire()
    if reason:
        raise _Blocked(reason)
    with _azure_lock:
        if _azure_client is None:
            from azure.communication.email import EmailClient

            _azure_client = EmailClient.from_connection_string(settings.azure_email_connection_string)
        client = _azure_client
    message = {
        "senderAddress": settings.azure_email_sender,
        "recipients": {"to": [{"address": to}]},
        "content": {"subject": subject, "plainText": text, "html": html_body},
    }
    result = client.begin_send(message).result(timeout=TIMEOUT_S) or {}
    state = str(result.get("status") or "")
    if state.lower() in ("failed", "canceled", "cancelled"):
        raise RuntimeError(f"Azure e-mail {state}: {result.get('error') or ''}".strip())
    return f"Azure Communication Services {result.get('id', '')} {state}".strip()


def _send_smtp(to: str, subject: str, text: str, html_body: str) -> str:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((settings.smtp_from_name, settings.smtp_from))
    msg["To"] = to
    msg["Message-ID"] = make_msgid(domain=settings.smtp_from.partition("@")[2] or None)
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=TIMEOUT_S, context=context)
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=TIMEOUT_S)
        server.starttls(context=context)
    with server:
        if settings.smtp_user and settings.smtp_password:
            server.login(settings.smtp_user, settings.smtp_password)
        server.send_message(msg)
    return f"via {settings.smtp_host}"


def _send_sendgrid(to: str, subject: str, text: str, html_body: str) -> str:
    payload = {
        "personalizations": [{"to": [{"email": to}]}],
        "from": {"email": settings.sendgrid_from, "name": settings.sendgrid_from_name},
        "subject": subject,
        "content": [{"type": "text/plain", "value": text}, {"type": "text/html", "value": html_body}],
    }
    resp = httpx.post("https://api.sendgrid.com/v3/mail/send", json=payload, timeout=TIMEOUT_S,
                      headers={"Authorization": f"Bearer {settings.sendgrid_api_key}"})
    if resp.status_code in (200, 201, 202):
        return f"SendGrid accepted {resp.headers.get('x-message-id', '')}".strip()
    try:
        errors = resp.json().get("errors") or []
        detail = "; ".join(e.get("message", "") for e in errors) or resp.text[:160]
    except ValueError:
        detail = resp.text[:160]
    raise RuntimeError(f"SendGrid {resp.status_code}: {detail}")


_EMAIL_SENDERS = {"azure": _send_azure, "sendgrid": _send_sendgrid, "smtp": _send_smtp}


def send_email(to: str, subject: str, text: str, html_body: str) -> dict:
    masked = mask_email(to)
    provider = _email_provider()
    if not email_configured():
        return _result("EMAIL", masked, "NOT_CONFIGURED",
                       "Set AZURE_COMMUNICATION_CONNECTION_STRING and AZURE_EMAIL_SENDER (or SendGrid / SMTP settings)")
    label = _EMAIL_LABEL[provider]
    if to.strip().lower() not in allowed_recipients():
        return _result("EMAIL", masked, "SKIPPED",
                       "Not a registered contact address: e-mail is limited to the four contact travelers", label)
    try:
        return _result("EMAIL", masked, "SENT", _EMAIL_SENDERS[provider](to, subject, text, html_body), label)
    except _Blocked as exc:
        log.info("E-mail to %s held back: %s", masked, exc)
        return _result("EMAIL", masked, "RATE_LIMITED", str(exc), label)
    except Exception as exc:  # noqa: BLE001
        log.warning("E-mail to %s failed: %s", masked, exc)
        return _result("EMAIL", masked, "FAILED", f"{type(exc).__name__}: {exc}", label)


# ---- SMS -----------------------------------------------------------------------------------------------------
def _send_twilio(phone: str, text: str) -> tuple[bool, str]:
    data = {"To": phone, "Body": text}
    if settings.twilio_messaging_service_sid:
        data["MessagingServiceSid"] = settings.twilio_messaging_service_sid
    else:
        data["From"] = settings.twilio_from
    url = f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/Messages.json"
    resp = httpx.post(url, data=data, auth=(settings.twilio_account_sid, settings.twilio_auth_token), timeout=TIMEOUT_S)
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if resp.status_code in (200, 201):
        return True, f"Twilio {body.get('sid', '')} {body.get('status', '')}".strip()
    return False, f"Twilio {resp.status_code}: {body.get('message') or resp.text[:160]}"


def _send_fast2sms(phone: str, text: str) -> tuple[bool, str]:
    digits = "".join(c for c in phone if c.isdigit())[-10:]
    payload = {"route": "q", "message": text, "numbers": digits, "flash": "0",
               "language": "english" if text.isascii() else "unicode"}
    resp = httpx.post("https://www.fast2sms.com/dev/bulkV2", data=payload,
                      headers={"authorization": settings.fast2sms_api_key}, timeout=TIMEOUT_S)
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code == 200 and body.get("return"):
        return True, f"Fast2SMS {body.get('request_id', '')}".strip()
    msg = body.get("message")
    return False, f"Fast2SMS {resp.status_code}: {msg if isinstance(msg, str) else msg or resp.text[:160]}"


def send_sms(phone: str, text: str) -> dict:
    masked = mask_phone(phone)
    if not sms_configured():
        return _result("SMS", masked, "NOT_CONFIGURED",
                       "Set TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN / TWILIO_FROM or FAST2SMS_API_KEY")
    try:
        ok, detail = (_send_twilio if _sms_provider() == "twilio" else _send_fast2sms)(phone, text)
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    if not ok:
        log.warning("SMS to %s failed: %s", masked, detail)
    return _result("SMS", masked, "SENT" if ok else "FAILED", detail, (_sms_provider() or "").title() or None)


def _sms_text(record: dict) -> str:
    text = record["message"]
    if record.get("self_service_url") and record["self_service_url"] not in text:
        text = f"{text} {record['self_service_url']}"
    return f"Meridian: {text}"


# ---- orchestration -------------------------------------------------------------------------------------------
def deliver(record: dict, passenger: dict, english: str | None = None) -> list[dict]:
    """Send one notification record by e-mail and SMS. Blocks until both attempts finish."""
    subject, text, html_body = compose_email(record, english)
    jobs = []
    if passenger.get("email"):
        jobs.append(executor.submit(send_email, passenger["email"], subject, text, html_body))
    if passenger.get("phone"):
        jobs.append(executor.submit(send_sms, passenger["phone"], _sms_text(record)))
    done, _ = wait(jobs, timeout=TIMEOUT_S + 10)
    results = [j.result() for j in jobs if j in done]
    record["deliveries"] = results
    record["status"] = _overall(results)
    db.log_delivery(record, results)
    return results


def dispatch(record: dict, passenger: dict, english: str | None = None) -> None:
    """Fire-and-forget delivery for long-lived contexts such as the voice session."""
    _record_pool.submit(deliver, record, dict(passenger), english)


def _overall(results: list[dict]) -> str:
    sent = sum(1 for r in results if r["status"] == "SENT")
    if sent and sent == len(results):
        return "SENT"
    if sent:
        return "PARTIAL"
    if results and all(r["status"] == "NOT_CONFIGURED" for r in results):
        return "NOT_CONFIGURED"
    if results and all(r["status"] in NOT_SENT for r in results):
        return "RATE_LIMITED" if any(r["status"] == "RATE_LIMITED" for r in results) else "SKIPPED"
    return "FAILED"


def deliver_many(items: list[tuple[dict, dict, str | None]]) -> dict:
    """Deliver several records in parallel; returns channel counts for the run summary."""
    jobs = [_record_pool.submit(deliver, rec, pax, english) for rec, pax, english in items]
    wait(jobs, timeout=TIMEOUT_S * 2)
    counts = {"email_sent": 0, "sms_sent": 0, "failed": 0, "not_configured": 0, "skipped": 0, "rate_limited": 0,
              "recipients": len(items)}
    for rec, _, _ in items:
        for r in rec.get("deliveries", []):
            if r["status"] == "SENT":
                counts["email_sent" if r["channel"] == "EMAIL" else "sms_sent"] += 1
            elif r["status"] == "FAILED":
                counts["failed"] += 1
            elif r["status"] == "SKIPPED":
                counts["skipped"] += 1
            elif r["status"] == "RATE_LIMITED":
                counts["rate_limited"] += 1
            else:
                counts["not_configured"] += 1
    return counts
