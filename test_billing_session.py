"""Ease Business long sign-in: a Google sign-in is swapped for a session code that keeps syncing for weeks."""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for k in ("MONGODB_URI", "MONGO_URI", "DATABASE_URL", "BUNNY_STORAGE_PASSWORD", "RENDER"):
    os.environ.pop(k, None)

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import billing_routes  # noqa: E402
import database  # noqa: E402
import gallery_routes  # noqa: E402

# Only the billing routes: importing server.py would start its background sync with the live server
app = FastAPI()
app.include_router(billing_routes.router)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(gallery_routes, "LOCAL_FILES_DIR", str(tmp_path / "files"))

    async def fake_google(request):
        if request.headers.get("authorization") != "Bearer good-google-token":
            raise HTTPException(status_code=401, detail="Your Google sign-in has expired. Please sign in again.")
        return "owner@example.com"

    monkeypatch.setattr(billing_routes, "_google_email", fake_google)
    return TestClient(app)


def _session(client):
    r = client.post("/api/v1/billing/session", headers={"Authorization": "Bearer good-google-token"})
    assert r.status_code == 200, r.text
    return r.json()


def test_session_needs_google(client):
    assert client.post("/api/v1/billing/session").status_code == 401
    assert client.post("/api/v1/billing/session", headers={"Authorization": "Bearer expired"}).status_code == 401


def test_session_syncs_without_google(client):
    s = _session(client)
    assert s["email"] == "owner@example.com" and len(s["session"]) > 30
    assert s["expiresAt"] > (time.time() + 50 * 86400) * 1000
    h = {"X-Ease-Session": s["session"]}
    r = client.put("/api/v1/billing/history", headers=h, json={"receipts": [{"receiptNo": "2001", "receivedFrom": "Kato"}]})
    assert r.status_code == 200, r.text
    # another device signed in to the same account sees it, still without a Google token
    other = {"X-Ease-Session": _session(client)["session"]}
    got = client.get("/api/v1/billing/history", headers=other).json()
    assert [x["receiptNo"] for x in got["receipts"]] == ["2001"]


def test_only_the_hash_is_stored(client):
    s = _session(client)
    assert gallery_routes._get(billing_routes.SESSIONS, s["session"]) is None
    assert gallery_routes._get(billing_routes.SESSIONS, billing_routes._session_id(s["session"]))["email"] == "owner@example.com"


def test_bad_expired_and_ended_sessions_are_refused(client):
    assert client.get("/api/v1/billing/history", headers={"X-Ease-Session": "made-up"}).status_code == 401
    s = _session(client)
    doc = gallery_routes._get(billing_routes.SESSIONS, billing_routes._session_id(s["session"]))
    doc["expires"] = time.time() - 1
    gallery_routes._put(billing_routes.SESSIONS, doc)
    assert client.get("/api/v1/billing/history", headers={"X-Ease-Session": s["session"]}).status_code == 401
    s2 = _session(client)
    assert client.delete("/api/v1/billing/session", headers={"X-Ease-Session": s2["session"]}).status_code == 200
    assert client.get("/api/v1/billing/history", headers={"X-Ease-Session": s2["session"]}).status_code == 401


def test_busy_session_is_renewed(client):
    s = _session(client)
    sid = billing_routes._session_id(s["session"])
    doc = gallery_routes._get(billing_routes.SESSIONS, sid)
    doc["expires"] = time.time() + 5 * 86400
    gallery_routes._put(billing_routes.SESSIONS, doc)
    assert client.get("/api/v1/billing/history", headers={"X-Ease-Session": s["session"]}).status_code == 200
    assert gallery_routes._get(billing_routes.SESSIONS, sid)["expires"] > time.time() + 50 * 86400


def test_google_token_still_works(client):
    r = client.get("/api/v1/billing/history", headers={"Authorization": "Bearer good-google-token"})
    assert r.status_code == 200
