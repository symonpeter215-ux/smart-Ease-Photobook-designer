"""
"New version" emails to customers, sent from our own address (own_mail) or, until that is ready, the admin's Gmail.

The admin starts a campaign (app, version, what's new, download link) from the console. The server
sends it in the background to every customer with a confirmed email who hasn't unsubscribed, at most
DAILY_LIMIT a day (a normal Gmail account allows about 500 and password reset codes need some room).
When the day's limit is reached the campaign waits; the admin presses "Send the rest" on a later day.
Progress is stored in app_settings (MongoDB and SQLite) so a server restart doesn't lose it.

The same sender also carries free-text messages to all customers (kind "message": subject, text, optional
link). Only one campaign runs at a time, and both kinds share the daily limit and the unsubscribe list.

Every campaign is kept in a history. Emails carry a tiny picture whose address is signed for that person and
campaign; when their mail app loads it, the email counts as opened (a guide: some mail apps block or preload it).
The sender's own Sent folder loads them too, many at once; such bursts are not counted (_without_bursts).
"""

import hashlib
import hmac
import html
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from database import get_db_connection
from mongo_db import get_mongo_db
import gmail_sender
import own_mail

DAILY_LIMIT = 450  # from Gmail; own_mail has its own
BURST_SECONDS, BURST_PEOPLE = 10, 5
_STATE_KEY = "release_mail"
_SECRET_KEY = "release_mail_secret"
_lock = threading.Lock()
_sending = {"active": False}


# ---------- Storage ----------

def _read_setting(key: str) -> Optional[Dict[str, Any]]:
    db = get_mongo_db()
    if db is not None:
        try:
            doc = db["app_settings"].find_one({"_id": key})
            if doc:
                return json.loads(doc["value"]) if "value" in doc else {k: v for k, v in doc.items() if k != "_id"}
        except Exception as e:
            print(f"[ReleaseMail] settings read error: {e}")
    conn = get_db_connection()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)")
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None
    finally:
        conn.close()


def _write_setting(key: str, value: Dict[str, Any]):
    text = json.dumps(value)
    db = get_mongo_db()
    if db is not None:
        try:
            db["app_settings"].replace_one({"_id": key}, {"_id": key, "value": text}, upsert=True)
        except Exception as e:
            print(f"[ReleaseMail] settings write error: {e}")
    conn = get_db_connection()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)")
        with conn:
            conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)", (key, text))
    finally:
        conn.close()


def _state() -> Dict[str, Any]:
    return _read_setting(_STATE_KEY) or {}


def _secret() -> str:
    s = _read_setting(_SECRET_KEY)
    if not s or not s.get("secret"):
        s = {"secret": secrets.token_hex(32)}
        _write_setting(_SECRET_KEY, s)
    return s["secret"]


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _sent_today(state: Dict[str, Any]) -> int:
    return int(state.get("day_count", 0)) if state.get("day") == _today() else 0


# ---------- Who sends ----------

def can_send() -> bool:
    return own_mail.is_ready() or gmail_sender.is_configured()


def daily_limit() -> int:
    return own_mail.DAILY_LIMIT if own_mail.is_ready() else DAILY_LIMIT


def _deliver(to: str, subject: str, plain: str, body: str, unsub: str) -> bool:
    if own_mail.is_ready():
        return own_mail.send(to, subject, plain, body)
    return gmail_sender.send(to, subject, plain, body, headers={"List-Unsubscribe": f"<{unsub}>"})


# ---------- Recipients and unsubscribe ----------

def _ensure_optout_column(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "release_emails_opt_out" not in cols:
        with conn:
            conn.execute("ALTER TABLE users ADD COLUMN release_emails_opt_out INTEGER DEFAULT 0")


def recipients() -> List[Dict[str, str]]:
    """Customers with a confirmed email (Google sign-in or the emailed code) who haven't unsubscribed."""
    conn = get_db_connection()
    try:
        _ensure_optout_column(conn)
        rows = conn.execute(
            "SELECT id, email, full_name FROM users WHERE email IS NOT NULL AND email != '' "
            "AND (email_verified = 1 OR auth_provider = 'google') AND COALESCE(release_emails_opt_out, 0) = 0"
        ).fetchall()
    finally:
        conn.close()
    seen, out = set(), []
    for r in rows:
        email = (r["email"] or "").strip().lower()
        if email and email not in seen:
            seen.add(email)
            out.append({"id": r["id"], "email": email, "name": r["full_name"] or ""})
    return out


def unsubscribe_token(user_id: str) -> str:
    return hmac.new(_secret().encode(), f"unsub:{user_id}".encode(), hashlib.sha256).hexdigest()[:32]


def unsubscribe(user_id: str, token: str) -> bool:
    if not user_id or not hmac.compare_digest(unsubscribe_token(user_id), token or ""):
        return False
    conn = get_db_connection()
    try:
        _ensure_optout_column(conn)
        with conn:
            conn.execute("UPDATE users SET release_emails_opt_out = 1 WHERE id = ?", (user_id,))
    finally:
        conn.close()
    db = get_mongo_db()
    if db is not None:
        try:
            db["users"].update_one({"_id": user_id}, {"$set": {"release_emails_opt_out": 1}})
        except Exception as e:
            print(f"[ReleaseMail] unsubscribe mongo error: {e}")
    return True


# ---------- History and opens ----------

def _campaign_id(campaign: Dict[str, Any]) -> str:
    """Campaigns from before the history have no id (and no opens); their start time stands in for it."""
    return campaign.get("id") or "old-" + "".join(c for c in campaign.get("createdAt", "") if c.isdigit())


def _history_tables(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS email_campaigns (id TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS email_opens (campaign_id TEXT, user_id TEXT, opened_at TEXT, "
                 "PRIMARY KEY (campaign_id, user_id))")


def _archive(campaign: Dict[str, Any]):
    cid, text = _campaign_id(campaign), json.dumps(campaign)
    db = get_mongo_db()
    if db is not None:
        try:
            db["email_campaigns"].replace_one({"_id": cid}, {"_id": cid, "value": text}, upsert=True)
        except Exception as e:
            print(f"[ReleaseMail] history write error: {e}")
    conn = get_db_connection()
    try:
        _history_tables(conn)
        with conn:
            conn.execute("INSERT OR REPLACE INTO email_campaigns (id, value) VALUES (?, ?)", (cid, text))
    finally:
        conn.close()


def _campaigns() -> Dict[str, Dict[str, Any]]:
    """Every campaign by id; the current one comes from the live state, so its numbers are up to date."""
    rows = None
    db = get_mongo_db()
    if db is not None:
        try:
            rows = [(d["_id"], d["value"]) for d in db["email_campaigns"].find()]
        except Exception as e:
            print(f"[ReleaseMail] history read error: {e}")
    if rows is None:
        conn = get_db_connection()
        try:
            _history_tables(conn)
            rows = [(r[0], r[1]) for r in conn.execute("SELECT id, value FROM email_campaigns").fetchall()]
        finally:
            conn.close()
    out = {cid: json.loads(text) for cid, text in rows}
    current = _state().get("campaign")
    if current:
        out[_campaign_id(current)] = current
    return out


def _opens() -> Dict[str, Dict[str, str]]:
    """First open per campaign and customer: {campaign id: {user id: time}}."""
    rows = None
    db = get_mongo_db()
    if db is not None:
        try:
            rows = [(d["campaign_id"], d["user_id"], d["opened_at"]) for d in db["email_opens"].find()]
        except Exception as e:
            print(f"[ReleaseMail] opens read error: {e}")
    if rows is None:
        conn = get_db_connection()
        try:
            _history_tables(conn)
            rows = [tuple(r) for r in conn.execute("SELECT campaign_id, user_id, opened_at FROM email_opens").fetchall()]
        finally:
            conn.close()
    out: Dict[str, Dict[str, str]] = {}
    for cid, uid, at in rows:
        out.setdefault(cid, {})[uid] = at
    return {cid: _without_bursts(people) for cid, people in out.items()}


def _without_bursts(people: Dict[str, str]) -> Dict[str, str]:
    """Leaves out opens by many customers within seconds: that is one person or program loading all the copies."""
    order = sorted((datetime.fromisoformat(at).timestamp(), uid) for uid, at in people.items())
    burst = set()
    for i in range(len(order) - BURST_PEOPLE + 1):
        group = order[i:i + BURST_PEOPLE]
        if group[-1][0] - group[0][0] <= BURST_SECONDS:
            burst.update(uid for _, uid in group)
    return {uid: at for uid, at in people.items() if uid not in burst}


def open_token(campaign_id: str, user_id: str) -> str:
    return hmac.new(_secret().encode(), f"open:{campaign_id}:{user_id}".encode(), hashlib.sha256).hexdigest()[:32]


def record_open(campaign_id: str, user_id: str, token: str) -> bool:
    """Keeps the first time only. Addresses that weren't made by this server are ignored."""
    if not campaign_id or not user_id or not hmac.compare_digest(
            open_token(campaign_id, user_id).encode(), (token or "").encode()):
        return False
    now = datetime.now(timezone.utc).isoformat()
    db = get_mongo_db()
    if db is not None:
        try:
            db["email_opens"].update_one(
                {"_id": f"{campaign_id}:{user_id}"},
                {"$setOnInsert": {"campaign_id": campaign_id, "user_id": user_id, "opened_at": now}}, upsert=True)
        except Exception as e:
            print(f"[ReleaseMail] open write error: {e}")
    conn = get_db_connection()
    try:
        _history_tables(conn)
        with conn:
            conn.execute("INSERT OR IGNORE INTO email_opens (campaign_id, user_id, opened_at) VALUES (?, ?, ?)",
                         (campaign_id, user_id, now))
    finally:
        conn.close()
    return True


def _pixel(campaign: Dict[str, Any], person: Dict[str, str]) -> str:
    """Nothing for test emails and campaigns from before the history: they have no id."""
    cid = campaign.get("id")
    if not cid:
        return ""
    url = f"{campaign['server']}/api/v1/email/open.gif?c={cid}&u={person['id']}&t={open_token(cid, person['id'])}"
    return f'<img src="{html.escape(url)}" width="1" height="1" alt="" style="border:0;">'


def _summary(cid: str, campaign: Dict[str, Any], opened: int) -> Dict[str, Any]:
    failed = len(campaign.get("failed") or [])
    return {"id": cid, "label": label(campaign), "createdAt": campaign.get("createdAt"),
            "sent": len(campaign.get("sent") or []) - failed, "failed": failed,
            "tracked": bool(campaign.get("id")), "opened": opened}


def history() -> List[Dict[str, Any]]:
    opens = _opens()
    items = [_summary(cid, c, len(opens.get(cid, {}))) for cid, c in _campaigns().items() if c.get("sent")]
    return sorted(items, key=lambda i: i["createdAt"] or "", reverse=True)


def history_detail(campaign_id: str) -> Optional[Dict[str, Any]]:
    campaign = _campaigns().get(campaign_id)
    if not campaign:
        return None
    opens = _opens().get(campaign_id, {})
    conn = get_db_connection()
    try:
        users = {(r["email"] or "").strip().lower(): r for r in
                 conn.execute("SELECT id, email, full_name FROM users WHERE email IS NOT NULL").fetchall()}
    finally:
        conn.close()
    failed = set(campaign.get("failed") or [])
    people = []
    for email in campaign.get("sent") or []:
        user = users.get(email)
        people.append({"id": user["id"] if user else "", "name": (user["full_name"] or "") if user else "",
                       "email": email, "failed": email in failed,
                       "openedAt": opens.get(user["id"]) if user else None})
    out = _summary(campaign_id, campaign, len(opens))
    out.update(text=campaign.get("text") or campaign.get("notes") or "", people=people)
    return out


# ---------- The email ----------

def label(campaign: Dict[str, Any]) -> str:
    """What the console calls this campaign: the subject of a message, or the app and version."""
    if campaign.get("kind") == "message":
        return campaign["subject"]
    return f"{campaign['app']} {campaign['version']}"


def _custom_message(campaign: Dict[str, Any], person: Dict[str, str]):
    """A message the admin wrote. Blank lines separate paragraphs; the text is always escaped."""
    unsub = f"{campaign['server']}/api/v1/email/unsubscribe?u={person['id']}&t={unsubscribe_token(person['id'])}"
    first = (person["name"] or "").split(" ")[0]
    greeting = f"Hi {first}," if first else "Hi,"
    text = campaign["text"].replace("\r\n", "\n").strip()
    url = campaign.get("url") or ""
    plain = (f"{greeting}\n\n{text}\n\n" + (f"{url}\n\n" if url else "")
             + f"Ease Creative Suite\n\nDon't want these emails? Unsubscribe: {unsub}\n")
    paragraphs = "".join("<p>" + html.escape(p.strip()).replace("\n", "<br>") + "</p>"
                         for p in text.split("\n\n") if p.strip())
    button = (f'<p style="margin:24px 0;"><a href="{html.escape(url)}" style="background:#0284c7;color:#ffffff;'
              f'padding:12px 20px;border-radius:8px;text-decoration:none;font-weight:700;">Open Ease Creative Suite</a></p>'
              if url else "")
    body = f"""<div style="font-family:Segoe UI,Arial,sans-serif;max-width:520px;margin:0 auto;color:#1f2937;line-height:1.5;">
  <p>{html.escape(greeting)}</p>
  {paragraphs}
  {button}
  <p>Ease Creative Suite</p>
  <hr style="border:none;border-top:1px solid #e5e7eb;margin:24px 0 12px;">
  <p style="font-size:12px;color:#9ca3af;">You're getting this because you have a Smart Ease account.
    <a href="{html.escape(unsub)}" style="color:#9ca3af;">Unsubscribe from these emails</a>.</p>
  {_pixel(campaign, person)}
</div>"""
    return campaign["subject"], plain, body, unsub


def _message(campaign: Dict[str, Any], person: Dict[str, str]):
    if campaign.get("kind") == "message":
        return _custom_message(campaign, person)
    app = campaign["app"]
    version = campaign["version"]
    url = campaign["url"]
    unsub = f"{campaign['server']}/api/v1/email/unsubscribe?u={person['id']}&t={unsubscribe_token(person['id'])}"
    first = (person["name"] or "").split(" ")[0]
    greeting = f"Hi {first}," if first else "Hi,"
    notes = campaign.get("notes") or ""
    subject = f"{app} {version} is out"
    plain = (f"{greeting}\n\nA new version of {app} ({version}) is ready.\n\n"
             + (f"What's new:\n{notes}\n\n" if notes else "")
             + f"Download it here: {url}\n\nInstall it over your current version; your albums and projects stay as they are.\n\n"
             f"Smart Ease\n\nDon't want update emails? Unsubscribe: {unsub}\n")
    notes_html = "".join(f"<li>{html.escape(line.strip(' -•'))}</li>" for line in notes.splitlines() if line.strip())
    body = f"""<div style="font-family:Segoe UI,Arial,sans-serif;max-width:520px;margin:0 auto;color:#1f2937;line-height:1.5;">
  <p>{html.escape(greeting)}</p>
  <p>A new version of <strong>{html.escape(app)}</strong> ({html.escape(version)}) is ready.</p>
  {f'<p style="margin-bottom:4px;"><strong>What&#39;s new</strong></p><ul style="margin-top:0;">{notes_html}</ul>' if notes_html else ''}
  <p style="margin:24px 0;"><a href="{html.escape(url)}" style="background:#0284c7;color:#ffffff;padding:12px 20px;border-radius:8px;text-decoration:none;font-weight:700;">Download {html.escape(app)} {html.escape(version)}</a></p>
  <p style="font-size:13px;color:#6b7280;">Install it over your current version; your albums and projects stay as they are.</p>
  <p>Smart Ease</p>
  <hr style="border:none;border-top:1px solid #e5e7eb;margin:24px 0 12px;">
  <p style="font-size:12px;color:#9ca3af;">You're getting this because you have a Smart Ease account.
    <a href="{html.escape(unsub)}" style="color:#9ca3af;">Unsubscribe from update emails</a>.</p>
  {_pixel(campaign, person)}
</div>"""
    return subject, plain, body, unsub


# ---------- Sending ----------

def status() -> Dict[str, Any]:
    state = _state()
    campaign = state.get("campaign")
    total = len(recipients())
    out = {
        "gmailConnected": can_send(),
        "recipients": total,
        "dailyLimit": daily_limit(),
        "sentToday": _sent_today(state),
        "sending": _sending["active"],
        "campaign": None,
    }
    if campaign:
        sent = set(campaign.get("sent") or [])
        remaining = sum(1 for p in recipients() if p["email"] not in sent)
        out["campaign"] = {k: campaign.get(k) for k in ("app", "version", "notes", "url", "createdAt")}
        out["campaign"]["label"] = label(campaign)
        out["campaign"]["problem"] = campaign.get("problem") or ""
        out["campaign"].update(sent=len(sent), failed=len(campaign.get("failed") or []), remaining=remaining)
    return out


def start(app: str, version: str, notes: str, url: str, server: str, replace: bool = False) -> Dict[str, Any]:
    return _start({"app": app, "version": version, "notes": notes, "url": url, "server": server.rstrip("/")}, replace)


def start_message(subject: str, text: str, url: str, server: str, replace: bool = False) -> Dict[str, Any]:
    return _start({"kind": "message", "subject": subject, "text": text, "url": url, "server": server.rstrip("/")}, replace)


def send_test(subject: str, text: str, url: str, server: str, to: Dict[str, str]) -> bool:
    """Sends the message to one person only (the admin); starts nothing and counts nobody as emailed."""
    if not can_send():
        raise ValueError("Connect Gmail first; emails are sent from it.")
    campaign = {"kind": "message", "subject": subject, "text": text, "url": url, "server": server.rstrip("/")}
    subject, plain, body, unsub = _message(campaign, to)
    try:
        return _deliver(to["email"], subject, plain, body, unsub)
    except own_mail.MailRefused as e:
        raise ValueError(str(e))


def _start(campaign: Dict[str, Any], replace: bool) -> Dict[str, Any]:
    # Checked before anything is stored, so a refused start never replaces the saved campaign.
    if not can_send():
        raise ValueError("Connect Gmail first; emails are sent from it.")
    if _sending["active"]:
        raise ValueError("Emails are being sent right now. Wait until they finish.")
    state = _state()
    old = state.get("campaign")
    if old and not replace and not _finished(old):
        raise ValueError(f"The emails for {label(old)} haven't all gone out yet. Send the rest, or start the new one anyway.")
    if old and old.get("sent"):
        _archive(old)
    state["campaign"] = {**campaign, "id": secrets.token_hex(6),
                         "createdAt": datetime.now(timezone.utc).isoformat(), "sent": [], "failed": []}
    _write_setting(_STATE_KEY, state)
    return continue_sending()


def _finished(campaign: Dict[str, Any]) -> bool:
    sent = set(campaign.get("sent") or [])
    return all(p["email"] in sent for p in recipients())


def continue_sending() -> Dict[str, Any]:
    """Starts the background sender for today's allowance (no-op if it is already running)."""
    if not can_send():
        raise ValueError("Connect Gmail first; update emails are sent from it.")
    state = _state()
    if not state.get("campaign"):
        raise ValueError("There is no update email to send.")
    limit = daily_limit()
    if _sent_today(state) >= limit:
        raise ValueError(f"Today's limit of {limit} emails is reached. Send the rest tomorrow.")
    with _lock:
        if not _sending["active"]:
            _sending["active"] = True
            threading.Thread(target=_send_worker, daemon=True).start()
    return status()


def _send_worker():
    try:
        state = _state()
        campaign = state["campaign"]
        sent = list(campaign.get("sent") or [])
        failed = list(campaign.get("failed") or [])
        done = set(sent)
        limit = daily_limit()
        campaign["problem"] = ""
        if state.get("day") != _today():
            state["day"], state["day_count"] = _today(), 0
        for i, person in enumerate(p for p in recipients() if p["email"] not in done):
            if state["day_count"] >= limit:
                break
            subject, plain, body, unsub = _message(campaign, person)
            try:
                ok = _deliver(person["email"], subject, plain, body, unsub)
            except own_mail.MailRefused as e:  # nobody is marked as emailed; "Send the rest" continues from here
                campaign["problem"] = str(e)
                break
            state["day_count"] += 1
            # Each address is tried once per campaign, so a bad address never blocks the rest.
            sent.append(person["email"])
            if not ok:
                failed.append(person["email"])
            if i % 10 == 9:
                campaign.update(sent=sent, failed=failed)
                _write_setting(_STATE_KEY, state)
            time.sleep(0.3)  # gentle pace
        campaign.update(sent=sent, failed=failed)
        _write_setting(_STATE_KEY, state)
        _archive(campaign)
    except Exception as e:
        print(f"[ReleaseMail] sender stopped: {e}")
    finally:
        _sending["active"] = False
