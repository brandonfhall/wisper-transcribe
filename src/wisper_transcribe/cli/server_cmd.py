"""``wisper server``."""
from __future__ import annotations

import os

import click

from ._root import main


@main.command()
# Default to loopback: the web UI has no auth or CSRF protection. Use
# --host 0.0.0.0 only on trusted networks (Docker passes it explicitly).
@click.option("--host", default="127.0.0.1", show_default=True,
              help="Bind host (use 0.0.0.0 to expose on the network — no auth, trusted networks only)")
@click.option("--port", default=8080, show_default=True, type=int, help="Bind port")
@click.option("--reload", is_flag=True, default=False, help="Auto-reload on code change (dev mode)")
@click.option("--debug", is_flag=True, default=False,
              help="Write full debug log to ./logs/wisper_<timestamp>.log")
def server(host: str, port: int, reload: bool, debug: bool) -> None:
    """Start the wisper web UI server.

    Opens a browser-based interface for transcription, speaker management,
    and configuration.  Visit http://localhost:8080 after starting.

    All web assets are served locally — no internet connection required at
    runtime once the package is installed.
    """
    if debug:
        from ..debug_log import setup_logging
        log_path = setup_logging(debug=True)
        if log_path:
            click.echo(f"  Debug log: {log_path}")

    try:
        import uvicorn
    except ImportError:
        raise click.ClickException(
            "uvicorn is required to run the web server.  "
            "Install with: pip install 'wisper-transcribe[web]' or pip install uvicorn"
        )
    # The lock is taken here, in the parent, before the first connect(): a
    # --reload worker can release a dead process's lock late on Windows, and
    # a trim in progress must stop the server before it migrates anything.
    from .. import db
    lock = db.ServerLock()
    try:
        lock.acquire()
    except db.ServerLockHeld:
        raise click.ClickException(
            "wisper storage trim is running; try again when it finishes"
        )
    try:
        # Fail before serving if the database can't be used (the lifespan checks
        # again for `uvicorn` launched directly and --reload subprocesses).
        # This connect migrates, so the lifespan sees no upgrade: report it here.
        before = db.schema_version()
        db.connect().close()
        if 0 < before < db.LATEST_VERSION:
            from ..web.app import _report_upgrade
            _report_upgrade(before)

        # Publish bind address so app.py can write server.json for CLI discovery.
        os.environ["WISPER_BIND"] = f"{host}:{port}"

        click.echo(f"Starting wisper web UI on http://{host}:{port}")
        click.echo("Press Ctrl+C to stop.")
        uvicorn.run(
            "wisper_transcribe.web.app:app",
            host=host,
            port=port,
            reload=reload,
            access_log=False,
            # One Ctrl+C closes the SSE streams that would otherwise hold
            # graceful shutdown open, so the process exits promptly.
            timeout_graceful_shutdown=3,
        )
    finally:
        lock.release()
