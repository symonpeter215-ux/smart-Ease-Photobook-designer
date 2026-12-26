"""Fast console: only changes go to MongoDB, live updates, the visitor's country, and the LivePay alert."""
import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest

from test_customer_email import client  # noqa: F401  (client is a fixture)
import api_routes
import console_live
import database
import livepay_watch
import mongo_db
import security
import visitor


class FakeCollection:
    def __init__(self):
        self.docs, self.writes, self.broken = {}, [], False

    def bulk_write(self, ops, ordered=False):
        if self.broken:
            raise RuntimeError("no connection")
        for op in ops:
            self.writes.append(op._filter["_id"])
            self.docs[op._filter["_id"]] = op._doc


class FakeMongo(dict):
    def __missing__(self, name):
        self[name] = FakeCollection()
        return self[name]


def sql(text, args=()):
    conn = database.get_db_connection()
    with conn:
        conn.execute(text, args)
    conn.close()


def add_plan(sub_id="s1", user="u1", expiry="2099-01-01 00:00:00", status="Active"):
    sql("INSERT INTO subscriptions (id, user_id, package_id, product_or_package, start_date, expiry_date, billing_interval, "
        "status, payment_status, created_at, updated_at) VALUES (?, ?, 'pkg_ease_select', 'Ease Select', '2026-12-01', ?, "
        "'monthly', ?, 'Verified', 'x', 'x')", (sub_id, user, expiry, status))


def add_payment(ref="SE1", user="u1", verified=1, provider="LivePay Card"):
    sql("INSERT INTO transactions (id, transaction_date, user_id, product_or_package, amount, net_amount, payment_status, "
        "payment_provider, transaction_reference, is_verified, created_at) VALUES (?, '2026-12-26', ?, 'Ease Select', 2.28, 2.28, ?, ?, ?, ?, '2026-12-26')",
        ("T" + ref, user, "Verified" if verified else "Pending", provider, ref, verified))


@pytest.fixture()
def mongo(client, monkeypatch):
    fake = FakeMongo()
    monkeypatch.setattr(mongo_db, "get_mongo_db", lambda: fake)
    mongo_db._sent.clear()
    yield fake
    mongo_db._sent.clear()


def recalc():
    conn = database.get_db_connection()
    database.recalculate_all_subscription_statuses(conn)
    conn.close()


def test_only_changes_are_saved(client, mongo):
    add_plan()
    recalc()
    assert set(mongo["users"].docs) == {"u1", "u2", "u3"} and "s1" in mongo["subscriptions"].docs
    for c in mongo.values():
        c.writes.clear()
    for _ in range(3):
        recalc()
    assert all(c.writes == [] for c in mongo.values())           # nothing changed: nothing sent
    sql("UPDATE users SET full_name = 'New Name' WHERE id = 'u2'")
    recalc()
    assert mongo["users"].writes == ["u2"] and mongo["users"].docs["u2"]["full_name"] == "New Name"


def test_a_plan_that_ends_is_saved(client, mongo):
    add_plan()
    recalc()
    sql("UPDATE subscriptions SET expiry_date = '2020-01-01 00:00:00' WHERE id = 's1'")
    recalc()
    assert mongo["subscriptions"].docs["s1"]["status"] == "Expired"


def test_a_failed_save_is_tried_again(client, mongo):
    recalc()
    sql("UPDATE users SET full_name = 'Kept' WHERE id = 'u1'")
    mongo["users"].broken = True
    recalc()
    mongo["users"].broken = False
    recalc()
    assert mongo["users"].docs["u1"]["full_name"] == "Kept"


def live_now(v=""):
    console_live._last.update(at=0.0, snap=None)
    return console_live.snapshot()


def test_live_says_what_changed(client):
    a = live_now()
    assert a["online"] == [] and live_now()["version"] == a["version"]
    add_payment()
    b = live_now()
    assert [k for k in a["parts"] if a["parts"][k] != b["parts"][k]] == ["payments"]
    database.record_user_login("a@example.com", product="Ease Select", device_hostname="PC-1", user_id="u1")
    c = live_now()
    assert b["parts"]["logins"] != c["parts"]["logins"]
    assert [(u["full_name"], u["last_app"], u["device_hostname"]) for u in c["online"]] == [("Ann Lee", "Ease Select", "PC-1")]
    sql("UPDATE users SET last_seen = '2026-01-01 00:00:00'")
    assert live_now()["online"] == []


def live_app(client):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.add_middleware(visitor.CountryMiddleware)
    app.include_router(console_live.router)
    app.include_router(api_routes.router)
    return app, TestClient(app)


def test_live_waits_then_answers_at_once(client, monkeypatch):
    app, c = live_app(client)
    assert c.get("/api/v1/admin/live").status_code in (401, 403)
    assert c.post("/api/v1/admin/livepay/fixed").status_code in (401, 403)
    app.dependency_overrides[security.require_admin] = lambda: {"id": "boss"}
    console_live._last.update(at=0.0, snap=None)
    v = c.get("/api/v1/admin/live").json()["version"]
    monkeypatch.setattr(console_live, "WAIT_SECONDS", 1.5)
    t = time.monotonic()
    assert c.get(f"/api/v1/admin/live?v={v}").json()["version"] == v and time.monotonic() - t >= 1.4
    monkeypatch.setattr(console_live, "WAIT_SECONDS", 20)
    import threading
    threading.Timer(1.0, add_payment).start()
    t = time.monotonic()
    assert c.get(f"/api/v1/admin/live?v={v}").json()["version"] != v and time.monotonic() - t < 4


def test_country(client):
    assert [visitor.clean(x) for x in ("ug", "XX", "T1", "", "Uganda")] == ["UG", None, None, None, None]
    app, c = live_app(client)
    user = {"id": "u1", "email": "a@example.com", "full_name": "Ann Lee", "smart_ease_account_id": "SE-u1"}
    app.dependency_overrides[security.require_user] = lambda: user
    app.dependency_overrides[security.require_admin] = lambda: user
    c.post("/api/v1/logins/record", json={"product": "Ease Select"}, headers={"CF-IPCountry": "KE"})
    assert c.get("/api/v1/logins/recent").json()["logins"][0]["country"] == "KE"
    c.post("/api/v1/client/heartbeat", json={}, headers={"CF-IPCountry": "UG"})
    c.post("/api/v1/client/heartbeat", json={})                 # unknown keeps the last known one
    users = {u["id"]: u for u in c.get("/api/v1/users").json()}
    assert users["u1"]["last_country"] == "UG" and users["u2"]["last_country"] is None
    add_payment()
    assert c.get("/api/v1/transactions").json()[0]["customer_country"] == "UG"


@pytest.fixture()
def watch(client, monkeypatch):
    told = []
    monkeypatch.setattr(livepay_watch, "_tell", lambda subject, text: told.append((subject, text)))
    livepay_watch._state.update(livepay_watch._fresh())
    yield told
    livepay_watch._state.update(livepay_watch._fresh())


def test_refused_key_alerts_once_then_says_when_it_is_back(watch):
    livepay_watch.checkout_failed(401, "Invalid API key", "u1")
    livepay_watch.checkout_failed(401, "Invalid API key", "u2")
    assert len(watch) == 1 and "Invalid API key" in watch[0][1] and livepay_watch.state()["down"]
    livepay_watch.checkout_worked()
    livepay_watch.checkout_worked()
    assert [s for s, _ in watch] == ["Card payments stopped working", "Card payments work again"]


def test_hiccups_and_one_customers_mistakes_do_not_alert(watch):
    livepay_watch.checkout_failed(502, "Bad gateway", "u1")
    livepay_watch.checkout_worked()
    livepay_watch.checkout_failed(502, "Bad gateway", "u1")
    livepay_watch.checkout_worked()
    for _ in range(5):
        livepay_watch.checkout_failed(400, "Invalid email", "u1")
    assert watch == []
    livepay_watch.checkout_failed(400, "Something", "u2")
    assert len(watch) == 1


def test_messages_seen_before(watch):
    for text in ("IP 74.220.48.29 not allowed", "Card payments not enabled", "Card payments are not configured on the server."):
        livepay_watch._state.update(livepay_watch._fresh())
        watch.clear()
        livepay_watch.checkout_failed(400, text, "u1")
        assert len(watch) == 1, text


def test_the_regular_check(watch, monkeypatch):
    answer = {"status": 200}

    class Fake:
        def __init__(self, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, params=None, headers=None):
            assert url.endswith("/transaction-status") and params["reference"] == "SE1"
            if answer["status"] == 0:
                raise httpx.ConnectTimeout("slow")
            return httpx.Response(answer["status"], json={"error": "Invalid API key"})

    monkeypatch.setattr(livepay_watch, "httpx", SimpleNamespace(AsyncClient=Fake, HTTPError=httpx.HTTPError))
    monkeypatch.setattr(security, "LIVEPAY_API_KEY", "k")
    monkeypatch.setattr(security, "LIVEPAY_ACCOUNT_NUMBER", "1")
    run = lambda: asyncio.new_event_loop().run_until_complete(livepay_watch.check())
    run()
    assert watch == []                                            # no finished payment to ask about yet
    add_payment()
    answer["status"] = 0
    run()
    assert watch == []
    run()
    assert len(watch) == 1 and "not answering" in watch[0][1]
    answer["status"] = 200
    run()
    assert watch[-1][0] == "Card payments work again"
    answer["status"] = 401
    run(), run()
    assert "Invalid API key" in watch[-1][1]
    answer["status"] = 200
    run()
    livepay_watch.checkout_failed(400, "Card payments not enabled", "u1")
    n = len(watch)
    run()
    assert len(watch) == n and livepay_watch.state()["down"]      # only a working checkout ends this one


def test_checkout_reports_and_customer_gets_a_plain_message(client, watch, monkeypatch):
    app, c = live_app(client)
    app.dependency_overrides[security.require_user] = lambda: {"id": "u1", "email": "a@example.com"}

    class Down:
        def __init__(self, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k): raise httpx.ConnectError("x")

    monkeypatch.setattr(security, "LIVEPAY_API_KEY", "k")
    monkeypatch.setattr(security, "LIVEPAY_ACCOUNT_NUMBER", "1")
    monkeypatch.setattr(security, "httpx", SimpleNamespace(AsyncClient=Down, HTTPError=httpx.HTTPError))
    body = {"package_id": "pkg_ease_select", "months": 1}
    r = c.post("/api/v1/payments/card/checkout", json=body, headers={"CF-IPCountry": "TZ"})
    assert r.status_code == 400 and "try again" in r.json()["detail"]
    c.post("/api/v1/payments/card/checkout", json=body)
    assert len(watch) == 1

    async def works(**k):
        return {"checkout_url": "https://pay"}
    monkeypatch.setattr(api_routes, "livepay_create_card_checkout", works)
    assert c.post("/api/v1/payments/card/checkout", json=body).json()["checkout_url"] == "https://pay"
    assert watch[-1][0] == "Card payments work again"
    conn = database.get_db_connection()
    rows = conn.execute("SELECT payment_status, country FROM transactions ORDER BY created_at").fetchall()
    conn.close()
    assert [tuple(r) for r in rows] == [("Failed", "TZ"), ("Failed", None), ("Pending", None)]


def test_admin_session_is_kept_briefly_and_ends_on_sign_out(client):
    boss = next(iter(security.ADMIN_EMAILS))
    sql("UPDATE users SET email = ? WHERE id = 'u1'", (boss,))
    token = security.create_session("u1", boss)
    ask = lambda t: asyncio.new_event_loop().run_until_complete(security.require_admin(f"Bearer {t}"))
    assert ask(token)["id"] == "u1" and ask(token)["id"] == "u1"
    security.delete_session(token)
    with_error = 0
    for t in (token, "wrong", security.create_session("u2", "b@example.com")):
        try:
            ask(t)
        except Exception as e:
            with_error += e.status_code in (401, 403)
    assert with_error == 3
