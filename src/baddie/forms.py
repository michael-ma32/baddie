"""Reads public application forms to see what they ask for. It never submits anything."""

import html as html_lib
import re
from dataclasses import dataclass, field

import httpx

from .sources import USER_AGENT

ASHBY_URL = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting"
ASHBY_QUERY = """query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) {
  jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, jobPostingId: $jobPostingId) {
    applicationForm { sections { fieldEntries { field isRequired descriptionHtml } } }
    surveyForms { sections { fieldEntries { field isRequired descriptionHtml } } }
  }
}"""
COVER_LETTER = re.compile(r"cover letter", re.I)
# Help text that mentions a cover letter only to say it is not wanted.
NO_COVER_LETTER = re.compile(
    r"\b(?:no|not|without|don.?t|instead of|rather than)\b[^.;]{0,40}cover letter|"
    r"cover letters?\b[^.;]{0,20}(?:\bnot|n.t)\b", re.I)
RESUME_FILE = re.compile(r"resume|\bcv\b", re.I)
LEVER_LABEL = re.compile(r"application-label[^>]*>\s*(?:<[^>]+>\s*)*([^<]+)")
LEVER_FIELDS = {"name": "Full name", "email": "Email", "phone": "Phone", "location": "Current location",
                "urls[LinkedIn]": "LinkedIn URL", "urls[GitHub]": "GitHub URL"}
GREENHOUSE_KINDS = {"input_text": "text", "textarea": "long", "input_file": "file",
                    "multi_value_single_select": "select", "multi_value_multi_select": "multi"}
ASHBY_KINDS = {"String": "text", "Email": "text", "Phone": "text", "Url": "text", "LongText": "long",
               "File": "file", "Location": "location", "ValueSelect": "select",
               "MultiValueSelect": "multi", "Boolean": "yesno", "EducationHistory": "education"}
AI_POLICY = re.compile(
    r"\b(?:without|do not use|don't use|not use|no|avoid|refrain from using)\s+"
    r"(?:the\s+use\s+of\s+|using\s+|any\s+)?(?:ai\b|a\.i\.|chatgpt|llms?\b|generative ai)|"
    r"\b(?:not|never)\s+(?:be\s+)?(?:written|generated)\s+(?:by|with|using)\s+(?:ai\b|chatgpt)|"
    r"\b(?:ai|chatgpt)[- ]generated\s+(?:answers|responses|applications|cover letters)\b.{0,40}\b(?:not|disqualif|reject)|"
    r"\bai usage attestation\b",
    re.I,
)


@dataclass
class Question:
    key: str
    label: str
    kind: str  # text, long, file, select, multi, yesno, location, education, or other
    required: bool = False
    options: list[str] = field(default_factory=list)
    takes_letter: bool = False  # a file field whose help text, not its label, asks for a cover letter


@dataclass
class Form:
    readable: bool
    cover_letter: str | None = None  # "required", "optional", or None
    questions: list[str] = field(default_factory=list)
    fields: list[Question] = field(default_factory=list)
    captcha: bool = False
    notes: list[str] = field(default_factory=list)  # help text shown under the questions


def greenhouse_questions(items: list[dict]) -> list[Question]:
    questions = []
    for item in items or []:
        label = (item.get("label") or "").strip()
        for entry in item.get("fields") or []:
            name, kind = str(entry.get("name")), entry.get("type")
            if kind == "input_hidden" or name.endswith("_text") and name in ("resume_text", "cover_letter_text"):
                continue
            if name == "location":
                name, kind = "candidate-location", "location"
            options = [str(v.get("label")) for v in entry.get("values") or []]
            questions.append(Question(name, label, GREENHOUSE_KINDS.get(kind, kind if kind == "location" else "other"),
                                      bool(item.get("required")), options))
    return questions


def parse_greenhouse_form(data: dict) -> Form:
    labels, cover = [], None
    for question in data.get("questions") or []:
        label = question.get("label") or ""
        labels.append(label)
        names = [str(f.get("name")) for f in question.get("fields") or []]
        if COVER_LETTER.search(label) or "cover_letter" in names:
            cover = "required" if question.get("required") else "optional"
    fields = greenhouse_questions(data.get("questions")) + greenhouse_questions(data.get("location_questions"))
    for section in data.get("compliance") or []:
        fields += greenhouse_questions(section.get("questions"))
    demographic = data.get("demographic_questions") or {}
    for item in demographic.get("questions") or []:
        options = [str(o.get("label")) for o in item.get("answer_options") or []]
        fields.append(Question(str(item.get("id")), (item.get("label") or "").strip(), "select",
                               bool(item.get("required")), options))
    return Form(True, cover, labels, fields)


def plain_text(markup: str | None) -> str:
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", markup or "")).split())


def help_asks_for_letter(question: Question, note: str) -> bool:
    return (question.kind == "file" and not RESUME_FILE.search(f"{question.key} {question.label}")
            and bool(COVER_LETTER.search(note)) and not NO_COVER_LETTER.search(note))


def parse_ashby_form(data: dict) -> Form:
    posting = data["data"]["jobPosting"]
    # Survey forms hold the voluntary self-identification questions, which can still be required.
    forms = [posting["applicationForm"], *(posting.get("surveyForms") or [])]
    labels, fields, notes, cover, by_help = [], [], [], None, None
    for section in (section for form in forms for section in form["sections"]):
        for entry in section["fieldEntries"]:
            item = entry["field"]
            label = (item.get("title") or "").strip()
            required = bool(entry.get("isRequired"))
            labels.append(label)
            if COVER_LETTER.search(label):
                cover = "required" if required else "optional"
            options = [str(v.get("label")) for v in item.get("selectableValues") or []]
            fields.append(Question(str(item.get("path")), label, ASHBY_KINDS.get(item.get("type"), "other"),
                                   required, options))
            note = plain_text(entry.get("descriptionHtml"))
            if note:
                notes.append(note)
            if by_help is None and help_asks_for_letter(fields[-1], note):
                by_help = fields[-1]
    # A field labeled as the cover letter wins, so the letter is never attached twice.
    if cover is None and by_help:
        by_help.takes_letter = True
        cover = "required" if by_help.required else "optional"
    return Form(True, cover, labels, fields, notes=notes)


def parse_lever_form(html: str) -> Form:
    # Lever's generic "Additional information" box is not a request for a cover letter.
    labels = [label.strip() for label in LEVER_LABEL.findall(html) if "{" not in label]
    cover = "optional" if any(COVER_LETTER.search(label) for label in labels) else None
    fields = [Question("resume", "Resume/CV", "file", True)] if 'name="resume"' in html else []
    for name, label in LEVER_FIELDS.items():
        if f'name="{name}"' in html:
            fields.append(Question(name, label, "location" if name == "location" else "text", name != "phone"))
    standard = {"Resume/CV", "Current company", "GitHub URL", "Portfolio URL", "Additional information",
                *LEVER_FIELDS.values()}
    fields += [Question(label, label, "other", True) for label in dict.fromkeys(labels) if label not in standard]
    return Form(True, cover, labels, fields, captcha="h-captcha" in html)


def read_form(job_id: str, url: str) -> Form:
    """Returns the form, or an unreadable Form when the platform cannot be read right now."""
    ats, slug, posting_id = job_id.split(":", 2)
    try:
        with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=30, follow_redirects=True) as http:
            if ats == "greenhouse":
                response = http.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{posting_id}?questions=true")
                response.raise_for_status()
                return parse_greenhouse_form(response.json())
            if ats == "ashby":
                response = http.post(ASHBY_URL, json={
                    "operationName": "ApiJobPosting", "query": ASHBY_QUERY,
                    "variables": {"organizationHostedJobsPageName": slug, "jobPostingId": posting_id},
                })
                response.raise_for_status()
                return parse_ashby_form(response.json())
            if ats == "lever":
                response = http.get(url.rstrip("/") + "/apply")
                response.raise_for_status()
                return parse_lever_form(response.text)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    return Form(False)


def forbids_ai(description: str, form: Form) -> bool:
    return bool(AI_POLICY.search(" ".join([description, *form.questions, *form.notes])))


def wants_cover_letter(form: Form, mode: str) -> bool:
    return form.cover_letter == "required" or (form.cover_letter == "optional" and mode == "any")
