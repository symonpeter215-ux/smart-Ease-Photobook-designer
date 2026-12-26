"""Admin console: tells it at once when something changes.

The console keeps one request open. The server looks every second (its own small database, no network)
and answers as soon as a payment, sign-in, customer, plan, who is online, or LivePay's state changes, or
after WAIT_SECONDS with nothing new. The console then fetches only what changed.
"""
import asyncio
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

from fastapi import APIRouter, Depends, Query, Request
from starlette.concurrency import run_in_threadpool

import livepay_watch
from database import get_db_connection
from security import require_admin

router = APIRouter(prefix="/api/v1")
WAIT_SECONDS = 20
ONLINE_MINUTES = 10

_last: Dict[str, Any] = {"at": 0.0, "db": None, "snap": None}


def _mark(conn, sql: str) -> str:
    return hashlib.md5(repr([tuple(r) for r in conn.execute(sql)]).encode()).hexdigest()[:12]


def snapshot() -> Dict[str, Any]:
    conn = get_db_connection()
    try:
        since = (datetime.now(timezone.utc) - timedelta(minutes=ONLINE_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
        online = [dict(r) for r in conn.execute(
            "SELECT id, full_name, email, last_app, device_hostname, last_country FROM users "
            "WHERE last_seen >= ? ORDER BY LOWER(full_name), id", (since,))]
        parts = {
            "payments": _mark(conn, "SELECT id, payment_status, is_verified, amount, refund_amount FROM transactions ORDER BY id"),
            "logins": _mark(conn, "SELECT COUNT(*), MAX(login_time), MAX(rowid) FROM user_logins"),
            "customers": _mark(conn, "SELECT id, full_name, email, connection_mode FROM users ORDER BY id"),
            "plans": _mark(conn, "SELECT id, status, expiry_date, payment_status, amount_paid FROM subscriptions ORDER BY id"),
        }
    finally:
        conn.close()
    lp = livepay_watch.state()
    livepay = {k: lp[k] for k in ("down", "problem", "since")}
    version = hashlib.md5(json.dumps([parts, online, livepay], sort_keys=True).encode()).hexdigest()[:16]
    return {"version": version, "parts": parts, "online": online, "livepay": livepay}


def _recent() -> Dict[str, Any]:
    """Several open consoles share one look per second."""
    if _last["snap"] is None or time.monotonic() - _last["at"] > 0.8:
        _last.update(snap=snapshot(), at=time.monotonic())
    return _last["snap"]


@router.get("/admin/live")
async def live(request: Request, v: str = Query(default=""), admin: Dict[str, Any] = Depends(require_admin)):
    end = time.monotonic() + WAIT_SECONDS
    while True:
        snap = await run_in_threadpool(_recent)
        if snap["version"] != v or time.monotonic() >= end or await request.is_disconnected():
            return snap
        await asyncio.sleep(1)


@router.post("/admin/livepay/fixed", dependencies=[Depends(require_admin)])
def livepay_fixed():
    livepay_watch.dismiss()
    return {"success": True}


@router.on_event("startup")
async def _start_livepay_watch():
    livepay_watch.start()
