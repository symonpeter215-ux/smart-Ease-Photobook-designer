"""
Ease Sign — contracts that clients sign online (part of Ease Billing).

Who can do what:
- The business owner signs in with Google (the same sign-in Ease Billing uses for receipt sync). Every contract
  belongs to one Google account and is only ever returned to that account.
- A client, second party or witness gets a private signing link. The link carries a long random code; this
  server keeps only its SHA-256, so a copy of the database cannot be turned back into working links.
  Links expire, are revoked when the contract is cancelled, and each signer can sign once.

Integrity:
- When a contract is sent its wording is frozen: the HTML can no longer be changed, and its SHA-256 is stored.
  A signer's browser shows that fingerprint and sends it back with the signature; a signature is only accepted
  for the exact wording that was sent.
- Every step (created, sent, opened, signed, countersigned, completed, cancelled) is written to an append-only
  audit trail with the time, network address and device.
- The final signed PDF is made once, after everyone has signed. Its SHA-256 is stored and it can't be replaced,
  so the business and the client download the very same file.

Storage: records in MongoDB on Render (SQLite locally, through gallery_routes); signed PDFs in Bunny Storage under
ease-sign/<random folder per account>/, served only through this server after the link or sign-in is checked.
No fingerprints or other biometric data are collected: a signature is the image of what the signer drew.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import Response

import billing_routes
import gallery_routes as store

router = APIRouter(prefix="/api/v1/sign", tags=["Ease Sign"])

CONTRACTS = "ease_sign_contracts"
LINKS = "ease_sign_links"
EVENTS = "ease_sign_events"
ACCOUNTS = "ease_sign_accounts"
FILES_PREFIX = "ease-sign"

MAX_HTML_BYTES = 3 * 1024 * 1024
MAX_DATA_BYTES = 400 * 1024
MAX_SIGNATURE_BYTES = 400 * 1024
MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_SIGNERS = 8
MAX_CONTRACTS = 5000
MAX_EVENTS = 300
MAX_AUDIT = 400
DEFAULT_EXPIRY_DAYS = 30
DOWNLOAD_DAYS_AFTER_COMPLETION = 365

PARTIES = ("client", "party", "witness", "owner")
STATUSES = ("draft", "sent", "opened", "client_signed", "countersigned", "completed", "cancelled")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

async def owner_email(request: Request) -> str:
    """The signed-in business owner (Google account email)."""
    return await billing_routes._account_email(request)


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _text(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _ip(request: Request) -> str:
    return store._client_ip(request)


def _ua(request: Request) -> str:
    return _text(request.headers.get("user-agent"), 300)


# Contract pages are shown to clients on easecreativesuite.com, so nothing that can run code is allowed in them
_UNSAFE_HTML = re.compile(r"<\s*(script|iframe|object|embed|form|input|button|textarea|select|link|meta|base)\b"
                          r"|\son[a-z]+\s*=|javascript:|vbscript:|data:text/html|@import|expression\s*\(",
                          re.IGNORECASE)


def _clean_html(html: Any) -> str:
    html = str(html or "")
    if not html.strip():
        raise HTTPException(status_code=400, detail="The contract is empty.")
    if len(html.encode("utf-8")) > MAX_HTML_BYTES:
        raise HTTPException(status_code=413, detail="The contract is too large. Use a smaller logo or fewer pictures.")
    if _UNSAFE_HTML.search(html):
        raise HTTPException(status_code=400, detail="The contract contains content that is not allowed.")
    return html


def _signature_png(value: Any) -> str:
    """A drawn signature as a PNG data URL (checked, size-limited)."""
    s = str(value or "")
    m = re.fullmatch(r"data:image/png;base64,([A-Za-z0-9+/=]+)", s)
    if not m:
        raise HTTPException(status_code=400, detail="Please draw your signature.")
    if len(s) > MAX_SIGNATURE_BYTES * 4 // 3 + 64:
        raise HTTPException(status_code=413, detail="The signature image is too large.")
    try:
        raw = base64.b64decode(m.group(1), validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="The signature could not be read. Please sign again.")
    if not raw.startswith(b"\x89PNG\r\n\x1a\n") or len(raw) < 67:  # 67 bytes: the smallest valid PNG
        raise HTTPException(status_code=400, detail="The signature could not be read. Please sign again.")
    return s


def _audit(c: Dict[str, Any], kind: str, request: Optional[Request], who: str = "", detail: str = ""):
    trail = c.setdefault("audit", [])
    trail.append({"at": store._now(), "kind": kind, "who": _text(who, 120), "detail": _text(detail, 300),
                  "ip": _ip(request) if request else "", "ua": _ua(request) if request else ""})
    if len(trail) > MAX_AUDIT:  # keep the first entries (creation / sending) and the latest ones
        c["audit"] = trail[:20] + trail[-(MAX_AUDIT - 20):]


def _account_folder(email: str) -> str:
    acc = store._get(ACCOUNTS, email)
    if not acc:
        acc = {"_id": email, "owner_id": email, "folder": secrets.token_urlsafe(18), "createdAt": store._now()}
        store._put(ACCOUNTS, acc)
    return acc["folder"]


def _effective_status(c: Dict[str, Any]) -> str:
    st = c.get("status", "draft")
    if st in ("sent", "opened", "client_signed"):
        exp = _parse(c.get("expires_at"))
        if exp and exp < _now_dt():
            return "expired"
    return st


def _external(c: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [s for s in c.get("signers", []) if s.get("party") != "owner"]


def _owner_signer(c: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return next((s for s in c.get("signers", []) if s.get("party") == "owner"), None)


def _signer_out(s: Dict[str, Any], full: bool) -> Dict[str, Any]:
    out = {"id": s["id"], "name": s.get("name", ""), "role": s.get("role", ""), "party": s.get("party", ""),
           "status": s.get("status", "pending"), "openedAt": s.get("opened_at"), "signedAt": s.get("signed_at"),
           "typedName": s.get("typed_name", "")}
    if full:
        out.update({"contact": s.get("contact", ""), "signature": s.get("signature", ""),
                    "ip": s.get("ip", ""), "device": s.get("ua", "")})
    elif s.get("status") == "signed":
        out["signature"] = s.get("signature", "")
    return out


def _summary(c: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": c["_id"], "number": c.get("number", ""), "title": c.get("title", ""),
            "category": c.get("category", ""), "templateId": c.get("template_id", ""),
            "clientName": c.get("client_name", ""), "amount": c.get("amount", 0), "currency": c.get("currency", "UGX"),
            "status": _effective_status(c), "archived": bool(c.get("archived")), "version": c.get("version", 1),
            "hash": c.get("hash", ""), "createdAt": c.get("created_at"), "updatedAt": c.get("updated_at"),
            "sentAt": c.get("sent_at"), "completedAt": c.get("completed_at"), "expiresAt": c.get("expires_at"),
            "signers": [_signer_out(s, False) for s in c.get("signers", [])],
            "final": {"hash": c["final"]["hash"], "size": c["final"]["size"], "at": c["final"]["at"]} if c.get("final") else None}


def _owned(cid: str, email: str) -> Dict[str, Any]:
    c = store._get(CONTRACTS, cid)
    if not c or c.get("owner_id") != email:
        raise HTTPException(status_code=404, detail="Contract not found.")
    return c


def _clean_signers(raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise HTTPException(status_code=400, detail="Add at least the client who will sign.")
    if len(raw) > MAX_SIGNERS:
        raise HTTPException(status_code=400, detail=f"A contract can have at most {MAX_SIGNERS} signers.")
    out, ids = [], set()
    for s in raw:
        if not isinstance(s, dict):
            continue
        sid = re.sub(r"[^A-Za-z0-9_-]", "", str(s.get("id") or ""))[:24] or secrets.token_hex(4)
        if sid in ids:
            raise HTTPException(status_code=400, detail="Two signers have the same id.")
        ids.add(sid)
        party = s.get("party") if s.get("party") in PARTIES else "client"
        name = _text(s.get("name"), 120)
        if not name:
            raise HTTPException(status_code=400, detail="Every signer needs a name.")
        out.append({"id": sid, "name": name, "role": _text(s.get("role"), 60) or party.title(), "party": party,
                    "contact": _text(s.get("contact"), 160), "status": "pending"})
    if sum(1 for s in out if s["party"] == "owner") != 1:
        raise HTTPException(status_code=400, detail="The contract needs exactly one signature place for your business.")
    if not any(s["party"] != "owner" for s in out):
        raise HTTPException(status_code=400, detail="Add the client who will sign.")
    return out


def _apply_fields(c: Dict[str, Any], p: Dict[str, Any]):
    c["title"] = _text(p.get("title"), 160) or c.get("title") or "Agreement"
    c["number"] = _text(p.get("number"), 60) or c.get("number", "")
    c["category"] = _text(p.get("category"), 80) or c.get("category", "")
    c["template_id"] = _text(p.get("templateId"), 80) or c.get("template_id", "")
    c["client_name"] = _text(p.get("clientName"), 160)
    try:
        c["amount"] = max(0.0, float(p.get("amount") or 0))
    except (TypeError, ValueError):
        c["amount"] = 0.0
    c["currency"] = _text(p.get("currency"), 8) or "UGX"
    biz = p.get("business") if isinstance(p.get("business"), dict) else {}
    c["business"] = {"name": _text(biz.get("name"), 120), "phone": _text(biz.get("phone"), 60),
                     "email": _text(biz.get("email"), 120), "tagline": _text(biz.get("tagline"), 120)}
    data = p.get("data") if isinstance(p.get("data"), dict) else {}
    if len(json.dumps(data)) > MAX_DATA_BYTES:
        raise HTTPException(status_code=413, detail="Too much contract information.")
    c["data"] = data
    try:
        days = int(p.get("expiresDays") or c.get("expires_days") or DEFAULT_EXPIRY_DAYS)
    except (TypeError, ValueError):
        days = DEFAULT_EXPIRY_DAYS
    c["expires_days"] = min(365, max(1, days))


def _event(c: Dict[str, Any], kind: str, signer: Optional[Dict[str, Any]] = None):
    try:
        owner = c["owner_id"]
        _put_event = {"_id": secrets.token_urlsafe(10), "owner_id": owner, "contract_id": c["_id"], "kind": kind,
                      "title": c.get("title", ""), "number": c.get("number", ""),
                      "signer": (signer or {}).get("name", ""), "role": (signer or {}).get("role", ""),
                      "read": False, "created_at": store._now()}
        if kind == "opened":  # one "opened" note per signer
            for e in store._by_owner(EVENTS, owner):
                if e.get("contract_id") == c["_id"] and e.get("kind") == "opened" and e.get("signer") == _put_event["signer"]:
                    return
        store._put(EVENTS, _put_event)
        events = store._by_owner(EVENTS, owner)
        if len(events) > MAX_EVENTS:
            for old in sorted(events, key=lambda e: e.get("created_at", ""))[:len(events) - MAX_EVENTS]:
                store._delete(EVENTS, old["_id"])
    except Exception as e:  # a missed note must never stop a signature
        print(f"[EaseSign] could not record {kind} event: {e}")


def _issue_links(c: Dict[str, Any]) -> List[Dict[str, Any]]:
    """New private links for everyone outside the business who hasn't signed yet (old links stop working)."""
    _revoke_links(c, only_pending=True)
    expires = c.get("expires_at")
    out = []
    for s in _external(c):
        if s.get("status") == "signed":
            continue
        token = secrets.token_urlsafe(32)
        h = _sha256(token.encode())
        store._put(LINKS, {"_id": h, "owner_id": c["owner_id"], "contract_id": c["_id"], "signer_id": s["id"],
                           "expires_at": expires, "created_at": store._now()})
        s["link_hash"] = h
        out.append({"signerId": s["id"], "name": s["name"], "role": s["role"], "contact": s.get("contact", ""), "token": token})
    return out


def _revoke_links(c: Dict[str, Any], only_pending: bool = False):
    for s in _external(c):
        if only_pending and s.get("status") == "signed":
            continue
        if s.get("link_hash"):
            store._delete(LINKS, s["link_hash"])
            s["link_hash"] = ""


# ---------------------------------------------------------------------------
# file storage for signed PDFs (private: only handed out through this server)
# ---------------------------------------------------------------------------

async def _save_file(path: str, data: bytes, content_type: str):
    store._require_file_storage()
    key = store._bunny_password()
    if key:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=30.0)) as client:
                resp = await client.put(f"{store.BUNNY_STORAGE_URL}/{path}", content=data,
                                        headers={"AccessKey": key, "Content-Type": content_type})
        except httpx.HTTPError as e:
            print(f"[EaseSign] Bunny upload error: {e}")
            raise HTTPException(status_code=502, detail="The signed PDF could not be stored. Please try again.")
        if resp.status_code not in (200, 201):
            print(f"[EaseSign] Bunny upload failed: {resp.status_code} {resp.text[:200]}")
            raise HTTPException(status_code=502, detail="The signed PDF could not be stored. Please try again.")
        return
    full = os.path.join(store.LOCAL_FILES_DIR, *path.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as fh:
        fh.write(data)


async def _read_file(path: str) -> bytes:
    key = store._bunny_password()
    if key:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=30.0)) as client:
                resp = await client.get(f"{store.BUNNY_STORAGE_URL}/{path}", headers={"AccessKey": key})
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="The signed PDF could not be fetched. Please try again.")
        if resp.status_code != 200:
            raise HTTPException(status_code=404, detail="The signed PDF was not found.")
        return resp.content
    full = os.path.join(store.LOCAL_FILES_DIR, *path.split("/"))
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail="The signed PDF was not found.")
    with open(full, "rb") as fh:
        return fh.read()


def _pdf_response(data: bytes, c: Dict[str, Any]) -> Response:
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", f"{c.get('number') or 'Contract'}_{c.get('title') or ''}_signed").strip("_")
    return Response(content=data, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{name}.pdf"', "Cache-Control": "no-store",
        "X-Content-SHA256": c["final"]["hash"]})


# ---------------------------------------------------------------------------
# business owner
# ---------------------------------------------------------------------------

@router.get("/contracts")
async def list_contracts(email: str = Depends(owner_email)):
    docs = store._by_owner(CONTRACTS, email)
    docs.sort(key=lambda c: c.get("updated_at") or "", reverse=True)
    return {"contracts": [_summary(c) for c in docs]}


@router.post("/contracts")
async def create_contract(request: Request, payload: Dict[str, Any] = Body(...), email: str = Depends(owner_email)):
    if len(store._by_owner(CONTRACTS, email)) >= MAX_CONTRACTS:
        raise HTTPException(status_code=400, detail="You have reached the contract limit for this account.")
    html = _clean_html(payload.get("html"))
    c = {"_id": secrets.token_urlsafe(12), "owner_id": email, "status": "draft", "version": 1,
         "created_at": store._now(), "updated_at": store._now(), "signers": _clean_signers(payload.get("signers"))}
    _apply_fields(c, payload)
    c["html"] = html
    c["hash"] = _sha256(html.encode("utf-8"))
    c["versions"] = [{"version": 1, "hash": c["hash"], "at": c["created_at"]}]
    _audit(c, "created", request, email, f"Version 1 · {c['hash'][:16]}")
    store._put(CONTRACTS, c)
    return {"contract": _summary(c)}


@router.get("/contracts/{cid}")
async def get_contract(cid: str, email: str = Depends(owner_email)):
    c = _owned(cid, email)
    out = _summary(c)
    out.update({"html": c.get("html", ""), "data": c.get("data", {}), "business": c.get("business", {}),
                "expiresDays": c.get("expires_days", DEFAULT_EXPIRY_DAYS), "versions": c.get("versions", []),
                "signers": [_signer_out(s, True) for s in c.get("signers", [])], "audit": c.get("audit", [])})
    return {"contract": out}


@router.put("/contracts/{cid}")
async def update_draft(cid: str, request: Request, payload: Dict[str, Any] = Body(...), email: str = Depends(owner_email)):
    c = _owned(cid, email)
    if c.get("status") != "draft":
        raise HTTPException(status_code=409, detail="This contract has been sent, so its wording is locked. Cancel it and make a new version to change it.")
    html = _clean_html(payload.get("html"))
    _apply_fields(c, payload)
    c["signers"] = _clean_signers(payload.get("signers"))
    new_hash = _sha256(html.encode("utf-8"))
    if new_hash != c.get("hash"):
        c["version"] = int(c.get("version", 1)) + 1
        c["html"], c["hash"] = html, new_hash
        c.setdefault("versions", []).append({"version": c["version"], "hash": new_hash, "at": store._now()})
        _audit(c, "edited", request, email, f"Version {c['version']} · {new_hash[:16]}")
    c["updated_at"] = store._now()
    store._put(CONTRACTS, c)
    return {"contract": _summary(c)}


@router.delete("/contracts/{cid}")
async def delete_draft(cid: str, email: str = Depends(owner_email)):
    c = _owned(cid, email)
    if c.get("status") != "draft":
        raise HTTPException(status_code=409, detail="Only drafts can be deleted. Sent contracts can be cancelled or archived.")
    store._delete(CONTRACTS, cid)
    return {"ok": True}


@router.post("/contracts/{cid}/send")
async def send_contract(cid: str, request: Request, payload: Dict[str, Any] = Body(default={}), email: str = Depends(owner_email)):
    """Locks the wording and creates the signing links. Calling it again re-issues links for signers who haven't
    signed (their earlier links stop working)."""
    c = _owned(cid, email)
    st = _effective_status(c)
    if st in ("completed", "cancelled", "countersigned"):
        raise HTTPException(status_code=409, detail="This contract can no longer be sent.")
    first = c.get("status") == "draft"
    now = _now_dt()
    if first or st == "expired" or payload.get("extend"):
        c["expires_at"] = _iso(now + timedelta(days=int(c.get("expires_days") or DEFAULT_EXPIRY_DAYS)))
    if first:
        c["status"] = "sent"
        c["sent_at"] = _iso(now)
        _audit(c, "sent", request, email, f"Wording locked · version {c.get('version', 1)} · SHA-256 {c['hash']}")
    else:
        _audit(c, "links_reissued", request, email)
    links = _issue_links(c)
    c["updated_at"] = store._now()
    store._put(CONTRACTS, c)
    return {"contract": _summary(c), "links": links}


@router.post("/contracts/{cid}/cancel")
async def cancel_contract(cid: str, request: Request, email: str = Depends(owner_email)):
    c = _owned(cid, email)
    if c.get("status") in ("completed", "cancelled"):
        raise HTTPException(status_code=409, detail="This contract can't be cancelled.")
    _revoke_links(c)
    c["status"] = "cancelled"
    c["updated_at"] = store._now()
    _audit(c, "cancelled", request, email, "Signing links revoked")
    store._put(CONTRACTS, c)
    return {"contract": _summary(c)}


@router.post("/contracts/{cid}/archive")
async def archive_contract(cid: str, payload: Dict[str, Any] = Body(default={}), email: str = Depends(owner_email)):
    c = _owned(cid, email)
    c["archived"] = bool(payload.get("archived", True))
    c["updated_at"] = store._now()
    store._put(CONTRACTS, c)
    return {"contract": _summary(c)}


@router.post("/contracts/{cid}/countersign")
async def countersign(cid: str, request: Request, payload: Dict[str, Any] = Body(...), email: str = Depends(owner_email)):
    c = _owned(cid, email)
    st = _effective_status(c)
    if st != "client_signed":
        msg = {"completed": "This contract is already fully signed.", "countersigned": "You have already signed this contract.",
               "expired": "This contract has expired. Re-send it to extend it."}.get(st, "Everyone else must sign before you countersign.")
        raise HTTPException(status_code=409, detail=msg)
    if payload.get("hash") != c.get("hash"):
        raise HTTPException(status_code=409, detail="The contract wording does not match the version that was signed.")
    if not payload.get("consent"):
        raise HTTPException(status_code=400, detail="Please confirm that you agree to the contract.")
    me = _owner_signer(c)
    me.update({"status": "signed", "signature": _signature_png(payload.get("signature")),
               "typed_name": _text(payload.get("name"), 120) or me.get("name", ""), "signed_at": store._now(),
               "ip": _ip(request), "ua": _ua(request)})
    c["status"] = "countersigned"
    c["updated_at"] = store._now()
    _audit(c, "countersigned", request, me["typed_name"], f"{me.get('role', 'Business')} signed · SHA-256 {c['hash']}")
    store._put(CONTRACTS, c)
    return {"contract": _summary(c)}


@router.post("/contracts/{cid}/final")
async def upload_final(cid: str, request: Request, email: str = Depends(owner_email)):
    """The signed PDF, made once everyone has signed. It is stored with its SHA-256 and can't be replaced."""
    c = _owned(cid, email)
    if c.get("final"):
        raise HTTPException(status_code=409, detail="The signed PDF has already been made.")
    if c.get("status") != "countersigned" or any(s.get("status") != "signed" for s in c.get("signers", [])):
        raise HTTPException(status_code=409, detail="Everyone must sign before the final PDF is made.")
    if int(request.headers.get("content-length") or 0) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="The signed PDF is too large.")
    data = await request.body()
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="The signed PDF is too large.")
    if not data.startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="That is not a PDF file.")
    digest = _sha256(data)
    path = f"{FILES_PREFIX}/{_account_folder(email)}/{c['_id']}/signed_v{c.get('version', 1)}_{digest[:12]}.pdf"
    await _save_file(path, data, "application/pdf")
    now = _now_dt()
    c["final"] = {"path": path, "hash": digest, "size": len(data), "at": _iso(now)}
    c["status"] = "completed"
    c["completed_at"] = _iso(now)
    c["updated_at"] = _iso(now)
    # signers keep their links to download their copy for a year
    c["expires_at"] = _iso(now + timedelta(days=DOWNLOAD_DAYS_AFTER_COMPLETION))
    for s in _external(c):
        if s.get("link_hash"):
            link = store._get(LINKS, s["link_hash"])
            if link:
                link["expires_at"] = c["expires_at"]
                store._put(LINKS, link)
    _audit(c, "completed", request, email, f"Signed PDF SHA-256 {digest} · {len(data)} bytes")
    store._put(CONTRACTS, c)
    _event(c, "completed")
    return {"contract": _summary(c)}


@router.get("/contracts/{cid}/final")
async def owner_final(cid: str, email: str = Depends(owner_email)):
    c = _owned(cid, email)
    if not c.get("final"):
        raise HTTPException(status_code=404, detail="The signed PDF hasn't been made yet.")
    return _pdf_response(await _read_file(c["final"]["path"]), c)


@router.get("/events")
async def my_events(email: str = Depends(owner_email)):
    events = sorted(store._by_owner(EVENTS, email), key=lambda e: e.get("created_at", ""), reverse=True)[:60]
    return {"events": [{"id": e["_id"], "contractId": e.get("contract_id"), "kind": e.get("kind"), "title": e.get("title", ""),
                        "number": e.get("number", ""), "signer": e.get("signer", ""), "role": e.get("role", ""),
                        "read": bool(e.get("read")), "at": e.get("created_at")} for e in events],
            "unread": sum(1 for e in events if not e.get("read"))}


@router.post("/events/read")
async def read_events(email: str = Depends(owner_email)):
    for e in store._by_owner(EVENTS, email):
        if not e.get("read"):
            e["read"] = True
            store._put(EVENTS, e)
    return {"ok": True}


# ---------------------------------------------------------------------------
# signers (no account: the private link is the key). The code travels in the X-Sign-Token header, not the URL.
# ---------------------------------------------------------------------------

_bad_tokens: Dict[str, List[float]] = {}


def _link(request: Request):
    ip = _ip(request)
    now = time.time()
    fails = [t for t in _bad_tokens.get(ip, []) if now - t < 900]
    if len(fails) >= 30:
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait a few minutes and open the link again.")
    token = (request.headers.get("x-sign-token") or "").strip()
    link = store._get(LINKS, _sha256(token.encode())) if 20 <= len(token) <= 100 else None
    c = store._get(CONTRACTS, link["contract_id"]) if link else None
    signer = next((s for s in (c or {}).get("signers", []) if s.get("id") == link.get("signer_id")), None) if link else None
    if not link or not c or not signer or signer.get("link_hash") != link["_id"] or c.get("owner_id") != link.get("owner_id"):
        fails.append(now)
        _bad_tokens[ip] = fails
        if len(_bad_tokens) > 10000:
            _bad_tokens.clear()
        raise HTTPException(status_code=404, detail="This signing link is not valid. Please ask the sender for a new link.")
    if c.get("status") == "cancelled":
        raise HTTPException(status_code=410, detail="This contract was cancelled by the sender.")
    exp = _parse(link.get("expires_at"))
    if exp and exp < _now_dt():
        raise HTTPException(status_code=410, detail="This signing link has expired. Please ask the sender for a new link.")
    return c, signer


@router.get("/public/contract")
async def public_contract(request: Request):
    c, me = _link(request)
    if me.get("status") == "pending":
        me["status"] = "opened"
        me["opened_at"] = store._now()
        if c.get("status") == "sent":
            c["status"] = "opened"
        c["updated_at"] = store._now()
        _audit(c, "opened", request, me["name"], me.get("role", ""))
        store._put(CONTRACTS, c)
        _event(c, "opened", me)
    return {"contract": {
        "title": c.get("title", ""), "number": c.get("number", ""), "business": c.get("business", {}),
        "html": c.get("html", ""), "hash": c.get("hash", ""), "version": c.get("version", 1),
        "status": _effective_status(c), "expiresAt": c.get("expires_at"), "sentAt": c.get("sent_at"),
        "finalReady": bool(c.get("final")), "finalHash": (c.get("final") or {}).get("hash", ""),
        "me": _signer_out(me, False),
        "signers": [_signer_out(s, False) for s in c.get("signers", [])]}}


@router.post("/public/sign")
async def public_sign(request: Request, payload: Dict[str, Any] = Body(...)):
    c, me = _link(request)
    if me.get("status") == "signed":
        raise HTTPException(status_code=409, detail="You have already signed this contract.")
    if c.get("status") not in ("sent", "opened"):
        raise HTTPException(status_code=409, detail="This contract is not waiting for signatures any more.")
    if payload.get("hash") != c.get("hash"):
        raise HTTPException(status_code=409, detail="The contract changed while you were reading it. Please reload the page.")
    if payload.get("consent") is not True:
        raise HTTPException(status_code=400, detail="Please tick the box to confirm you have read and agree to the contract.")
    typed = _text(payload.get("typedName"), 120)
    if len(typed) < 2:
        raise HTTPException(status_code=400, detail="Please type your full name.")
    me.update({"status": "signed", "signature": _signature_png(payload.get("signature")), "typed_name": typed,
               "signed_at": store._now(), "ip": _ip(request), "ua": _ua(request)})
    if all(s.get("status") == "signed" for s in _external(c)):
        c["status"] = "client_signed"
    c["updated_at"] = store._now()
    _audit(c, "signed", request, typed, f"{me.get('role', '')} · consent given · SHA-256 {c['hash']}")
    store._put(CONTRACTS, c)
    _event(c, "signed", me)
    return {"ok": True, "status": _effective_status(c)}


@router.get("/public/final")
async def public_final(request: Request):
    c, me = _link(request)
    if not c.get("final"):
        raise HTTPException(status_code=404, detail="The signed copy isn't ready yet. You'll be able to download it once everyone has signed.")
    _audit(c, "downloaded", request, me["name"], "Signed copy")
    store._put(CONTRACTS, c)
    return _pdf_response(await _read_file(c["final"]["path"]), c)
