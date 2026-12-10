import asyncio
import json

from baddie import applications, cli, db, outreach, sources

PROPS = {"job": {"title": " Backend Engineer ", "location": "New York, NY, US", "salaryRange": "$170K - $220K",
                 "minExperience": "3+ years", "sponsorsVisa": "US citizen/visa only", "skills": ["Python", "Go"],
                 "descriptionHtml": "<p>Build the API.</p>"},
         "company": {"slug": "acme", "name": "Acme", "team_size": 12}}


def test_a_yc_job_page_becomes_a_job():
    job = sources.parse_waas_job(125800, PROPS)
    assert (job.id, job.company, job.title, job.location) == ("waas:acme:125800", "Acme", "Backend Engineer",
                                                              "New York, NY, US")
    assert job.url == "https://www.workatastartup.com/jobs/125800" and job.posted_at is None
    assert job.description.startswith("Build the API.") and "Pay: $170K - $220K." in job.description
    assert sources.parse_waas_job(1, {"job": {}, "company": {}}) is None


def fake_board(monkeypatch, public: dict[int, str], errors: set[int] = frozenset()):
    calls = []

    async def fetch(http, number, throttle):
        calls.append(number)
        if number in errors:
            return "error", None
        if number in public:
            return "job", sources.Job(f"waas:{public[number]}:{number}", public[number], "Backend Engineer",
                                      "New York, NY", f"u/{number}", "d", None)
        return "missing", None

    monkeypatch.setattr(sources, "fetch_waas_job", fetch)
    monkeypatch.setattr(sources, "WAAS_MISS_STREAK", 5)
    return calls


def test_walks_past_gaps_and_stops_after_a_run_of_missing_numbers(monkeypatch):
    calls = fake_board(monkeypatch, {102: "a", 104: "b", 107: "c"})
    result = asyncio.run(sources.scan_waas(100, [90, 95]))
    assert [job.company for job in result["jobs"]] == ["a", "b", "c"]
    assert result["last_found"] == 107 and result["missed"] == [101, 103, 105, 106]
    assert calls == [90, 95, *range(101, 113)] and not result["error"]


def test_missing_numbers_are_checked_once_more_and_an_error_stops_the_walk(monkeypatch):
    fake_board(monkeypatch, {95: "late", 102: "a"}, errors={103})
    result = asyncio.run(sources.scan_waas(100, [95]))
    assert [job.company for job in result["jobs"]] == ["late", "a"]
    assert result["last_found"] == 102 and result["error"]


CONFIG = {"search": {"include_non_us": False, "max_job_age_hours": 24, "min_salary": 160_000,
                     "startup_max_team_size": 500}}


def test_first_run_only_finds_where_the_numbers_end(tmp_path, monkeypatch, capsys):
    conn = db.connect(tmp_path / "test.db")
    found = [sources.Job("waas:acme:200", "Acme", "Backend Engineer", "New York, NY", "u", "d", None)]

    async def scan(last_found, recheck):
        return {"jobs": found, "last_found": 200, "missed": [150], "checked": 90, "error": False}

    monkeypatch.setattr(sources, "scan_waas", scan)
    cli.scan_yc_job_board(conn, CONFIG)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0  # Their age is unknown.
    assert db.get_state(conn, "waas") == {"last_found": 200, "missed": []}
    cli.scan_yc_job_board(conn, CONFIG)
    assert conn.execute("SELECT status FROM jobs").fetchall()[0][0] == "pending"
    assert "1 new, 1 worth scoring" in capsys.readouterr().out
    assert db.get_state(conn, "waas")["missed"] == [150]


def test_a_yc_job_gets_a_note_and_no_tailored_resume(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "test.db")
    folder = tmp_path / "nectar"  # does not exist yet, as in a real run
    conn.execute("""INSERT INTO jobs (id, company, title, location, url, description, first_seen, last_seen, status,
                    score) VALUES ('waas:acme:9', 'Acme', 'Backend Engineer', 'NYC', 'https://yc/9', 'd', 'now',
                    'now', 'scored', 80)""")
    job = conn.execute("SELECT * FROM jobs").fetchone()
    drafted = {}

    def draft(conn, client, model, limit, resume, lead, lacking, facts):
        drafted["resume"] = resume
        return {"paragraphs": ["One.", "Two."], "problems": [], "cost": 0.05}

    def no_tailoring(*args):
        raise AssertionError("YC jobs use the profile resume, so nothing is tailored")

    monkeypatch.setattr(outreach, "draft", draft)
    monkeypatch.setattr(applications.tailor, "tailor", no_tailoring)
    config = {"budget": {"monthly_limit_usd": 1}, "models": {"tailor": "m"}}
    base = {"name": "TEST PERSON"}
    resumes = {"backend": base, "fullstack": {"name": "TEST PERSON"}}
    result = applications.build_package(conn, config, None, job, resumes, set(), "backend", folder,
                                        {"full_name": "Test Person"})
    assert result["status"] == "needs_you" and result["outcome"]["cost"] == 0.05
    assert drafted["resume"] is base and result["resume"] is None
    assert not list(folder.glob("*.pdf"))
    note = (folder / "note.md").read_text(encoding="utf-8")
    assert "https://yc/9" in note and "One.\n\nTwo." in note and "Test Person" in note
    assert "YC profile" in note and "attach" not in note
    package = json.loads((folder / "application.json").read_text(encoding="utf-8"))
    assert package["plan"] == [] and package["resume"] is None
    daily = applications.daily_list(conn)
    assert "Apply on YC's job board" in daily and "uv run baddie mark waas:acme:9 applied" in daily
    assert "uv run baddie fill waas:acme:9" not in daily


def test_waas_contact_lists_every_founder():
    company = {"founders": [{"name": "Christian Pickett"}, {"name": " "}, {"name": "Bera Sogut"}]}
    assert sources.waas_contact(company) == "Christian Pickett; Bera Sogut"
    assert sources.waas_contact({"founders": []}) is None
    assert sources.waas_contact({}) is None


def test_yc_greeting_uses_founder_or_team():
    from baddie.applications import yc_greeting
    assert yc_greeting({"company": "Orthogonal", "contact": "Christian Pickett"}) == "Hi Christian,"
    assert yc_greeting({"company": "Orthogonal", "contact": None}) == "Hi Orthogonal team,"
    assert yc_greeting({"company": "Poka", "contact": "Andrew Bass; Malay Shah"}) == "Hi Andrew and Malay,"
    assert yc_greeting({"company": "X", "contact": "Ann Lee; Bo Kim; Cy Park"}) == "Hi Ann, Bo, and Cy,"
