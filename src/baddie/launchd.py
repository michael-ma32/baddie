"""Runs BADDIE on a schedule with launchd, the Mac's built-in scheduler.

The job is a small settings file (a plist) in ~/Library/LaunchAgents, loaded with launchctl. It runs only while
you are logged in. launchd runs a time missed during sleep as soon as the Mac wakes, and RunAtLoad runs BADDIE
when you log in, which catches up a time missed while the Mac was shut down.
"""

import os
import plistlib
import re
import subprocess
from datetime import datetime
from pathlib import Path

LABEL = "com.baddie.auto"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=30, check=False)


def domain() -> str:
    """The logged-in user's launchd domain, where jobs that need your session run."""
    return f"gui/{os.getuid()}"


def notify(title: str, body: str) -> None:
    """Shows a Mac notification. The text goes in as arguments, so quotes in it cannot break the script."""
    subprocess.run(
        ["osascript", "-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
         "-e", "end run", title, body],
        capture_output=True, timeout=30, check=False,
    )


def python_path(root: Path) -> Path:
    return root / ".venv" / "bin" / "python"


def plist(root: Path, run_times: tuple[str, ...]) -> bytes:
    times = [datetime.strptime(at, "%I:%M%p") for at in run_times]
    log = str(root / "private" / "logs" / "launchd.log")  # Only errors from before BADDIE's own log opens.
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [str(python_path(root)), "-m", "baddie", "auto", "--scheduled"],
        "WorkingDirectory": str(root),
        "StartCalendarInterval": [{"Hour": t.hour, "Minute": t.minute} for t in times],
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": log,
        "StandardErrorPath": log,
    })


def install(root: Path, run_times: tuple[str, ...]) -> str | None:
    """Writes and loads the job, replacing any old one. Returns why it failed, or None."""
    if not python_path(root).exists():
        return ".venv/bin/python is missing. Run: uv sync"
    (root / "private" / "logs").mkdir(parents=True, exist_ok=True)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    launchctl("bootout", f"{domain()}/{LABEL}")  # Fails harmlessly when nothing was loaded.
    PLIST_PATH.write_bytes(plist(root, run_times))
    result = launchctl("bootstrap", domain(), str(PLIST_PATH))
    return (result.stderr or result.stdout).strip() if result.returncode else None


def remove() -> bool:
    """Unloads and deletes the job. Returns False when there was none."""
    if not PLIST_PATH.exists():
        return False
    launchctl("bootout", f"{domain()}/{LABEL}")
    PLIST_PATH.unlink()
    return True


def status() -> str | None:
    """What launchd reports about the job, or None when it is not loaded."""
    result = launchctl("print", f"{domain()}/{LABEL}")
    if result.returncode:
        return None
    runs = re.search(r"^\s*runs = (\d+)", result.stdout, re.MULTILINE)
    code = re.search(r"^\s*last exit code = (.+)$", result.stdout, re.MULTILINE)
    return (f"Loaded. Started {runs.group(1) if runs else '?'} times since login, "
            f"last exit code {code.group(1).strip() if code else 'none yet'}.")
