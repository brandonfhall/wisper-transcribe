"""Shared HTTP response helpers for route handlers."""
from __future__ import annotations

from urllib.parse import urlparse

from fastapi.responses import HTMLResponse, RedirectResponse


def invalid_input_response(msg: str) -> HTMLResponse:
    return HTMLResponse(content=msg, status_code=400)


def error_redirect(base: str, code: str) -> RedirectResponse:
    """Redirect to the local page ``base`` with ``?error=<code>``.

    ``base`` must be a path on this site. Backslashes are dropped (browsers
    read them as ``/``) and anything that would leave the site — a scheme, a
    host, or a ``//`` prefix — goes to ``/`` instead.
    """
    target = base.replace("\\", "")
    if not urlparse(target).netloc and target.startswith("/") and not target.startswith("//"):
        return RedirectResponse(url=f"{target}?error={code}", status_code=303)
    return RedirectResponse(url=f"/?error={code}", status_code=303)
