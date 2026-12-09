"""Ease Business plan: no free use; UGX 50,000 a month (6 months / 1 year cheaper) by card."""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for k in ("MONGODB_URI", "MONGO_URI", "DATABASE_URL", "BUNNY_STORAGE_PASSWORD", "RENDER", "SMTP_HOST", "SMTP_USER"):
    os.environ.pop(k, None)

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import api_routes  # noqa: E402
import billing_routes  # noqa: E402
import database  # noqa: E402
import gallery_routes  # noqa: E402

app = FastAPI()
app.include_router(billing_routes.router)
H = {"Authorization": "Bearer good-google-token"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(gallery_routes, "LOCAL_FILES_DIR", str(tmp_path / "files"))
    database.init_db()
    who = {"email": "shop@example.com"}

    async def fake_google(request):
        if request.headers.get("authorization") != "Bearer good-google-token":
            raise HTTPException(status_code=401, detail="Sign in")
        return who["email"]

    async def fake_checkout(**kw):
        fake_checkout.calls.append(kw)
        return {"checkout_url": "https://pay.example/" + kw["reference"]}
    fake_checkout.calls = []

    monkeypatch.setattr(billing_routes, "_google_email", fake_google)
    monkeypatch.setattr(api_routes, "livepay_create_card_checkout", fake_checkout)
    c = TestClient(app)
    c.who, c.checkouts = who, fake_checkout.calls
    return c


def test_needs_sign_in(client):
    assert client.get("/api/v1/billing/plan").status_code == 401
    assert client.post("/api/v1/billing/checkout", json={"months": 1}).status_code == 401


def test_new_account_must_pay(client):
    p = client.get("/api/v1/billing/plan", headers=H).json()
    assert not p["active"] and p["status"] == "unpaid"
    assert [(o["months"], o["ugx"], o["usd"]) for o in p["options"]] == [
        (1, 50000, 11.41), (6, 250000, 57.06), (12, 500000, 114.13)]


def test_started_but_unpaid_checkout_gives_no_access(client):
    assert client.post("/api/v1/billing/checkout", headers=H, json={"months": 1}).status_code == 200
    assert not client.get("/api/v1/billing/plan", headers=H).json()["active"]


def test_checkout_then_paid(client):
    r = client.post("/api/v1/billing/checkout", headers=H, json={"months": 6})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["checkout_url"].startswith("https://pay.example/") and body["amount"] == 57.06
    assert client.checkouts[0]["email"] == "shop@example.com"
    # the payment is confirmed (as the LivePay webhook does)
    conn = database.get_db_connection()
    api_routes.activate_paid_license(conn, body["reference"], 57.06, "USD", "test")
    conn.close()
    p =client.get("/api/v1/billing/plan", headers=H).json()
    assert p["active"] and p["status"] == "paid" and p["until"] > time.strftime("%Y-%m-%d")


def test_bad_months_refused(client):
    assert client.post("/api/v1/billing/checkout", headers=H, json={"months": 3}).status_code == 400


def test_smart_ease_account_sign_in(client):
    """Same sign-in as the website and Ease Gallery: a Smart Ease session token, no Google token."""
    import security
    user = billing_routes._smart_user("studio@example.com", create=True)
    token = security.create_session(user["id"], "studio@example.com")
    h = {"Authorization": f"Bearer {token}"}
    p = client.get("/api/v1/billing/plan", headers=h).json()
    assert p["email"] == "studio@example.com" and not p["active"]
    r = client.put("/api/v1/billing/history", headers=h, json={"receipts": [{"receiptNo": "77", "receivedFrom": "Kato"}]})
    assert r.status_code == 200, r.text
    assert [x["receiptNo"] for x in client.get("/api/v1/billing/history", headers=h).json()["receipts"]] == ["77"]
    # the standard checkout (as Ease Gallery uses) sells the Ease Business package
    r = client.post("/api/v1/billing/checkout", headers=h, json={"months": 12})
    assert r.status_code == 200 and r.json()["amount"] == 114.13
    security.delete_session(token)
    assert client.get("/api/v1/billing/plan", headers=h).status_code == 401


def test_admin_always_has_it(client):
    from security import ADMIN_EMAILS
    client.who["email"] = sorted(ADMIN_EMAILS)[0]
    p = client.get("/api/v1/billing/plan", headers=H).json()
    assert p["active"] and p["status"] == "admin"
