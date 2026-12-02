"""Ease Sign server tests: the whole signing flow on a throw-away SQLite database and file folder."""
import base64
import hashlib
import os
import struct
import sys
import zlib

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for k in ("MONGODB_URI", "MONGO_URI", "DATABASE_URL", "BUNNY_STORAGE_PASSWORD", "RENDER"):
    os.environ.pop(k, None)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import database  # noqa: E402
import gallery_routes  # noqa: E402
import sign_routes  # noqa: E402

# Only the Ease Sign routes: importing server.py would start its background sync with the live server
app = FastAPI()
app.include_router(sign_routes.router)


def _png() -> str:
    """A small real PNG (2x2 dark pixels) as a data URL."""
    raw = b"".join(b"\x00" + b"\x10\x10\x10\xff" * 8 for _ in range(8))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode()


OWNER = {"email": "owner@example.com"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(gallery_routes, "LOCAL_FILES_DIR", str(tmp_path / "files"))
    app.dependency_overrides[sign_routes.owner_email] = lambda: OWNER["email"]
    yield TestClient(app)
    app.dependency_overrides.clear()
    OWNER["email"] = "owner@example.com"


HTML = '<div class="es-page"><h1>Wedding Photography Agreement</h1><p>Terms.</p><div data-sig="c1"></div><div data-sig="me"></div></div>'
SIGNERS = [{"id": "c1", "name": "John Kato", "role": "Client", "party": "client", "contact": "+256700000001"},
           {"id": "w1", "name": "Mary Witness", "role": "Witness", "party": "witness"},
           {"id": "me", "name": "Rafia Pictures", "role": "Service provider", "party": "owner"}]


def _create(client, **extra):
    body = {"title": "Wedding Photography Agreement", "number": "RAF-2026-001", "html": HTML, "signers": SIGNERS,
            "clientName": "John Kato", "amount": 3500000, "data": {"x": 1}}
    body.update(extra)
    r = client.post("/api/v1/sign/contracts", json=body)
    assert r.status_code == 200, r.text
    return r.json()["contract"]


def _sign(client, token, h, **extra):
    body = {"signature": _png(), "typedName": "John Kato", "consent": True, "hash": h}
    body.update(extra)
    return client.post("/api/v1/sign/public/sign", json=body, headers={"X-Sign-Token": token})


def test_full_flow(client):
    c = _create(client)
    assert c["status"] == "draft" and c["hash"] == hashlib.sha256(HTML.encode()).hexdigest()

    r = client.post(f"/api/v1/sign/contracts/{c['id']}/send")
    assert r.status_code == 200
    links = {l["signerId"]: l["token"] for l in r.json()["links"]}
    assert set(links) == {"c1", "w1"}  # the business signs in the app, not through a link

    # wording is locked once sent
    assert client.put(f"/api/v1/sign/contracts/{c['id']}", json={"html": HTML + "x", "signers": SIGNERS}).status_code == 409

    # client opens: status + notification
    r = client.get("/api/v1/sign/public/contract", headers={"X-Sign-Token": links["c1"]})
    assert r.status_code == 200
    pub = r.json()["contract"]
    assert pub["html"] == HTML and pub["me"]["id"] == "c1" and "contact" not in pub["me"]
    assert client.get("/api/v1/sign/contracts").json()["contracts"][0]["status"] == "opened"

    # consent and matching wording are required
    assert _sign(client, links["c1"], pub["hash"], consent=False).status_code == 400
    assert _sign(client, links["c1"], "0" * 64).status_code == 409
    assert _sign(client, links["c1"], pub["hash"], signature="data:image/png;base64,AAAA").status_code == 400

    assert _sign(client, links["c1"], pub["hash"]).status_code == 200
    assert _sign(client, links["c1"], pub["hash"]).status_code == 409  # once only
    # witness still to sign -> not yet the business's turn
    assert client.post(f"/api/v1/sign/contracts/{c['id']}/countersign", json={"signature": _png(), "hash": c["hash"], "consent": True}).status_code == 409
    assert _sign(client, links["w1"], pub["hash"], typedName="Mary Witness").status_code == 200

    ev = client.get("/api/v1/sign/events").json()
    kinds = [e["kind"] for e in ev["events"]]
    assert "signed" in kinds and "opened" in kinds and ev["unread"] >= 3

    detail = client.get(f"/api/v1/sign/contracts/{c['id']}").json()["contract"]
    assert detail["status"] == "client_signed"
    assert [a["kind"] for a in detail["audit"]][:3] == ["created", "sent", "opened"]

    # final PDF only after the business countersigns
    assert client.post(f"/api/v1/sign/contracts/{c['id']}/final", content=b"%PDF-1.4 test").status_code == 409
    r = client.post(f"/api/v1/sign/contracts/{c['id']}/countersign", json={"signature": _png(), "hash": c["hash"], "consent": True, "name": "Peter"})
    assert r.status_code == 200 and r.json()["contract"]["status"] == "countersigned"

    assert client.post(f"/api/v1/sign/contracts/{c['id']}/final", content=b"not a pdf").status_code == 400
    pdf = b"%PDF-1.4 signed contract bytes"
    r = client.post(f"/api/v1/sign/contracts/{c['id']}/final", content=pdf)
    assert r.status_code == 200
    done = r.json()["contract"]
    assert done["status"] == "completed" and done["final"]["hash"] == hashlib.sha256(pdf).hexdigest()
    assert client.post(f"/api/v1/sign/contracts/{c['id']}/final", content=pdf).status_code == 409  # can't be replaced

    # both sides download the identical file
    mine = client.get(f"/api/v1/sign/contracts/{c['id']}/final")
    theirs = client.get("/api/v1/sign/public/final", headers={"X-Sign-Token": links["c1"]})
    assert mine.status_code == theirs.status_code == 200 and mine.content == theirs.content == pdf


def test_isolation_and_links(client):
    c = _create(client)
    links = {l["signerId"]: l["token"] for l in client.post(f"/api/v1/sign/contracts/{c['id']}/send").json()["links"]}

    OWNER["email"] = "someone-else@example.com"
    assert client.get(f"/api/v1/sign/contracts/{c['id']}").status_code == 404
    assert client.get("/api/v1/sign/contracts").json()["contracts"] == []
    assert client.post(f"/api/v1/sign/contracts/{c['id']}/cancel").status_code == 404
    OWNER["email"] = "owner@example.com"

    assert client.get("/api/v1/sign/public/contract", headers={"X-Sign-Token": "x" * 43}).status_code == 404
    assert client.get("/api/v1/sign/public/contract").status_code == 404

    # re-issuing replaces the old link
    new = {l["signerId"]: l["token"] for l in client.post(f"/api/v1/sign/contracts/{c['id']}/send").json()["links"]}
    assert client.get("/api/v1/sign/public/contract", headers={"X-Sign-Token": links["c1"]}).status_code == 404
    assert client.get("/api/v1/sign/public/contract", headers={"X-Sign-Token": new["c1"]}).status_code == 200

    # cancelling revokes the links
    assert client.post(f"/api/v1/sign/contracts/{c['id']}/cancel").status_code == 200
    assert client.get("/api/v1/sign/public/contract", headers={"X-Sign-Token": new["c1"]}).status_code == 404


def test_rejects_unsafe_html_and_bad_signers(client):
    for bad in ('<script>alert(1)</script>', '<img src=x onerror="alert(1)">', '<a href="javascript:x">a</a>', '<iframe src=x>'):
        r = client.post("/api/v1/sign/contracts", json={"title": "t", "html": bad, "signers": SIGNERS})
        assert r.status_code == 400, bad
    r = client.post("/api/v1/sign/contracts", json={"title": "t", "html": HTML, "signers": [SIGNERS[0]]})
    assert r.status_code == 400  # needs the business's own signature place
    r = client.post("/api/v1/sign/contracts", json={"title": "t", "html": HTML, "signers": [SIGNERS[2]]})
    assert r.status_code == 400  # needs someone to sign


def test_drafts_edit_versions_and_expiry(client):
    c = _create(client)
    r = client.put(f"/api/v1/sign/contracts/{c['id']}", json={"title": "Edited", "html": HTML + "<p>more</p>", "signers": SIGNERS})
    assert r.status_code == 200 and r.json()["contract"]["version"] == 2
    detail = client.get(f"/api/v1/sign/contracts/{c['id']}").json()["contract"]
    assert [v["version"] for v in detail["versions"]] == [1, 2]

    links = {l["signerId"]: l["token"] for l in client.post(f"/api/v1/sign/contracts/{c['id']}/send").json()["links"]}
    doc = gallery_routes._get(sign_routes.CONTRACTS, c["id"])
    doc["expires_at"] = "2000-01-01T00:00:00+00:00"
    gallery_routes._put(sign_routes.CONTRACTS, doc)
    link = gallery_routes._get(sign_routes.LINKS, hashlib.sha256(links["c1"].encode()).hexdigest())
    link["expires_at"] = "2000-01-01T00:00:00+00:00"
    gallery_routes._put(sign_routes.LINKS, link)
    assert client.get("/api/v1/sign/contracts").json()["contracts"][0]["status"] == "expired"
    assert client.get("/api/v1/sign/public/contract", headers={"X-Sign-Token": links["c1"]}).status_code == 410
    # re-sending an expired contract extends it with fresh links
    new = {l["signerId"]: l["token"] for l in client.post(f"/api/v1/sign/contracts/{c['id']}/send").json()["links"]}
    assert client.get("/api/v1/sign/public/contract", headers={"X-Sign-Token": new["c1"]}).status_code == 200

    d2 = _create(client)
    assert client.delete(f"/api/v1/sign/contracts/{d2['id']}").status_code == 200
    assert client.delete(f"/api/v1/sign/contracts/{c['id']}").status_code == 409  # sent: cancel instead
