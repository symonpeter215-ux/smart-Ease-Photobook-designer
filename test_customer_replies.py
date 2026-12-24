"""Support tab: customers' replies read from Gmail (faked here), and the separate permission to read."""
import base64
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for k in ("MONGODB_URI", "MONGO_URI", "DATABASE_URL", "BUNNY_STORAGE_PASSWORD", "RENDER", "SMTP_HOST", "SMTP_USER"):
    os.environ.pop(k, None)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import api_routes  # noqa: E402
import customer_replies  # noqa: E402
import database  # noqa: E402
import gmail_sender  # noqa: E402

URL = "/api/v1/admin/replies"


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def mail(mid, sender, kind, text, when, labels=(), filename=None):
    parts = [{"mimeType": kind, "body": {"data": b64(text)}}]
    if filename:
        parts.append({"mimeType": "image/png", "filename": filename, "body": {"attachmentId": "x"}})
    return {"id": mid, "threadId": "t" + mid, "internalDate": str(when), "labelIds": list(labels),
            "payload": {"mimeType": "multipart/mixed", "headers": [{"name": "From", "value": sender},
                                                                  {"name": "Subject", "value": "Re: Hello"}], "parts": parts}}


MAILS = {
    "1": mail("1", "Ann <A@example.com>", "text/plain",
              "I paid on Monday <b>\r\n\r\nOn Fri, 25 Dec 2026 at 01:50, Smart Ease <s@example.com>\r\nwrote:\r\n> Hi Ann", 1000, ["UNREAD"], "receipt.png"),
    "2": mail("2", "Ben <b@example.com>", "text/html", "<style>x</style><div>Thank you &amp; bye</div><blockquote>old</blockquote>", 2000),
    "3": mail("3", "Stranger <z@example.com>", "text/plain", "private", 3000),
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "test.db"))
    database.init_db()
    conn = database.get_db_connection()
    with conn:
        conn.execute("DELETE FROM users")
        for uid, email, name, verified in [("u1", "a@example.com", "Ann Lee", 1), ("u2", "b@example.com", "Ben", 1),
                                           ("u3", "c@example.com", "Unconfirmed", 0), ("u4", "x) OR from:(bank@example.com", "Odd", 1),
                                           ("u5", "me@example.com", "Me", 1)]:
            conn.execute("INSERT INTO users (id, email, full_name, email_verified, auth_provider, smart_ease_account_id, "
                         "product_owned, registered_date, created_at, updated_at) VALUES (?, ?, ?, ?, 'email', ?, 'None', '2026-12-01', '2026-12-01', '2026-12-01')",
                         (uid, email, name, verified, "SE-" + uid))
    conn.close()
    calls = []

    def answer(request):
        calls.append(request)
        if client_state["status"] != 200:
            return httpx.Response(client_state["status"], json={"error": "no"})
        mid = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, json=MAILS[mid] if mid in MAILS else {"messages": [{"id": i} for i in MAILS]})

    client_state = {"status": 200}
    real = httpx.Client
    monkeypatch.setattr(customer_replies.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    monkeypatch.setattr(gmail_sender, "_access_token", lambda cfg: "token")
    monkeypatch.setitem(gmail_sender._cache, "loaded", 0.0)
    customer_replies._cache.update(key=None, until=0.0, value=None)
    app = FastAPI()
    app.include_router(api_routes.router)
    c = TestClient(app)
    c.calls, c.gmail = calls, client_state
    c.anonymous = [c.get(URL).status_code, c.post("/api/v1/admin/gmail/connect").status_code]
    app.dependency_overrides[api_routes.require_admin] = lambda: {"id": "boss", "email": "boss@example.com", "full_name": "Boss"}
    yield c
    gmail_sender._cache.update(value=None, loaded=0.0)


def test_only_admins(client):
    assert all(s in (401, 403) for s in client.anonymous)


def test_nothing_is_read_without_permission(client):
    assert client.get(URL).json() == {"connected": False, "canRead": False, "messages": []}
    gmail_sender.save_config("me@example.com", "r", "2026-12-25")  # connected before this feature
    assert client.get(URL).json() == {"connected": True, "canRead": False, "messages": []}
    assert client.calls == []


def test_customers_replies(client):
    gmail_sender.save_config("me@example.com", "r", "2026-12-25", can_read=True)
    got = client.get(URL).json()["messages"]
    assert [m["email"] for m in got] == ["b@example.com", "a@example.com"]  # newest first, no strangers
    assert got[0]["text"] == "Thank you & bye" and not got[0]["unread"]
    assert got[1]["text"] == "I paid on Monday <b>" and got[1]["unread"] and got[1]["files"] == 1 and got[1]["userId"] == "u1"
    q = client.calls[0].url.params["q"]
    assert "from:(a@example.com OR b@example.com)" in q and "bank" not in q and "me@" not in q and "c@" not in q
    n = len(client.calls)
    client.get(URL)
    assert len(client.calls) == n  # kept for a minute
    client.get(URL + "?refresh=1")
    assert len(client.calls) > n


def test_gmail_refuses(client):
    gmail_sender.save_config("me@example.com", "r", "2026-12-25", can_read=True)
    client.gmail["status"] = 403
    r = client.get(URL)
    assert r.status_code == 502 and "Allow" in r.json()["detail"]


def test_reading_is_asked_for_only_when_wanted(client, monkeypatch):
    monkeypatch.setattr(api_routes, "GOOGLE_CLIENT_ID", "id")
    monkeypatch.setattr(api_routes, "GOOGLE_CLIENT_SECRET", "secret")
    connect = lambda body=None: client.post("/api/v1/admin/gmail/connect", json=body).json()["url"]
    assert "gmail.send" in connect() and "gmail.readonly" not in connect()
    assert "gmail.send" in connect({"read": True}) and "gmail.readonly" in connect({"read": True})
    gmail_sender.save_config("me@example.com", "r", "2026-12-25", can_read=True)
    assert "gmail.readonly" in connect()  # reconnecting keeps it
    assert client.get("/api/v1/admin/gmail/status").json()["canRead"] is True
