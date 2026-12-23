"""Upload files in the shared temp dir belong to one data dir's server."""
from __future__ import annotations

import tempfile
from pathlib import Path

from wisper_transcribe.web.temp_uploads import temp_prefix


def test_the_prefix_is_stable_and_differs_per_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path / "a"))
    first = temp_prefix("upload")
    assert first == temp_prefix("upload") and first.startswith("wisper_upload_")
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path / "b"))
    assert temp_prefix("upload") != first


def test_the_startup_sweep_leaves_another_servers_uploads(tmp_path, monkeypatch):
    from wisper_transcribe.web.app import _cleanup_orphaned_uploads

    temp = Path(tempfile.gettempdir())
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path / "other"))
    theirs = temp / f"{temp_prefix('upload')}job"
    theirs.mkdir()
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path / "mine"))
    mine = temp / f"{temp_prefix('upload')}job"
    mine.mkdir()
    _cleanup_orphaned_uploads()
    assert theirs.exists() and not mine.exists()
