"""folder_dialog: which dialog each platform opens, and what comes back.

No dialog ever opens here: ``subprocess.run`` is mocked.
"""
from __future__ import annotations

import os
import subprocess
import threading
import types

import pytest

from wisper_transcribe import folder_dialog as fd


def _done(stdout: str = "", code: int = 0):
    return types.SimpleNamespace(stdout=stdout, returncode=code)


@pytest.fixture
def run(monkeypatch):
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        return fake.result

    fake.result = _done()
    monkeypatch.setattr(fd.subprocess, "run", fake)
    fake.calls = calls
    return fake


def _platform(monkeypatch, name, tools=(), display=True):
    monkeypatch.setattr(fd.sys, "platform", name)
    monkeypatch.setattr(fd.shutil, "which", lambda t: f"/usr/bin/{t}" if t in tools else None)
    monkeypatch.delenv("WISPER_NO_FOLDER_DIALOG", raising=False)
    for var in ("DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(var, raising=False)
    if display:
        monkeypatch.setenv("DISPLAY", ":0")


def test_macos_uses_osascript(monkeypatch, run, tmp_path):
    _platform(monkeypatch, "darwin", tools=("osascript",))
    run.result = _done(str(tmp_path) + "/\n")
    assert fd.available()
    assert fd.choose_folder('Pick "it"') == os.path.normpath(str(tmp_path))
    cmd = run.calls[0]
    assert cmd[:2] == ["osascript", "-e"] and 'choose folder with prompt "Pick \\"it\\""' in cmd[2]


def test_linux_prefers_zenity_then_kdialog(monkeypatch, run, tmp_path):
    _platform(monkeypatch, "linux", tools=("zenity", "kdialog"))
    run.result = _done(str(tmp_path))
    assert fd.choose_folder("T") == os.path.normpath(str(tmp_path))
    assert run.calls[-1][:3] == ["zenity", "--file-selection", "--directory"]
    _platform(monkeypatch, "linux", tools=("kdialog",))
    fd.choose_folder("T")
    assert run.calls[-1][:2] == ["kdialog", "--getexistingdirectory"]


def test_linux_without_a_display_offers_no_dialog(monkeypatch):
    _platform(monkeypatch, "linux", tools=("zenity",), display=False)
    assert not fd.available()


def test_windows_runs_tk_in_a_child_process(monkeypatch, run, tmp_path):
    _platform(monkeypatch, "win32")
    monkeypatch.setattr(fd, "_has_tk", lambda: True)
    run.result = _done(str(tmp_path).replace("\\", "/"))
    assert fd.available()
    assert fd.choose_folder("T") == os.path.normpath(str(tmp_path))
    cmd = run.calls[0]
    assert cmd[0] == fd.sys.executable and cmd[1] == "-c" and "askdirectory" in cmd[2]


def test_the_env_switch_turns_it_off(monkeypatch):
    _platform(monkeypatch, "win32")
    monkeypatch.setenv("WISPER_NO_FOLDER_DIALOG", "1")
    assert not fd.available()


@pytest.mark.parametrize("result", [_done("", 0), _done("/x", 1), _done("relative/path", 0)])
def test_cancel_failure_or_odd_output_is_none(monkeypatch, run, result):
    _platform(monkeypatch, "darwin", tools=("osascript",))
    run.result = result
    assert fd.choose_folder("T") is None


def test_a_dialog_that_fails_to_start_or_times_out_is_none(monkeypatch):
    _platform(monkeypatch, "darwin", tools=("osascript",))
    for exc in (OSError("no"), subprocess.TimeoutExpired("osascript", 1)):
        def boom(cmd, exc=exc, **kw):
            raise exc
        monkeypatch.setattr(fd.subprocess, "run", boom)
        assert fd.choose_folder("T") is None
    assert fd._LOCK.acquire(blocking=False)  # released after a failure
    fd._LOCK.release()


def test_one_dialog_at_a_time(monkeypatch):
    _platform(monkeypatch, "darwin", tools=("osascript",))
    started, release = threading.Event(), threading.Event()

    def slow(cmd, **kw):
        started.set()
        release.wait(5)
        return _done("")

    monkeypatch.setattr(fd.subprocess, "run", slow)
    t = threading.Thread(target=fd.choose_folder, args=("T",))
    t.start()
    assert started.wait(5)
    with pytest.raises(fd.DialogBusy):
        fd.choose_folder("T")
    release.set()
    t.join(5)
