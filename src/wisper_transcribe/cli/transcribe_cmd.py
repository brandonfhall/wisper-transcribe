"""``wisper transcribe``."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import click

from .. import config as _config
from ._root import main


@main.command()
@click.argument("path", type=click.Path(exists=True, path_type=Path))
@click.option("-o", "--output", "output_dir", type=click.Path(path_type=Path), default=None, help="Output directory (default: same as input)")
@click.option("-m", "--model", "model_size", default=None, type=click.Choice(_config.MODEL_SIZES), help="Whisper model size (default: from config)")
@click.option("-l", "--language", default=None, help="Language code (e.g. en, fr) or 'auto' for auto-detect (default: from config)")
@click.option("--device", default="auto", show_default=True, type=click.Choice(_config.DEVICES), help="Compute device")
@click.option("--overwrite", is_flag=True, default=False, help="Overwrite existing output files")
@click.option("--timestamps/--no-timestamps", default=None, help="Include timestamps in output (default: from config)")
@click.option("-n", "--num-speakers", default=None, type=int, help="Expected number of speakers (improves diarization)")
@click.option("--min-speakers", default=None, type=int, help="Minimum number of speakers")
@click.option("--max-speakers", default=None, type=int, help="Maximum number of speakers")
@click.option("--no-diarize", is_flag=True, default=False, help="Skip speaker diarization")
@click.option("--enroll-speakers", is_flag=True, default=False, help="Interactively name and enroll detected speakers")
@click.option("--play-audio", is_flag=True, default=False, help="Play each speaker's audio excerpt during enrollment")
@click.option("--compute-type", default="auto", show_default=True,
              type=click.Choice(_config.COMPUTE_TYPES),
              help="CTranslate2 quantization (auto=float16 on CUDA, int8 on CPU)")
@click.option("--vad/--no-vad", default=None,
              help="Voice activity detection to skip silence (default: on, from config)")
@click.option("--forced-align/--no-forced-align", "forced_align", default=None,
              help="Re-time words against the audio before speaker assignment "
                   "(default: from config; auto = on when diarizing on a GPU)")
@click.option("--vocab-file", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None,
              help="Text file of custom words/names (one per line) to boost transcription accuracy")
@click.option("--initial-prompt", default=None,
              help="Text prepended as context to guide transcription style and vocabulary")
@click.option("--workers", default=1, type=click.IntRange(min=1),
              help="Parallel workers for folder processing (CPU-only; clamped to 1 on GPU)")
@click.option("--verbose", is_flag=True, default=False, help="Show detailed progress")
@click.option("--debug", is_flag=True, default=False,
              help="Write full debug log to ./logs/wisper_<timestamp>.log")
@click.option("--campaign", default=None,
              help="Campaign slug: write into its folder and use its roster")
@click.option("--keep-both", "keep_both", is_flag=True, default=False,
              help="A name already in the campaign: save this run as a new copy")
def transcribe(
    path: Path,
    output_dir: Optional[Path],
    model_size: Optional[str],
    language: Optional[str],
    device: str,
    overwrite: bool,
    timestamps: Optional[bool],
    num_speakers: Optional[int],
    min_speakers: Optional[int],
    max_speakers: Optional[int],
    no_diarize: bool,
    enroll_speakers: bool,
    play_audio: bool,
    compute_type: str,
    vad: Optional[bool],
    forced_align: Optional[bool],
    vocab_file: Optional[Path],
    initial_prompt: Optional[str],
    workers: int,
    verbose: bool,
    debug: bool,
    campaign: Optional[str],
    keep_both: bool,
):
    """Transcribe an audio file (or folder of files) to markdown.

    ``--model``/``--language``/``--timestamps`` default to None ("use config").
    ``--language auto`` is forwarded as the literal ``"auto"`` to request
    auto-detection.
    """
    if debug or verbose:
        from ..debug_log import setup_logging
        log_path = setup_logging(debug=debug, verbose=verbose)
        if log_path:
            click.echo(f"  Debug log: {log_path}")

    from ..pipeline import process_file, process_folder

    hotwords: Optional[list[str]] = None
    if vocab_file is not None:
        lines = Path(vocab_file).read_text(encoding="utf-8").splitlines()
        hotwords = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]

    extra: dict = {}
    if campaign:
        extra.update(_campaign_output_args(campaign, output_dir, path, keep_both, overwrite))
    out_dir = extra.pop("output_dir", output_dir)
    out_overwrite = extra.pop("overwrite", overwrite)

    kwargs = dict(
        output_dir=out_dir,
        model_size=model_size,
        device=device,
        language=language,
        include_timestamps=timestamps,
        overwrite=out_overwrite,
        no_diarize=no_diarize,
        num_speakers=num_speakers,
        min_speakers=min_speakers,
        max_speakers=max_speakers,
        enroll_speakers=enroll_speakers,
        play_audio=play_audio,
        compute_type=compute_type,
        vad_filter=vad,
        initial_prompt=initial_prompt,
        hotwords=hotwords,
        campaign=campaign,
        forced_alignment=None if forced_align is None else str(forced_align).lower(),
        **extra,
    )

    if path.is_dir():
        click.echo(f"Processing folder: {path}")
        successes, skipped, errors = process_folder(path, verbose=verbose, workers=workers, **kwargs)
        click.echo(f"\nDone. {len(successes)} transcribed, {len(skipped)} skipped, {len(errors)} errors.")
        for err in errors:
            click.echo(f"  ERROR: {err}", err=True)
    else:
        try:
            out = process_file(path, **kwargs)
            click.echo(f"Done: {out}")
        except Exception as e:
            raise click.ClickException(str(e))


def _keep_both_suffix() -> str:
    """The timestamp a CLI ``--keep-both`` copy is named after.

    The run's local start time, e.g. ``2026-10-05 0142``. No colon, which
    Windows forbids; colons separate a time on Windows drives.
    """
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H%M")


def _campaign_output_args(campaign: str, output_dir: Optional[Path], path: Path,
                          keep_both: bool, overwrite: bool) -> dict:
    """Resolve a CLI run's output into a campaign folder, and name clashes.

    ``--campaign`` writes into the campaign's folder when no ``-o`` names
    somewhere else; a name already in the campaign is refused unless
    ``--keep-both`` or ``--overwrite`` is given. Returns the extra kwargs
    (``output_dir``, ``output_stem``, ``overwrite``); an unknown slug or a
    taken folder is a ``ClickException``.
    """
    from .. import campaign_folders, campaign_paths, db
    from ..config import get_output_root
    from ..transcript_locations import _stem_row
    from ..atomic_files import nfc
    from ..transcript_store import next_free_stem

    root = get_output_root()
    with db.connection() as conn:
        row = conn.execute("SELECT id FROM campaigns WHERE slug = ?", (campaign,)).fetchone()
    if row is None:
        raise click.ClickException(f"No campaign with slug {campaign!r}. Run `wisper campaigns list`.")
    campaign_id = row[0]

    if output_dir is not None:
        try:
            same = Path(os.path.realpath(output_dir)) == Path(os.path.realpath(root))
        except OSError:
            same = False
        if not same:
            return {}  # -o elsewhere: roster-only, unchanged

    try:
        out = campaign_folders.ensure_folder(campaign_id)
    except campaign_paths.FolderTakenError as exc:
        raise click.ClickException(
            f"The campaign's folder name is taken by another folder: {exc}."
        ) from None
    except FileNotFoundError:
        raise click.ClickException("The transcripts folder isn't available.")

    source = path if path.is_file() else None
    stem = nfc(source.stem) if source is not None else None
    result: dict = {"output_dir": out}
    if stem is None:
        # A folder run names each member after its input file; process_file
        # skips (or overwrites) an existing output there.
        return result

    with db.connection() as conn:
        same = _stem_row(conn, campaign_id, stem)
    taken = same is not None
    md = out / f"{stem}.md"
    flac = out / f"{stem}.flac"
    if not (taken or md.is_file() or flac.is_file()):
        return result
    if keep_both:
        suffix = _keep_both_suffix()
        room = max(1, 100 - len(suffix) - 3)
        named = f"{stem[:room].rstrip()} ({suffix})"
        result["output_stem"] = next_free_stem(out, named, campaign_id)
        return result
    if overwrite:
        from ..transcript_locations import locate
        loc = locate(same[0]) if taken else None
        if loc is not None:
            # Reuse the row: write where its .md is (a misplaced session's is
            # still in the root), under its current name.
            result["output_dir"] = loc.dir
            result["output_stem"] = loc.stem
        else:
            result["output_stem"] = stem  # an unregistered file of that name
        return result
    raise click.ClickException(
        f"{stem!r} is already in the campaign. Pass --keep-both to save a new "
        "copy, or --overwrite to replace it."
    )


def _audio_extensions():
    from ..audio_utils import SUPPORTED_EXTENSIONS
    return SUPPORTED_EXTENSIONS
