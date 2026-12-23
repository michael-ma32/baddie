import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from baddie import applications, db, leads, outreach, sources, tailor

SEARCH = {"include_non_us": False, "max_job_age_hours": 24, "min_salary": 160_000}


def hours_ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def post(text: str, hours: float = 2, item_id: int = 1, author: str = "founder") -> dict:
    return {"id": item_id, "text": text, "created_at": hours_ago(hours), "author": author, "type": "comment"}


@pytest.mark.parametrize("text,found", [
    ("Email jo@acme.com today", ["jo@acme.com"]),
    ("jo [at] acme [dot] com", ["jo@acme.com"]),
    ("Write to Jobs (at) Acme.io", ["jobs@acme.io"]),
    ("hiring at acme dot com", ["hiring@acme.com"]),
    ("I work at acme.com on payments", []),
    ("We met at Acme. We liked it", []),
])
def test_emails(text, found):
    assert leads.emails(text) == found


def test_hn_post_becomes_a_lead_with_contact():
    text = ("Acme | Senior Backend Engineer | New York, NY | ONSITE | $180k-$220k<p>I&#x27;m Dana, CTO. "
            "We build payments APIs in Java. Email dana [at] acme [dot] com or "
            '<a href="https:&#x2F;&#x2F;acme.com&#x2F;jobs">https://acme.com/jobs</a>')
    lead = leads.parse_hn_post(post(text), SEARCH)
    assert lead["status"] == "pending" and lead["location_rank"] == 1
    assert (lead["company"], lead["title"]) == ("Acme", "Senior Backend Engineer")
    assert lead["contact"] == "dana@acme.com; HN user founder"
    assert lead["website"] == "https://acme.com/jobs"


def test_email_only_in_the_hn_profile_is_used():
    text = ('Acme | Senior Backend Engineer | New York, NY | ONSITE | $180k-$220k<p>Email in profile. '
            '<a href="https:&#x2F;&#x2F;acme.com&#x2F;jobs">https://acme.com/jobs</a>')
    lead = leads.parse_hn_post(post(text), SEARCH, "dana (at) acme dot com")
    assert lead["contact"] == "dana@acme.com (from their HN profile); Apply link: https://acme.com/jobs; HN user founder"
    assert leads.parse_hn_post(post(text), SEARCH)["contact"] == "Apply link: https://acme.com/jobs; HN user founder"


def test_profiles_are_looked_up_only_for_new_in_scope_posts_without_an_email(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    header = "Acme | Senior Backend Engineer | New York, NY | ONSITE | $180k-$220k<p>"
    items = [post(header + "Email in profile.", item_id=1, author="a"),
             post(header + "Email jo@acme.com", item_id=2, author="b"),
             post("Acme | Growth Lead | NYC", item_id=3, author="c"),
             post(header + "Email in profile.", item_id=4, author="d")]
    leads.add_hn(conn, items[3:], SEARCH)
    assert leads.authors_to_look_up(conn, items, SEARCH) == ["a"]


@pytest.mark.parametrize("header,company,title", [
    ("Cologne, Germany | UMH | Product Engineer | Full-time", "UMH", "Product Engineer"),
    ("Full-Time | PostHog | SRE, Product Manager, Backend Engineer | REMOTE", "PostHog", "SRE, Backend Engineer"),
    ("MixRank (YC S11) | Software Engineers | 100% Remote", "MixRank (YC S11)", "Software Engineers"),
    ("Taskade ( https://www.taskade.com ) | Full Stack Engineer | Remote", "Taskade", "Full Stack Engineer"),
    ("Zoo -- https://zoo.dev/ -- Los Angeles (hybrid) | Software Engineer", "Zoo", "Software Engineer"),
])
def test_hn_company_and_roles(header, company, title):
    lead = leads.parse_hn_post(post(header), SEARCH)
    assert (lead["company"], lead["title"]) == (company, title)


def test_hn_roles_listed_in_the_body():
    lead = leads.parse_hn_post(post("CoreWeave | New York, NY<p>Open roles: Senior Software Engineer, Recruiter"), SEARCH)
    assert lead["status"] == "pending" and lead["title"] == "Open roles: Senior Software Engineer"


@pytest.mark.parametrize("text,hours,reason", [
    ("Acme | Backend Engineer | NYC", 30 * 24, None),  # The post's own age never counts.
    ("Acme | Growth Lead | NYC", 2, "not_swe"),
    ("Acme | AI Engineer Intern | Tempe, AZ, USA", 2, "level"),
    ("Acme | Backend Engineer | Berlin, Germany | ONSITE", 2, "location"),
    ("Acme | Backend Engineer | NYC | $90k-$120k", 2, "salary"),
])
def test_hn_filters(text, hours, reason):
    assert leads.parse_hn_post(post(text, hours), SEARCH)["filter_reason"] == reason


@pytest.mark.parametrize("details,rank", [
    (["REMOTE"], 4),
    (["London", "REMOTE"], None),
    (["Cologne, Germany", "Full-time", "ONSITE (part remote)"], None),
    (["NY, SF, London (UK) & Toronto (CA) (In-Person)"], 1),
    (["Remote (North America & Europe)"], 4),
    (["REMOTE (worldwide, any timezone)"], 4),
    (["London, UK", "REMOTE (UK)"], None),
    (["Remote (US, CA)"], 4),
    (["San Francisco HYBRID (3 days/wk) or REMOTE (US)"], 2),
    (["Boulder, CO (US)", "Toronto (Canada)"], 4),
    (["Full-time"], 4),
])
def test_hn_location(details, rank):
    assert leads.hn_location(details, False) == rank


def test_deleted_posts_are_ignored():
    assert leads.parse_hn_post({"id": 1, "text": None}, SEARCH) is None


def test_newest_batches():
    meta = {"batches": {key: {"name": key} for key in ("summer-2026", "fall-2026", "winter-2027", "spring-2026")}}
    assert [b["name"] for b in leads.newest_batches(meta, 2)] == ["winter-2027", "fall-2026"]


def yc_company(slug: str, **extra) -> dict:
    return {"slug": slug, "name": slug.title(), "status": "Active", "all_locations": "San Francisco, CA, USA",
            "one_liner": "APIs for clinics", "batch": "Fall 2026", "team_size": 3,
            "url": f"https://www.ycombinator.com/companies/{slug}", "launched_at": 1795140522, **extra}


def test_yc_companies_with_a_board_join_the_scan(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    companies = [yc_company("found"), yc_company("known"), yc_company("none"), yc_company("abroad", all_locations="Paris, France")]
    added = leads.add_yc(conn, companies, [(companies[0], "ashby", "found"), (companies[2], None, None)],
                         {"known"}, SEARCH)
    assert added == (4, 1, 2)
    status = dict(conn.execute("SELECT id, COALESCE(filter_reason, status) FROM leads").fetchall())
    assert status == {"yc:found": "has_board", "yc:known": "has_board", "yc:none": "pending", "yc:abroad": "location"}
    assert conn.execute("SELECT ats FROM boards WHERE company_key = 'found'").fetchone()[0] == "ashby"
    lead = conn.execute("SELECT * FROM leads WHERE id = 'yc:none'").fetchone()
    assert lead["title"] == leads.YC_TITLE and "ycombinator.com/companies/none" in lead["contact"]


def add_scored(conn, lead_id: str, source: str, score: int, posted_at: str) -> None:
    lead = {"id": lead_id, "source": source, "company": lead_id, "title": "Engineer", "location": "NYC", "url": "u",
            "website": None, "contact": "c", "description": "d", "posted_at": posted_at, "status": "scored",
            "filter_reason": None, "location_rank": 1}
    leads.insert(conn, lead)
    conn.execute("UPDATE leads SET score = ?, reasons = '[]', gaps = '[]' WHERE id = ?", (score, lead_id))
    if source == "hn":  # As if check_postings confirmed a job posted then.
        conn.execute("UPDATE leads SET job_board = 'ashby', job_posted = ? WHERE id = ?", (posted_at, lead_id))
    conn.commit()


def test_drafts_hn_first_and_skip_stale_posts(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    add_scored(conn, "yc:a", "yc", 90, db.fresh_cutoff(24 * 90))
    add_scored(conn, "hn:fresh", "hn", 70, db.fresh_cutoff(2))
    add_scored(conn, "hn:old", "hn", 95, db.fresh_cutoff(48))
    add_scored(conn, "yc:low", "yc", 50, db.fresh_cutoff(1))
    assert [r["id"] for r in leads.to_draft(conn, 60, 5, 24)] == ["hn:fresh", "yc:a"]


def test_yc_hiring_flag_and_team_size_decide_drafts(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    for slug, score in (("pair", 95), ("trio", 80), ("hires", 65), ("unknown", 70), ("zero", 69)):
        add_scored(conn, f"yc:{slug}", "yc", score, db.fresh_cutoff(1))
    add_scored(conn, "hn:post", "hn", 60, db.fresh_cutoff(1))
    companies = [yc_company("pair", team_size=2), yc_company("trio"), yc_company("hires", team_size=2, isHiring=True),
                 yc_company("unknown", team_size=None), yc_company("zero", team_size=0)]
    leads.refresh_yc(conn, companies)
    ids = lambda size: [r["id"] for r in leads.to_draft(conn, 60, 9, 24, size)]
    assert ids(3) == ["hn:post", "yc:hires", "yc:trio", "yc:unknown", "yc:zero"]
    assert ids(0) == ["hn:post", "yc:hires", "yc:pair", "yc:trio", "yc:unknown", "yc:zero"]
    companies[0]["isHiring"], companies[2]["isHiring"] = True, False
    leads.refresh_yc(conn, companies)  # The flag follows YC in both directions.
    assert ids(3) == ["hn:post", "yc:pair", "yc:trio", "yc:unknown", "yc:zero"]


def test_yc_company_not_hiring_needs_a_higher_score(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    for slug, score in (("at", 65), ("under", 64), ("hires", 60), ("low", 59)):
        add_scored(conn, f"yc:{slug}", "yc", score, db.fresh_cutoff(1))
    add_scored(conn, "hn:post", "hn", 60, db.fresh_cutoff(1))
    leads.refresh_yc(conn, [yc_company("at"), yc_company("under"), yc_company("hires", isHiring=True),
                            yc_company("low", isHiring=True)])
    assert [r["id"] for r in leads.to_draft(conn, 60, 9, 24, 3, 65)] == ["hn:post", "yc:hires", "yc:at"]


def test_lead_kind_says_whether_yc_lists_it_as_hiring(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    add_scored(conn, "yc:a", "yc", 80, db.fresh_cutoff(1))
    leads.record(conn, "yc:a", "drafted", "a-yc", [])
    assert "YC company, not listed as hiring" in applications.daily_list(conn)
    leads.refresh_yc(conn, [yc_company("a", isHiring=True)])
    assert "YC company, listed as hiring" in applications.daily_list(conn)


def test_old_database_gets_the_new_lead_columns(tmp_path):
    path = tmp_path / "test.db"
    conn = db.connect(path)
    conn.execute("ALTER TABLE leads DROP COLUMN hiring")
    conn.execute("ALTER TABLE leads DROP COLUMN team_size")
    conn.commit()
    conn.close()
    columns = {row["name"] for row in db.connect(path).execute("PRAGMA table_info(leads)")}
    assert {"hiring", "team_size"} <= columns


def test_mark_and_daily_list(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    add_scored(conn, "hn:1", "hn", 80, db.fresh_cutoff(1))
    add_scored(conn, "yc:2", "yc", 75, db.fresh_cutoff(1))
    leads.record(conn, "hn:1", "drafted", "acme-hn", [])
    leads.record(conn, "yc:2", "needs_you", "beta-yc", ["The body is 40 words."])
    text = applications.daily_list(conn)
    assert "## Reach out (2)" in text and "private/outreach/acme-hn/message.md" in text
    assert "Write this one yourself: The body is 40 words." in text
    leads.mark(conn, "hn:1", "contacted")
    text = applications.daily_list(conn)
    assert "## Reach out (1)" in text and "## Contacted today (1)" in text
    with pytest.raises(ValueError):
        leads.mark(conn, "hn:404", "contacted")
    with pytest.raises(ValueError):
        leads.mark(conn, "hn:1", "applied")


def test_message_checks():
    good = ["word " * 50, "word " * 50]
    assert outreach.message_problems({"subject": "Backend help for Acme"}, good) == []
    problems = outreach.message_problems({"subject": ""}, ["too short"])
    assert any("words" in p for p in problems) and any("subject" in p for p in problems)


def test_interest_sentence_must_come_from_the_post():
    good = ["word " * 50, "word " * 50]
    post = "We're building a real-time sync engine for offline-first apps."
    sourced = {"subject": "Backend help", "interest_source": "real-time sync engine"}
    assert outreach.message_problems(sourced, good, post) == []
    invented = {"subject": "Backend help", "interest_source": "a beautiful design system"}
    assert any("interest" in p for p in outreach.message_problems(invented, good, post))
    assert any("interest" in p for p in outreach.message_problems({"subject": "Backend help"}, good, post))


def test_greeting_drops_notes_in_parentheses():
    assert outreach.greeting_name("Thunder Compute (YC S24)") == "Thunder Compute"
    assert outreach.greeting_name("Acme") == "Acme"
    assert leads.clean_company("https://huq.io/") == "https://huq.io/"


def test_vague_interest_is_not_a_reason():
    post = "We're building a real-time sync engine."
    vague = ["It's close to what I build at work. " + "word " * 45, "word " * 50]
    result = {"subject": "Backend help", "interest_source": "real-time sync engine"}
    assert any("not a reason" in p for p in outreach.message_problems(result, vague, post))


def test_greeting_name_must_appear_in_the_post():
    assert outreach.recipient({"recipient_first_name": "Dana"}, "I'm Dana, CTO.") == "Dana"
    assert outreach.recipient({"recipient_first_name": "Sam"}, "I'm Dana, CTO.") == ""


def test_message_markdown(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    add_scored(conn, "hn:9", "hn", 82, db.fresh_cutoff(1))
    lead = conn.execute("SELECT * FROM leads").fetchone()
    facts = {"full_name": "Test Person", "email": "t@example.com", "linkedin": "https://linkedin.example/t"}
    text = outreach.message_markdown(lead, {"subject": "Hello", "name": "", "paragraphs": ["One.", "Two."],
                                            "problems": []}, facts)
    assert "Subject: Hello" in text and f"Hi {lead['company']} team," in text and "Test Person" in text
    assert "uv run baddie mark hn:9 contacted" in text
    failed = outreach.message_markdown(lead, {"subject": None, "name": "", "paragraphs": None,
                                              "problems": ["Too long."]}, facts)
    assert "write this one yourself" in failed and "- Too long." in failed


POST = "We track supply chains. Email Leo \u2013 we\u2019d strongly prefer it if\n you write the message yourself :) Send a PDF resume."


def draft_result(**extra) -> dict:
    return {"subject": "Backend help", "recipient_first_name": "", "paragraphs": ["word " * 50, "word " * 50],
            "interest_source": "We track supply chains",
            "personal_message_request": "", "application_instructions": [], **extra}


def run_prepare(tmp_path, monkeypatch, *results, source="hn"):
    conn = db.connect(tmp_path / "test.db")
    add_scored(conn, f"{source}:1", source, 80, db.fresh_cutoff(1))
    conn.execute("UPDATE leads SET description = ?, hiring = 1", (POST,))
    lead = conn.execute("SELECT * FROM leads").fetchone()
    calls = iter(results)
    monkeypatch.setattr(outreach, "request_json", lambda *args: (next(calls), 0.01))
    monkeypatch.setattr(outreach.tailor, "tailor", lambda *args: {"resume": {"name": "TEST PERSON"}, "changes": [],
        "found": [], "missing": [], "lacking": ["Rust"], "unworded": [], "exact_before": [], "exact_after": [],
        "keyword_total": 0, "cost": 0.02})
    monkeypatch.setattr(outreach.tailor, "forbidden_terms", lambda *args: set())
    monkeypatch.setattr(outreach.resume_doc, "render", lambda resume, path: path.write_bytes(b"%PDF") and 1)
    monkeypatch.setattr(outreach, "letter_problems", lambda *args: [])
    monkeypatch.setattr(outreach, "voice_problems", lambda *args: [])
    config = {"models": {"tailor": "m"}, "budget": {"monthly_limit_usd": 1}}
    resumes = {"backend": {"name": "TEST PERSON"}, "fullstack": {"name": "TEST PERSON"}}
    result = outreach.prepare(conn, config, None, lead, resumes, set(), {}, tmp_path / "out")
    return conn, result, (result["folder"] / "message.md").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def plain_resume(monkeypatch):
    monkeypatch.setattr(outreach, "resume_text", lambda resume: "resume")


def test_post_asking_for_a_personal_message_gets_no_draft(tmp_path, monkeypatch):
    quote = "we'd strongly prefer it if you write the message yourself"
    conn, result, text = run_prepare(tmp_path, monkeypatch, draft_result(personal_message_request=quote))
    assert result["status"] == "needs_you" and result["cost"] == 0.03
    assert "BADDIE did not draft one" in text and quote in text and "Subject:" not in text
    daily = applications.daily_list(conn)
    assert f'Write this one yourself: The post says: "{quote}"' in daily and "Notes: private/outreach" in daily


def test_each_draft_comes_with_a_tailored_resume(tmp_path, monkeypatch):
    conn, result, text = run_prepare(tmp_path, monkeypatch, draft_result())
    assert result["status"] == "drafted" and result["cost"] == 0.03
    assert (result["folder"] / "Test_Person_Resume.pdf").exists() and (result["folder"] / "resume_review.md").exists()
    assert "Attach Test_Person_Resume.pdf from this folder" in text
    assert "Resume to attach:" in applications.daily_list(conn)


def test_request_not_copied_exactly_is_retried_and_never_drafted_over(tmp_path, monkeypatch):
    invented = draft_result(personal_message_request="No AI messages please")
    _, result, text = run_prepare(tmp_path, monkeypatch, invented, invented)
    assert result["status"] == "needs_you" and "may ask for a message you write yourself" in text
    _, result, text = run_prepare(tmp_path / "again", monkeypatch, invented, draft_result())
    assert result["status"] == "drafted" and "Subject: Backend help" in text


def test_application_instructions_are_shown_only_if_the_post_says_them(tmp_path, monkeypatch):
    asks = ["Send a PDF resume.", "Include a video."]
    _, result, text = run_prepare(tmp_path, monkeypatch, draft_result(application_instructions=asks))
    assert result["status"] == "drafted" and 'The post asks: "Send a PDF resume."' in text
    assert "video" not in text


def test_post_requests_only_apply_to_hacker_news(tmp_path, monkeypatch):
    found = draft_result(personal_message_request="write the message yourself", application_instructions=["PDF resume"])
    _, result, text = run_prepare(tmp_path, monkeypatch, found, source="yc")
    assert result["status"] == "drafted" and "The post asks" not in text


def test_leads_never_reach_prepare(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    add_scored(conn, "hn:1", "hn", 99, db.fresh_cutoff(1))
    assert applications.jobs_to_prepare(conn, 0, 10) == []
    assert json.loads(conn.execute("SELECT reasons FROM leads").fetchone()[0]) == []


@pytest.mark.parametrize("text,board", [
    ("Apply: https://jobs.ashbyhq.com/workwhilejobs?departmentId=065f", ("ashby", "workwhilejobs")),
    ("https://job-boards.greenhouse.io/affirm/jobs/1", ("greenhouse", "affirm")),
    ("https://boards.greenhouse.io/embed/job_board?for=acme", ("greenhouse", "acme")),
    ("https://jobs.lever.co/palantir/abc", ("lever", "palantir")),
    ("https://sumble-inc.workable.com", ("workable", "sumble-inc")),
    ("https://apply.workable.com/acme/j/123", ("workable", "acme")),
    ("https://apply.workable.com/j/C30D246CCB", None),
    ("https://maryandpip.com/careers/full-stack-engineer", None),
])
def test_board_link(text, board):
    assert leads.board_link(text) == board


def job(title: str, posted: str | None):
    return sources.Job("x", "Acme", title, "Remote", "u", "d", posted)


def test_only_the_job_posting_date_counts(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "test.db")
    links = {"hn:old": "https://acme.workable.com", "hn:new": "https://jobs.lever.co/fresh",
             "hn:undated": "https://jobs.ashbyhq.com/undated", "hn:none": "https://acme.com/jobs",
             "hn:email": "https://acme.com/jobs",
             "hn:sales": "https://jobs.lever.co/sales", "hn:down": "https://jobs.lever.co/down",
             "hn:reposted": "https://jobs.lever.co/reposted"}
    for lead_id, link in links.items():
        add_scored(conn, lead_id, "hn", 80, db.fresh_cutoff(1))  # Every post is an hour old.
        conn.execute("UPDATE leads SET website = ?, job_board = NULL, job_posted = NULL WHERE id = ?", (link, lead_id))
    conn.execute("UPDATE leads SET contact = 'jo@acme.com; HN user jo' WHERE id = 'hn:email'")
    conn.execute("UPDATE leads SET status = 'filtered', filter_reason = 'old_posting' WHERE id = 'hn:reposted'")
    boards = {
        ("workable", "acme"): [job("Software Engineer (Fullstack)", "2025-08-31T23:59:59+00:00"),
                               job("Account Executive", hours_ago(1))],
        ("lever", "fresh"): [job("Software Engineer (Fullstack)", "2025-08-31"), job("Backend Engineer", hours_ago(2))],
        ("ashby", "undated"): [job("Backend Engineer", None)],
        ("lever", "sales"): [job("Account Executive", hours_ago(1))],
        ("lever", "down"): None,
        ("lever", "reposted"): [job("Backend Engineer", hours_ago(3))],
    }

    async def fetch_board(http, ats, slug, company):
        return boards[(ats, slug)]

    monkeypatch.setattr(leads.sources, "fetch_board", fetch_board)
    assert asyncio.run(leads.check_postings(conn, None, 24)) == (3, 2)
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM leads")}
    reasons = {lead_id: (row["status"], row["filter_reason"]) for lead_id, row in rows.items()}
    assert reasons == {"hn:old": ("filtered", "old_posting"), "hn:sales": ("filtered", "old_posting"),
                       "hn:undated": ("filtered", "old_posting"), "hn:none": ("filtered", "no_job_date"),
                       "hn:new": ("scored", None), "hn:down": ("scored", None), "hn:reposted": ("scored", None),
                       "hn:email": ("filtered", "no_job_date")}
    assert leads.job_date_line(rows["hn:new"]).startswith("Job posted: 20")
    assert leads.job_date_line(rows["hn:email"]) == ""
    # Drafted: only a confirmed new job, never just a direct email. A page that could not be read waits.
    assert {r["id"] for r in leads.to_draft(conn, 60, None, 24)} == {"hn:new", "hn:reposted"}


def board_job(job_id: str, title: str, posted: str, location: str = "Remote"):
    return sources.Job(f"ashby:acme:{job_id}", "Acme", title, location, f"https://jobs.ashbyhq.com/acme/{job_id}", "d",
                       posted)


@pytest.mark.parametrize("text,expected", [
    ("https://jobs.ashbyhq.com/acme/1757f49e-7e19", ["1757f49e-7e19"]),
    ("https://jobs.ashbyhq.com/acme/1757f49e-7... and https://jobs.ashbyhq.com/acme?utm_source=hn", ["1757f49e-7e19"]),
    ("https://jobs.ashbyhq.com/acme/1757...", []),  # Fits two jobs, so it says nothing.
    ("https://jobs.ashbyhq.com/acme/1757f49e", []),  # Not cut, so the job is gone.
    ("https://jobs.ashbyhq.com/acme/...", []),
    ("https://jobs.ashbyhq.com/acme/ and more", None),
    ("https://jobs.ashbyhq.com/acme?utm_source=hn", None),
    ("https://jobs.ashbyhq.com/other/1757f49e-7e19", None),
])
def test_linked_jobs(text, expected):
    jobs = [board_job("1757f49e-7e19", "Engineer", hours_ago(1)), board_job("17570000-aaaa", "Engineer", hours_ago(1))]
    found = leads.linked_jobs(("ashby", "acme"), jobs, None, text)
    assert (found if found is None else [job.id.split(":")[-1] for job in found]) == expected


@pytest.mark.parametrize("link,ats,slug,job_id", [
    ("https://job-boards.greenhouse.io/acme/jobs/6226999004", "greenhouse", "acme", "6226999004"),
    ("https://jobs.lever.co/acme/00cf447c-2d4b", "lever", "acme", "00cf447c-2d4b"),
    ("https://apply.workable.com/acme/j/C30D246CCB/", "workable", "acme", "C30D246CCB"),
])
def test_linked_jobs_on_other_boards(link, ats, slug, job_id):
    jobs = [sources.Job(f"{ats}:{slug}:{job_id}", "Acme", "Engineer", "Remote", "u", "d", None)]
    assert leads.linked_jobs((ats, slug), jobs, link) == jobs
    assert leads.linked_jobs((ats, slug), jobs, link.split(job_id)[0]) is None


def test_a_new_job_the_post_does_not_mention_never_makes_it_new(tmp_path, monkeypatch):
    """A new data engineer job once got a draft written for an agents job posted months earlier."""
    conn = db.connect(tmp_path / "test.db")
    for lead_id, text in (("hn:linked", "Agents: https://jobs.ashbyhq.com/acme/1757f49e-7... "
                                        "Other roles: https://jobs.ashbyhq.com/acme?utm_source=hn"),
                          ("hn:board", "Roles: https://jobs.ashbyhq.com/acme")):
        add_scored(conn, lead_id, "hn", 80, db.fresh_cutoff(1))
        conn.execute("UPDATE leads SET description = ? WHERE id = ?", (text, lead_id))
    jobs = [board_job("1757f49e-7e19", "Software Engineer, Agents", "2026-08-11T00:18:10+00:00"),
            board_job("90b59408-db83", "Senior Data Engineer", hours_ago(2)),
            board_job("aaaa", "Backend Engineer", hours_ago(1), "London, UK")]

    async def fetch_board(http, ats, slug, company):
        return jobs

    monkeypatch.setattr(leads.sources, "fetch_board", fetch_board)
    assert asyncio.run(leads.check_postings(conn, None, 24)) == (1, 0)
    row = conn.execute("SELECT * FROM leads WHERE id = 'hn:linked'").fetchone()
    assert (row["filter_reason"], row["job_posted"][:10]) == ("old_posting", "2026-08-11")
    drafts = leads.to_draft(conn, 60, None, 24)
    assert [(r["id"], r["title"], r["job_url"]) for r in drafts] == [
        ("hn:board", "Senior Data Engineer", "https://jobs.ashbyhq.com/acme/90b59408-db83")]
    assert "Apply there: https://jobs.ashbyhq.com/acme/90b59408-db83" in leads.job_date_line(drafts[0])


def test_posts_once_dropped_for_their_own_age_are_looked_at_again(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    item = post("Acme | Senior Backend Engineer | New York, NY | ONSITE | $180k-$220k", hours=48)
    leads.add_hn(conn, [item], SEARCH)
    conn.execute("UPDATE leads SET status = 'filtered', filter_reason = 'stale'")
    assert leads.authors_to_look_up(conn, [item], SEARCH) == ["founder"]
    assert leads.add_hn(conn, [item], SEARCH) == (1, 1)
    assert conn.execute("SELECT status FROM leads").fetchone()[0] == "pending"


def test_yc_messages_off_keeps_boards_but_writes_to_no_one(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    companies = [{"slug": "board", "name": "Board", "status": "Active", "all_locations": "New York, NY, USA"},
                 {"slug": "none", "name": "None", "status": "Active", "all_locations": "New York, NY, USA"}]
    found = [(companies[0], "ashby", "board"), (companies[1], None, None)]
    leads.add_yc(conn, companies, found, set(), SEARCH, messages=False)
    rows = dict(conn.execute("SELECT id, filter_reason FROM leads").fetchall())
    assert rows == {"yc:board": "has_board", "yc:none": "messages_off"}
    assert conn.execute("SELECT ats FROM boards WHERE company_key = 'board'").fetchone()[0] == "ashby"


def test_candidate_details_for_posts_that_ask():
    facts = {"location": "New York, NY", "us_citizen": True}
    assert outreach.candidate_details(facts) == "based in New York, NY; US citizen, no sponsorship needed."
    assert outreach.candidate_details({}) == ""


def test_relocation_is_mentioned_only_for_jobs_in_that_city():
    facts = {"location": "San Jose, CA", "relocating_to": "New York", "us_citizen": True}
    assert outreach.candidate_details(facts, "NYC (Midtown)") == (
        "based in San Jose, CA, relocating to New York; US citizen, no sponsorship needed.")
    assert outreach.candidate_details(facts, "San Francisco, CA").startswith("based in San Jose, CA;")
    resume = {"contact": "San Jose, CA | me@example.com"}
    assert tailor.with_relocation(resume, "New York, NY", facts)["contact"] == (
        "San Jose, CA (relocating to New York) | me@example.com")
    assert tailor.with_relocation(resume, "Remote", facts) is resume
    assert tailor.with_relocation(resume, "New York, NY", {}) is resume
