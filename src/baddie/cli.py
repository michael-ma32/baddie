import argparse
import asyncio
import json
import os
import sys
import tomllib
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anthropic
from dotenv import load_dotenv

from . import account, applications, db, filler, filters, leads, outreach, scheduler, scorer, sources, tailor

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = ROOT / "data" / "baddie.db"
PROFILE_PATH = ROOT / "private" / "profile.md"
RESUMES_PATH = ROOT / "private" / "resumes"
APPLICATIONS_PATH = ROOT / "private" / "applications"
DAILY_PATH = ROOT / "private" / "daily"
ANSWERS_PATH = ROOT / "private" / "answers.toml"
LOGS_PATH = ROOT / "private" / "logs"
OUTREACH_PATH = ROOT / "private" / "outreach"
LOCK_PATH = ROOT / "data" / "auto.lock"
LAST_RUN_PATH = ROOT / "data" / "last_run.txt"  # When the last unattended run that finished started.
ACCOUNT_NOTICE_PATH = ROOT / "data" / "account_notice.txt"  # The account problem you were last told about.
RETRY_MISSING_BOARD_DAYS = 7
LOW_BUDGET_USD = 1.00  # Under this, a scheduled run warns you. One package costs about $0.16.
LOCATION_NAMES = {1: "New York", 2: "San Francisco", 3: "South Bay", 4: "US/Remote", 5: "Non-US"}


def load_config() -> dict:
    with open(ROOT / "config.toml", "rb") as file:
        return tomllib.load(file)


def sync_watchlist(conn, config) -> None:
    for item in config.get("watchlist", []):
        if item["ats"] not in sources.ENDPOINTS:
            sys.exit(f"Unknown ats '{item['ats']}' for {item['name']} in config.toml")
        conn.execute(
            "INSERT OR REPLACE INTO boards (company_key, name, ats, slug, source, checked_at) VALUES (?, ?, ?, ?, 'watchlist', ?)",
            (f"watch:{item['ats']}:{item['slug']}", item["name"], item["ats"], item["slug"], db.now()),
        )
    conn.commit()


def cmd_discover(conn, config, args) -> None:
    cutoff = (datetime.now(UTC) - timedelta(days=RETRY_MISSING_BOARD_DAYS)).isoformat()
    known = {
        row[0] for row in conn.execute(
            "SELECT company_key FROM boards WHERE ats IS NOT NULL OR checked_at > ?", (cutoff,)
        )
    }
    hiring, results = asyncio.run(sources.discover(known, args.limit))
    found = 0
    for company, ats, slug in results:
        found += ats is not None
        conn.execute(
            "INSERT OR REPLACE INTO boards (company_key, name, ats, slug, source, checked_at) VALUES (?, ?, ?, ?, 'yc', ?)",
            (company["slug"], company["name"], ats, slug, db.now()),
        )
    conn.executemany("UPDATE boards SET team_size = ? WHERE company_key = ? AND source = 'yc'",
                     [(team_size(c), c["slug"]) for c in hiring if c.get("slug")])
    startups = db.mark_startups(conn, config["search"]["startup_max_team_size"])
    print(f"Checked {len(results)} YC companies and matched {found} job boards. {startups} boards are startups.")


def team_size(company: dict) -> int | None:
    try:
        return int(company.get("team_size"))
    except (TypeError, ValueError):
        return None


def classify(job: sources.Job, search: dict) -> tuple[str, str | None, int | None]:
    reason = filters.title_rejection(job.title)
    if reason:
        return "filtered", reason, None
    rank = filters.location_rank(job.location, search["include_non_us"])
    if rank is None:
        return "filtered", "location", None
    if filters.is_stale(job.posted_at, search["max_job_age_hours"]):
        return "filtered", "stale", rank
    if filters.below_salary(job.description, search["min_salary"]):
        return "filtered", "salary", rank
    return "pending", None, rank


def cmd_scan(conn, config, args=None) -> None:
    sync_watchlist(conn, config)
    skip = {name.lower() for name in config["search"].get("skip_companies", [])}
    boards = [tuple(r) for r in conn.execute("SELECT DISTINCT name, ats, slug FROM boards WHERE ats IS NOT NULL")
              if r[0].lower() not in skip and (r[2] or "").lower() not in skip]
    if not boards:
        print("No job boards yet. Run: uv run baddie discover")
        return
    jobs, failed = asyncio.run(sources.scan(boards))
    new, pending = save_jobs(conn, jobs, config["search"])
    db.mark_startups(conn, config["search"]["startup_max_team_size"])
    print(f"Scanned {len(boards)} boards ({failed} failed), {len(jobs)} open jobs, "
          f"{new} new, {pending} worth scoring.")
    if config["search"].get("yc_job_board", True):
        scan_yc_job_board(conn, config)


def save_jobs(conn, jobs: list, search: dict) -> tuple[int, int]:
    """Saves jobs not seen before, filtered. Returns how many were new and how many are worth scoring."""
    stamp = db.now()
    new = pending = 0
    for job in jobs:
        exists = conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job.id,)).fetchone()
        if exists:
            conn.execute("UPDATE jobs SET last_seen = ? WHERE id = ?", (stamp, job.id))
            continue
        status, reason, rank = classify(job, search)
        conn.execute(
            """INSERT INTO jobs (id, company, title, location, url, description, posted_at, first_seen,
               last_seen, status, filter_reason, location_rank, contact) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (job.id, job.company, job.title, job.location, job.url, job.description, filters.to_utc(job.posted_at),
             stamp, stamp, status, reason, rank, job.contact),
        )
        new += 1
        pending += status == "pending"
    conn.commit()
    return new, pending


def scan_yc_job_board(conn, config) -> None:
    """New jobs on YC's own job board. Its jobs are numbered in order, so only numbers above the newest one seen
    are checked, and any job found there was posted since the last run. The first run only finds where the
    numbers end: its jobs could be days old and the page gives no date, so none of them are saved."""
    state = db.get_state(conn, "waas")
    first = state is None
    state = state or {"last_found": sources.WAAS_SEED, "missed": []}
    result = asyncio.run(sources.scan_waas(state["last_found"], state["missed"]))
    # The setup walk's gaps are days old, so checking them again would only cost time.
    db.set_state(conn, "waas", {"last_found": result["last_found"], "missed": [] if first else result["missed"]})
    stopped = " It stopped early because YC could not be read, and picks up from there next run."         if result["error"] else ""
    if first:
        print(f"YC job board: set up. Checked {result['checked']} job numbers; the newest is "
              f"{result['last_found']}. From the next run on, every new job there is picked up.{stopped}")
        return
    new, pending = save_jobs(conn, result["jobs"], config["search"])
    print(f"YC job board: checked {result['checked']} job numbers, {len(result['jobs'])} jobs found, "
          f"{new} new, {pending} worth scoring.{stopped}")


def cmd_refilter(conn, config, args=None) -> None:
    """Re-apply filters to saved jobs after a rule or config change. Scored jobs are kept."""
    rows = conn.execute("SELECT * FROM jobs WHERE status != 'scored'").fetchall()
    for row in rows:
        job = sources.Job(row["id"], row["company"], row["title"], row["location"], row["url"],
                          row["description"], row["posted_at"])
        status, reason, rank = classify(job, config["search"])
        conn.execute("UPDATE jobs SET status=?, filter_reason=?, location_rank=? WHERE id=?",
                     (status, reason, rank, row["id"]))
    below = [row["id"] for row in conn.execute("SELECT id, description FROM jobs WHERE status = 'scored'")
             if filters.below_salary(row["description"], config["search"]["min_salary"])]
    conn.executemany("UPDATE jobs SET status='filtered', filter_reason='salary' WHERE id=?",
                     [(job_id,) for job_id in below])
    conn.commit()
    pending = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'pending'").fetchone()[0]
    print(f"Re-filtered {len(rows)} jobs. {pending} are worth scoring. "
          f"{len(below)} scored jobs removed for pay below the minimum.")


def cmd_score(conn, config, args=None) -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("Scoring skipped: add ANTHROPIC_API_KEY to the .env file.")
        return
    summary = scorer.score_pending(
        conn, PROFILE_PATH.read_text(encoding="utf-8"), config["models"]["screen"],
        config["budget"]["monthly_limit_usd"], config["search"]["max_scores_per_run"],
        config["search"]["max_job_age_hours"],
    )
    print(f"Scored {summary['scored']} jobs, {summary['failed']} failed. {spending(conn, config)}")
    if summary["stopped"]:
        print(f"Stopped: {summary['stopped']}")


def cmd_rescore(conn, config, args=None) -> None:
    """Scores current matches again, for example after profile.md changes. Applied and skipped jobs are left alone."""
    count = conn.execute(
        """UPDATE jobs SET status = 'pending' WHERE status = 'scored' AND score >= ?
           AND id NOT IN (SELECT job_id FROM applications WHERE status IN ('applied', 'skipped'))""",
        (config["search"]["min_score_to_show"],),
    ).rowcount
    conn.commit()
    print(f"Rescoring {count} matches.")
    cmd_score(conn, config)


def spending(conn, config) -> str:
    return f"Spent ${scorer.spent(conn):.4f} of ${config['budget']['monthly_limit_usd']:.2f} this month."


def posted_ago(posted_at: str | None, first_seen: str | None = None, now: datetime | None = None) -> str:
    moment = filters.parse_time(posted_at or first_seen)
    if moment is None:
        return posted_at or "date unknown"
    hours = int(((now or datetime.now(UTC)) - moment).total_seconds() // 3600)
    ago = ("under an hour ago" if hours < 1 else "1 hour ago" if hours == 1
           else f"{hours} hours ago" if hours < 48 else f"{hours // 24} days ago")
    return ago if posted_at else f"date unknown, first seen {ago}"


def cmd_top(conn, config, args) -> None:
    rows = conn.execute(
        f"""SELECT j.*, {db.IS_STARTUP} AS startup FROM jobs j
           WHERE j.status = 'scored' AND j.score >= ? AND {db.FRESH_AT} >= ?
           ORDER BY startup DESC, {db.FRESH_AT} DESC, j.location_rank, j.score DESC LIMIT ?""",
        (config["search"]["min_score_to_show"], db.fresh_cutoff(config["search"]["max_job_age_hours"]), args.count),
    ).fetchall()
    if not rows:
        print("No scored matches yet.")
    for row in rows:
        tag = " (YC startup)" if row["startup"] else ""
        print(f"\n[{row['score']}] {row['title']} at {row['company']}{tag}")
        print(f"    {LOCATION_NAMES.get(row['location_rank'])} | {row['level_fit']} | "
              f"use {row['resume_track']} resume | posted {posted_ago(row['posted_at'], row['first_seen'])}")
        print(f"    Why: {'; '.join(json.loads(row['reasons']))}")
        if json.loads(row["gaps"]):
            print(f"    Gaps: {'; '.join(json.loads(row['gaps']))}")
        print(f"    {row['url']}")
        print(f"    Prepare: uv run baddie prepare {row['id']}")


def load_resumes() -> tuple[dict, set[str]]:
    resumes = {
        name: json.loads((RESUMES_PATH / f"{name}.json").read_text(encoding="utf-8"))
        for name in ("backend", "fullstack")
    }
    vocab = tailor.vocabulary(*(tailor.resume_text(r) for r in resumes.values()),
                              PROFILE_PATH.read_text(encoding="utf-8"))
    return resumes, vocab


def min_score() -> int:
    return load_config()["search"]["min_score_to_show"]


def save_daily_list(conn) -> Path:
    path = DAILY_PATH / f"{datetime.now().astimezone():%Y-%m-%d}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(applications.daily_list(conn, min_score=min_score(), budget_usd=load_config()["budget"]["monthly_limit_usd"]), encoding="utf-8")
    return path


def cmd_prepare(conn, config, args) -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("Skipped: add ANTHROPIC_API_KEY to the .env file.")
    if args.job_id is not None:  # A blank id is a mistake, not a request to prepare the next batch.
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (args.job_id,)).fetchone()
        if job is None:
            sys.exit(f"No saved job with id {args.job_id}. Run: uv run baddie top")
        existing = conn.execute("SELECT status FROM applications WHERE job_id = ?", (args.job_id,)).fetchone()
        if existing and existing["status"] == "applied":
            sys.exit("You already applied to this job.")
        jobs = [job]
    else:
        jobs = applications.jobs_to_prepare(conn, config["search"]["min_score_to_show"], args.limit,
                                            config["search"]["max_job_age_hours"])
    if not jobs:
        print("No new matches to prepare.")
        return
    resumes, vocab = load_resumes()
    facts = applications.load_facts(ANSWERS_PATH, PROFILE_PATH)
    client = anthropic.Anthropic(timeout=180.0, max_retries=2)
    for job in jobs:
        track = args.track or job["resume_track"] or "backend"
        try:
            result = applications.prepare(conn, config, client, job, resumes, vocab, track, APPLICATIONS_PATH, facts)
        except tailor.TailorError as error:
            print(f"Stopped at {job['company']}: {error}")
            break
        outcome = result["outcome"]
        print(f"\n{job['title']} at {job['company']}: {result['status'].replace('_', ' ')}")
        if "keyword_total" in outcome:
            print(f"  Keywords {len(outcome['exact_before'])} -> {len(outcome['exact_after'])} of "
                  f"{outcome['keyword_total']}. Cover letter: {result['note']}")
        else:
            print(f"  {result['note']}")
        for reason in result["reasons"]:
            print(f"  Needs you: {reason}")
        print(f"  Cost ${outcome['cost']:.4f}. Files: {result['folder']}")
    print(f"\n{spending(conn, config)}")
    print(f"Daily list: {save_daily_list(conn)}")


def cmd_replan(conn, config, args) -> None:
    """Re-applies answers.toml to prepared packages. Free: it reads forms but never calls Claude."""
    facts = applications.load_facts(ANSWERS_PATH, PROFILE_PATH)
    rows = conn.execute(
        """SELECT a.folder, a.reasons AS app_reasons, j.* FROM applications a JOIN jobs j ON j.id = a.job_id
           WHERE a.status IN ('ready', 'needs_you') AND a.folder IS NOT NULL ORDER BY j.score DESC"""
    ).fetchall()
    for row in rows:
        folder = applications.package_folder(APPLICATIONS_PATH, row["folder"])
        old_reasons = json.loads(row["app_reasons"] or "[]")
        result = applications.replan(conn, row, folder, facts, old_reasons)
        if result is None:
            print(f"{row['company']}, {row['title']}: could not read the form right now, left unchanged.")
            continue
        print(f"{row['company']}, {row['title']}: {len(old_reasons)} -> {len(result['reasons'])} items need you "
              f"({result['status'].replace('_', ' ')})")
        for reason in result["reasons"]:
            print(f"    {reason}")
    print(f"Daily list: {save_daily_list(conn)}")


def cmd_fill(conn, config, args) -> None:
    row = conn.execute("SELECT * FROM applications WHERE job_id = ?", (args.job_id,)).fetchone()
    if row is None or not row["folder"]:
        sys.exit(f"Prepare it first: uv run baddie prepare {args.job_id}")
    if row["status"] == "applied":
        sys.exit("You already applied to this job.")
    if applications.is_yc_job(args.job_id):
        sys.exit(f"Apply on YC's job board with your YC account, using the note in "
                 f"{APPLICATIONS_PATH / row['folder']}. Then run: uv run baddie mark {args.job_id} applied")
    package, files = applications.load_package(applications.package_folder(APPLICATIONS_PATH, row["folder"]))
    print(f"Opening {package['title']} at {package['company']}. BADDIE will not click Submit.")
    filler.open_and_fill(package["job_id"], package["url"], package["plan"], files)
    if input("Did you submit this application? [y/N] ").strip().lower() in ("y", "yes"):
        applications.mark(conn, args.job_id, "applied")
        print("Marked as applied.")
    print(f"Daily list: {save_daily_list(conn)}")


def cmd_mark(conn, config, args) -> None:
    if leads.is_lead(args.job_id):
        status = "skipped" if args.status == "skipped" else "contacted"  # "applied" to a lead means you wrote.
        try:
            leads.mark(conn, args.job_id, status)
        except ValueError as error:
            sys.exit(str(error))
    elif args.status == "contacted":
        sys.exit("Only a lead (an id starting with hn: or yc:) can be marked contacted. Mark a job applied.")
    else:
        applications.mark(conn, args.job_id, args.status)
        status = args.status
    print(f"Marked as {status}. Daily list: {save_daily_list(conn)}")


def lead_settings(config) -> dict:
    return {"hacker_news": True, "yc_batches": 3, "yc_messages": True, "min_score": 60, "min_team_size": 3,
            "min_score_not_hiring": 101,
            "max_scores_per_run": 300, **config.get("leads", {})}


def cmd_leads(conn, config, args) -> None:
    """Finds startups to contact directly, scores them, and drafts messages. Sends nothing."""
    settings = lead_settings(config)
    for line in leads.find(conn, config):
        print(line)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("Scoring skipped: add ANTHROPIC_API_KEY to the .env file.")
        return
    summary = scorer.score_leads(conn, PROFILE_PATH.read_text(encoding="utf-8"), config["models"]["screen"],
                                 config["budget"]["monthly_limit_usd"], settings["max_scores_per_run"])
    print(f"Scored {summary['scored']} leads, {summary['failed']} failed. {spending(conn, config)}")
    if summary["stopped"]:
        print(f"Stopped: {summary['stopped']}")
    rows = leads.to_draft(conn, settings["min_score"], args.limit, config["search"]["max_job_age_hours"],
                          settings["min_team_size"], settings["min_score_not_hiring"])
    if not settings["yc_messages"]:
        rows = [row for row in rows if row["source"] != "yc"]
    if not rows:
        print("No new leads to write to.")
        return
    resumes, vocab = load_resumes()
    facts = applications.load_facts(ANSWERS_PATH, PROFILE_PATH)
    client = anthropic.Anthropic(timeout=180.0, max_retries=2)
    for lead in rows:
        result = outreach.prepare(conn, config, client, lead, resumes, vocab, facts, OUTREACH_PATH)
        if result["status"] == "stopped":
            print(f"Stopped at {lead['company']}: {result['reason']}")
            break
        print(f"\n{lead['company']}, {lead['title']} (score {lead['score']}): {result['status'].replace('_', ' ')}")
        for problem in result["problems"]:
            print(f"  Write it yourself: {problem}")
        print(f"  Contact: {lead['contact'] or 'not listed'}")
        label = "Draft" if result["status"] == "drafted" else "Notes"
        print(f"  Cost ${result['cost']:.4f}. {label}: {result['folder'] / 'message.md'}")
        fit = "" if result["pages"] == 1 else f" It runs {result['pages']} pages, so trim it."
        print(f"  Resume: {result['resume']}{fit}")
    print(f"\n{spending(conn, config)}")
    print(f"Daily list: {save_daily_list(conn)}")


def cmd_today(conn, config, args) -> None:
    print(applications.daily_list(conn, min_score=config["search"]["min_score_to_show"],
                                  budget_usd=config["budget"]["monthly_limit_usd"]))
    print(f"Saved to {save_daily_list(conn)}")


def cmd_run(conn, config, args) -> None:
    has_boards = conn.execute("SELECT 1 FROM boards WHERE ats IS NOT NULL LIMIT 1").fetchone()
    if not has_boards:
        args.limit = None
        cmd_discover(conn, config, args)
    cmd_scan(conn, config)
    cmd_score(conn, config)
    cmd_top(conn, config, args)


def count_matches(conn, config) -> tuple[int, int, int]:
    """Scored matches, prepared packages, and leads with a draft or notes so far, to tell what one run added."""
    matches = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'scored' AND score >= ?",
                           (config["search"]["min_score_to_show"],)).fetchone()[0]
    packages = conn.execute("SELECT COUNT(*) FROM applications WHERE folder IS NOT NULL").fetchone()[0]
    drafts = conn.execute("SELECT COUNT(*) FROM leads WHERE folder IS NOT NULL").fetchone()[0]
    return matches, packages, drafts


def cmd_auto(conn, config, args) -> None:
    """The scheduled run: scan, score, and prepare, then exit. Logs everything and never opens a window."""
    if args.scheduled and scheduler.already_ran(LAST_RUN_PATH):
        return  # A sign-in after today's run already happened. Nothing is logged, so the log stays readable.
    started = datetime.now()
    try:
        with scheduler.lock(LOCK_PATH), scheduler.logged(LOGS_PATH) as log:
            before = count_matches(conn, config)
            try:
                account.check(conn, config["models"]["screen"], config["budget"]["monthly_limit_usd"])
                account.clear_notice(ACCOUNT_NOTICE_PATH)
                cmd_scan(conn, config)
                cmd_score(conn, config)
                cmd_prepare(conn, config, argparse.Namespace(job_id=None, limit=args.limit, track=None))
                print()
                cmd_leads(conn, config, argparse.Namespace(limit=None))
            except scorer.AccountError as problem:  # Not recorded as a run, so it is retried once you fix it.
                _, packages, drafts = (after - start for after, start in zip(count_matches(conn, config), before))
                done = f"Ready before it stopped: {packages} applications and {drafts} founder leads." \
                    if packages or drafts else ""
                print(f"Run stopped: {problem} {done}".rstrip())
                if packages or drafts:
                    save_daily_list(conn)
                if account.first_notice_today(ACCOUNT_NOTICE_PATH, problem):
                    scheduler.notify(problem.title, f"{problem.fix} {done}".rstrip())
                raise SystemExit(1) from problem
            except BaseException as error:  # Includes sys.exit, such as a missing API key.
                if isinstance(error, KeyboardInterrupt):
                    raise
                traceback.print_exc()
                scheduler.notify("BADDIE run failed", f"Details are in private/logs/{log.name}")
                raise SystemExit(1) from error
            scheduler.record_run(LAST_RUN_PATH, started)  # Only a finished run counts, so a failed one is retried.
            print(f"Daily list: {save_daily_list(conn)}")  # Written even on a quiet day, so every day has one.
            new_matches, new_packages, new_drafts = (
                after - start for after, start in zip(count_matches(conn, config), before))
            print(f"Run finished: {new_matches} new matches, {new_packages} packages prepared, "
                  f"{new_drafts} founder leads ready. {spending(conn, config)}")
            if new_matches or new_packages or new_drafts:
                scheduler.notify(f"BADDIE: {new_packages} applications and {new_drafts} founder leads ready",
                                 f"{new_matches} new matches. Run: uv run baddie today")
            left = config["budget"]["monthly_limit_usd"] - scorer.spent(conn)
            if left < LOW_BUDGET_USD:
                scheduler.notify("BADDIE is nearly out of budget",
                                 f"${left:.2f} left this month. Raise monthly_limit_usd in config.toml to keep preparing.")
    except scheduler.Busy as busy:
        print(f"Skipped: {busy}")


def cmd_schedule(conn, config, args) -> None:
    if args.action == "install":
        print(scheduler.install(ROOT, LAST_RUN_PATH))
    elif args.action == "remove":
        print(scheduler.remove())
    else:
        print(scheduler.status(LAST_RUN_PATH))


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(prog="baddie", description="Find great-fit jobs early.")
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser("discover", help="match YC hiring companies to job boards")
    discover.add_argument("--limit", type=int)
    commands.add_parser("scan", help="fetch jobs and apply free filters")
    commands.add_parser("refilter", help="re-apply filters to saved jobs")
    commands.add_parser("score", help="score pending jobs with Claude")
    commands.add_parser("rescore", help="score current matches again after you change profile.md")
    for name, help_text in (("top", "show best matches"), ("run", "scan, score, and show matches")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--count", type=int, default=15)
    for name, help_text in (("prepare", "build resume, letter, and answers for new matches"),
                            ("tailor", "same as prepare, for one job")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("job_id", nargs="?" if name == "prepare" else None)
        command.add_argument("--limit", type=int, help="most matches to prepare (default: all)")
        command.add_argument("--track", choices=["backend", "fullstack"])
    commands.add_parser("replan", help="re-apply answers.toml to prepared applications (free)")
    fill = commands.add_parser("fill", help="fill a prepared application in a browser; you click Submit")
    fill.add_argument("job_id")
    mark = commands.add_parser("mark", help="record an application as applied or skipped")
    mark.add_argument("job_id")
    mark.add_argument("status", choices=["applied", "skipped", "contacted"])
    lead_command = commands.add_parser("leads", help="find startups to contact directly and draft messages to founders")
    lead_command.add_argument("--limit", type=int, help="most messages to draft (default: all)")
    commands.add_parser("today", help="show today's applications and what needs you")
    auto = commands.add_parser("auto", help="scan, score, and prepare in one unattended run (what the schedule runs)")
    auto.add_argument("--limit", type=int, help="most matches to prepare (default: all)")
    auto.add_argument("--scheduled", action="store_true",
                      help="skip if a run already finished since the last 9 AM or 9 PM (the schedule uses this)")
    schedule = commands.add_parser("schedule", help="run BADDIE on its own at 9 AM and 9 PM")
    schedule.add_argument("action", choices=["install", "remove", "status"], nargs="?", default="status")
    args = parser.parse_args()

    config = load_config()
    conn = db.connect(DB_PATH)
    handlers = {"discover": cmd_discover, "scan": cmd_scan, "refilter": cmd_refilter,
                "score": cmd_score, "rescore": cmd_rescore, "top": cmd_top, "run": cmd_run, "tailor": cmd_prepare,
                "prepare": cmd_prepare, "replan": cmd_replan, "fill": cmd_fill, "mark": cmd_mark, "today": cmd_today,
                "auto": cmd_auto, "schedule": cmd_schedule, "leads": cmd_leads}
    try:
        handlers[args.command](conn, config, args)
    except scorer.AccountError as problem:
        sys.exit(f"Stopped: {problem}")
