"""The ``wisper`` command group and process-wide output setup."""
from __future__ import annotations

import os
import sys
import warnings

import click

# Suppress harmless multiline torchcodec/FFmpeg warnings from pyannote on Windows.
# Set WISPER_DEBUG=1 to disable all warning suppression for debugging.
if not os.environ.get("WISPER_DEBUG"):
    warnings.filterwarnings("ignore", module="pyannote.audio.core.io")


def _ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 for every command.

    Legacy console code pages (cp1252, cp437) can't encode the box-drawing and
    arrow characters written via progress.log(), which would crash a job that
    otherwise succeeded. Streams that can't be reconfigured (e.g. test
    capture objects) are left alone.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


_ensure_utf8_stdio()

from .. import __version__


class _WisperGroup(click.Group):
    """Report database refusals (too-new schema, dev data dir, runtime
    conflict, old SQLite) as a clean error instead of a traceback."""

    def invoke(self, ctx):
        from ..db import DatabaseError
        try:
            return super().invoke(ctx)
        except DatabaseError as exc:
            raise click.ClickException(str(exc)) from exc


@click.group(cls=_WisperGroup)
@click.version_option(__version__, prog_name="wisper")
def main():
    """wisper-transcribe: Podcast transcription with speaker diarization."""
