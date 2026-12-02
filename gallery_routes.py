"""
Ease Gallery — client photo delivery storage.

Photographers sign in with their Smart Ease account; each gallery (one per client) is a record in MongoDB
(SQLite when running locally) and its photos are files in the same Bunny Storage zone as the website
(`ease-creative-suite`, served at https://easecreativesuite.com).

Privacy model (temporary, until a private storage zone is set up):
- Each photo is stored under a long random path, so its address can't be guessed.
- The photo addresses are only handed out after the client enters the gallery PIN (or to the photographer).
- Anyone who is given a photo address can open it, the same as any file on the website.

Environment:
  BUNNY_STORAGE_PASSWORD        storage zone password (same one publish_to_bunny.py uses). Without it,
                                files are kept on the server's disk (local testing only).
  GALLERY_FILES_BASE_URL        public address of the zone (default https://easecreativesuite.com)
  GALLERY_MAX_BYTES_PER_ACCOUNT storage allowance per photographer (default 5 GB)
"""

import asyncio
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from database import get_db_connection
from mongo_db import get_mongo_db
from security import require_user

router = APIRouter(prefix="/api/v1/gallery", tags=["Ease Gallery"])

STORAGE_ZONE = "ease-creative-suite"
BUNNY_STORAGE_URL = f"https://storage.bunnycdn.com/{STORAGE_ZONE}"
FILES_PREFIX = "ease-gallery"
LOCAL_FILES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "gallery_files")

MAX_PHOTOS_PER_GALLERY = 300
MAX_PHOTO_BYTES = 40 * 1024 * 1024
MAX_GALLERIES_PER_ACCOUNT = 200
ALLOWED_TYPES = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "image/heic": ".heic", "image/heif": ".heif", "image/gif": ".gif",
}

GALLERIES = "ease_galleries"
STUDIOS = "ease_gallery_studios"
REVIEWS = "ease_gallery_reviews"


def _bunny_password() -> str:
    return "".join((os.environ.get("BUNNY_STORAGE_PASSWORD") or "").split())


def _files_base_url() -> str:
    return (os.environ.get("GALLERY_FILES_BASE_URL") or "https://easecreativesuite.com").rstrip("/")


def _max_bytes_per_account() -> int:
    try:
        return int(os.environ.get("GALLERY_MAX_BYTES_PER_ACCOUNT") or 5 * 1024 ** 3)
    except ValueError:
        return 5 * 1024 ** 3


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@router.get("/google-web-config")
async def google_web_config():
    """Google's web sign-in button needs the *Web application* client (the one with authorized JavaScript
    origins such as https://easecreativesuite.com). /auth/google/config prefers the desktop client, which
    Google refuses on web pages ("no registered origin"). Client IDs are public, so this is safe to share."""
    web_id = "".join((os.environ.get("GOOGLE_CLIENT_ID") or "").split())
    return {"enabled": bool(web_id), "clientId": web_id}


# ---------------------------------------------------------------------------
# Record store: MongoDB on Render, a SQLite table when running locally
# ---------------------------------------------------------------------------

def _sqlite() -> sqlite3.Connection:
    conn = get_db_connection()
    with conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gallery_docs (
                collection TEXT NOT NULL,
                id TEXT NOT NULL,
                owner_id TEXT,
                data TEXT NOT NULL,
                PRIMARY KEY (collection, id)
            );
        """)
    return conn


def _get(collection: str, doc_id: str) -> Optional[Dict[str, Any]]:
    db = get_mongo_db()
    if db is not None:
        doc = db[collection].find_one({"_id": doc_id})
        return dict(doc) if doc else None
    conn = _sqlite()
    row = conn.execute("SELECT data FROM gallery_docs WHERE collection = ? AND id = ?", (collection, doc_id)).fetchone()
    conn.close()
    return json.loads(row["data"]) if row else None


def _put(collection: str, doc: Dict[str, Any]):
    db = get_mongo_db()
    if db is not None:
        db[collection].replace_one({"_id": doc["_id"]}, doc, upsert=True)
        return
    conn = _sqlite()
    with conn:
        conn.execute("INSERT OR REPLACE INTO gallery_docs (collection, id, owner_id, data) VALUES (?, ?, ?, ?)",
                     (collection, doc["_id"], doc.get("owner_id"), json.dumps(doc)))
    conn.close()


def _delete(collection: str, doc_id: str):
    db = get_mongo_db()
    if db is not None:
        db[collection].delete_one({"_id": doc_id})
        return
    conn = _sqlite()
    with conn:
        conn.execute("DELETE FROM gallery_docs WHERE collection = ? AND id = ?", (collection, doc_id))
    conn.close()


def _by_owner(collection: str, owner_id: str) -> List[Dict[str, Any]]:
    db = get_mongo_db()
    if db is not None:
        return [dict(d) for d in db[collection].find({"owner_id": owner_id})]
    conn = _sqlite()
    rows = conn.execute("SELECT data FROM gallery_docs WHERE collection = ? AND owner_id = ?", (collection, owner_id)).fetchall()
    conn.close()
    return [json.loads(r["data"]) for r in rows]


# ---------------------------------------------------------------------------
# File store: Bunny Storage, or a local folder for testing
# ---------------------------------------------------------------------------

def _file_url(path: str, request: Request) -> str:
    if _bunny_password():
        return f"{_files_base_url()}/{path}"
    return f"{str(request.base_url).rstrip('/')}/api/v1/gallery/files/{path}"


def _require_file_storage():
    """On Render the server's own disk is wiped on every deploy, so photos may only be kept in Bunny."""
    if os.environ.get("RENDER") and not _bunny_password():
        raise HTTPException(status_code=503, detail="Ease Gallery cloud storage is not switched on yet. Please try again later or contact Smart Ease support.")


# At most 2 photos stream through this server at the same time. Each upload only ever holds one small
# chunk in memory, so memory stays flat however large the photos are (the server once ran out of memory
# when whole photos were read into memory, three at a time).
_UPLOAD_SLOTS = asyncio.Semaphore(2)


class _TooLarge(Exception):
    pass


async def _stream_to_storage(path: str, request: Request, content_type: str, max_bytes: int) -> int:
    """Passes the request body straight to Bunny (or a local file when testing). Returns the size."""
    _require_file_storage()
    declared = int(request.headers.get("content-length") or 0)
    if declared <= 0:
        raise HTTPException(status_code=411, detail="The photo could not be read. Please try again.")
    if declared > max_bytes:
        raise HTTPException(status_code=413, detail=f"This photo is larger than {max_bytes // (1024 * 1024)} MB.")
    size = 0
    key = _bunny_password()
    async with _UPLOAD_SLOTS:
        if key:
            async def chunks():
                nonlocal size
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > max_bytes:
                        raise _TooLarge()
                    yield chunk
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=30.0)) as client:
                    resp = await client.put(f"{BUNNY_STORAGE_URL}/{path}", content=chunks(), headers={
                        "AccessKey": key, "Content-Type": content_type, "Content-Length": str(declared)})
            except _TooLarge:
                raise HTTPException(status_code=413, detail=f"This photo is larger than {max_bytes // (1024 * 1024)} MB.")
            except httpx.HTTPError as e:
                print(f"[EaseGallery] Bunny upload error: {e}")
                raise HTTPException(status_code=502, detail="The photo could not be saved to cloud storage. Please try again.")
            if resp.status_code not in (200, 201):
                print(f"[EaseGallery] Bunny upload failed: {resp.status_code} {resp.text[:200]}")
                raise HTTPException(status_code=502, detail="The photo could not be saved to cloud storage. Please try again.")
        else:
            full = os.path.join(LOCAL_FILES_DIR, *path.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            try:
                with open(full, "wb") as fh:
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > max_bytes:
                            raise _TooLarge()
                        fh.write(chunk)
            except _TooLarge:
                os.remove(full)
                raise HTTPException(status_code=413, detail=f"This photo is larger than {max_bytes // (1024 * 1024)} MB.")
    if size == 0:
        await _remove_files([path])
        raise HTTPException(status_code=400, detail="The photo file is empty.")
    return size


async def _remove_files(paths: List[str]):
    key = _bunny_password()
    if key:
        async with httpx.AsyncClient(timeout=30.0) as client:
            for path in paths:
                try:
                    await client.delete(f"{BUNNY_STORAGE_URL}/{path}", headers={"AccessKey": key})
                except Exception as e:
                    print(f"[EaseGallery] Bunny delete failed for {path}: {e}")
        return
    for path in paths:
        try:
            os.remove(os.path.join(LOCAL_FILES_DIR, *path.split("/")))
        except OSError:
            pass


@router.get("/files/{path:path}")
async def local_file(path: str):
    """Serves files only when Bunny is not configured (local testing)."""
    if _bunny_password():
        raise HTTPException(status_code=404, detail="Not found.")
    base = os.path.realpath(LOCAL_FILES_DIR)
    full = os.path.realpath(os.path.join(base, *path.split("/")))
    if not full.startswith(base + os.sep) or not os.path.isfile(full):
        raise HTTPException(status_code=404, detail="Not found.")
    return FileResponse(full)


# ---------------------------------------------------------------------------
# Shapes sent to the app
# ---------------------------------------------------------------------------

def _clean_text(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


# ---------------------------------------------------------------------------
# Expiry and reminders (chosen by the photographer for each gallery)
# A gallery with an expiry date closes for the client after that day (UTC); the photographer still sees it
# and can extend it. Files are not deleted automatically. reminder_days is how many days before the expiry
# the client is warned in the gallery and the photographer gets a "Send reminder" button.
# ---------------------------------------------------------------------------

def _parse_expiry(value: Any) -> str:
    """'' / None = no expiry; otherwise a YYYY-MM-DD date that is not in the past."""
    text = str(value or "").strip()[:10]
    if not text:
        return ""
    try:
        day = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Please choose a valid expiry date.")
    if day < datetime.now(timezone.utc).date():
        raise HTTPException(status_code=400, detail="The expiry date can't be in the past.")
    return day.isoformat()


def _parse_reminder_days(value: Any) -> int:
    try:
        return max(0, min(60, int(value or 0)))
    except (TypeError, ValueError):
        return 0


def _clean_phone(value: Any) -> str:
    digits = re.sub(r"[^0-9]", "", str(value or ""))[:20]
    return digits if len(digits) >= 9 else ""


def _expiry_info(g: Dict[str, Any]) -> Dict[str, Any]:
    expires = g.get("expires_on") or ""
    if not expires:
        return {"expiresOn": "", "isExpired": False, "daysLeft": None, "reminderDays": g.get("reminder_days", 0), "remindNow": False}
    days_left = (datetime.strptime(expires, "%Y-%m-%d").date() - datetime.now(timezone.utc).date()).days
    reminder = int(g.get("reminder_days") or 0)
    return {"expiresOn": expires, "isExpired": days_left < 0, "daysLeft": days_left, "reminderDays": reminder,
            "remindNow": 0 <= days_left <= reminder}


def _refuse_if_expired(g: Dict[str, Any]):
    info = _expiry_info(g)
    if info["isExpired"]:
        raise HTTPException(status_code=410, detail=f"This gallery expired on {info['expiresOn']}. Please contact the studio if you still need your photos.")


def _photo_out(p: Dict[str, Any], request: Request) -> Dict[str, Any]:
    """url = the original (downloads); thumbUrl = small copy for the grid; previewUrl = screen-size copy
    for the full-screen viewer. Photos without copies yet fall back to the original."""
    return {"id": p["id"], "url": _file_url(p["path"], request), "name": p.get("name", ""),
            "size": p.get("size", 0), "addedAt": p.get("added_at", ""),
            "thumbUrl": _file_url(p["thumb_path"], request) if p.get("thumb_path") else "",
            "previewUrl": _file_url(p["preview_path"], request) if p.get("preview_path") else "",
            "w": p.get("w", 0), "h": p.get("h", 0)}


def _photo_paths(p: Dict[str, Any]) -> List[str]:
    """Every stored file of a photo: the original and its small copies."""
    return [x for x in (p.get("path"), p.get("thumb_path"), p.get("preview_path")) if x]


def _photo_bytes(p: Dict[str, Any]) -> int:
    return int(p.get("size", 0)) + int(p.get("variant_bytes", 0))


def _gallery_out(g: Dict[str, Any], request: Request, owner_view: bool) -> Dict[str, Any]:
    out = {
        "id": g["_id"],
        "client": g.get("client", ""),
        "title": g.get("title", ""),
        "category": g.get("category", ""),
        "isLocked": bool(g.get("is_locked")),
        "isPortfolio": bool(g.get("is_portfolio")),
        "createdAt": g.get("created_at", ""),
        "photos": [_photo_out(p, request) for p in g.get("photos", [])],
        "favorites": list(g.get("favorites", [])),
        "favoritesUpdatedAt": g.get("favorites_updated_at", ""),
        "ownerId": g.get("owner_id", ""),
        **_expiry_info(g),
    }
    if owner_view:
        out["pin"] = g.get("pin", "")
        out["clientPhone"] = g.get("client_phone", "")
    return out


def _studio_public(owner_id: str, request: Request) -> Dict[str, Any]:
    s = _get(STUDIOS, owner_id) or {}
    photo = s.get("photo_path") or ""
    return {"ownerId": owner_id, "profile": s.get("profile") or {},
            "photoUrl": _file_url(photo, request) if photo else ""}


def _approved_reviews(owner_id: str) -> List[Dict[str, Any]]:
    rows = [r for r in _by_owner(REVIEWS, owner_id) if r.get("status") == "approved"]
    rows.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    return [_review_out(r) for r in rows[:100]]


def _review_out(r: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": r["_id"], "author": r.get("author", ""), "service": r.get("service", ""),
            "stars": r.get("stars", 5), "quote": r.get("quote", ""), "status": r.get("status", "pending"),
            "date": (r.get("created_at") or "")[:10]}


def _owned_gallery(gid: str, user: Dict[str, Any]) -> Dict[str, Any]:
    g = _get(GALLERIES, gid)
    if not g or g.get("owner_id") != user["id"]:
        raise HTTPException(status_code=404, detail="Gallery not found.")
    return g


def _ensure_portfolio(user: Dict[str, Any]) -> Dict[str, Any]:
    """Every studio has one public portfolio gallery (shown on Home and the shared studio link)."""
    for g in _by_owner(GALLERIES, user["id"]):
        if g.get("is_portfolio"):
            return g
    g = {"_id": secrets.token_urlsafe(9), "owner_id": user["id"], "client": "Portfolio", "title": "Studio Portfolio",
         "category": "Portfolio", "pin": "", "is_locked": False, "is_portfolio": True, "photos": [],
         "favorites": [], "created_at": _now(), "updated_at": _now()}
    _put(GALLERIES, g)
    return g


# ---------------------------------------------------------------------------
# PIN guessing limit (per gallery and per network address, 15 minutes)
# ---------------------------------------------------------------------------

_PIN_WINDOW = 15 * 60
_pin_fails: Dict[str, List[float]] = {}


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for") or ""
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")


def _recent(key: str) -> List[float]:
    now = time.time()
    hits = [t for t in _pin_fails.get(key, []) if now - t < _PIN_WINDOW]
    if hits:
        _pin_fails[key] = hits
    else:
        _pin_fails.pop(key, None)
    return hits


def _check_pin(g: Dict[str, Any], pin: str, request: Request):
    ip = _client_ip(request)
    keys = ((f"g:{g['_id']}", 20), (f"ip:{ip}", 40))
    for key, limit in keys:
        if len(_recent(key)) >= limit:
            raise HTTPException(status_code=429, detail="Too many wrong PINs. Please wait 15 minutes, or contact the studio for help.")
    expected = (g.get("pin") or "").strip().upper()
    if not expected or not secrets.compare_digest(expected, (pin or "").strip().upper()):
        if len(_pin_fails) > 50000:
            _pin_fails.clear()
        for key, _ in keys:
            _pin_fails.setdefault(key, []).append(time.time())
        raise HTTPException(status_code=403, detail="That PIN is not correct. Please check your invitation or contact the studio.")


# ---------------------------------------------------------------------------
# Photographer (signed in)
# ---------------------------------------------------------------------------

@router.get("/mine")
async def my_galleries(request: Request, user: Dict[str, Any] = Depends(require_user)):
    _ensure_portfolio(user)
    galleries = sorted(_by_owner(GALLERIES, user["id"]), key=lambda g: g.get("created_at", ""), reverse=True)
    reviews = sorted(_by_owner(REVIEWS, user["id"]), key=lambda r: r.get("created_at", ""), reverse=True)
    used = sum(_photo_bytes(p) for g in galleries for p in g.get("photos", []))
    return {
        "success": True,
        "ownerId": user["id"],
        "storage": {"usedBytes": used, "maxBytes": _max_bytes_per_account(), "cloud": bool(_bunny_password())},
        "galleries": [_gallery_out(g, request, owner_view=True) for g in galleries],
        "studio": _studio_public(user["id"], request),
        "reviews": [_review_out(r) for r in reviews],
    }


@router.post("/galleries")
async def create_gallery(request: Request, payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(require_user)):
    client = _clean_text(payload.get("client"), 80)
    pin = _clean_text(payload.get("pin"), 20).upper()
    if not client:
        raise HTTPException(status_code=400, detail="Please enter the client name.")
    if len(pin) < 4:
        raise HTTPException(status_code=400, detail="The access PIN must be at least 4 characters.")
    mine = _by_owner(GALLERIES, user["id"])
    if len(mine) >= MAX_GALLERIES_PER_ACCOUNT:
        raise HTTPException(status_code=400, detail=f"You can have up to {MAX_GALLERIES_PER_ACCOUNT} galleries. Delete old ones first.")
    if any(not g.get("is_portfolio") and g.get("client", "").lower() == client.lower() for g in mine):
        raise HTTPException(status_code=409, detail=f'A gallery for "{client}" already exists.')
    g = {"_id": secrets.token_urlsafe(9), "owner_id": user["id"], "client": client,
         "title": _clean_text(payload.get("title"), 120) or f"{client} Collection",
         "category": _clean_text(payload.get("category"), 40), "pin": pin, "is_locked": False,
         "is_portfolio": False, "photos": [], "favorites": [], "created_at": _now(), "updated_at": _now(),
         "expires_on": _parse_expiry(payload.get("expiresOn")),
         "reminder_days": _parse_reminder_days(payload.get("reminderDays")),
         "client_phone": _clean_phone(payload.get("clientPhone"))}
    _put(GALLERIES, g)
    return {"success": True, "gallery": _gallery_out(g, request, owner_view=True)}


@router.patch("/galleries/{gid}")
async def update_gallery(gid: str, request: Request, payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(require_user)):
    g = _owned_gallery(gid, user)
    if "pin" in payload and not g.get("is_portfolio"):
        pin = _clean_text(payload.get("pin"), 20).upper()
        if len(pin) < 4:
            raise HTTPException(status_code=400, detail="The access PIN must be at least 4 characters.")
        g["pin"] = pin
    if "isLocked" in payload and not g.get("is_portfolio"):
        g["is_locked"] = bool(payload.get("isLocked"))
    if "title" in payload:
        g["title"] = _clean_text(payload.get("title"), 120) or g.get("title", "")
    if not g.get("is_portfolio"):
        if "expiresOn" in payload:
            g["expires_on"] = _parse_expiry(payload.get("expiresOn"))
        if "reminderDays" in payload:
            g["reminder_days"] = _parse_reminder_days(payload.get("reminderDays"))
        if "clientPhone" in payload:
            g["client_phone"] = _clean_phone(payload.get("clientPhone"))
    if "favorites" in payload:
        ids = {p["id"] for p in g.get("photos", [])}
        g["favorites"] = [i for i in (payload.get("favorites") or []) if i in ids]
        g["favorites_updated_at"] = _now()
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    return {"success": True, "gallery": _gallery_out(g, request, owner_view=True)}


@router.delete("/galleries/{gid}")
async def delete_gallery(gid: str, user: Dict[str, Any] = Depends(require_user)):
    g = _owned_gallery(gid, user)
    if g.get("is_portfolio"):
        raise HTTPException(status_code=400, detail="The studio portfolio can't be deleted; remove its photos instead.")
    await _remove_files([path for p in g.get("photos", []) for path in _photo_paths(p)])
    _delete(GALLERIES, gid)
    return {"success": True}


@router.post("/galleries/{gid}/photos")
async def upload_photo(gid: str, request: Request, name: str = "", user: Dict[str, Any] = Depends(require_user)):
    """Body is the raw image file (Content-Type image/jpeg etc.)."""
    g = _owned_gallery(gid, user)
    _require_file_storage()
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type not in ALLOWED_TYPES:
        raise HTTPException(status_code=415, detail="Only photos can be uploaded (JPG, PNG, WebP, HEIC).")
    if len(g.get("photos", [])) >= MAX_PHOTOS_PER_GALLERY:
        raise HTTPException(status_code=400, detail=f"This gallery already has {MAX_PHOTOS_PER_GALLERY} photos.")
    declared = int(request.headers.get("content-length") or 0)
    used = sum(_photo_bytes(p) for x in _by_owner(GALLERIES, user["id"]) for p in x.get("photos", []))
    if used + declared > _max_bytes_per_account():
        gb = _max_bytes_per_account() / 1024 ** 3
        raise HTTPException(status_code=413, detail=f"Your Ease Gallery storage ({gb:g} GB) is full. Delete old galleries to make room.")

    photo_id = secrets.token_urlsafe(6)
    path = f"{FILES_PREFIX}/{gid}/{secrets.token_urlsafe(18)}{ALLOWED_TYPES[content_type]}"
    size = await _stream_to_storage(path, request, content_type, MAX_PHOTO_BYTES)

    clean_name = re.sub(r"[\\/:*?\"<>|\r\n]+", "_", name or "")[:120] or f"photo{ALLOWED_TYPES[content_type]}"
    photo = {"id": photo_id, "path": path, "name": clean_name, "size": size, "type": content_type, "added_at": _now()}
    # Re-read so two uploads finishing together don't overwrite each other's entry.
    g = _owned_gallery(gid, user)
    g.setdefault("photos", []).append(photo)
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    return {"success": True, "photo": _photo_out(photo, request)}


MAX_VARIANT_BYTES = 6 * 1024 * 1024
VARIANT_KINDS = ("thumb", "preview")


@router.post("/galleries/{gid}/photos/{photo_id}/variant")
async def upload_photo_variant(gid: str, photo_id: str, request: Request, kind: str = "thumb",
                               w: int = 0, h: int = 0, user: Dict[str, Any] = Depends(require_user)):
    """A small copy of an uploaded photo made by the app: 'thumb' (grid) or 'preview' (full-screen viewer).
    w/h are the original photo's pixel size, so the grid can reserve space before images load."""
    if kind not in VARIANT_KINDS:
        raise HTTPException(status_code=400, detail="Unknown photo size.")
    g = _owned_gallery(gid, user)
    if not any(p["id"] == photo_id for p in g.get("photos", [])):
        raise HTTPException(status_code=404, detail="Photo not found.")
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type not in ("image/jpeg", "image/webp"):
        raise HTTPException(status_code=415, detail="Small copies must be JPEG or WebP.")
    path = f"{FILES_PREFIX}/{gid}/{secrets.token_urlsafe(18)}-{kind}{ALLOWED_TYPES[content_type]}"
    size = await _stream_to_storage(path, request, content_type, MAX_VARIANT_BYTES)

    # Re-read: other uploads may have changed the gallery meanwhile.
    g = _owned_gallery(gid, user)
    photo = next((p for p in g.get("photos", []) if p["id"] == photo_id), None)
    if not photo:
        await _remove_files([path])
        raise HTTPException(status_code=404, detail="Photo not found.")
    old = photo.get(f"{kind}_path")
    old_size = int(photo.get(f"{kind}_bytes", 0))
    photo[f"{kind}_path"] = path
    photo[f"{kind}_bytes"] = size
    photo["variant_bytes"] = max(0, int(photo.get("variant_bytes", 0)) - old_size + size)
    if 0 < w <= 20000 and 0 < h <= 20000:
        photo["w"], photo["h"] = int(w), int(h)
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    if old:
        await _remove_files([old])
    return {"success": True, "photo": _photo_out(photo, request)}


@router.delete("/galleries/{gid}/photos/{photo_id}")
async def delete_photo(gid: str, photo_id: str, user: Dict[str, Any] = Depends(require_user)):
    g = _owned_gallery(gid, user)
    keep, gone = [], []
    for p in g.get("photos", []):
        (gone if p["id"] == photo_id else keep).append(p)
    if not gone:
        raise HTTPException(status_code=404, detail="Photo not found.")
    await _remove_files([path for p in gone for path in _photo_paths(p)])
    g["photos"] = keep
    g["favorites"] = [i for i in g.get("favorites", []) if i != photo_id]
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    return {"success": True}


@router.put("/studio")
async def save_studio(request: Request, payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(require_user)):
    """About text, location and WhatsApp number shown to the studio's clients."""
    raw = payload.get("profile") if isinstance(payload.get("profile"), dict) else {}
    profile: Dict[str, str] = {}
    for key, val in list(raw.items())[:40]:
        if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_]{1,40}", key):
            profile[key] = str(val or "")[:2000]
    doc = _get(STUDIOS, user["id"]) or {"_id": user["id"], "owner_id": user["id"]}
    doc.update({"profile": profile, "updated_at": _now()})  # keeps the studio photo
    _put(STUDIOS, doc)
    return {"success": True, "studio": _studio_public(user["id"], request)}


MAX_STUDIO_PHOTO_BYTES = 15 * 1024 * 1024


@router.post("/studio/photo")
async def upload_studio_photo(request: Request, user: Dict[str, Any] = Depends(require_user)):
    """The photographer's own picture for the About page (portrait or landscape). Body is the raw image."""
    _require_file_storage()
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type not in ALLOWED_TYPES:
        raise HTTPException(status_code=415, detail="Please choose a photo (JPG, PNG, WebP or HEIC).")
    path = f"{FILES_PREFIX}/studio/{secrets.token_urlsafe(18)}{ALLOWED_TYPES[content_type]}"
    await _stream_to_storage(path, request, content_type, MAX_STUDIO_PHOTO_BYTES)
    doc = _get(STUDIOS, user["id"]) or {"_id": user["id"], "owner_id": user["id"], "profile": {}}
    old = doc.get("photo_path")
    doc.update({"photo_path": path, "updated_at": _now()})
    _put(STUDIOS, doc)
    if old:
        await _remove_files([old])
    return {"success": True, "studio": _studio_public(user["id"], request)}


@router.delete("/studio/photo")
async def delete_studio_photo(request: Request, user: Dict[str, Any] = Depends(require_user)):
    doc = _get(STUDIOS, user["id"])
    if doc and doc.get("photo_path"):
        await _remove_files([doc["photo_path"]])
        doc["photo_path"] = ""
        doc["updated_at"] = _now()
        _put(STUDIOS, doc)
    return {"success": True, "studio": _studio_public(user["id"], request)}


@router.patch("/reviews/{rid}")
async def moderate_review(rid: str, payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(require_user)):
    r = _get(REVIEWS, rid)
    if not r or r.get("owner_id") != user["id"]:
        raise HTTPException(status_code=404, detail="Review not found.")
    if payload.get("status") == "approved":
        r["status"] = "approved"
        _put(REVIEWS, r)
    return {"success": True, "review": _review_out(r)}


@router.delete("/reviews/{rid}")
async def delete_review(rid: str, user: Dict[str, Any] = Depends(require_user)):
    r = _get(REVIEWS, rid)
    if not r or r.get("owner_id") != user["id"]:
        raise HTTPException(status_code=404, detail="Review not found.")
    _delete(REVIEWS, rid)
    return {"success": True}


# ---------------------------------------------------------------------------
# Clients and visitors (no account)
# ---------------------------------------------------------------------------

@router.get("/public/gallery/{gid}")
async def public_gallery_info(gid: str, request: Request):
    """What the client sees before entering the PIN: names only, no photos."""
    g = _get(GALLERIES, gid)
    if not g or g.get("is_portfolio"):
        raise HTTPException(status_code=404, detail="This gallery link is not valid or the gallery was removed.")
    owner = g.get("owner_id", "")
    return {"success": True, "gallery": {"id": gid, "client": g.get("client", ""), "title": g.get("title", ""),
                                         "isLocked": bool(g.get("is_locked")), "ownerId": owner, **_expiry_info(g)},
            "studio": _studio_public(owner, request), "reviews": _approved_reviews(owner)}


@router.post("/public/gallery/{gid}/unlock")
async def public_gallery_unlock(gid: str, request: Request, payload: Dict[str, Any] = Body(...)):
    g = _get(GALLERIES, gid)
    if not g or g.get("is_portfolio"):
        raise HTTPException(status_code=404, detail="This gallery link is not valid or the gallery was removed.")
    if g.get("is_locked"):
        raise HTTPException(status_code=423, detail="This collection is locked by the studio. Please contact the studio.")
    _refuse_if_expired(g)
    _check_pin(g, payload.get("pin", ""), request)
    return {"success": True, "gallery": _gallery_out(g, request, owner_view=False)}


@router.post("/public/gallery/{gid}/favorites")
async def public_gallery_favorites(gid: str, request: Request, payload: Dict[str, Any] = Body(...)):
    g = _get(GALLERIES, gid)
    if not g or g.get("is_portfolio"):
        raise HTTPException(status_code=404, detail="Gallery not found.")
    if g.get("is_locked"):
        raise HTTPException(status_code=423, detail="This collection is locked by the studio.")
    _refuse_if_expired(g)
    _check_pin(g, payload.get("pin", ""), request)
    ids = {p["id"] for p in g.get("photos", [])}
    g["favorites"] = [i for i in (payload.get("photoIds") or []) if i in ids][:MAX_PHOTOS_PER_GALLERY]
    g["favorites_updated_at"] = _now()
    _put(GALLERIES, g)
    return {"success": True, "favorites": g["favorites"]}


@router.get("/public/studio/{owner_id}")
async def public_studio(owner_id: str, request: Request):
    """The shared studio link: profile, public portfolio photos and published reviews."""
    galleries = _by_owner(GALLERIES, owner_id)
    portfolio = next((g for g in galleries if g.get("is_portfolio")), None)
    if not galleries and not _get(STUDIOS, owner_id):
        raise HTTPException(status_code=404, detail="Studio not found.")
    return {"success": True, "studio": _studio_public(owner_id, request),
            "portfolio": [_photo_out(p, request) for p in (portfolio or {}).get("photos", [])],
            "reviews": _approved_reviews(owner_id)}


_review_hits: Dict[str, List[float]] = {}


@router.post("/public/studio/{owner_id}/reviews")
async def public_submit_review(owner_id: str, request: Request, payload: Dict[str, Any] = Body(...)):
    if not _by_owner(GALLERIES, owner_id):
        raise HTTPException(status_code=404, detail="Studio not found.")
    ip = _client_ip(request)
    now = time.time()
    hits = [t for t in _review_hits.get(ip, []) if now - t < 3600]
    if len(hits) >= 5:
        raise HTTPException(status_code=429, detail="Thank you! You have sent several reviews already; please try again later.")
    author = _clean_text(payload.get("author"), 80)
    quote = str(payload.get("quote") or "").strip()[:1500]
    if not author or not quote:
        raise HTTPException(status_code=400, detail="Please enter your name and your feedback.")
    try:
        stars = max(1, min(5, int(payload.get("stars") or 5)))
    except (TypeError, ValueError):
        stars = 5
    if len(_review_hits) > 50000:
        _review_hits.clear()
    _review_hits[ip] = hits + [now]
    r = {"_id": secrets.token_urlsafe(9), "owner_id": owner_id, "author": author,
         "service": _clean_text(payload.get("service"), 80), "stars": stars, "quote": quote,
         "status": "pending", "created_at": _now()}
    _put(REVIEWS, r)
    return {"success": True}
