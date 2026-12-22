"""``wisper storage``."""
from __future__ import annotations

import click

from .. import config as _config
from ._root import main


# ---------------------------------------------------------------------------
# wisper storage
# ---------------------------------------------------------------------------

def _fmt_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


@main.group("storage")
def storage_group():
    """Reclaim disk space used by older transcripts and recordings."""


def _echo_attention(attention) -> None:
    # Misplaced sessions, legacy journals, and blocked campaign folders are
    # listed above as organize actions or blocked lines; count only these.
    if attention is None:
        return
    count = (len(attention.missing_transcripts) + len(attention.missing_files)
             + len(attention.unclaimed))
    if not count:
        return
    click.echo("")
    click.echo(f"Needs attention ({count}):")
    for m in attention.missing_transcripts:
        where = f" [{m.campaign}]" if m.campaign else ""
        click.echo(f"  missing transcript: {m.stem}{where}")
    for row in attention.missing_files:
        click.echo(f"  missing file: {row.path}")
    for path in attention.unclaimed:
        click.echo(f"  no transcript: {path}")


@storage_group.command("trim")
@click.option("--apply", "apply_", is_flag=True, default=False,
              help="Do it. Without this flag nothing is changed.")
@click.option("--device", default="auto", show_default=True, type=click.Choice(_config.DEVICES),
              help="Compute device for extracting missing speaker voices")
def storage_trim(apply_: bool, device: str):
    """Move sessions into their campaign folders, then shrink stored audio.

    Moves every misplaced session's files into its campaign's folder and moves
    legacy journals out of the data dir, extracts any speaker voices a
    transcript lacks, converts each transcript's audio to a 16 kHz mono FLAC,
    converts each recording's combined.wav to combined.flac, deletes orphaned
    recording hand-off copies, and removes the segment and per-user audio a
    recording's combined track makes redundant. Only files wisper tracks are
    touched.

    Dry run by default. With --apply the web server must be stopped.
    """
    from .. import campaign_folders, db, storage_trim as trim

    campaign_folders.finish_pending_renames()  # before scanning the folders

    if apply_:
        lock = db.ServerLock()
        try:
            lock.acquire()
        except db.ServerLockHeld:
            raise click.ClickException("Stop the wisper server first, then run this again.")
        try:
            trim.check_runtime()
            with db.Heartbeat():
                current = trim.plan()
                _echo_plan(current)
                if not current.actions:
                    return
                report = trim.apply(current, device=device, progress=lambda m: click.echo(f"  {m}"))
        finally:
            lock.release()
        click.echo("")
        click.echo(
            f"Moved {len(report.organized)} into campaign folders; "
            f"converted {len(report.converted)} audio and "
            f"{len(report.converted_recordings)} recording(s), deleted "
            f"{len(report.dropped)} copy(ies) and "
            f"{len(report.orphans)} orphan(s), trimmed {len(report.trimmed)} recording(s); "
            + (f"freed {_fmt_bytes(report.freed_bytes)}." if report.freed_bytes >= 0
               else f"used {_fmt_bytes(-report.freed_bytes)} more."))
        for line in report.errors:
            click.echo(f"  ! {line}")
        _echo_attention(report.attention)
        if report.errors:
            raise SystemExit(1)
        return

    trim.check_runtime()
    current = trim.plan()
    _echo_plan(current)
    if current.actions:
        click.echo("")
        click.echo("Dry run: nothing was changed. Run again with --apply to do this.")


def _move_count(moves) -> str:
    """``"3 sessions and 1 journal"``; journals are organize actions too."""
    journals = sum(1 for a in moves if a.note == "journal")
    sessions = len(moves) - journals
    parts = [f"{n} {word}{'s' if n != 1 else ''}"
             for n, word in ((sessions, "session"), (journals, "journal")) if n]
    return " and ".join(parts)


def _echo_plan(current) -> None:
    from ..storage_trim import KIND_LABELS, ORGANIZE

    if not current.actions and not current.blocked:
        click.echo("Nothing to trim.")
    for a in current.actions:
        note = f"  {a.note}" if a.note and a.kind == ORGANIZE else ""
        click.echo(f"{KIND_LABELS[a.kind]:<16} {_fmt_bytes(a.size):>10}  {a.path}{note}")
    for name, sessions, why in current.blocked:
        noun = "session" if sessions == 1 else "sessions"
        click.echo(f"{name}: {sessions} {noun} can't be organized ({why}; "
                   "see Needs attention)")
    if current.actions:
        if current.move_bytes:
            click.echo(f"Move {_move_count(current.moves)} into their campaign "
                       f"folders ({_fmt_bytes(current.move_bytes)}, nothing deleted)")
        if current.total_bytes:
            click.echo(f"{'Deletions free':<16} {_fmt_bytes(current.total_bytes):>10}")
        if current.convert_bytes:
            click.echo(f"{'Converted':<16} {_fmt_bytes(current.convert_bytes):>10}  "
                       "replaced by 16 kHz mono FLAC, about 90 MB per hour of audio; "
                       "a compressed audio file can grow")
        if current.convert_recording_bytes:
            click.echo(f"{'Recordings':<16} {_fmt_bytes(current.convert_recording_bytes):>10}  "
                       "combined.wav → combined.flac (lossless, about half the size)")
    _echo_attention(current.attention)
