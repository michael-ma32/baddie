import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .filters import to_utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
    company_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    ats TEXT,
    slug TEXT,
    source TEXT NOT NULL,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT NOT NULL,
    url TEXT NOT NULL,
    description TEXT NOT NULL,
    posted_at TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    status TEXT NOT NULL,
    filter_reason TEXT,
    location_rank INTEGER,
    score INTEGER,
    level_fit TEXT,
    resume_track TEXT,
    reasons TEXT,
    gaps TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS usage (
    ts TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS applications (
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    folder TEXT,
    reasons TEXT,
    prepared_at TEXT NOT NULL,
    applied_at TEXT,
    updated_at TEXT NOT NULL
);
-- Startups to contact directly. Kept apart from jobs so they never reach prepare or fill.
CREATE TABLE IF NOT EXISTS leads (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT NOT NULL,
    url TEXT NOT NULL,
    website TEXT,
    contact TEXT,
    description TEXT NOT NULL,
    posted_at TEXT,
    first_seen TEXT NOT NULL,
    status TEXT NOT NULL,
    filter_reason TEXT,
    location_rank INTEGER,
    score INTEGER,
    level_fit TEXT,
    resume_track TEXT,
    reasons TEXT,
    gaps TEXT,
    folder TEXT,
    problems TEXT,
    updated_at TEXT NOT NULL,
    hiring INTEGER,
    team_size INTEGER
);
CREATE INDEX IF NOT EXISTS leads_status ON leads(status);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# Columns added after the first release. Older databases get them on connect.
ADDED_COLUMNS = {"jobs": {"contact": "TEXT"},
                 "boards": {"team_size": "INTEGER", "startup": "INTEGER NOT NULL DEFAULT 0"},
                 "leads": {"hiring": "INTEGER", "team_size": "INTEGER", "job_board": "TEXT", "job_posted": "TEXT",
                           "job_url": "TEXT"}}

# True when a job (aliased j) comes from a board marked as a startup.
IS_STARTUP = "EXISTS (SELECT 1 FROM boards b WHERE b.startup = 1 AND j.id LIKE b.ats || ':' || b.slug || ':%')"


# When a job (aliased j) was posted. An undated posting counts from when BADDIE first saw it.
FRESH_AT = "COALESCE(j.posted_at, j.first_seen)"


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # A scheduled run and a command you type can overlap, so wait for the other to finish writing.
    conn = sqlite3.connect(path, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for table, columns in ADDED_COLUMNS.items():
        present = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, kind in columns.items():
            if name not in present:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    normalize_posted_times(conn)
    return conn


def normalize_posted_times(conn: sqlite3.Connection) -> None:
    """Older rows kept each board's own time format. Convert them to UTC once."""
    rows = conn.execute(
        "SELECT id, posted_at FROM jobs WHERE posted_at IS NOT NULL AND posted_at NOT GLOB '*T??:??:??+00:00'"
    ).fetchall()
    changed = [(fixed, row["id"]) for row in rows if (fixed := to_utc(row["posted_at"])) != row["posted_at"]]
    if changed:
        conn.executemany("UPDATE jobs SET posted_at = ? WHERE id = ?", changed)
        conn.commit()


def mark_startups(conn: sqlite3.Connection, max_team_size: int) -> int:
    """A startup is a YC company with at most max_team_size people. A board with more open jobs than the
    company has people is a different company that shares the name, such as a public company, so it is not one."""
    conn.execute("UPDATE boards SET startup = 0")
    conn.execute(
        """UPDATE boards SET startup = 1 WHERE source = 'yc' AND ats IS NOT NULL AND team_size <= ?
           AND team_size >= (SELECT COUNT(*) FROM jobs WHERE jobs.id LIKE boards.ats || ':' || boards.slug || ':%')""",
        (max_team_size,),
    )
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM boards WHERE startup = 1").fetchone()[0]


def get_state(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_state(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, json.dumps(value)))
    conn.commit()


def fresh_cutoff(max_age_hours: float, now: datetime | None = None) -> str:
    """The oldest posting time still worth showing, in the same UTC format as stored times."""
    return ((now or datetime.now(UTC)) - timedelta(hours=max_age_hours)).isoformat(timespec="seconds")


def month_start(now: datetime | None = None) -> str:
    """The start of this calendar month in local time, as a stored UTC time. The budget resets then."""
    local = (now or datetime.now(UTC)).astimezone()
    # A naive time takes the offset in effect on the 1st, which differs from today's in a daylight saving month.
    first = datetime(local.year, local.month, 1).astimezone()
    return first.astimezone(UTC).isoformat(timespec="seconds")
