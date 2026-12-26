"""Which country the current request comes from.

Cloudflare (in front of Render) adds the header CF-IPCountry: two letters, e.g. UG. Nothing is looked up
elsewhere and no address is stored. Unknown (XX), Tor (T1) and a missing header give None.
"""
import re
from contextvars import ContextVar
from typing import Optional

_country: ContextVar[Optional[str]] = ContextVar("visitor_country", default=None)


def current_country() -> Optional[str]:
    return _country.get()


def clean(value: str) -> Optional[str]:
    code = (value or "").strip().upper()
    return code if re.fullmatch(r"[A-Z]{2}", code) and code != "XX" else None


class CountryMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        raw = next((v for k, v in scope.get("headers") or [] if k == b"cf-ipcountry"), b"")
        token = _country.set(clean(raw.decode("latin-1")))
        try:
            await self.app(scope, receive, send)
        finally:
            _country.reset(token)
