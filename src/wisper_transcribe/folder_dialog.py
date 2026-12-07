"""The operating system's own "choose a folder" dialog, opened by the server.

A browser never tells a page the full path of a folder the user picks, so the
web UI's **Browse…** asks the server to open the dialog on its own screen. It
is offered only when the browser runs on the same machine (the web route
checks the client is loopback) and that machine can show a window
(:func:`available`).

Every dialog runs in a child process, so no GUI toolkit runs on a server
thread (Tk and AppKit both expect the main thread):

- macOS: ``osascript`` ``choose folder``;
- Linux: ``zenity`` or ``kdialog``, else Tk; needs a display;
- Windows (and the Linux fallback): a short Tk script under this Python.

One dialog at a time: a second request gets :class:`DialogBusy`.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from typing import Optional

log = logging.getLogger(__name__)

#: How long a dialog may stay open before the request gives up.
TIMEOUT_S = 600

_LOCK = threading.Lock()

# Run as `python -c _TK_SCRIPT <title>`: prints the chosen folder, or nothing.
_TK_SCRIPT = (
    "import sys, tkinter\n"
    "from tkinter import filedialog\n"
    "root = tkinter.Tk()\n"
    "root.withdraw()\n"
    "root.attributes('-topmost', True)\n"
    "root.update()\n"
    "path = filedialog.askdirectory(parent=root, title=sys.argv[1], mustexist=True)\n"
    "sys.stdout.write(path or '')\n"
)


class DialogBusy(RuntimeError):
    """A folder dialog is already open."""


def _has_tk() -> bool:
    try:
        import tkinter  # noqa: F401
    except ImportError:
        return False
    return True


def _has_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def available() -> bool:
    """Whether this machine can show a folder dialog."""
    if os.environ.get("WISPER_NO_FOLDER_DIALOG"):
        return False
    if sys.platform == "darwin":
        return shutil.which("osascript") is not None
    if sys.platform == "win32":
        return _has_tk()
    if not _has_display():
        return False
    return bool(shutil.which("zenity") or shutil.which("kdialog") or _has_tk())


def _command(title: str) -> list[str]:
    if sys.platform == "darwin":
        prompt = title.replace("\\", "\\\\").replace('"', '\\"')
        return ["osascript", "-e", f'POSIX path of (choose folder with prompt "{prompt}")']
    if sys.platform != "win32":
        if shutil.which("zenity"):
            return ["zenity", "--file-selection", "--directory", f"--title={title}"]
        if shutil.which("kdialog"):
            return ["kdialog", "--getexistingdirectory", os.path.expanduser("~"),
                    "--title", title]
    return [sys.executable, "-c", _TK_SCRIPT, title]


def choose_folder(title: str = "Choose a folder") -> Optional[str]:
    """Open the dialog and wait. The chosen folder's absolute path, or None
    when the user cancels, the dialog fails, or it times out. Raises
    :class:`DialogBusy` while another dialog is open."""
    if not _LOCK.acquire(blocking=False):
        raise DialogBusy()
    try:
        try:
            done = subprocess.run(_command(title), capture_output=True, text=True,
                                  timeout=TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired):
            log.warning("The folder dialog failed", exc_info=True)
            return None
        path = (done.stdout or "").strip()
        if done.returncode != 0 or not path:
            return None  # cancelled (osascript, zenity, and kdialog exit 1)
        path = os.path.normpath(path)
        return path if os.path.isabs(path) else None
    finally:
        _LOCK.release()


__all__ = ["DialogBusy", "TIMEOUT_S", "available", "choose_folder"]
