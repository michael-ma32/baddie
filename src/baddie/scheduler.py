"""Runs BADDIE unattended on a schedule. Nothing stays running between runs.

This file holds what every OS shares. windows_tasks.py (Task Scheduler) and launchd.py (Mac) do the OS-specific part.
"""

import contextlib
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import launchd, windows_tasks

RUN_TIMES = ("9:00AM", "9:00PM")  # Local time, so these follow daylight saving.
# A run that crashed without cleaning up leaves its lock behind. No real run takes this long.
STALE_LOCK_SECONDS = 3 * 60 * 60


def backend():
    """The scheduler module for this computer, or None on an OS BADDIE cannot schedule."""
    return {"win32": windows_tasks, "darwin": launchd}.get(sys.platform)


class Busy(Exception):
    """Another unattended run is still going."""


@contextlib.contextmanager
def lock(path: Path, now: float | None = None):
    """Lets only one unattended run work at a time, for example when a missed run catches up near the next one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if (now or time.time()) - path.stat().st_mtime > STALE_LOCK_SECONDS:
            path.unlink()
    except FileNotFoundError:
        pass
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise Busy(f"Another run started at {datetime.fromtimestamp(path.stat().st_mtime):%H:%M} is still going.")
    os.write(handle, str(os.getpid()).encode())
    os.close(handle)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def slots(now: datetime) -> list[datetime]:
    """Each run time on today's date."""
    return [datetime.combine(now.date(), datetime.strptime(at, "%I:%M%p").time()) for at in RUN_TIMES]


def last_slot(now: datetime) -> datetime:
    """The most recent scheduled run time at or before now, which may be yesterday evening."""
    return max(slot if slot <= now else slot - timedelta(days=1) for slot in slots(now))


def next_slot(now: datetime) -> datetime:
    """The next scheduled run time after now, which may be tomorrow morning."""
    return min(slot if slot > now else slot + timedelta(days=1) for slot in slots(now))


def already_ran(last_run_path: Path, now: datetime | None = None) -> bool:
    """True when a run finished after the most recent scheduled time, so logging in again need not run it."""
    try:
        last_run = datetime.fromisoformat(last_run_path.read_text().strip())
    except (FileNotFoundError, ValueError):
        return False
    return last_run >= last_slot(now or datetime.now())


def record_run(last_run_path: Path, started: datetime) -> None:
    last_run_path.parent.mkdir(parents=True, exist_ok=True)
    last_run_path.write_text(started.isoformat(timespec="seconds"))


class Tee:
    """Writes to the log and, when there is one, the console. A scheduled run has no console."""

    def __init__(self, *streams):
        self.streams = [s for s in streams if s is not None]

    def write(self, text: str) -> int:
        for stream in self.streams:
            stream.write(text)
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


@contextlib.contextmanager
def logged(folder: Path):
    """Appends everything the run prints to this month's log file."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{datetime.now():%Y-%m}.log"
    with open(path, "a", encoding="utf-8") as log:
        log.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M} =====\n")
        tee = Tee(sys.stdout, log)
        with contextlib.redirect_stdout(tee), contextlib.redirect_stderr(tee):
            yield path


def notify(title: str, body: str) -> None:
    """Shows a desktop notification where the OS supports one."""
    if module := backend():
        try:
            module.notify(title, body)
        except Exception:  # A missed notification must never fail the run.
            pass


UNSUPPORTED = "Scheduling works on Windows and Mac only. Run uv run baddie auto yourself, or from cron."


def install(root: Path, last_run_path: Path) -> str:
    if not (module := backend()):
        return UNSUPPORTED
    if error := module.install(root, RUN_TIMES):
        return f"Not installed: {error}"
    return (f"Installed. BADDIE runs daily at {' and '.join(RUN_TIMES)}, and after you sign in "
            f"if one of those runs was missed.\n{status(last_run_path)}")


def remove() -> str:
    if not (module := backend()):
        return UNSUPPORTED
    return "Removed. BADDIE no longer runs on its own." if module.remove() else "No schedule was installed."


def status(last_run_path: Path) -> str:
    if not (module := backend()):
        return UNSUPPORTED
    if (report := module.status()) is None:
        return "Not installed. Run: uv run baddie schedule install"
    if module is windows_tasks:
        return report  # Task Scheduler already reports the last and next run.
    try:
        finished = datetime.fromisoformat(last_run_path.read_text().strip()).strftime("%Y-%m-%d %H:%M")
    except (FileNotFoundError, ValueError):
        finished = "none yet"
    return f"{report}\nLast finished run: {finished}\nNext run: {next_slot(datetime.now()):%Y-%m-%d %H:%M}"
