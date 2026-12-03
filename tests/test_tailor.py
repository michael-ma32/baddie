import copy

import pytest
from pypdf import PdfReader

from baddie.cover_letter import CLOSING, draft, letter_problems, voice_problems
from baddie.forms import (
    Form,
    forbids_ai,
    parse_ashby_form,
    parse_greenhouse_form,
    parse_lever_form,
    wants_cover_letter,
)
from baddie.resume_doc import render, render_cover_letter
from baddie.tailor import (
    add_listed_skills,
    apply_tailoring,
    forbidden_terms,
    keyword_coverage,
    rejection,
    resume_text,
    unknown_terms,
    vocabulary,
)

ORIGINAL = "Built REST APIs in Java with PostgreSQL, cutting latency by 40% for 200+ analysts."
BASE = {
    "name": "TEST PERSON",
    "contact": "New York, NY",
    "experience": [{
        "company": "Acme", "location": "New York, NY", "dates": "2024 – 2026", "title": "Engineer",
        "bullets": [
            {"id": "one", "label": "APIs", "text": ORIGINAL},
            {"id": "two", "label": "Reliability", "text": "Raised JUnit coverage from 45% to 80%."},
        ],
    }],
    "skills": [{"label": "Tools", "items": ["Redis", "Java", "PostgreSQL"]}],
    "education": {"school": "UC", "location": "CA", "dates": "2016 – 2020", "degree": "B.S."},
}
VOCAB = vocabulary(resume_text(BASE))


def check(rewrite, forbidden=frozenset()):
    return rejection(ORIGINAL, rewrite, VOCAB, set(forbidden))


def test_allows_honest_rewording():
    assert check("Built Java REST APIs with PostgreSQL for 200+ analysts, cutting latency by 40%.") is None


def test_rejects_changed_or_dropped_metric():
    assert "number" in check("Built REST APIs in Java with PostgreSQL, cutting latency by 60% for 200+ analysts.")
    assert "number" in check("Built REST APIs in Java with PostgreSQL, cutting latency for 200+ analysts.")


def test_rejects_invented_technology():
    assert "Kafka" in check("Built REST APIs in Java and Kafka, cutting latency by 40% for 200+ analysts.")


def test_rejects_lowercase_skill_the_posting_named():
    result = check("Built REST APIs in Java and kafka, cutting latency by 40% for 200+ analysts.", {"Kafka"})
    assert "Kafka" in result


def test_rejects_large_growth():
    assert "too long" in check(ORIGINAL + " " + "and more work " * 10)


def test_ordinary_sentence_start_is_not_a_technology():
    assert unknown_terms("Reduced latency. Improved uptime.", vocabulary("latency uptime")) == []


def test_apply_reorders_reverts_and_keeps_every_bullet():
    result = {
        "bullets": [
            {"id": "two", "text": "Raised JUnit test coverage from 45% to 80%."},
            {"id": "one", "text": "Built Kafka streams, cutting latency by 40% for 200+ analysts."},
            {"id": "made-up", "text": "Led 500 engineers."},
        ],
        "keywords": [{"term": "Kafka", "is_named_technology": True}, {"term": "Java", "is_named_technology": True}],
    }
    resume, changes = apply_tailoring(BASE, result, "Needs Kafka, Java, and PostgreSQL.", VOCAB)
    bullets = resume["experience"][0]["bullets"]
    assert [b["id"] for b in bullets] == ["two", "one"]
    assert bullets[1]["text"] == ORIGINAL
    assert {c["status"] for c in changes} == {"rewritten", "reverted"}
    assert "500" not in resume_text(resume)
    assert resume["skills"][0]["items"] == ["Java", "PostgreSQL", "Redis"]
    assert BASE["experience"][0]["bullets"][0]["id"] == "one"
    assert keyword_coverage(resume, result["keywords"]) == (["Java"], ["Kafka"])


def test_plain_capitalized_posting_word_is_not_a_forbidden_skill():
    result = {"bullets": [{"id": "two", "text": "Raised secure JUnit coverage from 45% to 80%."}], "keywords": []}
    vocab = vocabulary(resume_text(BASE), "secure")
    _, changes = apply_tailoring(BASE, result, "Secure systems with GraphQL.", vocab)
    assert next(c for c in changes if c["label"] == "Reliability")["status"] == "rewritten"
    assert forbidden_terms("Secure systems with GraphQL.", [], VOCAB) == {"GraphQL"}


def test_rejects_domain_the_candidate_lacks_and_bad_label():
    result = {
        "bullets": [
            {"id": "one", "label": "Payments APIs",
             "text": "Built payments APIs in Java, cutting latency by 40% for 200+ analysts."},
            {"id": "two", "label": "Payments Reliability", "text": "Raised JUnit coverage from 45% to 80%."},
        ],
        "keywords": [{"term": "payments", "is_named_technology": False, "candidate_has_it": False}],
    }
    resume, changes = apply_tailoring(BASE, result, "Payments team.", VOCAB)
    assert resume["experience"][0]["bullets"][0]["text"] == ORIGINAL
    assert "payments" in next(c for c in changes if c["label"] == "APIs")["reason"]
    assert resume["experience"][0]["bullets"][1]["label"] == "Reliability"


def test_accepts_new_label_and_posting_alias():
    result = {
        "bullets": [{"id": "one", "label": "Java APIs",
                     "text": "Built Java REST APIs on Postgres, cutting latency by 40% for 200+ analysts."}],
        "keywords": [{"term": "Postgres", "is_named_technology": True, "candidate_has_it": True}],
    }
    resume, _ = apply_tailoring(BASE, result, "Needs Postgres.", VOCAB)
    bullet = next(b for b in resume["experience"][0]["bullets"] if b["id"] == "one")
    assert bullet["label"] == "Java APIs" and "Postgres" in bullet["text"]


def test_adds_only_requested_skills_from_other_resume():
    resume = copy.deepcopy(BASE)
    other = {"skills": [{"label": "Other", "items": ["Jenkins", "Angular", "Java (Spring)"]}]}
    assert add_listed_skills(resume, other, "We use Jenkins and Java.") == ["Jenkins"]
    assert resume["skills"][-1]["items"][-1] == "Jenkins"


def test_keyword_aliases_count_as_found():
    keywords = [{"term": "Postgres", "is_named_technology": True}, {"term": "Go", "is_named_technology": True}]
    assert keyword_coverage(BASE, keywords) == (["Postgres"], ["Go"])


def test_rendered_pdf_is_one_page_of_readable_text(tmp_path):
    path = tmp_path / "resume.pdf"
    assert render(BASE, path) == 1
    reader = PdfReader(path)
    text = " ".join(reader.pages[0].extract_text().split())
    assert len(reader.pages) == 1
    assert "EXPERIENCE" in text and ORIGINAL in text and "Tools: Redis, Java, PostgreSQL" in text
    assert reader.metadata.author == "Test Person"


def test_long_resume_shrinks_to_fit_one_page(tmp_path):
    long_resume = copy.deepcopy(BASE)
    long_resume["experience"][0]["bullets"] = [
        {"id": str(i), "label": "Work", "text": ORIGINAL * 3} for i in range(13)
    ]
    assert render(long_resume, tmp_path / "long.pdf") == 1


def test_cover_letter_pdf(tmp_path):
    path = tmp_path / "letter.pdf"
    assert render_cover_letter(BASE, "Acme & Co", ["First paragraph.", "Second paragraph."], path) == 1
    text = PdfReader(path).pages[0].extract_text()
    assert "Dear Acme & Co Hiring Team," in text and "Best," in text and "Sincerely" not in text


def test_letter_checks_block_invented_claims():
    assert letter_problems(["I built APIs that cut latency by 40% over 5+ years."], BASE, {"payments"}) == []
    assert "99%" in letter_problems(["I cut latency by 99%."], BASE, set())[0]
    assert "payments" in letter_problems(["I built payments systems."], BASE, {"payments"})[0]
    assert letter_problems(["Your payments platform is a strong fit for APIs."], BASE, {"payments"}) == []


def test_form_parsers_find_cover_letter():
    greenhouse = {"questions": [{"label": "Cover Letter", "required": False,
                                 "fields": [{"name": "cover_letter"}]}]}
    assert parse_greenhouse_form(greenhouse).cover_letter == "optional"
    ashby = {"data": {"jobPosting": {"applicationForm": {"sections": [{"fieldEntries": [
        {"field": {"title": "Cover Letter"}, "isRequired": True}]}]}}}}
    assert parse_ashby_form(ashby).cover_letter == "required"
    assert parse_lever_form('<div class="application-label">Additional information</div>').cover_letter is None


def test_cover_letter_always_ends_with_fixed_closing(monkeypatch):
    body = {"paragraphs": ["At JPMorgan Chase I built a shared library for multiple teams."]}
    monkeypatch.setattr("baddie.cover_letter.request_json", lambda *args: (body, 0.01))
    job = {"company": "Acme", "title": "Engineer", "description": "Build APIs."}
    letter = draft(None, None, "model", 15.0, BASE, job, set())
    assert letter["paragraphs"] == [*body["paragraphs"], CLOSING]


def test_voice_checks_keep_jpmorgan_central_and_avoid_lists():
    assert voice_problems(["At JPMorgan Chase I built a library that cut setup time by 80%."]) == []
    assert "JPMorgan" in voice_problems(["At General Motors I tuned search."])[0]
    assert "metrics" in voice_problems(["At JPMorgan I hit 80%, 99.9%, 200+, and 8+."])[0]
    assert "stock" in voice_problems(["At JPMorgan I am passionate about systems."])[0]


@pytest.mark.parametrize("mode,field,expected", [
    ("any", "optional", True), ("required", "optional", False),
    ("required", "required", True), ("any", None, False),
])
def test_wants_cover_letter(mode, field, expected):
    assert wants_cover_letter(Form(True, field), mode) is expected


@pytest.mark.parametrize("text,expected", [
    ("Please answer without AI.", True), ("Do not use ChatGPT for this question.", True),
    ("Responses must not be written by AI.", True), ("You will build AI products.", False),
    ("We use generative AI every day.", False),
])
def test_forbids_ai(text, expected):
    assert forbids_ai(text, Form(True)) is expected


def test_voice_rejects_scripted_patterns():
    pitch = ["Orthogonal is building one integration for agents. The middle step is the part I keep thinking about."]
    problems = voice_problems(pitch + ["At JPMorgan I built an RBAC service."], "Orthogonal")
    assert any("describing the company" in p for p in problems)
    assert any("keep thinking about" in p for p in problems)
    assert voice_problems(["At JPMorgan the hard part was latency. Could we set up a short call?"])
    assert voice_problems(["At JPMorgan I built React UIs, which lines up with your stack."])
    assert voice_problems(["At JPMorgan I built services. Would you be open to a short call?"])
    plain = ["I'm a backend engineer at JPMorgan Chase and saw the senior role at Orthogonal.",
             "Resume's attached if it's useful, and I'd be glad to talk if it seems like a fit."]
    assert voice_problems(plain, "Orthogonal") == []


def test_side_projects_cover_gaps_and_numbers():
    from baddie.applications import side_projects
    from baddie.tailor import not_covered, with_projects
    profile = "# Profile\n\n## Skills\nJava\n\n## Side projects\n- BADDIE: an LLM agent pipeline, about 500 job boards.\n"
    projects = side_projects(profile)
    assert projects.startswith("- BADDIE") and "Java" not in projects
    assert side_projects("# Profile\n") == ""
    assert not_covered({"LLM", "Kafka"}, projects) == {"Kafka"}
    assert not_covered({"LLM"}, "") == {"LLM"}
    assert "<side_projects>" in with_projects("x", projects) and with_projects("x", "") == "x"
    resume = {"experience": [], "skills": [], "education": {"school": "S", "degree": "D"}}
    text = ["I built BADDIE, an LLM pipeline that scans about 500 job boards."]
    assert letter_problems(text, resume, set(), projects) == []
    assert letter_problems(text, resume, set())  # 500 is not on the resume alone
