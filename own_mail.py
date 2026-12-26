"""
Sends emails from our own address (OWN_MAIL_FROM, e.g. info@easecreativesuite.com) through Brevo's HTTPS API.

Set OWN_MAIL_KEY and OWN_MAIL_FROM on Render. Nothing is sent this way until Brevo reports the domain as
authenticated; until then the connected Gmail keeps sending.

These are separate names from BREVO_API_KEY / FROM_EMAIL on purpose: those two also switch on the sign-in alerts and
the "confirm your email first" rule (email_service.is_smtp_configured).
"""

import os
import time
from typing import Any, Dict

import httpx

KEY = "".join(os.environ.get("OWN_MAIL_KEY", "").split())
FROM = os.environ.get("OWN_MAIL_FROM", "").strip().lower()
REPLY_TO = os.environ.get("OWN_MAIL_REPLY_TO", "").strip() or "easecreativesuite@gmail.com"
NAME = "Ease Creative Suite"
DAILY_LIMIT = 250  # Brevo's free plan allows 300 a day; the rest is for password reset codes
API = "https://api.brevo.com/v3"

_ready: Dict[str, Any] = {"until": 0.0, "ok": False, "problem": ""}


class MailRefused(Exception):
    """The service refuses all mail right now (key, address or limit), so trying the next customer is pointless."""


def _headers() -> Dict[str, str]:
    return {"api-key": KEY, "accept": "application/json"}


def _refusal(resp) -> str:
    if resp.status_code in (401, 403):
        # Also Brevo's answer to a server address it doesn't know yet; its own words tell the two apart.
        return f"Brevo refused the key or our server: {resp.text[:200]}"
    if resp.status_code == 402:
        return "Brevo has no emails left for today."
    if resp.status_code == 429:
        return "Brevo's limit is reached. Try again later."
    return f"Brevo is not answering properly (HTTP {resp.status_code})."


def state(force: bool = False) -> Dict[str, Any]:
    """{'address', 'ready', 'problem'}. Ready is remembered for 10 minutes, a problem for 1."""
    if not (KEY and "@" in FROM):
        return {"address": "", "ready": False, "problem": ""}
    if force or time.time() >= _ready["until"]:
        ok, problem = False, ""
        try:
            resp = httpx.get(f"{API}/senders/domains", headers=_headers(), timeout=10.0)
            if resp.status_code != 200:
                problem = _refusal(resp)
            else:
                domain = FROM.split("@", 1)[1]
                ok = any(str(d.get("domain_name", "")).lower() == domain and d.get("authenticated") is True
                         for d in resp.json().get("domains") or [])
                problem = "" if ok else f"{domain} is not approved in Brevo yet"
        except Exception as e:
            print(f"[OwnMail] check error: {e}")
            problem = "Could not reach Brevo"
        _ready.update(ok=ok, problem=problem, until=time.time() + (600 if ok else 60))
    return {"address": FROM, "ready": _ready["ok"], "problem": _ready["problem"]}


def is_ready() -> bool:
    return state()["ready"]


def send(to: str, subject: str, plain_text: str, html_body: str) -> bool:
    """False when this one email failed; MailRefused when none would go through."""
    try:
        resp = httpx.post(f"{API}/smtp/email", headers=_headers(), timeout=20.0, json={
            "sender": {"name": NAME, "email": FROM}, "replyTo": {"email": REPLY_TO, "name": NAME},
            "to": [{"email": to}], "subject": subject, "htmlContent": html_body, "textContent": plain_text})
    except Exception as e:
        print(f"[OwnMail] send error to {to}: {e}")
        return False
    if resp.status_code < 300:
        return True
    print(f"[OwnMail] send to {to} failed: {resp.status_code} {resp.text[:300]}")
    if resp.status_code in (401, 402, 403, 429) or resp.status_code >= 500:
        _ready["until"] = 0.0
        raise MailRefused(_refusal(resp))
    return False
