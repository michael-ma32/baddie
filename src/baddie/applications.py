"""Prepares application packages, tracks their status, and builds the daily list."""

import json
import re
import shutil
import tomllib
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

from . import answers, cover_letter, forms, outreach, resume_doc, sources, tailor
from . import db, leads
from .db import now
from .scorer import AccountError

STATUSES = ("ready", "needs_you", "applied", "skipped")


def load_facts(path: Path, profile_path: Path | None = None) -> dict:
    with open(path, "rb") as file:
        facts = tomllib.load(file)
    if profile_path is not None and profile_path.exists():
        facts["side_projects"] = side_projects(profile_path.read_text(encoding="utf-8"))
    return facts


def side_projects(profile: str) -> str:
    """The profile's "Side projects" section: the candidate's own work that drafts may describe."""
    match = re.search(r"^## Side projects\s*\n(.*?)(?=^## |\Z)", profile, re.M | re.S)
    return match.group(1).strip() if match else ""


def prepare_letter(conn, config, client, job, form, outcome, folder: Path, person: str,
                   projects: str = "") -> tuple[str, float, Path | None]:
    if not form.readable:
        return "Could not read this application form, so no letter was drafted. Check it yourself.", 0.0, None
    if not forms.wants_cover_letter(form, config["application"]["cover_letters"]):
        return "This application does not ask for one.", 0.0, None
    if forms.forbids_ai(job["description"], form):
        return "NEEDS YOU: the application asks for a cover letter but restricts AI use, so write this yourself.", 0.0, None
    try:
        letter = cover_letter.draft(conn, client, config["models"]["tailor"], config["budget"]["monthly_limit_usd"],
                                    outcome["resume"], job, set(outcome["lacking"]), projects)
    except tailor.TailorError as error:
        return f"NEEDS YOU: no letter was drafted. {error}", 0.0, None
    if letter["paragraphs"] is None:
        return f"NEEDS YOU: the draft failed its checks. {' '.join(letter['problems'])}", letter["cost"], None
    path = folder / f"{person}_Cover_Letter.pdf"
    pages = resume_doc.render_cover_letter(outcome["resume"], job["company"], letter["paragraphs"], path)
    fit = "" if pages == 1 else f" It runs {pages} pages, so shorten it."
    return f"Drafted {path.name} because this application's cover letter field is {form.cover_letter}.{fit}", letter["cost"], path


def answers_markdown(plan: list[dict]) -> str:
    lines = ["## Application answers", ""]
    needs = [item for item in plan if item["action"] == "needs_you"]
    drafted = [item for item in plan if item["action"] == "draft"]
    filled = [item for item in plan if item["action"] == "fill" and not str(item["value"]).startswith("@")]
    if needs:
        lines += ["### Needs you", ""] + [f"- **{item['label']}**: {item['reason']}" for item in needs] + [""]
        for item in needs:
            if item["value"]:  # An unfinished draft, kept as a starting point.
                lines += [f"**Unfinished draft: {item['label']}**", "", item["value"], ""]
    if drafted:
        lines += ["### Drafted answers (review and personalize)", ""]
        for item in drafted:
            lines += [f"**{item['label']}**", "", item["value"], ""]
    if filled:
        lines += ["### Standard answers", ""] + [f"- {item['label']}: {item['value']}" for item in filled] + [""]
    return "\n".join(lines)


def blockers(form, plan: list[dict]) -> list[str]:
    reasons = [] if form.readable and form.fields else ["Could not read the application form"]
    if form.captcha:
        reasons.append("Form shows a CAPTCHA")
    reasons += [f"{item['label'][:70]}: {item['reason']}" for item in plan if item["action"] == "needs_you"]
    return reasons


def record(conn, job_id: str, status: str, folder: str, reasons: list[str]) -> None:
    conn.execute(
        """INSERT INTO applications (job_id, status, folder, reasons, prepared_at, updated_at) VALUES (?,?,?,?,?,?)
           ON CONFLICT(job_id) DO UPDATE SET status=excluded.status, folder=excluded.folder,
           reasons=excluded.reasons, updated_at=excluded.updated_at""",
        (job_id, status, folder, json.dumps(reasons), now(), now()),
    )
    conn.commit()


def prepare(conn, config, client, job, resumes: dict, vocab: set[str], track: str, root: Path, facts: dict) -> dict:
    """Builds the resume, letter, and answers for one job. Sends nothing.
    If the account stops working partway, the unfinished package is removed, so a later run builds it whole."""
    folder = tailor.output_dir(root, job)
    try:
        return build_package(conn, config, client, job, resumes, vocab, track, folder, facts)
    except AccountError:
        shutil.rmtree(folder, ignore_errors=True)  # This call made the folder, so nothing of the user's is in it.
        raise


def is_yc_job(job_id: str) -> bool:
    """A job on YC's own job board. You apply there with your YC account, so BADDIE cannot fill the form."""
    return job_id.startswith(f"{sources.WAAS_ATS}:")


def build_package(conn, config, client, job, resumes: dict, vocab: set[str], track: str, folder: Path,
                  facts: dict) -> dict:
    other = resumes["fullstack" if track == "backend" else "backend"]
    limit, model = config["budget"]["monthly_limit_usd"], config["models"]["tailor"]
    outcome = tailor.tailor(conn, client, model, limit, resumes[track], job, vocab, other)
    outcome["resume"] = tailor.with_relocation(outcome["resume"], job["location"], facts)
    person = resumes[track]["name"].title().replace(" ", "_")
    resume_path = folder / f"{person}_Resume.pdf"
    pages = resume_doc.render(outcome["resume"], resume_path)
    if is_yc_job(job["id"]):
        return build_yc_package(conn, config, client, job, track, folder, facts, outcome, resume_path, pages)

    form = forms.read_form(job["id"], job["url"])
    note, letter_cost, letter_path = prepare_letter(conn, config, client, job, form, outcome, folder, person,
                                                   facts.get("side_projects", ""))
    ai_restricted = forms.forbids_ai(job["description"], form)
    plan = answers.plan_form(form.fields, facts, ai_restricted, letter_path is not None, job["company"])
    answer_cost = 0.0
    try:
        answer_cost = answers.draft_answers(conn, client, model, limit, plan, outcome["resume"], job,
                                            set(outcome["lacking"]), facts.get("side_projects", ""))
    except tailor.TailorError as error:
        for item in plan:
            if item.action == "draft":
                item.action, item.reason = "needs_you", f"No draft was made. {error}"
    plan_data = answers.plan_to_dicts(plan)
    reasons = blockers(form, plan_data)
    if note.startswith("NEEDS YOU"):
        reasons.append(f"Cover letter: {note.removeprefix('NEEDS YOU: ')}")
    if pages > 1:
        reasons.append(f"Resume is {pages} pages")

    review = tailor.review_markdown(job, track, outcome, note)
    (folder / "review.md").write_text(f"{review}\n{answers_markdown(plan_data)}", encoding="utf-8")
    (folder / "application.json").write_text(json.dumps({
        "job_id": job["id"], "company": job["company"], "title": job["title"], "url": job["url"],
        "resume": resume_path.name, "cover_letter": letter_path.name if letter_path else None, "plan": plan_data,
    }, indent=1, ensure_ascii=False), encoding="utf-8")
    status = "needs_you" if reasons else "ready"
    record(conn, job["id"], status, folder.name, reasons)
    outcome["cost"] += letter_cost + answer_cost
    return {"status": status, "folder": folder, "reasons": reasons, "note": note, "outcome": outcome,
            "resume": resume_path, "pages": pages}


def contact_first_names(job) -> list[str]:
    contact = (job["contact"] if "contact" in job.keys() else None) or ""
    return [name.split()[0] for name in contact.split(";") if name.strip()]


def yc_greeting(job) -> str:
    """Greets every founder YC lists, or the team when YC lists no one."""
    names = contact_first_names(job)
    if len(names) > 2:
        return f"Hi {', '.join(names[:-1])}, and {names[-1]},"
    return f"Hi {' and '.join(names) or job['company'] + ' team'},"


def greeting_check(job) -> str:
    names = contact_first_names(job)
    if len(names) > 1:
        return ("The greeting names every founder YC lists, because the public page doesn't say which one gets the "
                "message. You can trim it to the founder the message box names.")
    if names:
        return f"The greeting uses {job['contact']}. If the message box names someone else, change the name."
    return "YC lists no founder for this company, so the note greets the team."


def build_yc_package(conn, config, client, job, track: str, folder: Path, facts: dict, outcome: dict,
                     resume_path: Path, pages: int) -> dict:
    """A YC job: the tailored resume and a short note to the founder, which you paste into YC's form."""
    limit, model = config["budget"]["monthly_limit_usd"], config["models"]["tailor"]
    lacking = set(outcome["lacking"])
    try:
        message = outreach.draft(conn, client, model, limit, outcome["resume"], {**dict(job), "source": "waas",
                                                                                 "hiring": 1}, lacking, facts)
    except tailor.TailorError as error:
        message = {"paragraphs": None, "problems": [str(error)], "cost": 0.0}
    reasons = [f"Apply on YC's job board with your YC account: {job['url']}"]
    if message["paragraphs"] is None:
        note = "No note passed the checks, so write a short one yourself:\n\n" + \
            "\n".join(f"- {problem}" for problem in message["problems"])
        reasons.append("Write the note to the founder yourself")
    else:
        note = "\n\n".join([yc_greeting(job), *message["paragraphs"],
                            "Best,\n" + "\n".join(outreach.signature(facts))])
    if pages > 1:
        reasons.append(f"Resume is {pages} pages")
    (folder / "note.md").write_text(
        f"# Note to the founder: {job['title']} at {job['company']}\n\n"
        f"Apply here, signed in with your YC account: {job['url']}\n"
        f"Paste this into the message box, attach {resume_path.name}, and answer any other questions yourself.\n"
        f"{greeting_check(job)}\n\n"
        f"---\n\n{note}\n", encoding="utf-8")
    review = tailor.review_markdown(job, track, outcome, "Not used: YC's form takes a short note instead (note.md).")
    (folder / "review.md").write_text(review, encoding="utf-8")
    (folder / "application.json").write_text(json.dumps({
        "job_id": job["id"], "company": job["company"], "title": job["title"], "url": job["url"],
        "resume": resume_path.name, "cover_letter": None, "note": "note.md", "plan": [],
    }, indent=1, ensure_ascii=False), encoding="utf-8")
    record(conn, job["id"], "needs_you", folder.name, reasons)
    outcome["cost"] += message["cost"]
    return {"status": "needs_you", "folder": folder, "reasons": reasons,
            "note": "Drafted note.md, a short note to the founder for YC's form.", "outcome": outcome,
            "resume": resume_path, "pages": pages}


def carry_over_drafts(plan: list, old_plan: list[dict]) -> None:
    """Keeps answers already drafted. A question with no draft yet goes to the user. Costs nothing."""
    old = {item["key"]: item for item in old_plan}
    for item in plan:
        if item.action != "draft":
            continue
        previous = old.get(item.key, {})
        if previous.get("value") and answers.has_placeholder(previous["value"]):
            item.action, item.value, item.reason = "needs_you", previous["value"], answers.PLACEHOLDER_REASON
        elif previous.get("action") == "draft" and previous.get("value"):
            item.value = previous["value"]
        else:
            item.action = "needs_you"
            item.reason = previous.get("reason") or "No draft was made for this question. Write it yourself."


def replan(conn, job, folder: Path, facts: dict, old_reasons: list[str]) -> dict | None:
    """Re-reads the form and re-applies answers.toml to a prepared package without calling Claude.
    Returns None when the form cannot be read right now."""
    form = forms.read_form(job["id"], job["url"])
    if not form.readable:
        return None
    package_path = folder / "application.json"
    package = json.loads(package_path.read_text(encoding="utf-8"))
    ai_restricted = forms.forbids_ai(job["description"], form)
    plan = answers.plan_form(form.fields, facts, ai_restricted, package.get("cover_letter") is not None, job["company"])
    carry_over_drafts(plan, package["plan"])
    plan_data = answers.plan_to_dicts(plan)
    # Cover letter and page-count problems come from prepare and do not change here.
    reasons = blockers(form, plan_data) + [r for r in old_reasons if r.startswith(("Cover letter:", "Resume is"))]

    package["plan"] = plan_data
    package_path.write_text(json.dumps(package, indent=1, ensure_ascii=False), encoding="utf-8")
    review_path = folder / "review.md"
    review = review_path.read_text(encoding="utf-8").split("\n## Application answers")[0]
    review_path.write_text(f"{review}\n{answers_markdown(plan_data)}", encoding="utf-8")
    status = "needs_you" if reasons else "ready"
    record(conn, job["id"], status, folder.name, reasons)
    return {"status": status, "reasons": reasons}


def jobs_to_prepare(conn, min_score: int, limit: int | None = None, max_age_hours: float = 24) -> list:
    """Startups first, then the newest postings, then preferred location, then best score.
    Postings older than max_age_hours are left out. No limit means every match."""
    return conn.execute(
        f"""SELECT j.* FROM jobs j LEFT JOIN applications a ON a.job_id = j.id
           WHERE j.status = 'scored' AND j.score >= ? AND a.job_id IS NULL AND {db.FRESH_AT} >= ?
           ORDER BY {db.IS_STARTUP} DESC, {db.FRESH_AT} DESC, j.location_rank, j.score DESC LIMIT ?""",
        (min_score, db.fresh_cutoff(max_age_hours), -1 if limit is None else limit),
    ).fetchall()


def package_folder(root: Path, stored: str) -> Path:
    """Finds a package on any computer, including rows saved with a full Windows path."""
    return root / PureWindowsPath(stored).name


def load_package(folder: Path) -> tuple[dict, dict[str, Path]]:
    package = json.loads((folder / "application.json").read_text(encoding="utf-8"))
    files = {"@resume": folder / package["resume"]}
    if package.get("cover_letter"):
        files["@cover_letter"] = folder / package["cover_letter"]
    return package, files


def mark(conn, job_id: str, status: str) -> None:
    stamp = now()
    applied_at = stamp if status == "applied" else None
    updated = conn.execute(
        "UPDATE applications SET status=?, applied_at=COALESCE(?, applied_at), updated_at=? WHERE job_id=?",
        (status, applied_at, stamp, job_id),
    )
    if updated.rowcount == 0:
        conn.execute(
            "INSERT INTO applications (job_id, status, reasons, prepared_at, applied_at, updated_at) VALUES (?,?,?,?,?,?)",
            (job_id, status, "[]", stamp, applied_at, stamp),
        )
    conn.commit()


def is_today(stamp: str | None, today=None) -> bool:
    if not stamp:
        return False
    moment = datetime.fromisoformat(stamp)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone().date() == (today or datetime.now().astimezone().date())


def spend_line(conn, day, budget_usd: float | None = None) -> str:
    """What Claude calls cost today and this month, from the same usage table the budget cap counts."""
    rows = conn.execute("SELECT ts, cost_usd FROM usage WHERE ts >= ?", (db.month_start(),)).fetchall()
    month = sum(row["cost_usd"] for row in rows)
    today = sum(row["cost_usd"] for row in rows if is_today(row["ts"], day))
    budget = f" of your ${budget_usd:.2f} monthly budget" if budget_usd else ""
    return f"API spend: ${today:.2f} today, ${month:.2f} this month{budget}."


def daily_list(conn, today=None, min_score: int | None = None, budget_usd: float | None = None) -> str:
    """Packages whose score has since fallen below min_score, for example after a rescore, get their own section."""
    rows = conn.execute(
        """SELECT a.*, j.company, j.title, j.url, j.score FROM applications a JOIN jobs j ON j.id = a.job_id
           ORDER BY j.score DESC"""
    ).fetchall()
    day = today or datetime.now().astimezone().date()
    applied = [r for r in rows if r["status"] == "applied" and is_today(r["applied_at"], day)]
    below = [r for r in rows if r["status"] in ("needs_you", "ready") and min_score is not None
             and r["score"] is not None and r["score"] < min_score]
    needs = [r for r in rows if r["status"] == "needs_you" and r not in below]
    ready = [r for r in rows if r["status"] == "ready" and r not in below]
    skipped = [r for r in rows if r["status"] == "skipped" and is_today(r["updated_at"], day)]
    lines = [f"# BADDIE daily list: {day:%A, %B} {day.day}, {day.year}", "",
             f"{len(applied)} applied today, {len(needs)} need you, {len(ready)} ready to review, {len(below)} below your cutoff, {len(skipped)} skipped today.", "",
             spend_line(conn, day, budget_usd), ""]

    def entry(row) -> str:
        return f"- **{row['company']}**, {row['title']} (score {row['score']}): {row['url']}"

    lines += [f"## Applied today ({len(applied)})", ""]
    for row in applied:
        moment = datetime.fromisoformat(row["applied_at"]).astimezone()
        lines.append(f"{entry(row)} at {moment:%I:%M %p}")
    lines += ["", f"## Needs you ({len(needs)})", ""]
    for row in needs:
        lines.append(entry(row))
        lines += [f"  - {reason}" for reason in json.loads(row["reasons"] or "[]")]
        if is_yc_job(row["job_id"]):
            lines.append(f"  - Note and resume: private/applications/{row['folder']}/")
            lines.append(f"  - After you apply: `uv run baddie mark {row['job_id']} applied`")
        else:
            lines.append(f"  - Open it: `uv run baddie fill {row['job_id']}`")
    lines += ["", f"## Ready for your review ({len(ready)})", ""]
    for row in ready:
        lines.append(entry(row))
        lines.append(f"  - Open it: `uv run baddie fill {row['job_id']}`")
    if below:
        lines += ["", f"## Below your cutoff of {min_score} ({len(below)})", "",
                  "These scored lower after they were prepared. Apply anyway, or skip them.", ""]
        for row in below:
            lines.append(entry(row))
            lines.append(f"  - Apply anyway: {row['url']}" if is_yc_job(row["job_id"])
                         else f"  - Apply anyway: `uv run baddie fill {row['job_id']}`")
            lines.append(f"  - Skip: `uv run baddie mark {row['job_id']} skipped`")
    lines += ["", f"## Skipped today ({len(skipped)})", ""] + [entry(row) for row in skipped]
    outreach, waiting, contacted = leads.daily_lines(conn, lambda stamp: is_today(stamp, day))
    lines[2] += f" {waiting} founders to reach out to, {contacted} contacted today."
    return "\n".join(lines + outreach) + "\n"
