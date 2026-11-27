"""
Two-computer limit for Smart Ease accounts.

Every desktop app sends its computer name when it signs in and when it checks in (/auth/me), so the
limit is enforced here for all apps at once. Rules:
- An account can be used on at most MAX_DEVICES computers. All apps on one computer count once.
- A third computer is refused until a slot is free.
- A slot frees when the customer signs out on that computer, when the computer has not been used for
  STALE_DAYS days, or when an admin removes it in the Subscription Manager.
- Not counted: the website (WebPortal), Ease School Sync (schools share one account across office PCs),
  admin accounts, and requests that do not name a computer.
Stored in MongoDB when it is configured, else in SQLite (local runs).
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from database import get_db_connection
from mongo_db import get_mongo_db

MAX_DEVICES = 2
STALE_DAYS = 30
COLLECTION = "account_devices"

# Names apps send when they don't know the computer: can't tell computers apart, so not counted.
_UNKNOWN_DEVICES = {"", "desktop", "desktop pc", "desktop computer", "webportal", "web portal", "web"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def device_key(device: Optional[str]) -> str:
    return " ".join(str(device or "").split()).lower()


def is_exempt(device: Optional[str], product: Optional[str] = None, email: Optional[str] = None) -> bool:
    """True when this sign-in or check-in doesn't count toward the limit."""
    from security import ADMIN_EMAILS  # imported here: security imports this module's neighbours
    if device_key(device) in _UNKNOWN_DEVICES:
        return True
    p = (product or "").lower().replace("-", "_").replace(" ", "_")
    if "school_sync" in p or "schoolsync" in p:
        return True
    return (email or "").strip().lower() in ADMIN_EMAILS


def _ensure_sqlite(conn: sqlite3.Connection):
    with conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS account_devices (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                device_key TEXT NOT NULL,
                device_name TEXT,
                last_product TEXT,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL
            );
        """)


def list_devices(user_id: str, include_stale: bool = False) -> List[Dict[str, Any]]:
    db = get_mongo_db()
    if db is not None:
        rows = [dict(d) for d in db[COLLECTION].find({"user_id": user_id})]
    else:
        conn = get_db_connection()
        _ensure_sqlite(conn)
        rows = [dict(r) for r in conn.execute("SELECT * FROM account_devices WHERE user_id = ?", (user_id,)).fetchall()]
        conn.close()
    cutoff = _now() - timedelta(days=STALE_DAYS)
    out = []
    for r in rows:
        r.pop("_id", None)
        try:
            stale = datetime.fromisoformat(r["last_seen"]) < cutoff
        except Exception:
            stale = True
        r["stale"] = stale
        if include_stale or not stale:
            out.append(r)
    out.sort(key=lambda r: r.get("last_seen") or "", reverse=True)
    return out


def _save(user_id: str, key: str, name: str, product: Optional[str], first_seen: Optional[str]):
    now = _now().isoformat()
    doc = {"_id": f"{user_id}|{key}", "user_id": user_id, "device_key": key, "device_name": name,
           "last_product": product or "", "first_seen": first_seen or now, "last_seen": now}
    db = get_mongo_db()
    if db is not None:
        db[COLLECTION].replace_one({"_id": doc["_id"]}, doc, upsert=True)
        return
    conn = get_db_connection()
    _ensure_sqlite(conn)
    with conn:
        conn.execute("""INSERT OR REPLACE INTO account_devices
                        (id, user_id, device_key, device_name, last_product, first_seen, last_seen)
                        VALUES (?, ?, ?, ?, ?, ?, ?)""",
                     (doc["_id"], user_id, key, name, doc["last_product"], doc["first_seen"], now))
    conn.close()


def remove_device(user_id: str, device: str) -> bool:
    key = device_key(device)
    db = get_mongo_db()
    if db is not None:
        return db[COLLECTION].delete_one({"_id": f"{user_id}|{key}"}).deleted_count > 0
    conn = get_db_connection()
    _ensure_sqlite(conn)
    with conn:
        n = conn.execute("DELETE FROM account_devices WHERE id = ?", (f"{user_id}|{key}",)).rowcount
    conn.close()
    return n > 0


def limit_message(devices: List[Dict[str, Any]]) -> str:
    names = " and ".join(d.get("device_name") or d.get("device_key") for d in devices[:MAX_DEVICES])
    return (f"This Smart Ease account is already used on {MAX_DEVICES} computers ({names}). "
            f"Sign out of the Smart Ease apps on one of them to use this computer, "
            f"or contact support at easecreativesuite@gmail.com.")


def check_device(user_id: str, email: Optional[str], device: Optional[str], product: Optional[str] = None) -> Optional[str]:
    """Registers this computer for the account. Returns None when allowed, or the message to show
    when the account is already used on MAX_DEVICES other computers."""
    if not user_id or is_exempt(device, product, email):
        return None
    key = device_key(device)
    name = " ".join(str(device).split())
    active = list_devices(user_id)
    mine = next((d for d in active if d["device_key"] == key), None)
    if mine is None and len(active) >= MAX_DEVICES:
        return limit_message(active)
    if mine is None:
        # Re-using a slot after 30 days idle keeps its first-seen date for the admin console.
        old = next((d for d in list_devices(user_id, include_stale=True) if d["device_key"] == key), None)
        first = old.get("first_seen") if old else None
    else:
        first = mine.get("first_seen")
    _save(user_id, key, name, product, first)
    return None


def require_device(user: Dict[str, Any], device: Optional[str], product: Optional[str] = None):
    """For signed-in requests: a computer over the limit is signed out (401), which makes every app
    clear its saved sign-in and show the sign-in screen, where the reason is explained."""
    msg = check_device(user.get("id"), user.get("email"), device, product)
    if msg:
        from security import delete_session
        token = user.get("_session_token")
        if token:
            delete_session(token)
        raise HTTPException(status_code=401, detail=msg)


def tag_session(token: Optional[str], device: Optional[str]):
    """Remembers which computer a session belongs to, so signing out there frees its slot."""
    key = device_key(device)
    if not token or key in _UNKNOWN_DEVICES:
        return
    from security import _hash_token, _ensure_sqlite_sessions
    sid = _hash_token(token)
    db = get_mongo_db()
    if db is not None:
        db["sessions"].update_one({"_id": sid}, {"$set": {"device_key": key}})
        return
    conn = get_db_connection()
    _ensure_sqlite_sessions(conn)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()]
    with conn:
        if "device_key" not in cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN device_key TEXT")
        conn.execute("UPDATE sessions SET device_key = ? WHERE id = ?", (key, sid))
    conn.close()


def release_session_device(user_id: str, token: Optional[str]):
    """On sign-out: frees the slot of the computer this session was on."""
    if not token:
        return
    from security import _hash_token, _ensure_sqlite_sessions
    sid = _hash_token(token)
    key = None
    db = get_mongo_db()
    if db is not None:
        sess = db["sessions"].find_one({"_id": sid}) or {}
        key = sess.get("device_key")
    else:
        conn = get_db_connection()
        _ensure_sqlite_sessions(conn)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()]
        if "device_key" in cols:
            row = conn.execute("SELECT device_key FROM sessions WHERE id = ?", (sid,)).fetchone()
            key = row[0] if row else None
        conn.close()
    if key:
        remove_device(user_id, key)
