"""Email all customers: who gets it, what it says, the test to the admin, and the guards. Gmail is faked."""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for k in ("MONGODB_URI", "MONGO_URI", "DATABASE_URL", "BUNNY_STORAGE_PASSWORD", "RENDER", "SMTP_HOST", "SMTP_USER"):
    os.environ.pop(k, None)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import api_routes  # noqa: E402
import database  # noqa: E402
import release_mail  # noqa: E402

MSG = {"subject": "Card payments\r\nBcc: x@example.com", "message": "First line\n<b>two</b>\n\nSecond part", "url": "https://easecreativesuite.com/"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "test.db"))
    database.init_db()
    conn = database.get_db_connection()
    with conn:
        conn.execute("DELETE FROM users")
        for uid, email, name, verified, provider in [
            ("u1", "a@example.com", "Ann Lee", 1, "email"),
            ("u2", "b@example.com", "", 0, "google"),
            ("u3", "c@example.com", "Not Confirmed", 0, "email"),
        ]:
            conn.execute("INSERT INTO users (id, email, full_name, email_verified, auth_provider, smart_ease_account_id, "
                         "product_owned, registered_date, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'None', '2026-12-01', '2026-12-01', '2026-12-01')",
                         (uid, email, name, verified, provider, "SE-" + uid))
    conn.close()
    sent = []

    def fake_send(to, subject, plain, body, headers=None, **kw):
        sent.append({"to": to, "subject": subject, "plain": plain, "body": body, "headers": headers or {}})
        return True

    monkeypatch.setattr(release_mail.gmail_sender, "is_configured", lambda: True)
    monkeypatch.setattr(release_mail.gmail_sender, "send", fake_send)
    monkeypatch.setattr(release_mail.time, "sleep", lambda s: None)
    app = FastAPI()
    app.include_router(api_routes.router)
    c = TestClient(app)
    c.anonymous_status = c.post("/api/v1/admin/customer-email/start", json=MSG).status_code
    app.dependency_overrides[api_routes.require_admin] = lambda: {"id": "boss", "email": "boss@example.com", "full_name": "Boss"}
    c.sent = sent
    return c


def wait_done():
    end = time.monotonic() + 10
    while release_mail._sending["active"] and time.monotonic() < end:
        threading_pause()
    assert not release_mail._sending["active"]


def threading_pause():
    import threading
    threading.Event().wait(0.02)


def test_only_admins(client):
    assert client.anonymous_status in (401, 403)
    assert client.sent == []


def test_test_email_goes_to_admin_only(client):
    r = client.post("/api/v1/admin/customer-email/test", json=MSG)
    assert r.status_code == 200 and r.json()["sentTo"] == "boss@example.com"
    assert [m["to"] for m in client.sent] == ["boss@example.com"]
    assert client.get("/api/v1/admin/release-email/status").json()["campaign"] is None


def test_send_to_all(client):
    assert client.post("/api/v1/admin/customer-email/start", json=MSG).status_code == 200
    wait_done()
    assert sorted(m["to"] for m in client.sent) == ["a@example.com", "b@example.com"]  # each once, confirmed only
    m = next(x for x in client.sent if x["to"] == "a@example.com")
    assert "\n" not in m["subject"] and "\r" not in m["subject"]
    assert "Hi Ann," in m["plain"] and "Hi Ann," in m["body"]
    assert "<b>two</b>" not in m["body"] and "&lt;b&gt;two" in m["body"]
    assert "/api/v1/email/unsubscribe?u=u1&t=" in m["plain"] and "List-Unsubscribe" in m["headers"]
    s = client.get("/api/v1/admin/release-email/status").json()["campaign"]
    assert s["sent"] == 2 and s["remaining"] == 0 and s["label"].startswith("Card payments")


def test_unsubscribed_customer_is_skipped(client):
    assert release_mail.unsubscribe("u1", release_mail.unsubscribe_token("u1"))
    client.post("/api/v1/admin/customer-email/start", json=MSG)
    wait_done()
    assert [m["to"] for m in client.sent] == ["b@example.com"]


def test_guards(client, monkeypatch):
    url = "/api/v1/admin/customer-email/start"
    assert client.post(url, json={"subject": "x", "message": " "}).status_code == 400
    assert client.post(url, json={**MSG, "url": "http://bad"}).status_code == 400
    monkeypatch.setitem(release_mail._sending, "active", True)
    assert client.post(url, json={**MSG, "replace": True}).status_code == 409
    monkeypatch.setitem(release_mail._sending, "active", False)
    monkeypatch.setattr(release_mail.gmail_sender, "is_configured", lambda: False)
    assert client.post(url, json=MSG).status_code == 409
    assert client.sent == [] and release_mail._state().get("campaign") is None


def test_version_email_still_works(client):
    r = client.post("/api/v1/admin/release-email/start",
                    json={"app": "Ease Select", "version": "9.9", "notes": "Faster", "url": "https://easecreativesuite.com/"})
    assert r.status_code == 200
    wait_done()
    assert len(client.sent) == 2 and client.sent[0]["subject"] == "Ease Select 9.9 is out"
    assert client.get("/api/v1/admin/release-email/status").json()["campaign"]["label"] == "Ease Select 9.9"
