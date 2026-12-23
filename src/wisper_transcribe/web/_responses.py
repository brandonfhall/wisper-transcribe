"""Shared HTTP response helpers for route handlers."""
from __future__ import annotations

import logging
import re

from fastapi.responses import HTMLResponse, RedirectResponse, Response

log = logging.getLogger(__name__)

# A same-site path: one leading "/", then word characters, hyphens and "/".
# Rejects "//host" and "/\host" (protocol-relative), schemes, query strings,
# CR/LF and anything else that could leave the site or split the header.
_LOCAL_PATH_RE = re.compile(r"/(?![/\\])[\w\-/]*")
_ERROR_CODE_RE = re.compile(r"[a-z0-9_]+")


class EarlyResponse(Exception):
    """Ends a route with ``response``: a missing or invalid object found by a
    shared lookup. The app's handler (``web/app.py``) sends it."""

    def __init__(self, response: Response) -> None:
        super().__init__(f"status {response.status_code}")
        self.response = response


def invalid_input_response(msg: str) -> HTMLResponse:
    return HTMLResponse(content=msg, status_code=400)


def error_redirect(base: str, code: str) -> RedirectResponse:
    """303 to ``base?error=code``.

    ``base`` must be a same-site path and ``code`` a lowercase error code.
    Anything else is a programming error: it is logged and the redirect falls
    back to ``/`` (bad base) or drops the ``error`` parameter (bad code), so a
    request never turns into an open redirect or a 500.
    """
    if not _LOCAL_PATH_RE.fullmatch(base):
        log.warning("error_redirect: refusing non-local base %r", base)
        base = "/"
    if not _ERROR_CODE_RE.fullmatch(code):
        log.warning("error_redirect: refusing malformed error code %r", code)
        return RedirectResponse(url=base, status_code=303)
    return RedirectResponse(url=f"{base}?error={code}", status_code=303)
