"""
Customers' emails to the connected Gmail, shown in the console's Support tab. Read only.

Gmail is asked only for messages from customers with a confirmed email, so the admin's other mail is
never fetched. Nothing is stored; the last answer is kept in memory for a minute.
"""

import base64
import html
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parseaddr
from typing import Any, Dict, List

import httpx

import gmail_sender
from database import get_db_connection

API = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
MAX_MESSAGES = 30
DAYS = 90
_EMAIL = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$")
_cache: Dict[str, Any] = {"key": None, "until": 0.0, "value": None}


class RepliesError(Exception):
    pass


def _customers(own_email: str) -> Dict[str, Dict[str, str]]:
    conn = get_db_connection()
    try:
        rows = conn.execute("SELECT id, email, full_name FROM users WHERE email IS NOT NULL "
                            "AND (email_verified = 1 OR auth_provider = 'google')").fetchall()
    finally:
        conn.close()
    out = {}
    for r in rows:
        email = (r["email"] or "").strip().lower()
        # Only plain addresses go into the Gmail search, so an odd one can't change what is searched.
        if _EMAIL.match(email) and email != own_email:
            out[email] = {"id": r["id"], "name": r["full_name"] or ""}
    return out


def _get(client: httpx.Client, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
    resp = client.get(url, params=params)
    if resp.status_code in (401, 403):
        print(f"[Replies] Gmail refused: {resp.status_code} {resp.text[:300]}")
        raise RepliesError("Gmail didn't allow reading. Press Allow and tick the box to read email.")
    if resp.status_code >= 400:
        print(f"[Replies] Gmail error: {resp.status_code} {resp.text[:300]}")
        raise RepliesError("Gmail didn't answer. Try again.")
    return resp.json()


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _parts(part: Dict[str, Any]):
    yield part
    for p in part.get("parts") or []:
        yield from _parts(p)


def _text(payload: Dict[str, Any]) -> str:
    found = {}
    for p in _parts(payload):
        kind, data = p.get("mimeType"), (p.get("body") or {}).get("data")
        if data and not p.get("filename") and kind in ("text/plain", "text/html") and kind not in found:
            found[kind] = _decode(data)
    if found.get("text/plain", "").strip():
        return found["text/plain"]
    page = re.sub(r"(?is)<(style|script|head|blockquote)\b.*?</\1>", "", found.get("text/html", ""))
    page = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr)>", "\n", page)
    return html.unescape(re.sub(r"(?s)<[^>]+>", "", page))


def _without_quote(text: str) -> str:
    """The customer's own words, without the email they answered underneath."""
    text = text.replace("\r\n", "\n").strip()
    cut = re.split(r"(?m)^(?:On [^\n]{5,200}(?:\n[^\n]{0,200})?wrote:|-{2,} ?Original Message ?-{2,}|_{20,}|>.*)\s*$", text, maxsplit=1)[0]
    return re.sub(r"\n{3,}", "\n\n", cut).strip() or text


def _message(raw: Dict[str, Any], customers: Dict[str, Dict[str, str]]):
    payload = raw.get("payload") or {}
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers") or []}
    email = parseaddr(headers.get("from", ""))[1].lower()
    person = customers.get(email)
    if not person:
        return None
    return {
        "id": raw["id"], "threadId": raw.get("threadId"), "userId": person["id"], "name": person["name"], "email": email,
        "subject": headers.get("subject", ""), "text": _without_quote(_text(payload))[:5000],
        "at": datetime.fromtimestamp(int(raw.get("internalDate", 0)) / 1000, timezone.utc).isoformat(),
        "unread": "UNREAD" in (raw.get("labelIds") or []),
        "files": sum(1 for p in _parts(payload) if p.get("filename")),
    }


def latest(refresh: bool = False) -> Dict[str, Any]:
    cfg = gmail_sender.load_config()
    if not cfg:
        return {"connected": False, "canRead": False, "messages": []}
    if not cfg.get("can_read"):
        return {"connected": True, "canRead": False, "messages": []}
    key = (cfg["email"], cfg.get("connected_at"))
    if not refresh and _cache["key"] == key and time.time() < _cache["until"]:
        return _cache["value"]
    token = gmail_sender._access_token(cfg)
    if not token:
        raise RepliesError("Gmail is no longer connected. Press Reconnect.")
    customers = _customers(cfg["email"])
    emails = sorted(customers)
    ids: List[str] = []
    try:
        with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=20.0) as client:
            groups = [emails[i:i + 40] for i in range(0, len(emails), 40)]
            with ThreadPoolExecutor(max_workers=6) as pool:
                for found in pool.map(lambda g: _get(client, API, {
                        "q": f"-in:sent -in:drafts newer_than:{DAYS}d from:({' OR '.join(g)})",
                        "maxResults": MAX_MESSAGES}), groups):
                    ids += [m["id"] for m in found.get("messages") or []]
                raws = list(pool.map(lambda i: _get(client, f"{API}/{i}", {"format": "full"}), dict.fromkeys(ids)))
    except httpx.HTTPError as e:
        print(f"[Replies] {e}")
        raise RepliesError("Gmail didn't answer. Try again.")
    messages = [m for m in (_message(r, customers) for r in raws) if m]
    messages.sort(key=lambda m: m["at"], reverse=True)
    value = {"connected": True, "canRead": True, "gmail": cfg["email"], "messages": messages[:MAX_MESSAGES]}
    _cache.update(key=key, until=time.time() + 60, value=value)
    return value
