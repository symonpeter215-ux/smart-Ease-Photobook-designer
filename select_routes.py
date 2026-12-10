"""
Ease Select — free-version usage kept per account.

Without a plan, Ease Select selects up to FREE_PER_FOLDER photos per folder (and sorts up to that many
files of each kind). The web app (https://easecreativesuite.com/select/) has no disk of its own to keep
that count on, and a count kept in the browser is gone when its storage is cleared, so it is kept here,
against the signed-in account. The count only grows: unselecting, deleting or moving files doesn't
give a free use back.

Storage: one record per account (MongoDB on Render, SQLite locally) in ease_select_free_usage. Folder
names are stored as SHA-1 keys (MongoDB keys can't hold dots).
"""

import hashlib
from typing import Any, Dict, List

from fastapi import APIRouter, Body, Depends, HTTPException

import gallery_routes as store  # shared record store (_get/_put)
from security import require_user

router = APIRouter(prefix="/api/v1/select", tags=["Ease Select"])

USAGE = "ease_select_free_usage"
FREE_PER_FOLDER = 10
FIELDS = {"selected", "raw", "jpeg", "video", "audio"}
MAX_FOLDERS = 20000
MAX_NAMES = 5000


def _key(folder: str) -> str:
    return hashlib.sha1(folder.strip().lower().encode("utf-8")).hexdigest()


def _has_plan(user: Dict[str, Any]) -> bool:
    from api_routes import get_license_status
    try:
        return bool(get_license_status(user["id"], user.get("email") or "", product="ease_select").get("active"))
    except Exception as e:
        print(f"[EaseSelect] license check failed: {e}")
        return False


@router.post("/free-usage")
async def free_usage(payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(require_user)):
    """Splits names into allowed and refused for the free version, and records the newly allowed ones.

    Body: folder (the shoot's name), field (selected | raw | jpeg | video | audio), names (file names,
    or stems for "selected"), alsoUsed (names already counted on disk, optional), dryRun (optional).
    A name counted before is allowed again at no cost. With an Ease Select plan nothing is limited."""
    folder = str(payload.get("folder") or "").strip()[:500]
    field = str(payload.get("field") or "selected")
    names: List[str] = [str(n).strip().lower()[:300] for n in (payload.get("names") or []) if str(n).strip()][:MAX_NAMES]
    also = {str(n).strip().lower()[:300] for n in (payload.get("alsoUsed") or []) if str(n).strip()}
    if not folder or field not in FIELDS:
        raise HTTPException(status_code=400, detail="folder and a valid field are required.")

    if _has_plan(user):
        return {"success": True, "unlimited": True, "allowed": names, "refused": [], "limit": FREE_PER_FOLDER}

    doc = store._get(USAGE, user["id"]) or {"_id": user["id"], "owner_id": user["id"], "folders": {}}
    folders = doc.setdefault("folders", {})
    rec = folders.get(_key(folder)) or {}
    counted = set(rec.get(field) or []) | also
    allowed, refused, fresh = [], [], []
    for n in names:
        if n in counted:
            allowed.append(n)
        elif len(counted) < FREE_PER_FOLDER:
            counted.add(n)
            fresh.append(n)
            allowed.append(n)
        else:
            refused.append(n)

    if fresh and not payload.get("dryRun"):
        if _key(folder) not in folders and len(folders) >= MAX_FOLDERS:
            raise HTTPException(status_code=429, detail="Too many folders on the free version.")
        rec[field] = sorted(set(rec.get(field) or []) | set(fresh))
        folders[_key(folder)] = rec
        store._put(USAGE, doc)

    used = len(set(rec.get(field) or []) | also)
    return {"success": True, "unlimited": False, "allowed": allowed, "refused": refused,
            "limit": FREE_PER_FOLDER, "used": used, "left": max(0, FREE_PER_FOLDER - used)}
