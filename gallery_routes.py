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
  UPLOAD_GATEWAY_URL            address of the upload gateway (upload_gateway/worker.js on Cloudflare)
  UPLOAD_GATEWAY_SECRET         long random text, the same as GATEWAY_SECRET on the gateway. With both set,
                                photo and video bytes go to the gateway instead of through this server
                                (Render's free plan only includes 5 GB of outgoing traffic a month).

Storage allowances come from the photographer's plan (GALLERY_PLANS below).
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
from datetime import datetime, timedelta, timezone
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

MAX_PHOTOS_PER_GALLERY = 1500          # hard ceiling; the photographer's plan may allow fewer
MAX_PHOTO_BYTES = 40 * 1024 * 1024
MAX_GALLERIES_PER_ACCOUNT = 200
ALLOWED_TYPES = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "image/heic": ".heic", "image/heif": ".heif", "image/gif": ".gif",
}

# Other files delivered to clients: videos, audio, PDFs and anything else (documents, RAW, ZIP...).
# Files are served from the website's own domain, so only extensions on these lists keep their extension;
# any other file (including .html, .svg, .js) is stored as ".bin" and can only be downloaded, never run
# as a web page. The client still gets the original file name.
MAX_FILE_BYTES = 4 * 1024 ** 3
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".3gp", ".mts", ".m2ts", ".wmv", ".mpg", ".mpeg"}
AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".aac", ".ogg", ".oga", ".flac", ".opus", ".wma", ".aif", ".aiff"}
OTHER_SAFE_EXTS = {".pdf", ".zip", ".rar", ".7z", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt",
                   ".csv", ".rtf", ".odt", ".ods", ".odp", ".psd", ".ai", ".eps", ".tif", ".tiff", ".cr2", ".cr3",
                   ".nef", ".arw", ".dng", ".raf", ".orf", ".rw2", ".heic", ".heif", ".jpg", ".jpeg", ".png",
                   ".webp", ".gif", ".bmp", ".indd", ".lrtemplate", ".srt", ".vtt"}


def _file_kind(content_type: str, name: str) -> str:
    """'image' (handled as a photo), 'video', 'audio', 'pdf' or 'file'."""
    ext = os.path.splitext(name or "")[1].lower()
    if content_type in ALLOWED_TYPES:
        return "image"
    if content_type.startswith("video/") or ext in VIDEO_EXTS:
        return "video"
    if content_type.startswith("audio/") or ext in AUDIO_EXTS:
        return "audio"
    if content_type == "application/pdf" or ext == ".pdf":
        return "pdf"
    return "file"


def _stored_ext(name: str) -> str:
    ext = os.path.splitext(name or "")[1].lower()
    return ext if ext in VIDEO_EXTS | AUDIO_EXTS | OTHER_SAFE_EXTS else ".bin"

GALLERIES = "ease_galleries"
STUDIOS = "ease_gallery_studios"
REVIEWS = "ease_gallery_reviews"
EVENTS = "ease_gallery_events"         # notifications for the photographer (opened / selected / downloaded)

# ---------------------------------------------------------------------------
# Plans. Everyone starts on the free trial; Basic and Pro are monthly packages sold through the
# normal Smart Ease checkout (packages pkg_gallery_basic / pkg_gallery_pro in database.py).
# Limits only stop NEW galleries and uploads; nothing already uploaded is ever removed.
# ---------------------------------------------------------------------------
GB = 1024 ** 3
GALLERY_PLANS = {
    # No free trial: without a paid plan nothing can be created or uploaded ("free" = no plan yet).
    "free": {"name": "No Plan", "price": 0, "maxBytes": 0, "maxClientGalleries": 0, "maxPhotos": 0,
             "packageId": ""},
    "basic": {"name": "Basic", "price": 6, "maxBytes": 10 * GB, "maxClientGalleries": MAX_GALLERIES_PER_ACCOUNT,
              "maxPhotos": MAX_PHOTOS_PER_GALLERY, "packageId": "pkg_gallery_basic"},
    "pro": {"name": "Pro", "price": 12, "maxBytes": 40 * GB, "maxClientGalleries": MAX_GALLERIES_PER_ACCOUNT,
            "maxPhotos": MAX_PHOTOS_PER_GALLERY, "packageId": "pkg_gallery_pro"},
}
PLAN_BY_PACKAGE = {v["packageId"]: k for k, v in GALLERY_PLANS.items() if v["packageId"]}


def _register_plan_prices():
    """Lets the shared checkouts (card: /payments/card/checkout, Whop: /payments/whop/checkout) sell the
    Ease Gallery plans with the same choices as the other apps: 1 month, 6 months (pay 5) and 1 year (pay 10)."""
    try:
        import api_routes
        for plan in GALLERY_PLANS.values():
            if plan["packageId"]:
                p = float(plan["price"])
                api_routes.PLAN_OPTIONS.setdefault(plan["packageId"], [(1, p), (6, round(p * 5, 2)), (12, round(p * 10, 2))])
                api_routes.PLAN_SORT_ORDER.setdefault(plan["packageId"], 20 + plan["price"])
    except Exception as e:  # the gallery still works; only paying for a plan would be unavailable
        print(f"[EaseGallery] Could not register plan prices: {e}")


_register_plan_prices()


def _user_plan(user: Dict[str, Any]) -> Dict[str, Any]:
    """The photographer's current Ease Gallery plan (the best active one), or the free trial."""
    best, expiry = "free", None
    try:
        conn = get_db_connection()
        # Smart Ease admin accounts (ADMIN_EMAILS) always have Pro, so the studio owner can use and test the app.
        email = (user.get("email") or "").strip().lower()
        if not email:
            row = conn.execute("SELECT email FROM users WHERE id = ?", (user["id"],)).fetchone()
            email = (row["email"] if row else "") or ""
        from security import ADMIN_EMAILS
        if email.strip().lower() in ADMIN_EMAILS:
            conn.close()
            return {"id": "pro", "expiryDate": None, **GALLERY_PLANS["pro"]}
        rows = conn.execute(
            f"""SELECT package_id, status, expiry_date FROM subscriptions
                WHERE user_id = ? AND payment_status = 'Verified'
                  AND package_id IN ({','.join('?' * len(PLAN_BY_PACKAGE))})""",
            (user["id"], *PLAN_BY_PACKAGE.keys())).fetchall()
        conn.close()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        last_end = ""   # when the most recent paid plan ran out (for the account pause)
        for r in rows:
            end = str(r["expiry_date"] or "").replace("T", " ")[:19]
            if end and last_end < end <= now:   # only plans that really ran out (not a cancelled future date)
                last_end = end
            if r["status"] not in ("Active", "Expiring Soon", "Lifetime"):
                continue
            if end and end < now:
                continue
            plan = PLAN_BY_PACKAGE[r["package_id"]]
            if GALLERY_PLANS[plan]["price"] > GALLERY_PLANS[best]["price"]:
                best, expiry = plan, r["expiry_date"]
    except Exception as e:
        print(f"[EaseGallery] Plan lookup failed for {user.get('id')}: {e}")
        return {"id": best, "expiryDate": expiry, **GALLERY_PLANS[best]}
    out = {"id": best, "expiryDate": expiry, **GALLERY_PLANS[best]}
    if best == "free" and last_end:
        # The plan ran out: client galleries stay open for PAUSE_AFTER_DAYS, then clients see "paused".
        ended = datetime.strptime(last_end[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        pauses = ended + timedelta(days=PAUSE_AFTER_DAYS)
        out.update({"endedOn": ended.strftime("%Y-%m-%d"), "pausesOn": pauses.strftime("%Y-%m-%d"),
                    "paused": datetime.now(timezone.utc) >= pauses})
    return out


# A photographer whose plan ran out keeps their client galleries open for about 2 months; after that the
# client's gallery page shows ACCOUNT_PAUSED instead of the photos (nothing is deleted; paying reopens it).
PAUSE_AFTER_DAYS = 60
ACCOUNT_PAUSED = "This studio's account is paused. Please contact the studio."


def _owner_paused(owner_id: str) -> bool:
    return bool(owner_id) and bool(_user_plan({"id": owner_id}).get("paused"))


def _refuse_if_paused(g: Dict[str, Any]):
    if _owner_paused(g.get("owner_id", "")):
        raise HTTPException(status_code=423, detail=ACCOUNT_PAUSED)


def _plans_for_sale() -> List[Dict[str, Any]]:
    """Plans with their month choices and which of them can also be paid with Whop (as on the website)."""
    try:
        import api_routes
        from security import whop_configured
        whop_on = whop_configured()
    except Exception:
        api_routes, whop_on = None, False
    out = []
    for k, v in GALLERY_PLANS.items():
        if not v["packageId"]:
            continue
        options = [{"months": m, "price": p, "label": "1 month" if m == 1 else ("1 year" if m == 12 else f"{m} months")}
                   for m, p in (api_routes.PLAN_OPTIONS.get(v["packageId"], []) if api_routes else [(1, v["price"])])]
        whop_months = api_routes.whop_months_for(v["packageId"]) if (api_routes and whop_on and
                                                                       hasattr(api_routes, "whop_months_for")) else []
        out.append({"id": k, "name": v["name"], "price": v["price"], "gb": v["maxBytes"] // GB,
                    "packageId": v["packageId"], "options": options, "whopMonths": whop_months})
    return out


def _upgrade_hint() -> str:
    return " Upgrade to Basic ($6/month, 10 GB) or Pro ($12/month, 40 GB) for more."


PLAN_REQUIRED = ("Ease Gallery starts after payment. Choose Basic ($6/month, 10 GB) or Pro ($12/month, 40 GB) "
                 "to create galleries, upload photos and send questionnaires.")


def _require_paid_plan(user: Dict[str, Any]) -> Dict[str, Any]:
    """No free trial: creating galleries, uploading and questionnaires need an active paid plan."""
    plan = _user_plan(user)
    if plan["id"] == "free":
        raise HTTPException(status_code=402, detail=PLAN_REQUIRED)
    return plan


def _bunny_password() -> str:
    return "".join((os.environ.get("BUNNY_STORAGE_PASSWORD") or "").split())


def _files_base_url() -> str:
    return (os.environ.get("GALLERY_FILES_BASE_URL") or "https://easecreativesuite.com").rstrip("/")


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


# Each upload only ever holds one small chunk in memory (it streams straight on to Bunny), so memory stays
# flat however large the photos are (the server once ran out of memory when whole photos were read into
# memory). The limit only guards against floods: with 2 slots, slow phone connections held them for minutes
# and every other photo and small copy waited in line. Small copies (grid / viewer, under 3 MB) skip the line.
_UPLOAD_SLOTS = asyncio.Semaphore(12)


class _TooLarge(Exception):
    pass


class _NoLimit:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


async def _stream_to_storage(path: str, request: Request, content_type: str, max_bytes: int,
                             limited: bool = True) -> int:
    """Passes the request body straight to Bunny (or a local file when testing). Returns the size."""
    _require_file_storage()
    declared = int(request.headers.get("content-length") or 0)
    if declared <= 0:
        raise HTTPException(status_code=411, detail="The photo could not be read. Please try again.")
    if declared > max_bytes:
        raise HTTPException(status_code=413, detail=f"This file is larger than {max_bytes // (1024 * 1024)} MB.")
    size = 0
    key = _bunny_password()
    async with (_UPLOAD_SLOTS if limited else _NoLimit()):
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
                raise HTTPException(status_code=413, detail=f"This file is larger than {max_bytes // (1024 * 1024)} MB.")
            except httpx.HTTPError as e:
                print(f"[EaseGallery] Bunny upload error: {e}")
                raise HTTPException(status_code=502, detail="The photo could not be saved to cloud storage. Please try again.")
            if resp.status_code not in (200, 201):
                print(f"[EaseGallery] Bunny upload failed: {resp.status_code} {resp.text[:200]}")
                if resp.status_code in (401, 403):
                    # Every upload will fail until the storage password on the server is corrected.
                    raise HTTPException(status_code=503, detail=(
                        "Cloud storage refused the photo: the storage password set on the server is wrong "
                        "(BUNNY_STORAGE_PASSWORD on Render). Your photos are safe on your device; try again once it is fixed."))
                raise HTTPException(status_code=502, detail=f"The photo could not be saved to cloud storage (code {resp.status_code}). Please try again.")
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
                raise HTTPException(status_code=413, detail=f"This file is larger than {max_bytes // (1024 * 1024)} MB.")
            except Exception:
                # The upload was stopped or the connection dropped: never keep half a file.
                try:
                    os.remove(full)
                except OSError:
                    pass
                raise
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


# ---------------------------------------------------------------------------
# Download control, chosen by the photographer for each gallery:
#   all            client downloads every photo
#   favorites      client downloads only the photos they hearted
#   view           no downloads (no watermark)
#   proofing       no downloads; client sees watermarked copies (for choosing photos)
#   after_payment  watermarked + no downloads until the photographer taps "Mark as paid"
# While watermarked, the client is never given an address of a clean copy: the grid and viewer use the
# watermarked copies the photographer's app made (wmthumb / wmpreview), and originals only come from
# /download after the rules above allow it.
# ---------------------------------------------------------------------------
DOWNLOAD_MODES = ("all", "favorites", "view", "proofing", "after_payment")
THEMES = ("classic", "ivory", "noir", "emerald")
MAX_FOLDERS = 20


def _download_mode(g: Dict[str, Any]) -> str:
    mode = g.get("download_mode") or "all"
    return mode if mode in DOWNLOAD_MODES else "all"


def _is_watermarked(g: Dict[str, Any]) -> bool:
    mode = _download_mode(g)
    return mode == "proofing" or (mode == "after_payment" and not g.get("is_paid"))


def _can_download(g: Dict[str, Any], photo_id: str) -> bool:
    mode = _download_mode(g)
    if mode == "all":
        return True
    if mode == "favorites":
        return photo_id in set(g.get("favorites", []))
    if mode == "after_payment":
        return bool(g.get("is_paid"))
    return False


def _photo_out(p: Dict[str, Any], request: Request, g: Optional[Dict[str, Any]] = None,
               owner_view: bool = True) -> Dict[str, Any]:
    """Photographer: url = the original; thumbUrl / previewUrl = small copies for the grid and viewer;
    wmThumbUrl / wmPreviewUrl = watermarked copies. Client: never the original (downloads go through
    /download); clean or watermarked copies depending on the gallery's download setting."""
    f = lambda key: _file_url(p[key], request) if p.get(key) else ""
    kind = p.get("kind", "image")
    out = {"id": p["id"], "name": p.get("name", ""), "size": p.get("size", 0), "addedAt": p.get("added_at", ""),
           "modifiedAt": p.get("modified", 0), "w": p.get("w", 0), "h": p.get("h", 0), "folder": p.get("folder", ""), "kind": kind,
           "type": p.get("type", "")}
    if owner_view or g is None:
        out["origSize"] = p.get("orig_size") or p.get("size", 0)
    if owner_view or g is None:
        out.update({"url": f("path"), "thumbUrl": f("thumb_path"), "previewUrl": f("preview_path"),
                    "wmThumbUrl": f("wmthumb_path"), "wmPreviewUrl": f("wmpreview_path")})
        if kind != "image":
            out["previewUrl"] = f("path")   # videos / audio / PDFs play or open from the file itself
        return out
    if kind != "image":
        # Videos, audio, PDFs, other files: the small picture is a still from the video (if any); the file
        # itself plays or opens in the viewer, except while the gallery is watermarked (proofing / unpaid).
        if _is_watermarked(g):
            out.update({"url": "", "thumbUrl": f("wmthumb_path"), "previewUrl": "", "watermarked": True})
        else:
            out.update({"url": "", "thumbUrl": f("thumb_path"), "previewUrl": f("path"), "watermarked": False})
        out["canDownload"] = _can_download(g, p["id"])
        return out
    if _is_watermarked(g):
        # No watermarked copy yet: nothing is shown until the photographer's app makes one.
        out.update({"url": "", "thumbUrl": f("wmthumb_path") or f("wmpreview_path"),
                    "previewUrl": f("wmpreview_path") or f("wmthumb_path"), "watermarked": True})
    else:
        original = f("path")
        out.update({"url": "", "thumbUrl": f("thumb_path") or f("preview_path") or original,
                    "previewUrl": f("preview_path") or original, "watermarked": False})
    out["canDownload"] = _can_download(g, p["id"])
    return out


def _photo_paths(p: Dict[str, Any]) -> List[str]:
    """Every stored file of a photo: the original and its small and watermarked copies."""
    paths = [x for x in (p.get("path"), p.get("thumb_path"), p.get("preview_path"),
                         p.get("wmthumb_path"), p.get("wmpreview_path")) if x]
    return list(dict.fromkeys(paths))  # the viewer copy can be the photo itself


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
        "photos": [_photo_out(p, request, g, owner_view) for p in g.get("photos", [])],
        "favorites": list(g.get("favorites", [])),
        "favoritesUpdatedAt": g.get("favorites_updated_at", ""),
        "ownerId": g.get("owner_id", ""),
        "downloadMode": _download_mode(g),
        "isPaid": bool(g.get("is_paid")),
        "watermarked": _is_watermarked(g),
        "folders": list(g.get("folders", [])),
        "coverPhotoId": g.get("cover_photo_id", ""),
        "theme": g.get("theme") if g.get("theme") in THEMES else "classic",
        **_expiry_info(g),
    }
    out["comments"] = [_comment_out(c) for c in g.get("comments", [])]
    if owner_view:
        out["pin"] = g.get("pin", "")
        out["clientPhone"] = g.get("client_phone", "")
        out["printRequests"] = [_print_request_out(r) for r in reversed(g.get("print_requests", []))]
    return out


# ---------------------------------------------------------------------------
# Print requests: the client picks photos and asks the studio for prints or photobook boards
# (A3 / A4 / A5). The studio is notified and arranges price and payment with the client directly.
# ---------------------------------------------------------------------------
PRINT_PRODUCTS = {"print": "Print", "board": "Photobook board"}
PRINT_SIZES = ("A3", "A4", "A5")
MAX_PRINT_REQUESTS = 50
MAX_PRINT_ITEMS = 100


def _print_request_out(r: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": r.get("id", ""), "name": r.get("name", ""), "phone": r.get("phone", ""), "note": r.get("note", ""),
            "status": r.get("status", "new"), "createdAt": r.get("created_at", ""),
            "items": [{"photoId": i.get("photo_id", ""), "photoName": i.get("photo_name", ""),
                       "product": i.get("product", "print"), "size": i.get("size", "A4"),
                       "qty": int(i.get("qty", 1))} for i in r.get("items", [])],
            "totalQty": sum(int(i.get("qty", 1)) for i in r.get("items", []))}


# ---------------------------------------------------------------------------
# Edit notes: the client taps a photo and writes what to change ("remove the pole behind me").
# The studio sees them per photo and in one list, with the file names for Ease Retouch Beta,
# and marks each one done. The client sees the notes they wrote and when they are done.
# ---------------------------------------------------------------------------
MAX_COMMENTS_PER_GALLERY = 500
MAX_COMMENT_CHARS = 500


def _comment_out(c: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": c.get("id", ""), "photoId": c.get("photo_id", ""), "photoName": c.get("photo_name", ""),
            "text": c.get("text", ""), "name": c.get("name", ""), "status": c.get("status", "new"),
            "createdAt": c.get("created_at", ""), "doneAt": c.get("done_at", "")}


def _clean_folders(value: Any) -> List[str]:
    seen, folders = set(), []
    for name in (value if isinstance(value, list) else [])[:MAX_FOLDERS]:
        name = _clean_text(name, 40)
        if name and name.lower() not in seen:
            seen.add(name.lower())
            folders.append(name)
    return folders


# ---------------------------------------------------------------------------
# Notifications for the photographer: "Sarah opened her gallery", "picked 42 favorites",
# "downloaded everything". Repeats within a short time update the last note instead of adding more.
# ---------------------------------------------------------------------------
MAX_EVENTS_PER_OWNER = 200


def _add_event(g: Dict[str, Any], kind: str, count: int = 0, all_photos: bool = False, merge_minutes: int = 30):
    owner = g.get("owner_id", "")
    if not owner:
        return
    try:
        events = _by_owner(EVENTS, owner)
        now = datetime.now(timezone.utc)
        for e in events:
            if e.get("gallery_id") == g["_id"] and e.get("kind") == kind and not e.get("read"):
                try:
                    age = (now - datetime.fromisoformat(e.get("updated_at") or e.get("created_at"))).total_seconds()
                except (TypeError, ValueError):
                    continue
                if age < merge_minutes * 60:
                    if kind == "opened":
                        return  # already told
                    e.update({"count": count if kind == "favorites" else int(e.get("count", 0)) + count,
                              "all": bool(e.get("all")) or all_photos, "updated_at": _now()})
                    _put(EVENTS, e)
                    return
        _put(EVENTS, {"_id": secrets.token_urlsafe(9), "owner_id": owner, "gallery_id": g["_id"],
                      "client": g.get("client", ""), "kind": kind, "count": count, "all": all_photos,
                      "read": False, "created_at": _now(), "updated_at": _now()})
        if len(events) + 1 > MAX_EVENTS_PER_OWNER:
            for old in sorted(events, key=lambda e: e.get("created_at", ""))[:len(events) + 1 - MAX_EVENTS_PER_OWNER]:
                _delete(EVENTS, old["_id"])
    except Exception as e:  # a missed note must never break the client's gallery
        print(f"[EaseGallery] Could not record {kind} event: {e}")


def _event_out(e: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": e["_id"], "galleryId": e.get("gallery_id", ""), "client": e.get("client", ""),
            "kind": e.get("kind", ""), "count": int(e.get("count", 0)), "all": bool(e.get("all")),
            "read": bool(e.get("read")), "at": e.get("updated_at") or e.get("created_at", "")}


STUDIO_NOT_PUBLISHED = "This studio's page isn't published yet. Please contact the studio directly."


def _studio_is_published(owner_id: str) -> bool:
    """The public studio page (Home photos, About Us, Location, reviews) is part of a paid plan; on the free
    trial the photographer can set it all up and preview it, but visitors don't see it."""
    return _user_plan({"id": owner_id})["id"] != "free"


def _studio_public(owner_id: str, request: Request, for_visitors: bool = False) -> Dict[str, Any]:
    s = _get(STUDIOS, owner_id) or {}
    photo = s.get("photo_path") or ""
    profile = dict(s.get("profile") or {})
    published = True
    if for_visitors and not _studio_is_published(owner_id):
        # Free trial: the client of the trial gallery gets the studio's WhatsApp number only.
        published = False
        profile = {k: v for k, v in profile.items() if k == "whatsapp"}
        photo = ""
    return {"ownerId": owner_id, "profile": profile, "published": published,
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
    plan = _user_plan(user)
    return {
        "success": True,
        "ownerId": user["id"],
        "storage": {"usedBytes": used, "maxBytes": plan["maxBytes"], "cloud": bool(_bunny_password())},
        "plan": {"id": plan["id"], "name": plan["name"], "price": plan["price"], "expiryDate": plan["expiryDate"],
                 "maxBytes": plan["maxBytes"], "maxClientGalleries": plan["maxClientGalleries"],
                 "maxPhotos": plan["maxPhotos"],
                 # Plan ran out: when client galleries show "paused" (endedOn + 60 days).
                 "endedOn": plan.get("endedOn", ""), "pausesOn": plan.get("pausesOn", ""),
                 "paused": bool(plan.get("paused")),
                 "clientGalleries": sum(1 for g in galleries if not g.get("is_portfolio"))},
        "plans": _plans_for_sale(),
        "galleries": [_gallery_out(g, request, owner_view=True) for g in galleries],
        "studio": {**_studio_public(user["id"], request), "published": plan["id"] != "free"},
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
    plan = _require_paid_plan(user)
    mine = _by_owner(GALLERIES, user["id"])
    if len(mine) >= MAX_GALLERIES_PER_ACCOUNT:
        raise HTTPException(status_code=400, detail=f"You can have up to {MAX_GALLERIES_PER_ACCOUNT} galleries. Delete old ones first.")
    if sum(1 for x in mine if not x.get("is_portfolio")) >= plan["maxClientGalleries"]:
        raise HTTPException(status_code=402, detail=(
            f"Your free trial includes {plan['maxClientGalleries']} client gallery of up to {plan['maxPhotos']} photos."
            if plan["id"] == "free" else f"Your plan allows {plan['maxClientGalleries']} client galleries.") + _upgrade_hint())
    if any(not g.get("is_portfolio") and g.get("client", "").lower() == client.lower() for g in mine):
        raise HTTPException(status_code=409, detail=f'A gallery for "{client}" already exists.')
    g = {"_id": secrets.token_urlsafe(9), "owner_id": user["id"], "client": client,
         "title": _clean_text(payload.get("title"), 120) or f"{client} Collection",
         "category": _clean_text(payload.get("category"), 40), "pin": pin, "is_locked": False,
         "is_portfolio": False, "photos": [], "favorites": [], "created_at": _now(), "updated_at": _now(),
         "expires_on": _parse_expiry(payload.get("expiresOn")),
         "reminder_days": _parse_reminder_days(payload.get("reminderDays")),
         "client_phone": _clean_phone(payload.get("clientPhone")),
         "download_mode": payload.get("downloadMode") if payload.get("downloadMode") in DOWNLOAD_MODES else "all",
         "is_paid": False, "folders": _clean_folders(payload.get("folders")), "cover_photo_id": "",
         "theme": payload.get("theme") if payload.get("theme") in THEMES else "classic"}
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
    renamed = ""
    if "client" in payload and not g.get("is_portfolio"):
        # Rename: the link (gallery id) and the PIN stay the same, so the client's invitation still works.
        client = _clean_text(payload.get("client"), 80)
        if not client:
            raise HTTPException(status_code=400, detail="Please enter the client name.")
        if client != g.get("client", ""):
            if any(x["_id"] != gid and not x.get("is_portfolio") and x.get("client", "").lower() == client.lower()
                   for x in _by_owner(GALLERIES, user["id"])):
                raise HTTPException(status_code=409, detail=f'A gallery for "{client}" already exists.')
            g["client"] = renamed = client
    if not g.get("is_portfolio"):
        if "expiresOn" in payload:
            g["expires_on"] = _parse_expiry(payload.get("expiresOn"))
        if "reminderDays" in payload:
            g["reminder_days"] = _parse_reminder_days(payload.get("reminderDays"))
        if "clientPhone" in payload:
            g["client_phone"] = _clean_phone(payload.get("clientPhone"))
        if "downloadMode" in payload:
            if payload.get("downloadMode") not in DOWNLOAD_MODES:
                raise HTTPException(status_code=400, detail="Unknown download setting.")
            g["download_mode"] = payload["downloadMode"]
        if "isPaid" in payload:
            g["is_paid"] = bool(payload.get("isPaid"))
        if "theme" in payload:
            g["theme"] = payload.get("theme") if payload.get("theme") in THEMES else "classic"
    if "folders" in payload:
        g["folders"] = _clean_folders(payload.get("folders"))
        names = {n.lower(): n for n in g["folders"]}
        for p in g.get("photos", []):  # photos of a removed folder go back to "All photos"
            p["folder"] = names.get((p.get("folder") or "").lower(), "")
    if "coverPhotoId" in payload:
        cover = str(payload.get("coverPhotoId") or "")
        g["cover_photo_id"] = cover if any(p["id"] == cover for p in g.get("photos", [])) else ""
    if "favorites" in payload:
        ids = {p["id"] for p in g.get("photos", [])}
        g["favorites"] = [i for i in (payload.get("favorites") or []) if i in ids]
        g["favorites_updated_at"] = _now()
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    if renamed:  # the studio's notifications show the new name too
        for e in _by_owner(EVENTS, user["id"]):
            if e.get("gallery_id") == gid and e.get("client") != renamed:
                e["client"] = renamed
                _put(EVENTS, e)
    return {"success": True, "gallery": _gallery_out(g, request, owner_view=True)}


@router.delete("/galleries/{gid}")
async def delete_gallery(gid: str, user: Dict[str, Any] = Depends(require_user)):
    g = _owned_gallery(gid, user)
    if g.get("is_portfolio"):
        raise HTTPException(status_code=400, detail="The studio portfolio can't be deleted; remove its photos instead.")
    _delete(GALLERIES, gid)
    await _remove_files([path for p in g.get("photos", []) for path in _photo_paths(p)])
    return {"success": True}


def _check_room(g: Dict[str, Any], user: Dict[str, Any], plan: Dict[str, Any], adding_bytes: int):
    """Refuses an upload when the gallery is full or the plan's storage would run out."""
    if len(g.get("photos", [])) >= plan["maxPhotos"]:
        raise HTTPException(status_code=402 if plan["id"] == "free" else 400, detail=(
            f"Your free trial allows {plan['maxPhotos']} photos per gallery." + _upgrade_hint()
            if plan["id"] == "free" else f"This gallery already has {plan['maxPhotos']} photos."))
    used = sum(_photo_bytes(p) for x in _by_owner(GALLERIES, user["id"]) for p in x.get("photos", []))
    if used + adding_bytes > plan["maxBytes"]:
        gb = plan["maxBytes"] / GB
        raise HTTPException(status_code=402, detail=f"Your Ease Gallery storage ({gb:g} GB, {plan['name']}) is full. "
                                                    f"Delete old galleries to make room" +
                                                    (", or upgrade to Pro ($12/month, 40 GB)." if plan["id"] != "pro" else "."))


def _store_type_for(kind: str, content_type: str, name: str):
    """(extension, stored Content-Type, size limit) for an uploaded file."""
    if kind == "image":
        return ALLOWED_TYPES[content_type], content_type, MAX_PHOTO_BYTES
    ext = _stored_ext(name)
    # Media keeps its type so it plays in the browser; everything else is a plain download.
    store_type = content_type if kind in ("video", "audio", "pdf") and ext != ".bin" else "application/octet-stream"
    return ext, store_type, MAX_FILE_BYTES


@router.post("/galleries/{gid}/photos")
async def upload_photo(gid: str, request: Request, name: str = "", folder: str = "", preview: int = 0,
                       osize: int = 0, modified: int = 0, user: Dict[str, Any] = Depends(require_user)):
    """Body is the raw image file (Content-Type image/jpeg etc.). folder = one of the gallery's folders.
    preview=1: the app sent a screen-size copy (fast upload), so the same file is also the viewer copy
    and no separate 'preview' needs uploading. osize = the size of the file on the photographer's device
    (before any fast copy), so the app can recognise files that are already in the gallery.
    modified = the file's own date (ms since 1970), for sorting by date modified."""
    g = _owned_gallery(gid, user)
    plan = _require_paid_plan(user)
    _require_file_storage()
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower() or "application/octet-stream"
    kind = _file_kind(content_type, name)
    _check_room(g, user, plan, int(request.headers.get("content-length") or 0))

    ext, store_type, limit = _store_type_for(kind, content_type, name)
    path = f"{FILES_PREFIX}/{gid}/{secrets.token_urlsafe(18)}{ext}"
    size = await _stream_to_storage(path, request, store_type, limit)
    photo = _record_photo(gid, user, path, size, name, kind, ext, store_type, content_type, folder, preview, osize,
                          modified)
    return {"success": True, "photo": _photo_out(photo, request)}


def _file_date(value: Any) -> int:
    """A file's own date as sent by the app (ms since 1970); 0 when missing or not a number."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _record_photo(gid: str, user: Dict[str, Any], path: str, size: int, name: str, kind: str, ext: str,
                  store_type: str, content_type: str, folder: str, preview: int, osize: int,
                  modified: int = 0) -> Dict[str, Any]:
    """Adds a file already saved in storage to the gallery (the same file twice is only added once)."""
    # Re-read so two uploads finishing together don't overwrite each other's entry.
    g = _owned_gallery(gid, user)
    same = next((p for p in g.get("photos", []) if p.get("path") == path), None)
    if same:
        return same
    photo = {"id": secrets.token_urlsafe(6), "path": path, "name": _clean_file_name(name, kind, ext), "size": size,
             "type": store_type, "kind": kind, "added_at": _now()}
    if osize > 0:
        photo["orig_size"] = osize
    if modified > 0:
        photo["modified"] = modified
    if preview and kind == "image" and content_type in ("image/jpeg", "image/webp"):
        photo["preview_path"] = path
    folder_names = {n.lower(): n for n in g.get("folders", [])}
    photo["folder"] = folder_names.get(_clean_text(folder, 40).lower(), "")
    g.setdefault("photos", []).append(photo)
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    return photo


def _clean_file_name(name: str, kind: str, ext: str) -> str:
    return re.sub(r"[\\/:*?\"<>|\r\n]+", "_", name or "")[:120] or f"{kind}{ext}"


# ---------------------------------------------------------------------------
# Large files (videos, big documents) go up in pieces, several at a time. A stopped upload or a dropped
# connection continues from the pieces already saved instead of starting again, and the same file picked
# again (same name, size and date on the device) continues the same upload instead of adding a copy.
# Bunny can't append to a file, so each piece is stored on its own; when all have arrived the server
# joins them into one file in the background (the app checks back every few seconds), then removes them.
# ---------------------------------------------------------------------------
UPLOADS = "ease_gallery_uploads"
CHUNK_BYTES = 8 * 1024 * 1024
UPLOAD_KEEP_DAYS = 7                 # unfinished uploads (and their pieces) are removed after a week
ASSEMBLE_STALE_SECS = 20 * 60        # a join that never finished (server restarted) is started again
_JOIN_TASKS: Dict[str, asyncio.Task] = {}


def _parts_dir(uid: str) -> str:
    return f"{FILES_PREFIX}/_parts/{uid}"


def _part_path(uid: str, n: int) -> str:
    return f"{_parts_dir(uid)}/{n:05d}"


def _chunk_total(s: Dict[str, Any]) -> int:
    return max(1, -(-int(s["size"]) // int(s["chunk_size"])))


def _chunk_len(s: Dict[str, Any], n: int) -> int:
    return min(int(s["chunk_size"]), int(s["size"]) - n * int(s["chunk_size"]))


def _iso_age_secs(value: str) -> float:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(value)).total_seconds()
    except (TypeError, ValueError):
        return 1e12


async def _received_parts(s: Dict[str, Any]) -> List[int]:
    """Pieces already saved in full (checked in storage, so it is right even after a server restart)."""
    found: Dict[str, int] = {}
    key = _bunny_password()
    if key:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(f"{BUNNY_STORAGE_URL}/{_parts_dir(s['_id'])}/",
                                    headers={"AccessKey": key, "Accept": "application/json"})
        if resp.status_code == 404:
            return []
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail="Could not check the upload. Please try again.")
        for item in resp.json() or []:
            if not item.get("IsDirectory"):
                found[str(item.get("ObjectName", ""))] = int(item.get("Length") or 0)
    else:
        folder = os.path.join(LOCAL_FILES_DIR, *_parts_dir(s["_id"]).split("/"))
        if os.path.isdir(folder):
            for name in os.listdir(folder):
                found[name] = os.path.getsize(os.path.join(folder, name))
    return [n for n in range(_chunk_total(s)) if found.get(f"{n:05d}") == _chunk_len(s, n)]


async def _remove_parts(uid: str):
    key = _bunny_password()
    if key:
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                await client.delete(f"{BUNNY_STORAGE_URL}/{_parts_dir(uid)}/", headers={"AccessKey": key})
        except Exception as e:
            print(f"[EaseGallery] Could not remove upload pieces {uid}: {e}")
        return
    shutil.rmtree(os.path.join(LOCAL_FILES_DIR, *_parts_dir(uid).split("/")), ignore_errors=True)


async def _forget_old_uploads(owner_id: str):
    for s in _by_owner(UPLOADS, owner_id):
        finished_long_ago = s.get("photo_id") and _iso_age_secs(s.get("updated_at", "")) > 86400
        if finished_long_ago or _iso_age_secs(s.get("updated_at", "")) > UPLOAD_KEEP_DAYS * 86400:
            _delete(UPLOADS, s["_id"])
            await _remove_parts(s["_id"])


def _own_upload(gid: str, uid: str, user: Dict[str, Any]) -> Dict[str, Any]:
    s = _get(UPLOADS, uid)
    if not s or s.get("owner_id") != user["id"] or s.get("gid") != gid:
        raise HTTPException(status_code=404, detail="This upload was not found. Please upload the file again.")
    return s


def _upload_answer(s: Dict[str, Any], received: List[int]) -> Dict[str, Any]:
    out = {"success": True, "uploadId": s["_id"], "chunkSize": s["chunk_size"], "chunks": _chunk_total(s),
           "received": received}
    gw = _gateway()
    if gw and _chunk_total(s) <= GATEWAY_MAX_PIECES:
        # The pieces go to the upload gateway (Cloudflare), not through this server.
        out["gateway"] = gw[0]
        out["ticket"] = _make_ticket(gw[1], {"m": "parts", "d": _parts_dir(s["_id"]), "c": _chunk_total(s),
                                             "s": int(s["chunk_size"]), "z": int(s["size"]),
                                             "e": int(time.time()) + UPLOAD_KEEP_DAYS * 86400})
    return out


@router.post("/galleries/{gid}/uploads")
async def start_upload(gid: str, request: Request, payload: Dict[str, Any] = Body(...),
                       user: Dict[str, Any] = Depends(require_user)):
    """Starts (or continues) a large upload: { name, size, type, folder, fingerprint, modified }.
    Answers with the upload id, the piece size and the pieces already saved."""
    g = _owned_gallery(gid, user)
    plan = _require_paid_plan(user)
    _require_file_storage()
    name = str(payload.get("name") or "")[:200]
    size = int(payload.get("size") or 0)
    content_type = str(payload.get("type") or "").split(";")[0].strip().lower() or "application/octet-stream"
    if size <= 0:
        raise HTTPException(status_code=400, detail="The file is empty.")
    kind = _file_kind(content_type, name)
    ext, store_type, limit = _store_type_for(kind, content_type, name)
    if size > limit:
        raise HTTPException(status_code=413, detail=f"This file is larger than {limit // (1024 * 1024)} MB.")
    fingerprint = _clean_text(payload.get("fingerprint"), 300)
    await _forget_old_uploads(user["id"])
    if fingerprint:
        for s in _by_owner(UPLOADS, user["id"]):
            if s.get("gid") == gid and s.get("fingerprint") == fingerprint and int(s.get("size", 0)) == size:
                if s.get("photo_id"):
                    p = next((x for x in g.get("photos", []) if x["id"] == s["photo_id"]), None)
                    if p:   # already uploaded: never add it twice
                        return {"success": True, "uploadId": s["_id"], "done": True, "photo": _photo_out(p, request)}
                    continue   # the photographer deleted it since: a new upload
                s["updated_at"] = _now()
                _put(UPLOADS, s)
                return _upload_answer(s, await _received_parts(s))
    _check_room(g, user, plan, size)
    s = {"_id": secrets.token_urlsafe(12), "owner_id": user["id"], "gid": gid,
         "name": _clean_file_name(name, kind, ext), "size": size, "type": store_type, "kind": kind, "ext": ext,
         "folder": _clean_text(payload.get("folder"), 40), "fingerprint": fingerprint,
         "modified": _file_date(payload.get("modified")),
         "chunk_size": _gateway_chunk_bytes(size) if _gateway() else CHUNK_BYTES,
         "created_at": _now(), "updated_at": _now()}
    _put(UPLOADS, s)
    return _upload_answer(s, [])


@router.put("/galleries/{gid}/uploads/{uid}/chunks/{n}")
async def upload_chunk(gid: str, uid: str, n: int, request: Request, user: Dict[str, Any] = Depends(require_user)):
    """Body: piece n of the file, exactly chunkSize bytes (the last piece: what is left)."""
    s = _own_upload(gid, uid, user)
    if s.get("photo_id"):
        return {"success": True, "done": True}
    if n < 0 or n >= _chunk_total(s):
        raise HTTPException(status_code=400, detail="Unknown piece of the file.")
    expected = _chunk_len(s, n)
    if int(request.headers.get("content-length") or 0) != expected:
        raise HTTPException(status_code=400, detail="This piece of the file has the wrong size. Please try again.")
    size = await _stream_to_storage(_part_path(uid, n), request, "application/octet-stream", expected)
    if size != expected:
        await _remove_files([_part_path(uid, n)])
        raise HTTPException(status_code=400, detail="This piece of the file did not arrive in full. Please try again.")
    latest = _get(UPLOADS, uid)
    if latest:
        latest["updated_at"] = _now()
        _put(UPLOADS, latest)
    return {"success": True}


async def _join_parts(s: Dict[str, Any], path: str):
    total = _chunk_total(s)
    gw = _gateway()
    if gw and total <= GATEWAY_MAX_PIECES:
        # The gateway reads the pieces and saves the whole file, so the bytes never pass through this server.
        ticket = _make_ticket(gw[1], {"m": "join", "d": _parts_dir(s["_id"]), "c": total, "s": int(s["chunk_size"]),
                                      "z": int(s["size"]), "p": path, "t": s["type"], "e": int(time.time()) + 3600})
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(1800.0, connect=30.0)) as client:
                resp = await client.post(f"{gw[0]}/join", json={"ticket": ticket})
            if resp.status_code == 200:
                return
            print(f"[EaseGallery] Upload gateway could not join {s['_id']}: {resp.status_code} {resp.text[:200]}")
        except httpx.HTTPError as e:
            print(f"[EaseGallery] Upload gateway unreachable for joining {s['_id']}: {e}")
        # The file is never lost: this server joins the pieces itself instead (the old way).
    key = _bunny_password()
    if not key:
        full = os.path.join(LOCAL_FILES_DIR, *path.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)

        def join():
            with open(full, "wb") as out:
                for n in range(total):
                    with open(os.path.join(LOCAL_FILES_DIR, *_part_path(s["_id"], n).split("/")), "rb") as part:
                        shutil.copyfileobj(part, out, 1024 * 1024)
        await asyncio.to_thread(join)
        return
    async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=30.0)) as client:
        async def body():
            for n in range(total):
                async with client.stream("GET", f"{BUNNY_STORAGE_URL}/{_part_path(s['_id'], n)}",
                                         headers={"AccessKey": key}) as part:
                    if part.status_code != 200:
                        raise RuntimeError(f"piece {n} could not be read ({part.status_code})")
                    async for chunk in part.aiter_bytes():
                        yield chunk
        resp = await client.put(f"{BUNNY_STORAGE_URL}/{path}", content=body(), headers={
            "AccessKey": key, "Content-Type": s["type"], "Content-Length": str(s["size"])})
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"storage answered {resp.status_code} {resp.text[:200]}")


async def _assemble_upload(uid: str):
    s = _get(UPLOADS, uid)
    if not s:
        return
    path = f"{FILES_PREFIX}/{s['gid']}/{secrets.token_urlsafe(18)}{s['ext']}"
    try:
        await _join_parts(s, path)
        g = _get(GALLERIES, s["gid"])
        if not g:   # the gallery was deleted meanwhile
            await _remove_files([path])
            _delete(UPLOADS, uid)
            await _remove_parts(uid)
            return
        photo = {"id": secrets.token_urlsafe(6), "path": path, "name": s["name"], "size": int(s["size"]),
                 "orig_size": int(s["size"]), "type": s["type"], "kind": s["kind"], "added_at": _now()}
        if s.get("modified"):
            photo["modified"] = s["modified"]
        folder_names = {f.lower(): f for f in g.get("folders", [])}
        photo["folder"] = folder_names.get((s.get("folder") or "").lower(), "")
        g.setdefault("photos", []).append(photo)
        g["updated_at"] = _now()
        _put(GALLERIES, g)
        s = _get(UPLOADS, uid) or s
        s["photo_id"] = photo["id"]
        s.pop("assembling_since", None)
        s.pop("assemble_error", None)
        s["updated_at"] = _now()
        _put(UPLOADS, s)
        await _remove_parts(uid)
    except Exception as e:
        print(f"[EaseGallery] Joining upload {uid} failed: {e}")
        await _remove_files([path])
        s = _get(UPLOADS, uid)
        if s:
            s.pop("assembling_since", None)
            s["assemble_error"] = "The file could not be saved to cloud storage. Please try again."
            _put(UPLOADS, s)
    finally:
        _JOIN_TASKS.pop(uid, None)


@router.post("/galleries/{gid}/uploads/{uid}/complete")
async def complete_upload(gid: str, uid: str, request: Request, user: Dict[str, Any] = Depends(require_user)):
    """Called when every piece is sent; call again every few seconds while it answers assembling: true.
    missing: [...] = pieces that never arrived (send them, then call this again)."""
    s = _own_upload(gid, uid, user)
    if s.get("photo_id"):
        g = _owned_gallery(gid, user)
        p = next((x for x in g.get("photos", []) if x["id"] == s["photo_id"]), None)
        if not p:
            raise HTTPException(status_code=410, detail="This file was removed from the gallery.")
        return {"success": True, "photo": _photo_out(p, request)}
    if s.get("assembling_since") and _iso_age_secs(s["assembling_since"]) < ASSEMBLE_STALE_SECS:
        return {"success": True, "assembling": True}
    if s.get("assemble_error"):
        error = s.pop("assemble_error")
        _put(UPLOADS, s)
        raise HTTPException(status_code=502, detail=error)
    received = set(await _received_parts(s))
    missing = [n for n in range(_chunk_total(s)) if n not in received]
    if missing:
        return {"success": True, "missing": missing}
    g = _owned_gallery(gid, user)
    _check_room(g, user, _require_paid_plan(user), 0)
    s["assembling_since"] = _now()
    s["updated_at"] = _now()
    _put(UPLOADS, s)
    _JOIN_TASKS[uid] = asyncio.create_task(_assemble_upload(uid))
    return {"success": True, "assembling": True}


@router.delete("/galleries/{gid}/uploads/{uid}")
async def cancel_upload(gid: str, uid: str, user: Dict[str, Any] = Depends(require_user)):
    """The photographer discarded an unfinished upload: its pieces are removed."""
    s = _own_upload(gid, uid, user)
    if s.get("photo_id") or s.get("assembling_since"):
        return {"success": True, "finished": bool(s.get("photo_id"))}
    _delete(UPLOADS, uid)
    await _remove_parts(uid)
    return {"success": True}


MAX_VARIANT_BYTES = 6 * 1024 * 1024
# thumb / preview: clean small copies; wmthumb / wmpreview: the same with the studio watermark across the middle.
VARIANT_KINDS = ("thumb", "preview", "wmthumb", "wmpreview")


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
    size = await _stream_to_storage(path, request, content_type, MAX_VARIANT_BYTES, limited=False)
    return await _record_variant(gid, photo_id, kind, path, size, w, h, user, request)


async def _record_variant(gid: str, photo_id: str, kind: str, path: str, size: int, w: int, h: int,
                          user: Dict[str, Any], request: Request) -> Dict[str, Any]:
    # Re-read: other uploads may have changed the gallery meanwhile.
    g = _owned_gallery(gid, user)
    photo = next((p for p in g.get("photos", []) if p["id"] == photo_id), None)
    if not photo:
        await _remove_files([path])
        raise HTTPException(status_code=404, detail="Photo not found.")
    if photo.get(f"{kind}_path") == path:   # already recorded (the app asked twice)
        return {"success": True, "photo": _photo_out(photo, request)}
    old = photo.get(f"{kind}_path")
    old_size = int(photo.get(f"{kind}_bytes", 0))
    photo[f"{kind}_path"] = path
    photo[f"{kind}_bytes"] = size
    photo["variant_bytes"] = max(0, int(photo.get("variant_bytes", 0)) - old_size + size)
    if 0 < w <= 20000 and 0 < h <= 20000:
        photo["w"], photo["h"] = int(w), int(h)
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    if old and old != photo.get("path"):  # the viewer copy may be the photo itself (fast upload)
        await _remove_files([old])
    return {"success": True, "photo": _photo_out(photo, request)}


# ---------------------------------------------------------------------------
# Upload gateway (upload_gateway/worker.js, a free Cloudflare Worker). Render's free plan includes 5 GB of
# outgoing traffic a month, and every file sent through this server counted against it (videos twice: once
# in pieces, once when joined). With UPLOAD_GATEWAY_URL and UPLOAD_GATEWAY_SECRET set, the app sends file
# bytes to the gateway, which saves them in Bunny. This server only signs tickets (where a file may be saved
# and how large it may be) and checks the gateway's signed receipts before adding the file to a gallery.
# Without the two settings (or when the gateway can't be reached) files come through this server as before.
# ---------------------------------------------------------------------------
GATEWAY_MAX_PIECES = 45            # the gateway joins at most 48 pieces (Cloudflare's free-plan request limit)
GATEWAY_TICKET_SECS = 6 * 3600


def _gateway():
    """(address, secret) of the upload gateway, or None when it is not set up."""
    url = (os.environ.get("UPLOAD_GATEWAY_URL") or "").strip().rstrip("/")
    secret = (os.environ.get("UPLOAD_GATEWAY_SECRET") or "").strip()
    if url.startswith("http") and len(secret) >= 32 and _bunny_password():
        return url, secret
    return None


def _gateway_chunk_bytes(size: int) -> int:
    """8 MB pieces, larger for very large files so there are never more than GATEWAY_MAX_PIECES (whole MBs)."""
    mb = 1024 * 1024
    per_piece = -(-int(size) // GATEWAY_MAX_PIECES)          # rounded up
    return max(CHUNK_BYTES, -(-per_piece // mb) * mb)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _sign(secret: str, message: str) -> str:
    return _b64(hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest())


def _make_ticket(secret: str, payload: Dict[str, Any]) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_sign(secret, 'ticket|' + body)}"


def _checked_receipt(payload: Dict[str, Any], user: Dict[str, Any], gid: str, kind: str):
    """The ticket this server signed + the gateway's receipt that the file was saved: (ticket contents, size)."""
    gw = _gateway()
    if not gw:
        raise HTTPException(status_code=503, detail="Uploading through the gateway is switched off. Please upload the file again.")
    ticket = str(payload.get("ticket") or "")
    receipt = str(payload.get("receipt") or "")
    try:
        size = int(payload.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    body, _, sig = ticket.partition(".")
    refused = HTTPException(status_code=400, detail="The upload could not be confirmed. Please upload the file again.")
    if not body or not hmac.compare_digest(sig.encode(), _sign(gw[1], "ticket|" + body).encode()):
        raise refused
    if not hmac.compare_digest(receipt.encode(), _sign(gw[1], f"receipt|{ticket}|{size}").encode()):
        raise refused
    t = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    if t.get("g") != gid or t.get("o") != user["id"] or t.get("k") != kind or not (0 < size <= int(t.get("max") or 0)):
        raise refused
    return t, size


def _variant_ticket(secret: str, gid: str, photo_id: str, kind: str, user: Dict[str, Any]) -> str:
    path = f"{FILES_PREFIX}/{gid}/{secrets.token_urlsafe(18)}-{kind}.jpg"
    return _make_ticket(secret, {"m": "put", "p": path, "max": MAX_VARIANT_BYTES, "t": "image/jpeg",
                                 "e": int(time.time()) + 86400, "g": gid, "o": user["id"], "k": "variant",
                                 "ph": photo_id, "vk": kind})


@router.post("/galleries/{gid}/photos/ticket")
async def photo_upload_ticket(gid: str, payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(require_user)):
    """{ name, size, type } -> { gateway, ticket } to send the file to the upload gateway, then
    /photos/register. gateway: null = the gateway is not set up: upload to /photos as before."""
    gw = _gateway()
    if not gw:
        return {"success": True, "gateway": None}
    g = _owned_gallery(gid, user)
    plan = _require_paid_plan(user)
    name = str(payload.get("name") or "")[:200]
    try:
        size = int(payload.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    content_type = str(payload.get("type") or "").split(";")[0].strip().lower() or "application/octet-stream"
    if size <= 0:
        raise HTTPException(status_code=400, detail="The file is empty.")
    kind = _file_kind(content_type, name)
    ext, store_type, limit = _store_type_for(kind, content_type, name)
    if size > limit:
        raise HTTPException(status_code=413, detail=f"This file is larger than {limit // (1024 * 1024)} MB.")
    _check_room(g, user, plan, size)
    path = f"{FILES_PREFIX}/{gid}/{secrets.token_urlsafe(18)}{ext}"
    ticket = _make_ticket(gw[1], {"m": "put", "p": path, "max": size, "t": store_type,
                                  "e": int(time.time()) + GATEWAY_TICKET_SECS, "g": gid, "o": user["id"],
                                  "k": "file", "n": name, "ct": content_type})
    return {"success": True, "gateway": gw[0], "ticket": ticket}


@router.post("/galleries/{gid}/photos/register")
async def register_photo(gid: str, request: Request, payload: Dict[str, Any] = Body(...),
                         user: Dict[str, Any] = Depends(require_user)):
    """{ ticket, receipt, size, folder, preview, osize, modified }: adds a file the gateway saved to the gallery.
    Photos also get tickets for their small copies (variantTickets), so those skip a request each."""
    t, size = _checked_receipt(payload, user, gid, "file")
    kind = _file_kind(t["ct"], t["n"])
    ext, store_type, _ = _store_type_for(kind, t["ct"], t["n"])
    try:
        preview, osize = int(payload.get("preview") or 0), int(payload.get("osize") or 0)
    except (TypeError, ValueError):
        preview, osize = 0, 0
    photo = _record_photo(gid, user, t["p"], size, t["n"], kind, ext, store_type, t["ct"],
                          str(payload.get("folder") or ""), preview, osize, _file_date(payload.get("modified")))
    out = {"success": True, "photo": _photo_out(photo, request)}
    if kind == "image":
        secret = _gateway()[1]
        out["variantTickets"] = {k: _variant_ticket(secret, gid, photo["id"], k, user) for k in VARIANT_KINDS}
    return out


@router.post("/galleries/{gid}/photos/{photo_id}/variant/ticket")
async def variant_upload_ticket(gid: str, photo_id: str, kind: str = "thumb", user: Dict[str, Any] = Depends(require_user)):
    """A ticket for one small JPEG copy (see /variant). gateway: null = upload to /variant as before."""
    gw = _gateway()
    if not gw:
        return {"success": True, "gateway": None}
    if kind not in VARIANT_KINDS:
        raise HTTPException(status_code=400, detail="Unknown photo size.")
    g = _owned_gallery(gid, user)
    if not any(p["id"] == photo_id for p in g.get("photos", [])):
        raise HTTPException(status_code=404, detail="Photo not found.")
    return {"success": True, "gateway": gw[0], "ticket": _variant_ticket(gw[1], gid, photo_id, kind, user)}


@router.post("/galleries/{gid}/photos/{photo_id}/variant/register")
async def register_variant(gid: str, photo_id: str, request: Request, payload: Dict[str, Any] = Body(...),
                           user: Dict[str, Any] = Depends(require_user)):
    """{ ticket, receipt, size, w, h }: records a small copy the gateway saved."""
    t, size = _checked_receipt(payload, user, gid, "variant")
    if t.get("ph") != photo_id or t.get("vk") not in VARIANT_KINDS:
        raise HTTPException(status_code=400, detail="The upload could not be confirmed. Please upload the file again.")
    try:
        w, h = int(payload.get("w") or 0), int(payload.get("h") or 0)
    except (TypeError, ValueError):
        w, h = 0, 0
    return await _record_variant(gid, photo_id, t["vk"], t["p"], size, w, h, user, request)


@router.post("/galleries/{gid}/photos/folder")
async def move_photos_to_folder(gid: str, request: Request, payload: Dict[str, Any] = Body(...),
                                user: Dict[str, Any] = Depends(require_user)):
    """Moves photos into one of the gallery's folders ('' = no folder)."""
    g = _owned_gallery(gid, user)
    names = {n.lower(): n for n in g.get("folders", [])}
    target = _clean_text(payload.get("folder"), 40)
    if target and target.lower() not in names:
        raise HTTPException(status_code=400, detail="That folder does not exist in this gallery.")
    ids = set(payload.get("photoIds") or [])
    moved = 0
    for p in g.get("photos", []):
        if p["id"] in ids:
            p["folder"] = names.get(target.lower(), "") if target else ""
            moved += 1
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    return {"success": True, "moved": moved, "gallery": _gallery_out(g, request, owner_view=True)}


@router.get("/galleries/{gid}/selection")
async def gallery_selection(gid: str, request: Request, user: Dict[str, Any] = Depends(require_user)):
    """The client's hearted photos with their originals, for editing (Ease Retouch Beta can use this)."""
    g = _owned_gallery(gid, user)
    favs = set(g.get("favorites", []))
    picked = [p for p in g.get("photos", []) if p["id"] in favs]
    return {"success": True, "galleryId": gid, "client": g.get("client", ""), "title": g.get("title", ""),
            "updatedAt": g.get("favorites_updated_at", ""),
            "photos": [{"id": p["id"], "name": p.get("name", ""), "url": _file_url(p["path"], request),
                        "size": p.get("size", 0), "folder": p.get("folder", "")} for p in picked]}


@router.get("/notifications")
async def my_notifications(user: Dict[str, Any] = Depends(require_user)):
    events = sorted(_by_owner(EVENTS, user["id"]), key=lambda e: e.get("updated_at") or e.get("created_at", ""),
                    reverse=True)
    return {"success": True, "unread": sum(1 for e in events if not e.get("read")),
            "notifications": [_event_out(e) for e in events[:50]]}


@router.post("/notifications/read")
async def mark_notifications_read(user: Dict[str, Any] = Depends(require_user)):
    for e in _by_owner(EVENTS, user["id"]):
        if not e.get("read"):
            e["read"] = True
            _put(EVENTS, e)
    return {"success": True}


@router.delete("/notifications")
async def clear_notifications(user: Dict[str, Any] = Depends(require_user)):
    """The photographer clears their client-activity history (only their own)."""
    events = _by_owner(EVENTS, user["id"])
    for e in events:
        _delete(EVENTS, e["_id"])
    return {"success": True, "removed": len(events)}


@router.delete("/notifications/{event_id}")
async def delete_notification(event_id: str, user: Dict[str, Any] = Depends(require_user)):
    """The photographer deletes one entry from their client-activity history (only their own)."""
    e = _get(EVENTS, event_id)
    if not e or e.get("owner_id") != user["id"]:
        raise HTTPException(status_code=404, detail="That notification is already gone.")
    _delete(EVENTS, event_id)
    return {"success": True}


@router.delete("/galleries/{gid}/photos/{photo_id}")
async def delete_photo(gid: str, photo_id: str, user: Dict[str, Any] = Depends(require_user)):
    g = _owned_gallery(gid, user)
    keep, gone = [], []
    for p in g.get("photos", []):
        (gone if p["id"] == photo_id else keep).append(p)
    if not gone:
        raise HTTPException(status_code=404, detail="Photo not found.")
    g["photos"] = keep
    g["favorites"] = [i for i in g.get("favorites", []) if i != photo_id]
    if g.get("cover_photo_id") == photo_id:
        g["cover_photo_id"] = ""
    g["updated_at"] = _now()
    # Save BEFORE deleting the files: nothing may run between reading the gallery and saving it, or two
    # deletes (or a delete and an upload) at once would put back a removed photo whose files are gone.
    _put(GALLERIES, g)
    await _remove_files([path for p in gone for path in _photo_paths(p)])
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

def _cover_thumb_url(g: Dict[str, Any], request: Request) -> str:
    """The small cover picture shown on the client's card before the PIN: the chosen cover, else the newest
    photo (the same one the photographer's card shows). Watermarked galleries only ever show a watermarked copy."""
    photos = g.get("photos", [])
    chosen = next((p for p in photos if p["id"] == g.get("cover_photo_id")), None)
    for p in ([chosen] if chosen else []) + list(reversed(photos)):
        if _is_watermarked(g):
            path = p.get("wmthumb_path") or p.get("wmpreview_path")
        elif p.get("kind", "image") != "image":
            path = p.get("thumb_path")   # a video's still; never the video or document itself
        else:
            path = p.get("thumb_path") or p.get("preview_path") or p.get("path")
        if path:
            return _file_url(path, request)
    return ""


@router.get("/public/gallery/{gid}")
async def public_gallery_info(gid: str, request: Request):
    """What the client sees before entering the PIN: names only, no photos."""
    g = _get(GALLERIES, gid)
    if not g or g.get("is_portfolio"):
        raise HTTPException(status_code=404, detail="This gallery link is not valid or the gallery was removed.")
    owner = g.get("owner_id", "")
    studio = _studio_public(owner, request, for_visitors=True)
    return {"success": True, "gallery": {"id": gid, "client": g.get("client", ""), "title": g.get("title", ""),
                                         "isLocked": bool(g.get("is_locked")), "ownerId": owner,
                                         "isPaused": _owner_paused(owner), "pausedMessage": ACCOUNT_PAUSED,
                                         "coverUrl": _cover_thumb_url(g, request), **_expiry_info(g)},
            "studio": studio, "reviews": _approved_reviews(owner) if studio["published"] else []}


@router.post("/public/gallery/{gid}/unlock")
async def public_gallery_unlock(gid: str, request: Request, payload: Dict[str, Any] = Body(...)):
    g = _get(GALLERIES, gid)
    if not g or g.get("is_portfolio"):
        raise HTTPException(status_code=404, detail="This gallery link is not valid or the gallery was removed.")
    if g.get("is_locked"):
        raise HTTPException(status_code=423, detail="This collection is locked by the studio. Please contact the studio.")
    _refuse_if_expired(g)
    _refuse_if_paused(g)
    _check_pin(g, payload.get("pin", ""), request)
    _add_event(g, "opened", merge_minutes=60)
    return {"success": True, "gallery": _gallery_out(g, request, owner_view=False)}


@router.post("/public/gallery/{gid}/favorites")
async def public_gallery_favorites(gid: str, request: Request, payload: Dict[str, Any] = Body(...)):
    g = _get(GALLERIES, gid)
    if not g or g.get("is_portfolio"):
        raise HTTPException(status_code=404, detail="Gallery not found.")
    if g.get("is_locked"):
        raise HTTPException(status_code=423, detail="This collection is locked by the studio.")
    _refuse_if_expired(g)
    _refuse_if_paused(g)
    _check_pin(g, payload.get("pin", ""), request)
    ids = {p["id"] for p in g.get("photos", [])}
    g["favorites"] = [i for i in (payload.get("photoIds") or []) if i in ids][:MAX_PHOTOS_PER_GALLERY]
    g["favorites_updated_at"] = _now()
    _put(GALLERIES, g)
    _add_event(g, "favorites", count=len(g["favorites"]), merge_minutes=120)
    # In "favorites only" mode what the client may download changes with their hearts.
    return {"success": True, "favorites": g["favorites"],
            "canDownload": [p["id"] for p in g.get("photos", []) if _can_download(g, p["id"])]}


@router.post("/public/gallery/{gid}/prints")
async def public_request_prints(gid: str, request: Request, payload: Dict[str, Any] = Body(...)):
    """The client asks the studio for prints / photobook boards of chosen photos."""
    g = _get(GALLERIES, gid)
    if not g or g.get("is_portfolio"):
        raise HTTPException(status_code=404, detail="Gallery not found.")
    if g.get("is_locked"):
        raise HTTPException(status_code=423, detail="This collection is locked by the studio.")
    _refuse_if_expired(g)
    _refuse_if_paused(g)
    _check_pin(g, payload.get("pin", ""), request)
    by_id = {p["id"]: p for p in g.get("photos", [])}
    items, seen = [], set()
    for raw in (payload.get("items") or [])[:MAX_PRINT_ITEMS]:
        if not isinstance(raw, dict):
            continue
        pid, product, size = str(raw.get("photoId") or ""), raw.get("product"), raw.get("size")
        if pid not in by_id or product not in PRINT_PRODUCTS or size not in PRINT_SIZES:
            continue
        try:
            qty = max(1, min(99, int(raw.get("qty") or 1)))
        except (TypeError, ValueError):
            qty = 1
        key = (pid, product, size)
        if key in seen:
            continue
        seen.add(key)
        items.append({"photo_id": pid, "photo_name": by_id[pid].get("name", ""), "product": product,
                      "size": size, "qty": qty})
    if not items:
        raise HTTPException(status_code=400, detail="Choose at least one photo, a product and a size.")
    requests_ = g.setdefault("print_requests", [])
    if sum(1 for r in requests_ if r.get("status", "new") == "new") >= MAX_PRINT_REQUESTS:
        raise HTTPException(status_code=429, detail="Too many open print requests. Please contact the studio.")
    req = {"id": secrets.token_urlsafe(6), "name": _clean_text(payload.get("name"), 60),
           "phone": _clean_phone(payload.get("phone")), "note": _clean_text(payload.get("note"), 500),
           "items": items, "status": "new", "created_at": _now()}
    requests_.append(req)
    del requests_[:-MAX_PRINT_REQUESTS * 2]  # keep the newest only
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    _add_event(g, "prints", count=sum(i["qty"] for i in items), merge_minutes=0)
    return {"success": True, "request": _print_request_out(req)}


@router.patch("/galleries/{gid}/prints/{rid}")
async def update_print_request(gid: str, rid: str, request: Request, payload: Dict[str, Any] = Body(...),
                               user: Dict[str, Any] = Depends(require_user)):
    """The photographer marks a print request done (or back to new), or removes it."""
    g = _owned_gallery(gid, user)
    reqs = g.get("print_requests", [])
    r = next((x for x in reqs if x.get("id") == rid), None)
    if not r:
        raise HTTPException(status_code=404, detail="Print request not found.")
    if payload.get("remove"):
        g["print_requests"] = [x for x in reqs if x.get("id") != rid]
    else:
        r["status"] = "done" if payload.get("status") == "done" else "new"
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    return {"success": True, "gallery": _gallery_out(g, request, owner_view=True)}


def _client_gallery(gid: str, pin: Any, request: Request) -> Dict[str, Any]:
    """The gallery a client may act on: exists, open, not expired or paused, and the PIN matches."""
    g = _get(GALLERIES, gid)
    if not g or g.get("is_portfolio"):
        raise HTTPException(status_code=404, detail="Gallery not found.")
    if g.get("is_locked"):
        raise HTTPException(status_code=423, detail="This collection is locked by the studio.")
    _refuse_if_expired(g)
    _refuse_if_paused(g)
    _check_pin(g, pin or "", request)
    return g


@router.post("/public/gallery/{gid}/comments")
async def public_add_comment(gid: str, request: Request, payload: Dict[str, Any] = Body(...)):
    """The client writes an edit note on one photo."""
    g = _client_gallery(gid, payload.get("pin"), request)
    photo = next((p for p in g.get("photos", []) if p["id"] == str(payload.get("photoId") or "")), None)
    if not photo:
        raise HTTPException(status_code=404, detail="That photo is no longer in the gallery.")
    text = _clean_text(payload.get("text"), MAX_COMMENT_CHARS)
    if not text:
        raise HTTPException(status_code=400, detail="Please write what you would like changed.")
    comments = g.setdefault("comments", [])
    if len(comments) >= MAX_COMMENTS_PER_GALLERY:
        raise HTTPException(status_code=429, detail="This gallery has too many notes. Please contact the studio.")
    c = {"id": secrets.token_urlsafe(6), "photo_id": photo["id"], "photo_name": photo.get("name", ""),
         "text": text, "name": _clean_text(payload.get("name"), 60), "status": "new", "created_at": _now()}
    comments.append(c)
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    _add_event(g, "comments", count=1, merge_minutes=120)
    return {"success": True, "comment": _comment_out(c), "comments": [_comment_out(x) for x in comments]}


@router.delete("/public/gallery/{gid}/comments/{cid}")
async def public_delete_comment(gid: str, cid: str, request: Request, payload: Dict[str, Any] = Body(...)):
    """The client takes back a note the studio has not done yet."""
    g = _client_gallery(gid, payload.get("pin"), request)
    comments = g.get("comments", [])
    c = next((x for x in comments if x.get("id") == cid), None)
    if not c:
        raise HTTPException(status_code=404, detail="That note is already gone.")
    if c.get("status") == "done":
        raise HTTPException(status_code=409, detail="The studio has already done this edit.")
    g["comments"] = [x for x in comments if x.get("id") != cid]
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    return {"success": True, "comments": [_comment_out(x) for x in g["comments"]]}


@router.patch("/galleries/{gid}/comments/{cid}")
async def update_comment(gid: str, cid: str, request: Request, payload: Dict[str, Any] = Body(...),
                         user: Dict[str, Any] = Depends(require_user)):
    """The photographer marks an edit note done (or not done), or removes it."""
    g = _owned_gallery(gid, user)
    comments = g.get("comments", [])
    c = next((x for x in comments if x.get("id") == cid), None)
    if not c:
        raise HTTPException(status_code=404, detail="That note is already gone.")
    if payload.get("remove"):
        g["comments"] = [x for x in comments if x.get("id") != cid]
    elif payload.get("status") == "done":
        c["status"], c["done_at"] = "done", _now()
    else:
        c["status"] = "new"
        c.pop("done_at", None)
    g["updated_at"] = _now()
    _put(GALLERIES, g)
    return {"success": True, "comments": [_comment_out(x) for x in g.get("comments", [])]}


MAX_LINKS_PER_REQUEST = 50


@router.post("/public/gallery/{gid}/download")
async def public_gallery_download(gid: str, request: Request, payload: Dict[str, Any] = Body(...)):
    """Addresses of the originals the client may download (the photographer's download setting decides).
    all=true marks the start of a "Download all" so the photographer is told once."""
    g = _get(GALLERIES, gid)
    if not g or g.get("is_portfolio"):
        raise HTTPException(status_code=404, detail="Gallery not found.")
    if g.get("is_locked"):
        raise HTTPException(status_code=423, detail="This collection is locked by the studio.")
    _refuse_if_expired(g)
    _refuse_if_paused(g)
    _check_pin(g, payload.get("pin", ""), request)
    wanted = [str(i) for i in (payload.get("photoIds") or [])][:MAX_LINKS_PER_REQUEST]
    by_id = {p["id"]: p for p in g.get("photos", [])}
    allowed = [by_id[i] for i in wanted if i in by_id and _can_download(g, i)]
    if wanted and not allowed:
        mode = _download_mode(g)
        reason = {
            "favorites": "Only the photos you hearted can be downloaded from this gallery.",
            "after_payment": "Downloads open once the studio confirms payment. Please contact the studio.",
        }.get(mode, "The studio has switched off downloads for this gallery.")
        raise HTTPException(status_code=403, detail=reason)
    if allowed:
        total = int(payload.get("total") or len(allowed))
        _add_event(g, "downloaded", count=len(allowed), all_photos=bool(payload.get("all")) and
                   total >= len(g.get("photos", [])), merge_minutes=30)
    return {"success": True, "photos": [{"id": p["id"], "name": p.get("name", ""), "kind": p.get("kind", "image"),
                                         "size": p.get("size", 0),
                                         "url": _file_url(p["path"], request)} for p in allowed]}


@router.get("/public/studio/{owner_id}")
async def public_studio(owner_id: str, request: Request):
    """The shared studio link: profile, public portfolio photos and published reviews."""
    galleries = _by_owner(GALLERIES, owner_id)
    portfolio = next((g for g in galleries if g.get("is_portfolio")), None)
    if not galleries and not _get(STUDIOS, owner_id):
        raise HTTPException(status_code=404, detail="Studio not found.")
    if not _studio_is_published(owner_id):
        raise HTTPException(status_code=402, detail=ACCOUNT_PAUSED if _owner_paused(owner_id) else STUDIO_NOT_PUBLISHED)
    return {"success": True, "studio": _studio_public(owner_id, request),
            "portfolio": [_photo_out(p, request) for p in (portfolio or {}).get("photos", [])],
            "reviews": _approved_reviews(owner_id)}


_review_hits: Dict[str, List[float]] = {}


@router.post("/public/studio/{owner_id}/reviews")
async def public_submit_review(owner_id: str, request: Request, payload: Dict[str, Any] = Body(...)):
    if not _by_owner(GALLERIES, owner_id):
        raise HTTPException(status_code=404, detail="Studio not found.")
    if not _studio_is_published(owner_id):
        raise HTTPException(status_code=402, detail=STUDIO_NOT_PUBLISHED)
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
