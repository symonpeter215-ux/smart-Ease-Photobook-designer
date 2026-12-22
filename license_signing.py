"""
Signed licences: proof that a licence answer really came from this server.

The apps keep the last licence answer in a file so they work offline. Without a signature anyone could
edit that file (or run a pretend server) and unlock an app for free. Each active licence therefore
carries "signed": the facts (account, app, computer, plan, end date) plus an Ed25519 signature that only
the private key can make. The apps hold the public key and check it (license_check.py in each app).

LICENSE_SIGNING_KEY (Render environment): base64 of the 32-byte private key. Without it nothing is
signed and everything works as before. Never change it once apps with its public key are released:
those apps would refuse every licence.
"""

import base64
import json
import os
import time
from typing import Any, Dict, Optional

_cache: Dict[str, Any] = {}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _private_key():
    raw = "".join((os.environ.get("LICENSE_SIGNING_KEY") or "").split())
    if not raw:
        return None
    if _cache.get("raw") != raw:
        key = None
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(raw, validate=True))
        except Exception as e:
            print(f"[Licence] LICENSE_SIGNING_KEY can't be used: {type(e).__name__}")  # never print the key
        _cache.update(raw=raw, key=key)
    return _cache["key"]


def public_key() -> Optional[str]:
    """The public half (safe to show), or None when signing is off."""
    key = _private_key()
    if key is None:
        return None
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")


def with_signature(lic: Dict[str, Any], user: Dict[str, Any], product: str, device: Optional[str]) -> Dict[str, Any]:
    """The licence answer plus its "signed" proof. Only active licences need one.
    Signing trouble never stops a customer's answer."""
    if not lic.get("active"):
        return lic
    try:
        key = _private_key()
        if key is None:
            return lic
        facts = {
            "v": 1,
            "email": (user.get("email") or "").strip().lower(),
            "product": product,
            "device": " ".join(str(device or "").split()).lower(),
            "packageId": lic.get("packageId"),
            "packageName": lic.get("packageName"),
            "status": lic.get("status"),
            "lifetime": bool(lic.get("lifetime")),
            "expiryDate": lic.get("expiryDate"),
            "issued": int(time.time()),
        }
        body = _b64(json.dumps(facts, separators=(",", ":"), default=str).encode("utf-8"))
        return {**lic, "signed": body + "." + _b64(key.sign(body.encode("ascii")))}
    except Exception as e:
        print(f"[Licence] signing failed: {type(e).__name__}")
        return lic
