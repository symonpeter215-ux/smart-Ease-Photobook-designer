"""
Ease Billing — receipt history sync and receipt image storage.

The Ease Billing web app (https://easecreativesuite.com/receipt/) used to write straight to Bunny Storage with
the storage zone password written into its JavaScript, which let anyone overwrite any file in the zone.
It now calls these endpoints instead; only this server holds the password.

Sign-in: the app sends the Google access token it already has (Authorization: Bearer ...). Each Google
account gets its own receipt list, so phone and PC stay in step when both use the same Google account.

Storage:
- Receipt list: one record per Google account (MongoDB on Render, SQLite locally), collection ease_billing_accounts.
- Receipt images: Bunny Storage under ease-billing/<random folder per account>/receipt_images/, so addresses
  can't be guessed from a receipt number.

Environment:
  BUNNY_STORAGE_PASSWORD   storage zone password (already set for Ease Gallery)
"""

import hashlib
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Dict, Tuple

import httpx
from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import FileResponse

import gallery_routes as store  # shared record store (_get/_put) and Bunny helpers

router = APIRouter(prefix="/api/v1/billing", tags=["Ease Billing"])

ACCOUNTS = "ease_billing_accounts"
FILES_PREFIX = "ease-billing"
MAX_RECEIPTS = 20000
MAX_LIST_BYTES = 8 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024

# access token -> (email, valid until); avoids asking Google on every call
_TOKEN_CACHE: Dict[str, Tuple[str, float]] = {}


# Long sign-ins. A Google access token lasts one hour, after which phones and office computers stopped
# syncing until someone signed in again. After a Google sign-in the app asks for an Ease session
# (POST /session): a random code kept on the device and sent as X-Ease-Session. Only its SHA-256 is stored.
SESSIONS = "ease_billing_sessions"
SESSION_DAYS = 60


def _session_id(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _session_email(code: str) -> str:
    """The account for a session code, or '' when the code is unknown or expired. Renews busy sessions."""
    if not code or len(code) > 200:
        return ""
    doc = store._get(SESSIONS, _session_id(code))
    now = time.time()
    if not doc or float(doc.get("expires") or 0) <= now:
        return ""
    if float(doc["expires"]) - now < SESSION_DAYS * 86400 / 2:  # in use: keep it going, written rarely
        doc["expires"] = now + SESSION_DAYS * 86400
        store._put(SESSIONS, doc)
    return doc.get("email") or ""


async def _account_email(request: Request) -> str:
    email = _session_email((request.headers.get("x-ease-session") or "").strip())
    if email:
        return email
    email = _smart_ease_email(request)
    if email:
        return email
    return await _google_email(request)


def _smart_ease_email(request: Request) -> str:
    """The email of a Smart Ease account session (the same sign-in as the website, Ease Gallery and the
    desktop apps: email + password or Google), or '' when the bearer token is not one."""
    auth = request.headers.get("authorization") or ""
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token or len(token) > 4096:
        return ""
    try:
        from security import _load_session, _load_user
        sess = _load_session(token)
        if not sess:
            return ""
        user = _load_user(sess["user_id"]) or {}
        return (user.get("email") or sess.get("email") or "").strip().lower()
    except Exception as e:
        print(f"[EaseBilling] Smart Ease session check failed: {e}")
        return ""


async def _google_email(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token or len(token) > 4096:
        raise HTTPException(status_code=401, detail="Sign in with Google to sync your receipts.")
    cached = _TOKEN_CACHE.get(token)
    if cached and cached[1] > time.time():
        return cached[0]
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get("https://www.googleapis.com/oauth2/v3/userinfo",
                                    headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as e:
        print(f"[EaseBilling] Google check failed: {e}")
        raise HTTPException(status_code=503, detail="Could not reach Google to check your sign-in. Please try again.")
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Your Google sign-in has expired. Please sign in again.")
    info = resp.json()
    email = (info.get("email") or "").strip().lower()
    if not email or info.get("email_verified") is False:
        raise HTTPException(status_code=401, detail="Your Google account has no verified email address.")
    if len(_TOKEN_CACHE) > 5000:
        _TOKEN_CACHE.clear()
    _TOKEN_CACHE[token] = (email, time.time() + 300)
    return email


def _account(email: str) -> Dict[str, Any]:
    doc = store._get(ACCOUNTS, email)
    if not doc:
        doc = {"_id": email, "owner_id": email, "folder": secrets.token_urlsafe(18),
               "receipts": [], "updatedAt": None, "createdAt": store._now()}
    return doc


@router.post("/session")
async def start_session(request: Request):
    """Swap a fresh Google sign-in for an Ease session that lasts SESSION_DAYS (renewed while in use)."""
    email = await _google_email(request)
    code = secrets.token_urlsafe(32)
    expires = time.time() + SESSION_DAYS * 86400
    store._put(SESSIONS, {"_id": _session_id(code), "owner_id": email, "email": email,
                          "expires": expires, "createdAt": store._now(),
                          "device": (request.headers.get("user-agent") or "")[:160]})
    return {"session": code, "email": email, "expiresAt": int(expires * 1000)}


@router.delete("/session")
async def end_session(request: Request):
    code = (request.headers.get("x-ease-session") or "").strip()
    if code and len(code) <= 200:
        store._delete(SESSIONS, _session_id(code))
    return {"ok": True}


# ---------------------------------------------------------------------------
# Plan. Ease Business is UGX 50,000 a month (6 months and 1 year cost less), package pkg_ease_business,
# paid through the normal Smart Ease card checkout. There is no free trial: the app opens only for an
# account with a running payment. Smart Ease admin accounts always have the plan.
# ---------------------------------------------------------------------------
PACKAGE_ID = "pkg_ease_business"
UGX = {1: 50000, 6: 250000, 12: 500000}


def _smart_user(email: str, create: bool = False) -> Dict[str, Any]:
    """The Smart Ease customer for this Google email (made on first payment), or {}."""
    from database import get_db_connection
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM users WHERE LOWER(email) = ?", (email,)).fetchone()
        if row:
            return dict(row)
        try:
            from mongo_db import get_mongo_db
            db = get_mongo_db()
            found = db["users"].find_one({"email": email}) if db is not None else None
            if found:
                return {**dict(found), "id": found.get("id") or found.get("_id")}
        except Exception as e:
            print(f"[EaseBusiness] MongoDB customer lookup failed: {e}")
        if not create:
            return {}
        now = datetime.now(timezone.utc).isoformat()
        uid = f"USR-G-{secrets.token_hex(5).upper()}"
        doc = {"id": uid, "smart_ease_account_id": f"SE-G-{secrets.token_hex(3).upper()}",
               "full_name": email.split("@")[0].replace(".", " ").title(), "email": email,
               "registered_date": now, "product_owned": "Ease Business", "package_name": "Free Account",
               "source_app": "Ease Business", "auth_provider": "google", "created_at": now, "updated_at": now}
        with conn:
            conn.execute(f"INSERT INTO users ({', '.join(doc)}) VALUES ({', '.join('?' * len(doc))})",
                         tuple(doc.values()))
        try:
            from mongo_db import get_mongo_db
            db = get_mongo_db()
            if db is not None:
                db["users"].replace_one({"_id": uid}, {"_id": uid, **doc}, upsert=True)
        except Exception as e:
            print(f"[EaseBusiness] Could not copy new customer to MongoDB: {e}")
        return doc
    finally:
        conn.close()


def _paid_until(user_id: str) -> str:
    """End of the latest verified Ease Business payment that is still running, or ''."""
    if not user_id:
        return ""
    from database import get_db_connection
    conn = get_db_connection()
    try:
        rows = conn.execute("""SELECT status, expiry_date FROM subscriptions WHERE user_id = ? AND package_id = ?
                               AND payment_status = 'Verified'""", (user_id, PACKAGE_ID)).fetchall()
    finally:
        conn.close()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    best = ""
    for r in rows:
        end = str(r["expiry_date"] or "").replace("T", " ")[:19]
        if r["status"] in ("Active", "Expiring Soon", "Lifetime") and (not end or end > now):
            best = max(best, end or "9999-12-31")
    return best


def _plan(email: str) -> Dict[str, Any]:
    from security import ADMIN_EMAILS
    options = [{"months": m, "ugx": UGX.get(m), "usd": p,
                "label": "1 month" if m == 1 else ("1 year" if m == 12 else f"{m} months")}
               for m, p in _plan_prices()]
    try:
        import api_routes
        from security import whop_configured
        whop = api_routes.whop_months_for(PACKAGE_ID) if whop_configured() else []
    except Exception:
        whop = []
    out = {"email": email, "options": options, "packageId": PACKAGE_ID, "whopMonths": whop}
    if email in ADMIN_EMAILS:
        return {**out, "active": True, "status": "admin", "until": None}
    paid = _paid_until(_smart_user(email).get("id", ""))
    if paid:
        return {**out, "active": True, "status": "paid", "until": None if paid.startswith("9999") else paid[:10]}
    return {**out, "active": False, "status": "unpaid", "until": None}


def _plan_prices():
    import api_routes
    return api_routes.PLAN_OPTIONS.get(PACKAGE_ID, [])


@router.get("/plan")
async def get_plan(request: Request):
    """Whether this account may use Ease Business now (paid or admin), with the prices."""
    return _plan(await _account_email(request))


@router.post("/checkout")
async def checkout(request: Request, payload: Dict[str, Any] = Body(...)):
    """Starts a card checkout for 1, 6 or 12 months. Returns {checkout_url, reference, ...}."""
    email = await _account_email(request)
    user = _smart_user(email, create=True)
    import api_routes
    return await api_routes.card_checkout({"package_id": PACKAGE_ID, "months": payload.get("months")}, user=user)


@router.get("/history")
async def get_history(request: Request):
    email = await _account_email(request)
    doc = store._get(ACCOUNTS, email)
    return {"email": email, "receipts": (doc or {}).get("receipts") or [],
            "updatedAt": (doc or {}).get("updatedAt"), "exists": bool(doc)}


@router.put("/history")
async def put_history(request: Request, payload: Dict[str, Any] = Body(...)):
    email = await _account_email(request)
    if int(request.headers.get("content-length") or 0) > MAX_LIST_BYTES:
        raise HTTPException(status_code=413, detail="The receipt list is too large to sync.")
    receipts = payload.get("receipts")
    if not isinstance(receipts, list) or len(receipts) > MAX_RECEIPTS:
        raise HTTPException(status_code=400, detail="Invalid receipt list.")
    clean = []
    for r in receipts:
        if not isinstance(r, dict):
            continue
        r = {k: v for k, v in r.items() if k not in ("thumbnail", "realImageDataUrl", "_id")}
        clean.append(r)
    doc = _account(email)
    doc["receipts"] = clean
    doc["updatedAt"] = store._now()
    store._put(ACCOUNTS, doc)
    return {"ok": True, "count": len(clean), "updatedAt": doc["updatedAt"]}


@router.post("/receipt-image")
async def upload_receipt_image(request: Request, receiptNo: str = Query(..., min_length=1, max_length=40)):
    email = await _account_email(request)
    safe_no = "".join(c for c in receiptNo if c.isalnum() or c in "-_")
    if not safe_no:
        raise HTTPException(status_code=400, detail="Invalid receipt number.")
    doc = _account(email)
    if not store._get(ACCOUNTS, email):
        store._put(ACCOUNTS, doc)  # keep the folder name for later uploads
    path = f"{FILES_PREFIX}/{doc['folder']}/receipt_images/Receipt_{safe_no}.jpg"
    await store._stream_to_storage(path, request, "image/jpeg", MAX_IMAGE_BYTES)
    if store._bunny_password():
        url = f"{store._files_base_url()}/{path}"
    else:
        url = f"{str(request.base_url).rstrip('/')}/api/v1/billing/files/{path}"
    return {"ok": True, "imageUrl": url}


@router.get("/files/{path:path}")
async def local_file(path: str):
    """Only used when testing without Bunny (files kept on this computer)."""
    if store._bunny_password() or ".." in path or not path.startswith(FILES_PREFIX + "/"):
        raise HTTPException(status_code=404)
    import os
    full = os.path.join(store.LOCAL_FILES_DIR, *path.split("/"))
    if not os.path.isfile(full):
        raise HTTPException(status_code=404)
    return FileResponse(full, media_type="image/jpeg")
