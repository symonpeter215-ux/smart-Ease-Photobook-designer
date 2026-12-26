"""Sending from our own address: only when the domain is approved, codes fall back to Gmail, and bursts of opens."""
from types import SimpleNamespace

import httpx
import pytest

from test_customer_email import MSG, client, wait_done  # noqa: F401  (client is a fixture)
import api_routes
import email_service
import own_mail
import release_mail

START = "/api/v1/admin/customer-email/start"


@pytest.fixture()
def brevo(monkeypatch):
    b = SimpleNamespace(approved=True, status=201, domain_status=200, posts=[], refuse_after=None)

    def get(url, headers=None, timeout=None):
        assert url == "https://api.brevo.com/v3/senders/domains" and headers["api-key"] == "k"
        return httpx.Response(b.domain_status, json={"domains": [{"domain_name": "easecreativesuite.com",
                                                                  "authenticated": b.approved, "verified": True}]})

    def post(url, headers=None, timeout=None, json=None):
        if b.refuse_after is not None and len(b.posts) >= b.refuse_after:
            return httpx.Response(401, json={"message": "unrecognised IP address"})
        b.posts.append(json)
        return httpx.Response(b.status, json={"messageId": "1"})

    monkeypatch.setattr(own_mail, "httpx", SimpleNamespace(get=get, post=post))
    monkeypatch.setattr(own_mail, "KEY", "k")
    monkeypatch.setattr(own_mail, "FROM", "info@easecreativesuite.com")
    own_mail._ready.update(until=0.0, ok=False, problem="")
    yield b
    own_mail._ready.update(until=0.0, ok=False, problem="")


def test_customers_get_it_from_our_address(client, brevo):
    assert client.post(START, json=MSG).status_code == 200
    wait_done()
    assert client.sent == [] and sorted(p["to"][0]["email"] for p in brevo.posts) == ["a@example.com", "b@example.com"]
    p = brevo.posts[0]
    assert p["sender"]["email"] == "info@easecreativesuite.com" and p["replyTo"]["email"] == "easecreativesuite@gmail.com"
    assert "symonpeter" not in str(p) and "/api/v1/email/unsubscribe?u=" in p["textContent"]
    assert client.get("/api/v1/admin/release-email/status").json()["dailyLimit"] == 250


def test_gmail_is_used_until_the_domain_is_approved(client, brevo):
    brevo.approved = False
    client.post(START, json=MSG)
    wait_done()
    assert brevo.posts == [] and len(client.sent) == 2
    own = client.get("/api/v1/admin/gmail/status").json()["own"]
    assert not own["ready"] and "not approved" in own["problem"]


def test_a_refusal_stops_and_the_rest_can_be_sent_later(client, brevo):
    brevo.refuse_after = 1
    client.post(START, json=MSG)
    wait_done()
    c = client.get("/api/v1/admin/release-email/status").json()["campaign"]
    assert (c["sent"], c["failed"], c["remaining"]) == (1, 0, 1) and "unrecognised IP" in c["problem"]
    brevo.refuse_after = None
    client.post("/api/v1/admin/release-email/continue")
    wait_done()
    c = client.get("/api/v1/admin/release-email/status").json()["campaign"]
    assert (c["sent"], c["remaining"], c["problem"]) == (2, 0, "")
    assert len({p["to"][0]["email"] for p in brevo.posts}) == len(brevo.posts) == 2  # nobody twice


def test_password_reset_code(client, brevo):
    assert email_service.can_send_email()
    assert email_service.send_password_reset_code("a@example.com", "Ann", "123456")
    assert "123456" in brevo.posts[0]["subject"] and client.sent == []
    brevo.refuse_after = 1  # the service stops working: the code still goes out, from Gmail
    assert email_service.send_password_reset_code("a@example.com", "Ann", "654321")
    assert [m["to"] for m in client.sent] == ["a@example.com"] and "654321" in client.sent[0]["subject"]
    brevo.refuse_after, brevo.status = None, 400
    own_mail._ready["until"] = 0.0
    assert email_service.send_password_reset_code("a@example.com", "Ann", "111111") and len(client.sent) == 2


def test_sign_in_rules_stay_as_they_were(client, brevo):
    assert own_mail.is_ready()
    assert not email_service.is_smtp_configured() and not api_routes.email_verification_required()
    email_service.dispatch_login_security_email("a@example.com", "Ann")
    assert brevo.posts == [] and client.sent == []


def test_the_test_button(client, brevo):
    assert client.post("/api/v1/admin/gmail/test").json()["sentTo"] == "boss@example.com"
    assert brevo.posts[0]["to"] == [{"email": "boss@example.com"}]
    brevo.refuse_after = 0
    r = client.post("/api/v1/admin/customer-email/test", json=MSG)
    assert r.status_code == 409 and "unrecognised IP" in r.json()["detail"]


def test_off_without_settings(client):
    assert own_mail.state() == {"address": "", "ready": False, "problem": ""}


def test_bursts_of_opens_are_not_counted():
    at = lambda s: f"2026-12-25T12:24:{s:09.6f}+00:00"
    real = {"r1": "2026-12-24T23:19:22+00:00", "r2": "2026-12-25T04:22:48+00:00"}
    burst = {f"b{i}": at(49 + i * 0.1) for i in range(52)}
    assert release_mail._without_bursts({**real, **burst}) == real
    few = {f"u{i}": at(i) for i in range(4)}
    assert release_mail._without_bursts(few) == few
    slow = {f"u{i}": at(i * 5) for i in range(8)}
    assert release_mail._without_bursts(slow) == slow
