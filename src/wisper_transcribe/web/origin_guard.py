"""Refuses requests that another website makes through the user's browser.

The server has no login, and binding to 127.0.0.1 doesn't keep other sites out:
the browser runs on the same computer. Two checks cover it:

- A request that can change something must come from wisper's own pages. The
  browser says so in ``Sec-Fetch-Site`` or, over plain HTTP on a network,
  ``Origin``; a page can't forge either. A client that sends neither (curl, a
  script) isn't a browser and is let through.
- The ``Host`` must be a name an outside site can't own: an IP address,
  ``localhost``, a one-word or local-network name, or one listed in
  ``WISPER_ALLOWED_HOSTS``. Otherwise a site could point its own domain at
  127.0.0.1 (DNS rebinding), count as the same origin, and read every page.
"""
from __future__ import annotations

import ipaddress
import os
import re
from typing import Optional
from urllib.parse import urlsplit

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Suffixes that public DNS never resolves.
_LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa")

_HOST_REFUSED = (
    "This address isn't one wisper answers to. If you reach wisper through your own "
    "domain name, add the name to the WISPER_ALLOWED_HOSTS environment variable.")
_ORIGIN_REFUSED = "Refused: this request came from another website."


def _hostname(netloc: str) -> Optional[str]:
    if not re.fullmatch(r"[\w.\-:\[\]]+", netloc):
        return None  # not a bare host[:port]
    try:
        return (urlsplit(f"//{netloc}").hostname or "").rstrip(".") or None
    except ValueError:
        return None


def _extra_hosts() -> set[str]:
    names = os.environ.get("WISPER_ALLOWED_HOSTS", "").split(",")
    return {n.strip().lower().rstrip(".") for n in names if n.strip()}


def host_allowed(host_header: str) -> bool:
    """True when ``Host`` can't belong to an outside website."""
    name = _hostname(host_header)
    if name is None:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return "." not in name or name.endswith(_LOCAL_SUFFIXES) or name in _extra_hosts()


def same_site_write(headers: dict[str, str]) -> bool:
    """True when a changing request came from wisper's own page, or not from a browser."""
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        # "same-site" is another port on this host, so another program's page.
        return fetch_site in ("same-origin", "none")
    origin = headers.get("origin")
    if origin is None:
        return True
    # A reverse proxy can replace Host and pass the original on. Another site
    # can't send that header: the browser would ask this server first.
    hosts = {headers.get(h, "").lower() for h in ("host", "x-forwarded-host")}
    return _netloc(origin) in hosts - {""}


def _netloc(url: str) -> Optional[str]:
    try:
        return urlsplit(url).netloc.lower() or None
    except ValueError:
        return None


class OriginGuardMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if not host_allowed(headers.get("host", "")):
            refusal = _HOST_REFUSED
        elif scope["method"] not in _SAFE_METHODS and not same_site_write(headers):
            refusal = _ORIGIN_REFUSED
        else:
            await self.app(scope, receive, send)
            return
        await PlainTextResponse(refusal, status_code=403)(scope, receive, send)
