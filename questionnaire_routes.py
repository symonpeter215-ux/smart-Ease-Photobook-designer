"""
Ease Gallery — event questionnaires.

The photographer creates a questionnaire for an event (Kwanjula, Kukyaala, Wedding, Graduation, End-of-Year,
Birthday) and sends the client a link. The client fills it in from any browser (no account, no app), can save
and come back with the same link, reviews the answers and submits. The photographer is notified, gets an
event programme built from the answers (only times the client gave; nothing invented), can edit it, add
private notes, lock the answers, and export it (the app makes the PDF / JPEG).

Records (same store as galleries: MongoDB on Render, SQLite locally):
  ease_gallery_questionnaires   one per questionnaire (owner_id = photographer)
  ease_gallery_qlinks           _id = the link's random token -> questionnaire id (so a link never shows an id,
                                and a replaced or switched-off link stops working at once)
"""

import json
import re
import secrets
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Body, Depends, HTTPException

from gallery_routes import (GALLERIES, STUDIOS, _add_event, _by_owner, _clean_phone, _clean_text, _delete, _get,
                            _now, _put, _require_paid_plan)
from security import require_user

router = APIRouter(prefix="/api/v1/gallery", tags=["Ease Gallery questionnaires"])

QUESTIONNAIRES = "ease_gallery_questionnaires"
QLINKS = "ease_gallery_qlinks"
MAX_QUESTIONNAIRES_PER_ACCOUNT = 300
MAX_PROGRAMME_ITEMS = 80
MAX_HISTORY = 10

# ---------------------------------------------------------------------------
# The questions (one place for the client form, the studio screens and the checks)
# Field types: text, longtext, number, time (HH:MM), date (YYYY-MM-DD), phone.
# "tl" puts the answer in the event programme: activity name, where ("venue" = the event venue answer),
# who ("@question.field" = taken from another answer).
# ---------------------------------------------------------------------------

def _q(key, label, fields, tl=None):
    return {"key": key, "label": label, "fields": fields, **({"tl": tl} if tl else {})}


def _f(k, ftype, label=""):
    return {"k": k, "type": ftype, "label": label}


TIME = [_f("time", "time", "Time")]
TIME_PLACE = [_f("time", "time", "Time"), _f("place", "text", "Where")]

GENERAL = {
    "title": "General Event Information",
    "questions": [
        _q("venue", "What is the event venue?", [_f("text", "text", "Venue")]),
        _q("venue_count", "How many venues will the event take place at?", [_f("number", "number", "Number of venues")]),
        _q("guests", "How many guests are expected?", [_f("number", "number", "Expected guests")]),
        _q("event_start", "What time does the event start?", TIME, {"activity": "Event starts", "place": "venue"}),
        _q("event_end", "What time is the event expected to end?", TIME, {"activity": "Event ends", "place": "venue"}),
        _q("coordinator", "Who is the main event coordinator? Provide their phone number.",
           [_f("name", "text", "Coordinator's name"), _f("phone", "phone", "Phone number")]),
        _q("coverage_start", "What time should the photography team start coverage?", TIME,
           {"activity": "Photography coverage starts", "people": "Photography team"}),
        _q("coverage_end", "What time should the photography team finish coverage?", TIME,
           {"activity": "Photography coverage ends", "people": "Photography team"}),
        _q("instructions", "Are there any special instructions for the photography team?",
           [_f("text", "longtext", "Special instructions")]),
    ],
}

CATEGORIES: Dict[str, Dict[str, Any]] = {
    "kwanjula": {
        "label": "Introduction (Kwanjula)",
        "questions": [
            _q("bride_prep", "What time will the bride begin preparing, and where?", TIME_PLACE,
               {"activity": "Bride's preparation", "people": "Bride"}),
            _q("entourage_depart", "What time will the groom's entourage depart, and from where?", TIME_PLACE,
               {"activity": "Groom's entourage departs", "people": "Groom's entourage"}),
            _q("entourage_arrive", "What time is the groom's entourage expected to arrive?", TIME,
               {"activity": "Groom's entourage arrives", "place": "venue", "people": "Groom's entourage"}),
        ],
    },
    "kukyaala": {
        "label": "Kukyaala",
        "questions": [
            _q("family_prep", "What time will the bride's family begin preparing?", TIME,
               {"activity": "Bride's family preparation", "people": "Bride's family"}),
            _q("delegation_arrive", "What time is the groom's delegation expected to arrive?", TIME,
               {"activity": "Groom's delegation arrives", "place": "venue", "people": "Groom's delegation"}),
        ],
    },
    "wedding": {
        "label": "Wedding",
        "questions": [
            _q("bride_prep", "What time will the bride begin preparing, and where?", TIME_PLACE,
               {"activity": "Bride's preparation", "people": "Bride"}),
            _q("groom_prep", "What time will the groom begin preparing, and where?", TIME_PLACE,
               {"activity": "Groom's preparation", "people": "Groom"}),
            _q("entourage_depart", "What time will the bridal entourage depart?", TIME,
               {"activity": "Bridal entourage departs", "people": "Bridal entourage"}),
            _q("entourage_arrive", "What time should the bridal entourage arrive at the church or ceremony venue?",
               TIME, {"activity": "Bridal entourage arrives at the ceremony", "people": "Bridal entourage"}),
            _q("ceremony_end", "What time is the ceremony expected to end?", TIME, {"activity": "Ceremony ends"}),
            _q("reception_arrive", "What time should the couple arrive at the reception?", TIME,
               {"activity": "Couple arrives at the reception", "people": "Couple"}),
            _q("grand_entrance", "What time will the couple make their grand entrance?", TIME,
               {"activity": "Couple's grand entrance", "people": "Couple"}),
            _q("couple_shoot", "What time should the couple's photoshoot take place?", TIME,
               {"activity": "Couple's photoshoot", "people": "Couple"}),
            _q("family_photos", "When should family group photographs be taken?",
               [_f("time", "time", "Time"), _f("note", "text", "Details (optional)")],
               {"activity": "Family group photographs", "people": "Couple and families"}),
            _q("couple_depart", "What time is the couple expected to depart?", TIME,
               {"activity": "Couple departs", "people": "Couple"}),
        ],
    },
    "graduation": {
        "label": "Graduation Party",
        "questions": [
            _q("graduate_name", "What is the graduate's full name?", [_f("text", "text", "Graduate's full name")]),
            _q("graduation_date", "What is the official graduation date?", [_f("date", "date", "Graduation date")]),
            _q("party_venue", "Where will the graduation party take place?", [_f("text", "text", "Party venue")]),
            _q("graduate_arrive", "What time is the graduate expected to arrive?", TIME,
               {"activity": "Graduate arrives", "place": "@party_venue.text", "people": "@graduate_name.text"}),
            _q("grand_entrance", "What time will the graduate make their grand entrance?", TIME,
               {"activity": "Graduate's grand entrance", "place": "@party_venue.text", "people": "@graduate_name.text"}),
            _q("graduate_shoot", "What time should the graduate's photoshoot take place?", TIME,
               {"activity": "Graduate's photoshoot", "people": "@graduate_name.text"}),
            _q("party_end", "What time is the party expected to end?", TIME,
               {"activity": "Party ends", "place": "@party_venue.text"}),
        ],
    },
    "end_of_year": {
        "label": "End-of-Year Party",
        "questions": [
            _q("company", "What is the name of the company or organisation?", [_f("text", "text", "Company / organisation")]),
            _q("theme", "What is the event theme?", [_f("text", "text", "Theme")]),
            _q("dress_code", "What is the dress code?", [_f("text", "text", "Dress code")]),
            _q("guests_arrive", "What time are guests expected to arrive?", TIME,
               {"activity": "Guests arrive", "place": "venue", "people": "Guests"}),
            _q("vip_photos", "What time should VIP photographs be taken?", TIME,
               {"activity": "VIP photographs", "people": "VIP guests"}),
            _q("party_end", "What time is the event expected to end?", TIME, {"activity": "Party ends", "place": "venue"}),
        ],
    },
    "birthday": {
        "label": "Birthday Party",
        "questions": [
            _q("person_name", "What is the birthday person's name?", [_f("text", "text", "Name")]),
            _q("milestone", "What age or milestone is being celebrated?", [_f("text", "text", "Age / milestone")]),
            _q("guests_arrive", "What time are guests expected to arrive?", TIME,
               {"activity": "Guests arrive", "place": "venue", "people": "Guests"}),
            _q("person_arrive", "What time is the birthday person expected to arrive?", TIME,
               {"activity": "Birthday person arrives", "place": "venue", "people": "@person_name.text"}),
            _q("grand_entrance", "What time will the birthday person make their grand entrance?", TIME,
               {"activity": "Grand entrance", "people": "@person_name.text"}),
            _q("family_photos", "What time should family photographs be taken?", TIME,
               {"activity": "Family photographs", "people": "Family"}),
            _q("party_end", "What time is the party expected to end?", TIME, {"activity": "Party ends", "place": "venue"}),
        ],
    },
    # The photographer names the event and writes the questions (General Event Information comes first,
    # and can be edited or removed too).
    "custom": {"label": "Custom", "questions": []},
}

# Kinds of answer a photographer can choose for a question they add or change.
ANSWER_TYPES: Dict[str, List[Dict[str, str]]] = {
    "text": [_f("text", "text", "Answer")],
    "longtext": [_f("text", "longtext", "Answer")],
    "number": [_f("number", "number", "Number")],
    "time": TIME,
    "time_place": TIME_PLACE,
    "date": [_f("date", "date", "Date")],
    "phone": [_f("phone", "phone", "Phone number")],
    "name_phone": [_f("name", "text", "Name"), _f("phone", "phone", "Phone number")],
}
MAX_SECTIONS = 12
MAX_QUESTIONS = 150
KEY_RE = re.compile(r"^[a-z0-9_]{1,40}$")

STATUS_LABELS = {"draft": "Draft", "link_sent": "Link Sent", "in_progress": "In Progress",
                 "submitted": "Submitted", "updated": "Updated"}
FIELD_LIMITS = {"text": 200, "longtext": 2000, "number": 7, "time": 5, "date": 10, "phone": 25}
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _sections(category: str, label: str = "") -> List[Dict[str, Any]]:
    """The standard questions for an event category."""
    cat = CATEGORIES[category]
    return [GENERAL, {"title": label or (cat["label"] if category != "custom" else "Event Questions"),
                      "questions": cat["questions"]}]


def _q_label(q: Dict[str, Any]) -> str:
    """The event name the client and the studio see (a custom event keeps the name the photographer gave)."""
    return q.get("custom_label") or CATEGORIES[q["category"]]["label"]


def _q_sections(q: Dict[str, Any]) -> List[Dict[str, Any]]:
    """This questionnaire's questions: the photographer's own edited copy, or the standard ones."""
    return q.get("sections") or _sections(q["category"], q.get("custom_label", ""))


def _qtype(question: Dict[str, Any]) -> str:
    """The answer kind of a question ('' = a standard question whose answer boxes match no single kind)."""
    sig = [(f["k"], f["type"]) for f in question["fields"]]
    for name, fields in ANSWER_TYPES.items():
        if sig == [(f["k"], f["type"]) for f in fields]:
            return name
    return ""


def _with_types(sections: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{"title": s["title"], "questions": [{**qq, "type": _qtype(qq)} for qq in s["questions"]]} for s in sections]


def _spec_out(q: Dict[str, Any]) -> Dict[str, Any]:
    return {"category": q["category"], "label": _q_label(q), "sections": _with_types(_q_sections(q))}


def _all_specs() -> Dict[str, Any]:
    return {k: _spec_out({"category": k}) for k in CATEGORIES}


def _clean_sections(raw: Any, current: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The photographer's edited questions. A question keeps its key (so the client's answer stays with it)
    and, unless its answer kind was changed, its answer boxes and its place in the event programme."""
    if not isinstance(raw, list) or not raw:
        raise HTTPException(status_code=400, detail="Please add at least one question.")
    if len(raw) > MAX_SECTIONS:
        raise HTTPException(status_code=400, detail=f"A questionnaire can have up to {MAX_SECTIONS} sections.")
    known = {qq["key"]: qq for s in current for qq in s["questions"]}
    used, out, total = set(), [], 0
    for s in raw:
        if not isinstance(s, dict):
            continue
        title = _clean_text(s.get("title"), 80) or "Questions"
        questions = []
        for item in (s.get("questions") or []):
            if not isinstance(item, dict):
                continue
            label = _clean_text(item.get("label"), 300)
            if not label:
                continue
            key = str(item.get("key") or "")
            kind = str(item.get("type") or "")
            base = known.get(key) if KEY_RE.match(key) else None
            if base and (not kind or kind == _qtype(base)):
                fields, tl = base["fields"], base.get("tl")
            else:
                if kind not in ANSWER_TYPES:
                    raise HTTPException(status_code=400, detail=f'Please choose the kind of answer for "{label[:60]}".')
                fields = ANSWER_TYPES[kind]
                tl = (base or {}).get("tl") if kind in ("time", "time_place") else None
                if kind in ("time", "time_place") and not tl:
                    tl = {"activity": label[:120]}
                if not base:
                    key = ""
            if kind in ("time", "time_place") or (tl and not kind):
                activity = _clean_text(item.get("activity"), 120)
                if activity and tl:
                    tl = {**tl, "activity": activity}
            if not key or key in used:
                key = "c_" + secrets.token_hex(4)
            used.add(key)
            questions.append(_q(key, label, fields, tl))
            total += 1
        out.append({"title": title, "questions": questions})
    if not total:
        raise HTTPException(status_code=400, detail="Please add at least one question.")
    if total > MAX_QUESTIONS:
        raise HTTPException(status_code=400, detail=f"A questionnaire can have up to {MAX_QUESTIONS} questions.")
    return [s for s in out if s["questions"]]


# ---------------------------------------------------------------------------
# Answers: only this questionnaire's questions, each value checked by its type
# ---------------------------------------------------------------------------

def _clean_answers(sections: List[Dict[str, Any]], raw: Any) -> Dict[str, Dict[str, str]]:
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="The answers could not be read. Please try again.")
    out: Dict[str, Dict[str, str]] = {}
    for section in sections:
        for q in section["questions"]:
            given = raw.get(q["key"])
            if not isinstance(given, dict):
                continue
            row: Dict[str, str] = {}
            for f in q["fields"]:
                value = given.get(f["k"])
                if value is None:
                    continue
                kind = f["type"]
                text = str(value).strip()
                if kind == "longtext":
                    text = text.replace("\r\n", "\n")[:FIELD_LIMITS[kind]]
                else:
                    text = " ".join(text.split())[:FIELD_LIMITS[kind]]
                if not text:
                    continue
                if kind == "time" and not TIME_RE.match(text):
                    raise HTTPException(status_code=400, detail=f'Please enter a valid time for "{q["label"]}" (for example 14:30).')
                if kind == "date":
                    try:
                        if not DATE_RE.match(text):
                            raise ValueError
                        datetime.strptime(text, "%Y-%m-%d")
                    except ValueError:
                        raise HTTPException(status_code=400, detail=f'Please enter a valid date for "{q["label"]}".')
                if kind == "number":
                    if not text.isdigit():
                        raise HTTPException(status_code=400, detail=f'Please enter a number for "{q["label"]}".')
                    text = str(int(text))
                if kind == "phone":
                    digits = re.sub(r"[^0-9]", "", text)
                    if len(digits) < 9:
                        raise HTTPException(status_code=400, detail=f'Please enter the full phone number for "{q["label"]}".')
                    text = ("+" if text.startswith("+") else "") + digits[:15]
                row[f["k"]] = text
            if row:
                out[q["key"]] = row
    return out


# ---------------------------------------------------------------------------
# Event programme: only activities the client gave (a time or a place); nothing invented.
# ---------------------------------------------------------------------------

def _answer_ref(answers: Dict[str, Dict[str, str]], ref: str) -> str:
    if not ref:
        return ""
    if ref == "venue":
        return (answers.get("venue") or {}).get("text", "")
    if ref.startswith("@"):
        key, _, field = ref[1:].partition(".")
        return (answers.get(key) or {}).get(field, "")
    return ref


def _sort_programme(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Chronological; an evening event that runs past midnight keeps 00:00-04:59 after the evening times.
    Activities without a time go last, in questionnaire order."""
    timed = [i for i in items if i.get("time")]
    untimed = [i for i in items if not i.get("time")]
    late = any(i["time"] >= "12:00" for i in timed)

    def key(i):
        t = i["time"]
        return ("1" if late and t < "05:00" else "0") + t

    return sorted(timed, key=key) + untimed


def _build_programme(sections: List[Dict[str, Any]], answers: Dict[str, Dict[str, str]]) -> List[Dict[str, Any]]:
    items = []
    for section in sections:
        for q in section["questions"]:
            tl = q.get("tl")
            a = answers.get(q["key"]) or {}
            if not tl or not a:
                continue
            place = a.get("place") or _answer_ref(answers, tl.get("place", ""))
            items.append({
                "id": secrets.token_hex(4), "activity": tl["activity"], "time": a.get("time", ""),
                "place": place, "people": _answer_ref(answers, tl.get("people", "")),
                "notes": a.get("note", ""), "internal": "", "source": "client", "edited": False,
                "clientTime": a.get("time", ""), "question": q["key"],
            })
    return _sort_programme(items)


def _clean_programme(raw: Any, old: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="The programme could not be read.")
    before = {i.get("id"): i for i in old}
    out = []
    for item in raw[:MAX_PROGRAMME_ITEMS]:
        if not isinstance(item, dict):
            continue
        activity = _clean_text(item.get("activity"), 120)
        if not activity:
            continue
        t = str(item.get("time") or "").strip()
        if t and not TIME_RE.match(t):
            raise HTTPException(status_code=400, detail=f'Please enter a valid time for "{activity}" (for example 14:30).')
        prev = before.get(item.get("id")) or {}
        row = {
            "id": prev.get("id") or secrets.token_hex(4), "activity": activity, "time": t,
            "place": _clean_text(item.get("place"), 160), "people": _clean_text(item.get("people"), 160),
            "notes": str(item.get("notes") or "").strip()[:600],
            "internal": str(item.get("internal") or "").strip()[:600],
            "source": prev.get("source", "studio"), "clientTime": prev.get("clientTime", ""),
            "question": prev.get("question", ""),
        }
        # "edited": a client activity the studio changed (activity, time, place or people).
        row["edited"] = bool(prev) and prev.get("source") == "client" and (
            prev.get("edited") or any(row[k] != prev.get(k, "") for k in ("activity", "time", "place", "people", "notes")))
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------

def _studio_name(owner_id: str) -> Dict[str, str]:
    s = _get(STUDIOS, owner_id) or {}
    profile = s.get("profile") or {}
    name = ""
    try:
        about = json.loads(profile.get("about") or "{}")
        name = str(about.get("studioName") or "").strip()
    except Exception:
        name = ""
    if name.lower() == "ease gallery":
        name = ""
    return {"name": name, "whatsapp": re.sub(r"[^0-9]", "", str(profile.get("whatsapp") or ""))}


def _owner_out(q: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": q["_id"], "token": q.get("token", ""), "category": q["category"],
        "categoryLabel": _q_label(q), "customLabel": q.get("custom_label", ""), "client": q.get("client", ""),
        "clientPhone": q.get("client_phone", ""), "galleryId": q.get("gallery_id", ""),
        "eventName": q.get("event_name", ""), "eventDate": q.get("event_date", ""), "details": q.get("details", ""),
        "status": q.get("status", "draft"), "statusLabel": STATUS_LABELS.get(q.get("status", "draft"), "Draft"),
        "active": q.get("active", True), "locked": bool(q.get("locked")),
        "createdAt": q.get("created_at", ""), "linkSentAt": q.get("link_sent_at", ""),
        "savedAt": q.get("saved_at", ""), "submittedAt": q.get("submitted_at", ""),
        "firstSubmittedAt": q.get("first_submitted_at", ""), "answers": q.get("answers") or {},
        "history": q.get("history") or [], "programme": q.get("programme") or [],
        "programmeEdited": bool(q.get("programme_edited")), "programmeUpdatedAt": q.get("programme_updated_at", ""),
        "clientUpdatedAfterEdit": bool(q.get("client_updated_after_edit")),
        "internalNotes": q.get("internal_notes", ""), "spec": _spec_out(q), "questionsEdited": bool(q.get("sections")),
    }


def _public_out(q: Dict[str, Any]) -> Dict[str, Any]:
    studio = _studio_name(q["owner_id"])
    submitted = q.get("status") in ("submitted", "updated")
    return {
        "category": q["category"], "categoryLabel": _q_label(q),
        "client": q.get("client", ""), "eventName": q.get("event_name", ""), "eventDate": q.get("event_date", ""),
        "studioName": studio["name"], "studioWhatsapp": studio["whatsapp"],
        "status": q.get("status", "draft"), "submitted": submitted, "submittedAt": q.get("submitted_at", ""),
        "locked": bool(q.get("locked")), "answers": q.get("answers") or {}, "spec": _spec_out(q),
    }


def _owned(qid: str, user: Dict[str, Any]) -> Dict[str, Any]:
    q = _get(QUESTIONNAIRES, qid)
    if not q or q.get("owner_id") != user["id"]:
        raise HTTPException(status_code=404, detail="Questionnaire not found.")
    return q


def _new_link(q: Dict[str, Any]):
    if q.get("token"):
        _delete(QLINKS, q["token"])
    token = secrets.token_urlsafe(24)
    _put(QLINKS, {"_id": token, "qid": q["_id"], "owner_id": q["owner_id"], "created_at": _now()})
    q["token"] = token


def _by_token(token: str) -> Dict[str, Any]:
    link = _get(QLINKS, str(token or "")[:80]) if token else None
    q = _get(QUESTIONNAIRES, link["qid"]) if link else None
    if not q or q.get("token") != token:
        raise HTTPException(status_code=404, detail="This questionnaire link is not valid. Please ask your photographer for a new link.")
    if not q.get("active", True):
        raise HTTPException(status_code=410, detail="This questionnaire link is no longer active. Please contact your photographer.")
    return q


def _refuse_if_locked(q: Dict[str, Any]):
    if q.get("locked"):
        raise HTTPException(status_code=423, detail="Your photographer has locked this questionnaire, so it can't be changed. Please contact them if something needs to change.")


# ---------------------------------------------------------------------------
# Photographer
# ---------------------------------------------------------------------------

@router.get("/questionnaires")
async def list_questionnaires(user: Dict[str, Any] = Depends(require_user)):
    rows = sorted(_by_owner(QUESTIONNAIRES, user["id"]), key=lambda q: q.get("created_at", ""), reverse=True)
    return {"success": True, "questionnaires": [_owner_out(q) for q in rows], "specs": _all_specs(),
            "statusLabels": STATUS_LABELS}


@router.post("/questionnaires")
async def create_questionnaire(payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(require_user)):
    _require_paid_plan(user)
    category = str(payload.get("category") or "")
    if category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="Please choose the event category.")
    if len(_by_owner(QUESTIONNAIRES, user["id"])) >= MAX_QUESTIONNAIRES_PER_ACCOUNT:
        raise HTTPException(status_code=400, detail="You have reached the questionnaire limit. Please delete old ones first.")
    client = _clean_text(payload.get("client"), 80)
    gallery_id = str(payload.get("galleryId") or "")[:40]
    if gallery_id:
        g = _get(GALLERIES, gallery_id)
        if not g or g.get("owner_id") != user["id"]:
            raise HTTPException(status_code=404, detail="That client gallery was not found.")
        client = client or g.get("client", "")
    if not client:
        raise HTTPException(status_code=400, detail="Please choose a client or type the client's name.")
    event_date = str(payload.get("eventDate") or "").strip()[:10]
    if event_date:
        try:
            datetime.strptime(event_date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="Please choose a valid event date.")
    custom_label = _clean_text(payload.get("customLabel"), 60)
    if category == "custom" and not custom_label:
        raise HTTPException(status_code=400, detail="Please type the name of the event (for example Baby Shower).")
    copy_from = str(payload.get("copyFrom") or "")[:40]
    source = _owned(copy_from, user) if copy_from else None
    now = _now()
    q = {
        "_id": "Q" + secrets.token_hex(8), "owner_id": user["id"], "category": category, "client": client,
        "custom_label": custom_label,
        "client_phone": _clean_phone(payload.get("clientPhone")), "gallery_id": gallery_id,
        "event_name": _clean_text(payload.get("eventName"), 120), "event_date": event_date,
        "details": str(payload.get("details") or "").strip()[:600], "status": "draft", "active": True,
        "locked": False, "answers": {}, "history": [], "programme": [], "programme_edited": False,
        "internal_notes": "", "created_at": now, "updated_at": now,
    }
    if source:   # start from the questions of one of the studio's earlier questionnaires
        q["sections"] = json.loads(json.dumps(_q_sections(source)))
        if not custom_label and source.get("category") == category:
            q["custom_label"] = source.get("custom_label", "")
    _new_link(q)
    _put(QUESTIONNAIRES, q)
    return {"success": True, "questionnaire": _owner_out(q)}


@router.patch("/questionnaires/{qid}")
async def update_questionnaire(qid: str, payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(require_user)):
    q = _owned(qid, user)
    action = str(payload.get("action") or "")
    if action == "link_sent":
        if q.get("status") == "draft":
            q["status"] = "link_sent"
        q["link_sent_at"] = q.get("link_sent_at") or _now()
    elif action in ("lock", "unlock"):
        q["locked"] = action == "lock"
    elif action in ("deactivate", "activate"):
        q["active"] = action == "activate"
    elif action == "regenerate":
        _new_link(q)
        q["active"] = True
    elif action == "rebuild":
        q["programme"] = _build_programme(_q_sections(q), q.get("answers") or {})
        q["programme_edited"] = False
        q["client_updated_after_edit"] = False
        q["programme_updated_at"] = _now()
    elif action:
        raise HTTPException(status_code=400, detail="Unknown action.")

    if "programme" in payload:
        q["programme"] = _clean_programme(payload["programme"], q.get("programme") or [])
        q["programme_edited"] = True
        q["client_updated_after_edit"] = False
        q["programme_updated_at"] = _now()
    if "customLabel" in payload:
        label = _clean_text(payload.get("customLabel"), 60)
        if q["category"] == "custom" and not label:
            raise HTTPException(status_code=400, detail="Please type the name of the event.")
        q["custom_label"] = label
    if payload.get("resetQuestions"):
        q.pop("sections", None)
    elif "sections" in payload:
        q["sections"] = _clean_sections(payload["sections"], _q_sections(q))
    if "internalNotes" in payload:
        q["internal_notes"] = str(payload.get("internalNotes") or "").strip()[:3000]
    if "eventName" in payload:
        q["event_name"] = _clean_text(payload.get("eventName"), 120)
    if "client" in payload:
        q["client"] = _clean_text(payload.get("client"), 80) or q.get("client", "")
    if "clientPhone" in payload:
        q["client_phone"] = _clean_phone(payload.get("clientPhone"))
    if "eventDate" in payload:
        d = str(payload.get("eventDate") or "").strip()[:10]
        if d:
            try:
                datetime.strptime(d, "%Y-%m-%d")
            except ValueError:
                raise HTTPException(status_code=400, detail="Please choose a valid event date.")
        q["event_date"] = d
    if "details" in payload:
        q["details"] = str(payload.get("details") or "").strip()[:600]
    q["updated_at"] = _now()
    _put(QUESTIONNAIRES, q)
    return {"success": True, "questionnaire": _owner_out(q)}


@router.delete("/questionnaires/{qid}")
async def delete_questionnaire(qid: str, user: Dict[str, Any] = Depends(require_user)):
    q = _owned(qid, user)
    if q.get("token"):
        _delete(QLINKS, q["token"])
    _delete(QUESTIONNAIRES, q["_id"])
    return {"success": True}


# ---------------------------------------------------------------------------
# Client (the link is the only key; no account)
# ---------------------------------------------------------------------------

@router.get("/public/questionnaire/{token}")
async def public_questionnaire(token: str):
    return {"success": True, "questionnaire": _public_out(_by_token(token))}


@router.post("/public/questionnaire/{token}/save")
async def save_questionnaire_progress(token: str, payload: Dict[str, Any] = Body(...)):
    q = _by_token(token)
    _refuse_if_locked(q)
    q["answers"] = _clean_answers(_q_sections(q), payload.get("answers"))
    if q.get("status") in ("draft", "link_sent"):
        q["status"] = "in_progress"
    q["saved_at"] = _now()
    q["updated_at"] = _now()
    _put(QUESTIONNAIRES, q)
    return {"success": True, "savedAt": q["saved_at"]}


@router.post("/public/questionnaire/{token}/submit")
async def submit_questionnaire(token: str, payload: Dict[str, Any] = Body(...)):
    q = _by_token(token)
    _refuse_if_locked(q)
    answers = _clean_answers(_q_sections(q), payload.get("answers"))
    if not answers:
        raise HTTPException(status_code=400, detail="Please answer at least one question before submitting.")
    was_submitted = q.get("status") in ("submitted", "updated")
    now = _now()
    if was_submitted and q.get("answers"):
        history = list(q.get("history") or [])
        history.append({"answers": q["answers"], "submittedAt": q.get("submitted_at", "")})
        q["history"] = history[-MAX_HISTORY:]
    q["answers"] = answers
    q["status"] = "updated" if was_submitted else "submitted"
    q["submitted_at"] = now
    q["first_submitted_at"] = q.get("first_submitted_at") or now
    q["updated_at"] = now
    if q.get("programme_edited"):
        # The studio already worked on the programme: keep it, and tell them the answers changed.
        q["client_updated_after_edit"] = True
    else:
        q["programme"] = _build_programme(_q_sections(q), answers)
        q["programme_updated_at"] = now
    _put(QUESTIONNAIRES, q)
    _add_event({"_id": q["_id"], "owner_id": q["owner_id"], "client": q.get("client") or q.get("event_name", "")},
               "questionnaire_updated" if was_submitted else "questionnaire", merge_minutes=0)
    return {"success": True, "status": q["status"], "submittedAt": now}
