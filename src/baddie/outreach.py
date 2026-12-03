"""Drafts a short email to a startup's founder. BADDIE never sends it: you edit and send it yourself."""

import json
import re
from pathlib import Path

from . import leads, resume_doc, tailor
from .cover_letter import VOICE, letter_problems, voice_problems
from .tailor import TailorError, not_covered, request_json, resume_text, with_projects

MAX_OUTPUT_TOKENS = 3000
MAX_DESCRIPTION_CHARS = 12000
ATTEMPTS = 2
MIN_WORDS, MAX_WORDS = 50, 150
MAX_SUBJECT_WORDS = 10
VAGUE_LINK = re.compile(r"\b(?:close to|similar to|related to|in line with|aligns? with|aligned with|lines up with)\s+"
                        r"(?:what|the (?:work|kind|sort)|my|the things?)\b", re.I)
PARENTHETICAL = re.compile(r"\s*\([^)]*\)")

SCHEMA = {
    "type": "object",
    "properties": {
        "subject": {"type": "string"},
        "recipient_first_name": {"type": "string", "description": "Empty unless the text names the person writing it"},
        "paragraphs": {"type": "array", "items": {"type": "string"}},
        "interest_source": {"type": "string",
                            "description": "Exact words from the company text that the interest sentence is about"},
        "personal_message_request": {"type": "string", "description": "Exact words from the post, or empty"},
        "application_instructions": {"type": "array", "items": {"type": "string"},
                                     "description": "Exact words from the post, or empty"},
    },
    "required": ["subject", "recipient_first_name", "paragraphs", "interest_source", "personal_message_request",
                 "application_instructions"],
    "additionalProperties": False,
}

INSTRUCTIONS = f"""You draft a short cold email from one software engineer to a startup's founder or hiring engineer. The engineer will review it and send it under their own name, with their resume attached.

Return a subject line of at most 8 words and the body in 2 short paragraphs totaling 70 to 140 words. No greeting or sign-off, because both are added after your text.
Write it like a quick, real note, not a pitch:
- Start with who the candidate is in one plain sentence, such as their role and years of experience, and what they are writing about. If the text names an open role, name it once.
- Then one or two sentences on the most relevant thing they've done, tied to what the post says the team needs.
- Include one or two sentences on why this company's work interests the candidate. Pick one specific thing the text says the company is building or a specific problem it names, in a few plain words. Then give the reason: the concrete technical problem inside that work which the candidate has already solved in something they built, at work or in a side project, and what they built for it. Name the shared problem itself, for example keeping permissions consistent across many services, syncing a large directory without overloading it, or checking model output in code before trusting it. Saying the work is "close to", "similar to", or "related to" what they do is not a reason. It is not praise either: do not describe the product back, compliment it, or announce feelings. Put it in the second paragraph, never as the opening. Copy the words from the company text that this is about into interest_source, exactly as written.
- If the post asks applicants to include something, such as their location, work authorization, or an example, include it briefly and plainly. Use the candidate details given.
- End with one short, low-pressure line that leaves the next step to the reader, for example that the resume is attached and they'd be glad to talk if it seems like a fit. Vary the wording.
Set recipient_first_name only when the text says who wrote it, such as "I'm Adriaan, the founder". Otherwise leave it empty.
For a company with no job posting yet, do not claim they are hiring. Say the candidate would like to help if they expect to hire an engineer in the next few months. For a company YC lists as hiring, you may say you saw that YC lists them as hiring, but do not name a role.

For a Hacker News job post, also copy these out of the post word for word, exactly as written. Leave them empty for any other source.
personal_message_request: the sentence or phrase that asks people to write their message themselves, or not to use AI to write it. Do not include statements about the product, or about using AI in the job. If the post has one, leave subject and paragraphs empty.
application_instructions: each other request about how to apply or what to include, such as a subject line, a question to answer, a file format, or a place to mention. Leave out plain links and contact addresses that come with no such request. Leave out job requirements.

{VOICE}"""


def words(paragraphs: list[str]) -> int:
    return sum(len(p.split()) for p in paragraphs)


def message_problems(result: dict, paragraphs: list[str], description: str | None = None) -> list[str]:
    problems = []
    if description is not None and paragraphs and not quoted(result.get("interest_source", ""), description):
        problems.append("Base the interest sentence on something the company text actually says, and copy those "
                        "exact words into interest_source.")
    vague = VAGUE_LINK.search(" ".join(paragraphs))
    if vague:
        problems.append(f"\"{vague.group()}\" is not a reason. Name the technical problem the company's work shares "
                        "with something the candidate built.")
    count = words(paragraphs)
    if not MIN_WORDS <= count <= MAX_WORDS:
        problems.append(f"The body is {count} words. Keep it between {MIN_WORDS} and {MAX_WORDS}.")
    subject = result.get("subject", "").strip()
    if not subject or len(subject.split()) > MAX_SUBJECT_WORDS:
        problems.append(f"The subject must be 1 to {MAX_SUBJECT_WORDS} words.")
    return problems


def greeting_name(company: str) -> str:
    """The company as people say it: "Thunder Compute (YC S24)" is greeted as "Thunder Compute"."""
    return PARENTHETICAL.sub("", company).strip() or company


def recipient(result: dict, description: str) -> str:
    """Keep the name only if it really appears in the post, so the greeting never invents a person."""
    name = (result.get("recipient_first_name") or "").strip()
    return name if name and re.search(rf"\b{re.escape(name)}\b", description) else ""


def quoted(quote: str, description: str) -> bool:
    """Whether the post really says this, ignoring case, spacing, and curly quotes."""
    def plain(text: str) -> str:
        return " ".join(text.replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"').split()).casefold()
    return bool(plain(quote)) and plain(quote) in plain(description)


def candidate_details(facts: dict, location: str | None = None) -> str:
    """Location and work authorization, which posts often ask for and the resume does not say."""
    parts = []
    if facts.get("location"):
        moving = f", relocating to {facts['relocating_to']}" if tailor.relocating_for(location, facts) else ""
        parts.append(f"based in {facts['location']}{moving}")
    if facts.get("us_citizen"):
        parts.append("US citizen, no sponsorship needed")
    elif facts.get("authorized_to_work_in_us"):
        parts.append("authorized to work in the US" + (", needs sponsorship" if facts.get("needs_sponsorship") else
                                                         ", no sponsorship needed"))
    return "; ".join(parts) + "." if parts else ""


def draft(conn, client, model: str, limit_usd: float, resume: dict, lead, lacking: set[str],
          facts: dict | None = None) -> dict:
    """Returns the subject, greeting name, and paragraphs (None if checks still fail or the post asks people to write
    their own message), the problems, the post's application instructions, and the cost."""
    if lead["source"] == "hn":
        kind = "Hacker News job post"
    elif lead["source"] == "waas":
        kind = ("Job posted on Y Combinator's job board. This message goes to the founder with the application, "
                "so name the role")
    elif lead["hiring"]:
        kind = "New Y Combinator company that YC lists as hiring, with no specific posting found"
    else:
        kind = "New Y Combinator company with no job posting yet"
    content = (
        f"<company>\nSource: {kind}\nCompany: {lead['company']}\nRole: {lead['title']}\n"
        f"Location: {lead['location']}\n\n{lead['description'][:MAX_DESCRIPTION_CHARS]}\n</company>\n\n"
        f"<resume>\n{resume_text(resume)}\n</resume>"
    )
    projects = (facts or {}).get("side_projects", "")
    content = with_projects(content, projects)
    lacking = not_covered(lacking, projects)
    if lacking:
        content += f"\n\nThe candidate does not have: {', '.join(sorted(lacking))}."
    details = candidate_details(facts or {}, lead["location"])
    if details:
        content += f"\n\nCandidate details. Mention them only if the post asks applicants for them, and otherwise leave them out: {details}"
    cost, problems, asks = 0.0, [], []
    stopped = {"subject": None, "name": "", "paragraphs": None}
    for _ in range(ATTEMPTS):
        request = content
        if problems:
            request += "\n\nA previous draft was rejected. Fix these problems: " + " ".join(problems)
        result, call_cost = request_json(conn, client, model, limit_usd, INSTRUCTIONS, request, SCHEMA,
                                         "medium", MAX_OUTPUT_TOKENS)
        cost += call_cost
        paragraphs = [p.strip() for p in result["paragraphs"] if p.strip()]
        personal = ""
        if lead["source"] == "hn":
            personal = result["personal_message_request"].strip()
            asks = [q.strip() for q in result["application_instructions"] if quoted(q, lead["description"])]
        if personal and quoted(personal, lead["description"]):
            return {**stopped, "personal": True, "problems": [f'The post says: "{personal}"'], "asks": asks,
                    "cost": cost}
        problems = (letter_problems(paragraphs, resume, lacking, projects) + voice_problems(paragraphs, lead["company"])
                    + message_problems(result, paragraphs, lead["description"]))
        if personal:  # Never draft over a possible request, even one that was not copied exactly.
            problems.insert(0, "The post may ask for a message you write yourself, so read it. "
                               "personal_message_request must be exact words from the post, or empty.")
        if not problems:
            return {"subject": result["subject"].strip(), "name": recipient(result, lead["description"]),
                    "paragraphs": paragraphs, "problems": [], "asks": asks, "cost": cost}
    return {**stopped, "problems": problems, "asks": asks, "cost": cost}


def folder_name(lead) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", lead["company"].lower()).strip("-")[:40] or "company"
    return f"{slug}-{lead['id'].split(':', 1)[0]}"


def signature(facts: dict) -> list[str]:
    links = " | ".join(facts[key] for key in ("email", "linkedin", "github") if facts.get(key))
    return [line for line in (facts.get("full_name", ""), links) if line]


def message_markdown(lead, message: dict, facts: dict, resume_name: str = "", pages: int = 1) -> str:
    reasons, gaps = json.loads(lead["reasons"] or "[]"), json.loads(lead["gaps"] or "[]")
    lines = [
        f"# Reach out: {lead['company']}", "",
        f"- Lead: {lead['title']} ({leads.kind(lead)}), "
        f"score {lead['score']}",
        f"- Contact: {lead['contact'] or 'not listed'}",
        f"- {leads.job_date_line(lead)}" if leads.job_date_line(lead) else "",
        f"- Link: {lead['url']}",
    ]
    if lead["website"]:
        lines.append(f"- Website: {lead['website']}")
    lines += [f"- Why it fits: {'; '.join(reasons)}" if reasons else "", f"- Gaps: {'; '.join(gaps)}" if gaps else ""]
    lines += [f'- The post asks: "{ask}"' for ask in message.get("asks", [])]
    lines = [line for line in lines if line]
    attach = "Attach your resume."
    if resume_name:
        attach = f"Attach {resume_name} from this folder (resume_review.md shows what changed)."
    if resume_name and pages > 1:
        attach += f" It runs {pages} pages, so trim it first."
    lines += ["", f"{attach} BADDIE does not send this. After you send it, run:",
              f"`uv run baddie mark {lead['id']} contacted`", "", "---", ""]
    if message["paragraphs"] is None:
        lines += ["The post asks for a message you write yourself, so BADDIE did not draft one:"
                  if message.get("personal") else "No draft passed the checks, so write this one yourself:", ""]
        lines += [f"- {problem}" for problem in message["problems"]]
        return "\n".join(lines) + "\n"
    lines += [f"Subject: {message['subject']}", "", f"Hi {message['name'] or greeting_name(lead['company']) + ' team'},", ""]
    for paragraph in message["paragraphs"]:
        lines += [paragraph, ""]
    lines += ["Best,", *signature(facts)]
    return "\n".join(lines) + "\n"


def prepare(conn, config, client, lead, resumes: dict, vocab: set[str], facts: dict, root: Path) -> dict:
    """Tailors a resume to the lead, drafts the message, and saves both. Sends nothing.
    Nothing is written until every call has finished, so a run that stops partway leaves no half-made folder."""
    track = lead["resume_track"] or "backend"
    base = resumes.get(track, resumes["backend"])
    other = resumes.get("fullstack" if track == "backend" else "backend")
    model, limit = config["models"]["tailor"], config["budget"]["monthly_limit_usd"]
    try:
        outcome = tailor.tailor(conn, client, model, limit, base, lead, vocab, other)
    except TailorError as error:
        return {"status": "stopped", "reason": str(error), "cost": 0.0}
    lacking = tailor.forbidden_terms(lead["description"], [], vocab) | set(outcome["lacking"])
    try:
        message = draft(conn, client, model, limit, outcome["resume"], lead, lacking, facts)
    except TailorError as error:
        return {"status": "stopped", "reason": str(error), "cost": outcome["cost"]}
    folder = root / folder_name(lead)
    folder.mkdir(parents=True, exist_ok=True)
    resume_path = folder / f"{base['name'].title().replace(' ', '_')}_Resume.pdf"
    pages = resume_doc.render(tailor.with_relocation(outcome["resume"], lead["location"], facts), resume_path)
    (folder / "resume_review.md").write_text(
        tailor.review_markdown(lead, track, outcome, "Not needed: this is a direct message."), encoding="utf-8")
    (folder / "message.md").write_text(message_markdown(lead, message, facts, resume_path.name, pages), encoding="utf-8")
    status = "drafted" if message["paragraphs"] is not None else "needs_you"
    leads.record(conn, lead["id"], status, folder.name, message["problems"])
    return {"status": status, "folder": folder, "problems": message["problems"], "resume": resume_path,
            "pages": pages, "cost": outcome["cost"] + message["cost"]}
