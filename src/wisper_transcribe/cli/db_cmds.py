"""``wisper db``."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import click

from ._root import main


# ---------------------------------------------------------------------------
# wisper db
# ---------------------------------------------------------------------------

@main.group("db")
def db_group():
    """Inspect, back up, dump, or reindex the wisper database."""


@db_group.command("status")
def db_status():
    """Show schema version, integrity checks, and runtime leases.

    Read-only: never migrates, so it also works on a database that startup
    refuses.
    """
    from .. import db

    st = db.status()
    click.echo(f"Database       : {st.path}")
    click.echo(f"SQLite         : {st.sqlite_version}")
    if st.capability_error:
        click.echo(f"  ! {st.capability_error}")
    if not st.exists:
        click.echo("Not created yet (it is created on first use).")
        return
    click.echo(f"Size           : {st.size_bytes / 1024:.1f} KB")
    click.echo(f"Schema version : {st.version} (this build: {st.latest})")
    if st.version > st.latest:
        click.echo("  ! Newer than this build; upgrade wisper before using it.")
    elif st.version < st.latest:
        click.echo("  Migrations pending; they run on next start.")
    integrity_ok = st.integrity == ["ok"]
    click.echo(f"Integrity      : {'ok' if integrity_ok else 'FAILED'}")
    for line in ([] if integrity_ok else st.integrity[:20]):
        click.echo(f"  {line}")
    click.echo(f"Foreign keys   : {'ok' if st.fk_violations == 0 else f'{st.fk_violations} violation(s)'}")
    if st.schema_drift:
        click.echo(
            "  ! Schema differs from what this build creates at this version. "
            "The database was probably created by an unmerged development build."
        )
    if not st.frozen:
        click.echo("Build          : unmerged development build (schema not frozen)")
    for m in st.migrations:
        backup = ""
        if m["backup_dir"]:
            backup = f", backup {m['backup_dir']}"
            if not (st.path.parent / m["backup_dir"]).exists():
                backup += " (pruned)"
        click.echo(f"  v{m['version']} applied {m['applied_at']}{backup}")
    if st.leases:
        click.echo("Runtime leases :")
        for lease in st.leases:
            vm = " (Docker Desktop VM)" if lease["crosses_vm"] else ""
            state = "active" if lease["age_s"] < db.LEASE_TTL_S else "expired"
            click.echo(
                f"  {lease['runtime']:<9} {lease['holder']}{vm} "
                f"— heartbeat {lease['heartbeat_at']} ({state})"
            )


@db_group.command("backup")
@click.argument("dest", required=False, type=click.Path(dir_okay=False, path_type=Path))
def db_backup(dest: Optional[Path]):
    """Copy the database to DEST (default: <data dir>/backups/wisper-<time>.db).

    Uses SQLite's backup API, so it is consistent even while the server runs.
    """
    from .. import db

    out = db.backup(dest=dest)
    click.echo(f"Backed up to {out}")


@db_group.command("reindex")
def db_reindex():
    """Drop and rebuild the full-text search index from the transcript files.

    The index is derived from the files, so this never loses data. The
    running server's index is rebuilt too (it shares the database).
    """
    from .. import search_index
    from ..transcript_reconcile import reconcile

    reconcile()

    def report(done: int, todo: int) -> None:
        if done == todo or done % 25 == 0:
            click.echo(f"  {done}/{todo}", err=True)

    n = search_index.rebuild(report=report)
    click.echo(f"Indexed {n} transcript(s).")


@db_group.command("dump")
@click.option("-o", "--output", "output", type=click.Path(dir_okay=False, path_type=Path),
              default=None, help="Write to a file instead of stdout")
def db_dump(output: Optional[Path]):
    """Print the whole database as SQL text."""
    from .. import db

    lines = db.dump()
    if output is None:
        for line in lines:
            click.echo(line)
        return
    # Write beside the target and swap it in only once the dump finished, so
    # a failed dump (no database, a read error) never truncates an old file.

    partial = output.with_name(output.name + ".partial")
    try:
        with open(partial, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")
        os.replace(partial, output)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    click.echo(f"Wrote {output}")
