"""Notices when LivePay stops working and emails the admin, once per problem, and again when it is back.

Two signals:
  - a customer's checkout: LivePay refused it or did not answer
  - every few minutes (live server only) LivePay is asked about an old finished payment. This changes nothing there.
"""
import asyncio
import html
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx

CHECK_SECONDS = 300          # normal
RECHECK_SECONDS = 60         # after a failed check
REFUSED = re.compile(r"api key|unauthori[sz]ed|not allowed|not enabled|not configured|disabled|suspend|deactivat|blocked", re.I)

_lock = threading.RLock()


def _fresh() -> Dict[str, Any]:
    return {"down": False, "problem": "", "since": "", "source": "", "checked": "", "misses": 0, "refused": []}


_state = _fresh()


def state() -> Dict[str, Any]:
    with _lock:
        return {k: _state[k] for k in ("down", "problem", "since", "checked")}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _db():
    from mongo_db import get_mongo_db
    return get_mongo_db()


def _save():
    """Remembered in MongoDB, so a server restart doesn't send the same alert again."""
    try:
        db = _db()
        if db is not None:
            doc = {k: _state[k] for k in ("down", "problem", "since", "source")}
            db["service_state"].replace_one({"_id": "livepay"}, {"_id": "livepay", **doc}, upsert=True)
    except Exception as e:
        print(f"[LivePayWatch] could not save: {e}")


def load():
    try:
        db = _db()
        doc = db["service_state"].find_one({"_id": "livepay"}) if db is not None else None
        if doc:
            with _lock:
                _state.update({k: doc.get(k, _state[k]) for k in ("down", "problem", "since", "source")})
    except Exception as e:
        print(f"[LivePayWatch] could not load: {e}")


def _email(subject: str, text: str):
    from email_service import send_email
    from security import ADMIN_EMAILS
    body = "".join(f"<p>{html.escape(p)}</p>" for p in text.split("\n\n"))
    for to in sorted(ADMIN_EMAILS):
        try:
            if not send_email(to, subject, text, body):
                print("[LivePayWatch] the alert email was not sent")
        except Exception as e:
            print(f"[LivePayWatch] alert email error: {e}")


def _tell(subject: str, text: str):
    def work():
        _save()
        _email(subject, text)
    threading.Thread(target=work, daemon=True).start()


def _went_down(problem: str, source: str):
    with _lock:
        if _state["down"]:
            return
        _state.update(down=True, problem=problem, source=source, since=_now())
    print(f"[LivePayWatch] DOWN: {problem}")
    _tell("Card payments stopped working",
          f"Customers can't pay by card right now.\n\nReason: {problem}\n\n"
          "Check your LivePay account: https://partners.livepay.me/\n\nYou'll get another email when it works again.")


def _came_back():
    with _lock:
        was_down = _state["down"]
        _state.update(_fresh(), checked=_state["checked"])
    if was_down:
        print("[LivePayWatch] working again")
        _tell("Card payments work again", "LivePay is answering again. Customers can pay by card.")


def checkout_worked():
    _came_back()


def checkout_failed(status: int, message: str, user_id: str = ""):
    """A customer could not open the card payment page. `status` is LivePay's answer (0 = no answer)."""
    message = " ".join(str(message or "").split())[:200]
    if status in (401, 403) or REFUSED.search(message):
        # The key, the allowed addresses or the account: it stays broken until someone fixes it.
        return _went_down(message or f"LivePay refused the payment (error {status})", "refused")
    if status == 0 or status >= 500:
        with _lock:
            _state["misses"] += 1
            enough = _state["misses"] >= 2
        if enough:
            _went_down("LivePay is not answering", "silent")
        return
    # Could be this one customer's details; several different customers in a row can't be.
    with _lock:
        _state["refused"].append(user_id)
        enough = len(_state["refused"]) >= 3 and len(set(_state["refused"])) >= 2
    if enough:
        _went_down(f"LivePay refused several customers in a row: {message}", "refused")


def dismiss():
    """The admin says it's fixed. The next failure alerts again."""
    with _lock:
        _state.update(_fresh(), checked=_state["checked"])
    _save()


def _known_payment() -> Optional[str]:
    from database import get_db_connection
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT transaction_reference FROM transactions WHERE payment_provider = 'LivePay Card' "
                           "AND is_verified = 1 ORDER BY created_at DESC LIMIT 1").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


async def check():
    """Asks LivePay about an old finished payment, to see that it answers and accepts our key."""
    import security
    if not security.LIVEPAY_API_KEY or not security.LIVEPAY_ACCOUNT_NUMBER:
        return _went_down("The LivePay key is missing on the server", "refused")
    reference = _known_payment()
    if not reference:
        return
    problem = ""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(f"{security.LIVEPAY_BASE_URL}/transaction-status",
                                 params={"accountNumber": security.LIVEPAY_ACCOUNT_NUMBER, "currency": "USD",
                                         "reference": reference},
                                 headers={"Authorization": f"Bearer {security.LIVEPAY_API_KEY}"})
        if r.status_code in (401, 403):
            try:
                data = r.json()
                why = data.get("error") or data.get("message") or ""
            except Exception:
                why = ""
            problem = f"LivePay refuses our key: {why or 'error ' + str(r.status_code)}"[:200]
        elif r.status_code >= 500:
            problem = f"LivePay has a fault (error {r.status_code})"
    except httpx.HTTPError:
        problem = "LivePay is not answering"
    with _lock:
        _state["checked"] = _now()
        if problem:
            _state["misses"] += 1
            enough = _state["misses"] >= 2   # one bad answer can be a hiccup
        else:
            _state["misses"] = 0
            # A refused checkout is only over when a checkout works; this check can't see that.
            back = _state["down"] and _state["source"] != "refused"
    if problem:
        if enough:
            _went_down(problem, "silent")
    elif back:
        _came_back()


async def loop():
    load()
    await asyncio.sleep(45)
    while True:
        try:
            await check()
        except Exception as e:
            print(f"[LivePayWatch] check error: {e}")
        await asyncio.sleep(RECHECK_SECONDS if _state["misses"] else CHECK_SECONDS)


def start():
    if os.environ.get("RENDER"):   # copies on a computer must never ask LivePay or send alerts
        asyncio.get_event_loop().create_task(loop())
