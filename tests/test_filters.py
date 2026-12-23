import plistlib
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from baddie import launchd, scheduler, windows_tasks
from baddie.cli import posted_ago
from baddie.filters import below_salary, is_stale, location_rank, title_rejection, to_utc
from baddie.sources import parse_ashby, parse_greenhouse, parse_lever


@pytest.mark.parametrize("title", [
    "Senior Software Engineer", "Backend Engineer", "Software Engineer II",
    "Full Stack Engineer", "Member of Technical Staff", "Sr. Java Developer",
    "Full Stack Engineer - Customer Experience", "Senior / Staff Product Engineer",
    "Senior Software Engineer I", "Senior Software Engineer II, Ads Data Solutions",
    "Sr Software Engineer II - Ads Manager (Front End)", "Engineer, Platform",
    "Senior React Engineer", "Senior Golang Engineer, Data Processing", "Forward-Deployed Engineer",
    "Founding Engineer", "Founding Full Stack Engineer", "Founding Infrastructure Engineer",
])
def test_titles_kept(title):
    assert title_rejection(title) is None


@pytest.mark.parametrize("title,reason", [
    ("Staff Software Engineer", "level"),
    ("Engineering Manager", "level"), ("Software Engineer I", "level"),
    ("Manager, Software Engineering", "level"), ("Software Engineering Manager", "level"),
    ("Program Manager, Engineering Brand", "level"), ("Security Engineer", "not_swe"),
    ("Software Engineer Intern", "level"), ("Solutions Engineer", "field"),
    ("iOS Software Engineer", "field"), ("Account Executive", "not_swe"),
])
def test_titles_rejected(title, reason):
    assert title_rejection(title) == reason


@pytest.mark.parametrize("location,rank", [
    ("New York, NY", 1), ("San Francisco, CA", 2), ("Sunnyvale, CA", 3),
    ("Remote", 4), ("Austin, TX", 4), ("Remote (US)", 4),
    ("London | New York", 1), ("San Francisco / New York", 1),
    ("San Jose, Costa Rica", None), ("Remote (Canada)", None), ("Berlin, Germany", None),
    ("Argentina | Remote", None), ("Toronto | Remote", None), ("Berlin | Dortmund | Remote", None),
    ("Remote - European Union | United Kingdom | Remote", None), ("Sao Paulo | Remote", None),
    ("Bogota, CO", None), ("Denver, CO", 4), ("Vancouver, WA", 4),
    ("San Francisco | Remote", 2), ("Remote | Remote", 4),
    ("United States | Canada | Remote", 4), ("Remote - US | Remote - Canada | Remote", 4),
    ("na", 4), ("N/A", 4), ("", 4), ("Remote - Europe, Americas", 4), ("Latin America", None),
])
def test_location_rank(location, rank):
    assert location_rank(location) == rank


def test_non_us_can_be_enabled():
    assert location_rank("Berlin, Germany", include_non_us=True) == 5


@pytest.mark.parametrize("text,below", [
    ("Pay range: $130,000 - $150,000 per year", True),
    ("$120K-$155K", True),
    ("Pay range: $140,000 - $180,000", False),
    ("The range is $190K to $230K", False),
    ("$150-170k base", False),
    ("New York: $130,000-$150,000. San Francisco: $150,000-$175,000.", False),
    ("We raised $100M to $200M in funding", False),
    ("$50 - $70 per hour", False),
    ("Signing bonus of $10,000 - $20,000", False),
    ("Competitive salary and equity", False),
])
def test_below_salary(text, below):
    assert below_salary(text, 160_000) is below


def test_stale():
    now = datetime(2026, 11, 23, 12, tzinfo=UTC)
    assert is_stale("2026-11-22T11:00:00Z", 24, now)
    assert not is_stale("2026-11-22T13:00:00Z", 24, now)
    # 8 AM Eastern is 13:00 UTC, so it is still inside the day.
    assert not is_stale("2026-11-22T08:00:00-05:00", 24, now)
    assert not is_stale(None, 24, now)
    assert not is_stale("not a date", 24, now)


@pytest.mark.parametrize("stamp,stored", [
    ("2026-11-22T08:00:00-05:00", "2026-11-22T13:00:00+00:00"),
    ("2026-11-22T13:00:00.512Z", "2026-11-22T13:00:00+00:00"),
    ("2026-11-22T13:00:00", "2026-11-22T13:00:00+00:00"),
    (None, None),
    ("garbage", "garbage"),
])
def test_to_utc(stamp, stored):
    assert to_utc(stamp) == stored


def test_posted_ago():
    now = datetime(2026, 11, 23, 12, tzinfo=UTC)
    assert posted_ago("2026-11-23T11:30:00+00:00", None, now) == "under an hour ago"
    assert posted_ago("2026-11-23T01:00:00+00:00", None, now) == "11 hours ago"
    assert posted_ago("2026-11-20T12:00:00+00:00", None, now) == "3 days ago"
    assert posted_ago(None, "2026-11-23T09:00:00+00:00", now) == "date unknown, first seen 3 hours ago"
    assert posted_ago(None, None, now) == "date unknown"


def test_greenhouse_ignores_updated_at():
    data = {"jobs": [{"id": 1, "title": "SWE", "updated_at": "2026-11-23T00:00:00Z"}]}
    assert parse_greenhouse("Co", "co", data)[0].posted_at is None


def test_lock_lets_one_run_at_a_time(tmp_path):
    path = tmp_path / "auto.lock"
    with scheduler.lock(path):
        with pytest.raises(scheduler.Busy):
            with scheduler.lock(path):
                pass
    assert not path.exists()


def test_lock_left_by_a_crash_is_cleared(tmp_path):
    path = tmp_path / "auto.lock"
    path.write_text("123")
    with scheduler.lock(path, now=time.time() + scheduler.STALE_LOCK_SECONDS + 60):
        pass
    assert not path.exists()


def test_schedule_runs_hidden_at_both_times(tmp_path):
    script = windows_tasks.install_script(tmp_path, scheduler.RUN_TIMES)
    assert "pythonw.exe" in script and "-m baddie auto --scheduled" in script
    assert "'9:00AM'" in script and "'9:00PM'" in script
    assert "-StartWhenAvailable" in script and "-WakeToRun" in script
    assert "-AtLogOn" in script and "$logon)" in script


def test_mac_job_runs_at_both_times_and_at_login(tmp_path):
    job = plistlib.loads(launchd.plist(tmp_path, scheduler.RUN_TIMES))
    assert job["Label"] == launchd.LABEL
    assert job["ProgramArguments"] == [str(tmp_path / ".venv" / "bin" / "python"),
                                       "-m", "baddie", "auto", "--scheduled"]
    assert job["StartCalendarInterval"] == [{"Hour": 9, "Minute": 0}, {"Hour": 21, "Minute": 0}]
    assert job["RunAtLoad"] is True and job["WorkingDirectory"] == str(tmp_path)


def test_next_slot_is_the_upcoming_run_time():
    assert scheduler.next_slot(datetime(2026, 11, 26, 12, 28)) == datetime(2026, 11, 26, 21, 0)
    assert scheduler.next_slot(datetime(2026, 11, 26, 21, 0)) == datetime(2026, 11, 27, 9, 0)
    assert scheduler.next_slot(datetime(2026, 11, 26, 2, 6)) == datetime(2026, 11, 26, 9, 0)


def test_scheduler_picks_the_os(monkeypatch):
    for platform, expected in (("win32", windows_tasks), ("darwin", launchd), ("linux", None)):
        monkeypatch.setattr(scheduler.sys, "platform", platform)
        assert scheduler.backend() is expected
    assert scheduler.install(Path("."), Path("x")) == scheduler.UNSUPPORTED


def test_last_slot_is_the_most_recent_run_time():
    assert scheduler.last_slot(datetime(2026, 11, 26, 12, 28)) == datetime(2026, 11, 26, 9, 0)
    assert scheduler.last_slot(datetime(2026, 11, 26, 9, 0)) == datetime(2026, 11, 26, 9, 0)
    assert scheduler.last_slot(datetime(2026, 11, 26, 23, 0)) == datetime(2026, 11, 26, 21, 0)
    assert scheduler.last_slot(datetime(2026, 11, 26, 2, 6)) == datetime(2026, 11, 25, 21, 0)


def test_sign_in_catches_up_only_a_missed_run(tmp_path):
    path = tmp_path / "last_run.txt"
    noon = datetime(2026, 11, 26, 12, 28)
    assert not scheduler.already_ran(path, noon)  # Never ran.
    scheduler.record_run(path, datetime(2026, 11, 25, 21, 0, 4))
    assert not scheduler.already_ran(path, noon)  # Missed 9 AM while shut down, so run on sign-in.
    scheduler.record_run(path, datetime(2026, 11, 26, 9, 0, 3))
    assert scheduler.already_ran(path, noon)  # 9 AM ran, so signing in again does nothing.
    path.write_text("garbage")
    assert not scheduler.already_ran(path, noon)


def test_parse_ashby_skips_unlisted_and_adds_locations():
    data = {"jobs": [
        {"id": "1", "title": " SWE ", "location": "New York", "isRemote": True, "isListed": True,
         "secondaryLocations": [{"location": "Miami, FL"}], "jobUrl": "u", "descriptionPlain": "d"},
        {"id": "2", "title": "Hidden", "isListed": False},
    ]}
    jobs = parse_ashby("Co", "co", data)
    assert len(jobs) == 1
    assert jobs[0].title == "SWE"
    assert jobs[0].location == "New York | Miami, FL | Remote"


def test_parse_greenhouse_unescapes_content():
    data = {"jobs": [{"id": 1, "title": "SWE", "location": {"name": "NYC"}, "absolute_url": "u",
                      "content": "&lt;p&gt;Build &amp;amp; ship&lt;/p&gt;"}]}
    assert parse_greenhouse("Co", "co", data)[0].description == "Build & ship"


def test_parse_lever():
    data = [{"id": "1", "text": "SWE", "hostedUrl": "u", "createdAt": 1763856000000,
             "workplaceType": "remote", "categories": {"location": "US"},
             "descriptionPlain": "intro", "lists": [{"text": "Needs", "content": "<li>Java</li>"}]}]
    job = parse_lever("Co", "co", data)[0]
    assert job.location == "Remote US"
    assert "Java" in job.description


def test_workable_jobs_are_read():
    from baddie import sources
    data = {"jobs": [{"shortcode": "C30", "title": " Software Engineer ", "city": "", "state": "", "country": "United States",
                      "telecommuting": True, "url": "https://apply.workable.com/j/C30", "description": "<p>Build</p>",
                      "published_on": "2025-08-31"}]}
    [found] = sources.parse_workable("Sumble", "sumble-inc", data)
    assert (found.id, found.title, found.location) == ("workable:sumble-inc:C30", "Software Engineer", "United States | Remote")
    assert (found.description, found.posted_at) == ("Build", "2025-08-31T23:59:59+00:00")


def test_north_america_includes_the_us():
    assert location_rank("North America | EMEA | Remote") == 4
    assert location_rank("EMEA | Remote") is None
