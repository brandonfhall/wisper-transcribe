"""Read what a rendered page passes to its script in ``static/pages/``."""
from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path

WEB_DIR = Path(__file__).parent.parent / "src" / "wisper_transcribe"
PAGES_DIR = WEB_DIR / "static" / "pages"
TEMPLATES_DIR = WEB_DIR / "web" / "templates"


class _Scripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.found.append(dict(attrs))


def script_dataset(html: str, name: str) -> dict[str, str]:
    """``document.currentScript.dataset`` for the page's one ``pages/<name>`` tag."""
    parser = _Scripts()
    parser.feed(html)
    (attrs,) = [a for a in parser.found
                if (a.get("src") or "").startswith(f"/static/pages/{name}?")]
    out = {}
    for key, value in attrs.items():
        if key.startswith("data-"):
            first, *rest = key[5:].split("-")
            out[first + "".join(w.capitalize() for w in rest)] = value or ""
    return out
