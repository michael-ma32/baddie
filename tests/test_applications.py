import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import sync_playwright

from baddie import answers, applications, db, scorer
from baddie.answers import Planned, has_placeholder, plan_form, plan_question
from baddie.filler import SUBMISSION, apply_url, fill_page
from baddie.forms import Question, forbids_ai, parse_ashby_form, parse_greenhouse_form

FACTS = {
    "first_name": "Test", "last_name": "Person", "full_name": "Test Person", "email": "t@example.com",
    "phone": "555-0100", "linkedin": "https://linkedin.example/t", "github": "https://github.example/t",
    "location": "New York, NY", "most_recent_company": "Acme", "most_recent_title": "Engineer II",
    "authorized_to_work_in_us": True,
    "needs_sponsorship": False, "salary": "$160,000 base.", "how_heard": "Company careers page",
}


def plan(label, kind="text", required=True, options=(), ai=False, letter=False, key="k"):
    return plan_question(Question(key, label, kind, required, list(options)), FACTS, ai, letter)


@pytest.mark.parametrize("label,value", [
    ("First Name", "Test"), ("Preferred Name", "Test"), ("Last Name", "Person"), ("Legal Name", "Test Person"),
    ("Email", "t@example.com"), ("Phone Number", "555-0100"), ("LinkedIn Profile", "https://linkedin.example/t"),
    ("Where have you most recently worked?", "Acme"), ("What are your salary expectations?", "$160,000 base."),
    ("Current/Most Recent Company Name", "Acme"), ("Current/Most Recent Job Title", "Engineer II"),
    ("Please provide the name of your current (or most recent) company", "Acme"),
])
def test_standard_answers(label, value):
    item = plan(label)
    assert (item.action, item.value) == ("fill", value)


@pytest.mark.parametrize("label,value", [
    ("LinkedIn Profile", "https://linkedin.example/t"), ("LinkedIn URL (optional)", "https://linkedin.example/t"),
    ("Link to your GitHub profile", "https://github.example/t"), ("Email address:", "t@example.com"),
    ("Full Name", "Test Person"), ("Location", "New York, NY"), ("Current company", "Acme"),
])
def test_long_boxes_named_after_a_saved_fact_are_filled(label, value):
    item = plan(label, "long")
    assert (item.action, item.value) == ("fill", value)


@pytest.mark.parametrize("label", [
    "What would you change about LinkedIn?", "Describe your best GitHub project", "LinkedIn Profile or portfolio",
    "Tell us about an email system you built", "Why this location?", "Name a project you are proud of",
])
def test_long_essays_that_mention_a_saved_fact_are_still_drafted(label):
    assert plan(label, "long").action == "draft"


@pytest.mark.parametrize("text,expected", [
    ("[Add your LinkedIn profile URL here.]", True), ("I fixed it by [describe the change].", True),
    ("I admire [Company].", True), ("[Your story\nhere]", True),
    ("No gaps here.", False), ("I read items[i] first.", False), ("See [my post](https://example.com).", False),
    ("It is documented [1].", False),
])
def test_placeholder_detection(text, expected):
    assert has_placeholder(text) is expected


def test_drafts_with_gaps_go_to_the_user(monkeypatch):
    monkeypatch.setattr(answers, "request_json", lambda *args: ({"answers": [
        {"key": "a", "text": "It was [describe the mistake]."}, {"key": "b", "text": "Because of the product."}]}, 0.01))
    monkeypatch.setattr(answers, "resume_text", lambda resume: "")
    monkeypatch.setattr(answers, "letter_problems", lambda *args: [])
    items = [Planned("a", "A mistake?", "long", True, "draft"), Planned("b", "Why us?", "long", True, "draft")]
    job = {"company": "Acme", "title": "Engineer", "description": "d"}
    assert answers.draft_answers(None, None, "m", 1.0, items, {}, job, set()) == 0.01
    assert [item.action for item in items] == ["needs_you", "draft"]
    review = applications.answers_markdown(answers.plan_to_dicts(items))
    assert "**A mistake?**: Draft has a [bracketed] gap" in review and "It was [describe the mistake]." in review


@pytest.mark.parametrize("old_action", ["draft", "needs_you"])
def test_replan_keeps_an_unfinished_draft_but_hands_it_over(old_action):
    items = [Planned("a", "A mistake?", "long", True, "draft")]
    applications.carry_over_drafts(items, [{"key": "a", "action": old_action, "value": "It was [describe it]."}])
    assert (items[0].action, items[0].value) == ("needs_you", "It was [describe it].")


def test_fill_never_types_a_gap():
    items = [{"key": "why", "label": "Why", "kind": "long", "action": "draft", "value": "It was [describe it]."},
             {"key": "name", "label": "Name", "kind": "text", "action": "fill", "value": "Test"}]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content('<textarea id="why"></textarea><input id="name">')
        failed = fill_page(page, items, {})
        values = page.evaluate("() => [why.value, document.getElementById('name').value]")
        browser.close()
    assert values == ["", "Test"] and [item["label"] for item in failed] == ["Why"]


def test_work_questions_use_saved_answers():
    yes_no = ["Yes", "No"]
    assert plan("Will you now or in the future require sponsorship?", "select", options=yes_no).value == "No"
    assert plan("Are you legally authorized to work in the US?", "select", options=yes_no).value == "Yes"
    assert plan("Will you require visa sponsorship?", "yesno").value == "No"


@pytest.mark.parametrize("label", [
    "Please review and acknowledge the Candidate Arbitration Agreement",
    "Candidate AI Usage Attestation:", "Are you a U.S. person?", "Have you ever worked at Acme before?",
    "Are you at least 18 years of age?", "Are you currently subject to any non-compete?",
    "What's your postal code?", "Are you willing to work from the office?",
])
def test_legal_and_personal_questions_need_the_user(label):
    item = plan(label, "select", options=["Yes", "No"])
    assert item.action == "needs_you" and item.value == ""


def test_demographics_are_declined_never_guessed():
    item = plan("Gender", "select", options=["Male", "Female", "Decline to self-identify"])
    assert item.value == "Decline to self-identify"
    assert plan("Race", "select", options=["A", "B"]).action == "needs_you"
    assert plan("Race", "select", required=False, options=["A", "B"]).action == "skip"


def test_location_preference_picks_new_york_only():
    assert plan("What is your location preference?", "multi", options=["SF", "NYC"]).value == "NYC"
    assert plan("What is your preferred office location?", "select", options=["SF", "Austin"]).action == "needs_you"


def test_open_questions_are_drafted_unless_ai_is_restricted():
    assert plan("What have you built recently?", "long").action == "draft"
    assert plan("Why do you want to work here?", "text").action == "draft"
    restricted = plan("Why do you want to work here?", "long", ai=True)
    assert restricted.action == "needs_you" and "yourself" in restricted.reason


def test_files():
    assert plan("Resume/CV", "file", key="resume").value == "@resume"
    assert plan("Cover Letter", "file", required=False, letter=True, key="cover_letter").value == "@cover_letter"
    assert plan("Cover Letter", "file", required=False, key="cover_letter").action == "skip"


PERSONAL_FACTS = {**FACTS, "state": "New York", "country": "United States", "us_citizen": True,
                  "security_clearance": False, "can_get_clearance": True, "ever_held_clearance": False,
                  "ever_denied_clearance": False, "veteran": False,
                  "willing_to_work_onsite": True, "willing_to_relocate": True,
                  "start_date": "Two weeks after accepting an offer", "has_conflicts_of_interest": False, "past_employers": ["Acme"],
                  "race": "Asian", "ethnicity_detail": "Korean", "hispanic_or_latino": False,
                  "gender": "Female", "sexual_orientation": "Heterosexual", "lgbtq": False, "has_disability": False,
                  "transgender": False, "pronouns": "She/her/hers",
                  "education": {"school": "University of California, Santa Barbara", "degree": "Bachelor of Science",
                                "field_of_study": "Computer Science", "start": "2015-09", "end": "2019-06"},
                  "languages": "English and Korean, fluent", "spoken_languages": ["English", "Korean"]}
GREENHOUSE_RACES = ["American Indian or Alaskan Native", "Asian", "Black or African American", "Hispanic or Latino",
                    "White", "Native Hawaiian or Other Pacific Islander", "Two or More Races", "Decline To Self Identify"]


def personal(label, kind="select", options=("Yes", "No"), company="Robinhood", required=True):
    return plan_question(Question("k", label, kind, required, list(options)), PERSONAL_FACTS, False, False, company)


@pytest.mark.parametrize("label,options,value", [
    ("What is your military status?", ["I am on active duty", "I identify as a non-protected veteran",
                                       "I have never served in the military", "I don't wish to answer"],
     "I have never served in the military"),
    ("Are you a veteran/have you served in the military?", ["Retired", "No military service"], "No military service"),
    ("Are you a veteran or active member of the United States Armed Forces?",
     ["Yes, I am a veteran or active member", "No, I am not a veteran or active member"],
     "No, I am not a veteran or active member"),
    ("Military Veteran Status", ["I am not a Protected Veteran", "I am a Protected Veteran"], "I am not a Protected Veteran"),
    ("Are you a US Citizen or Lawful Permanent Resident?", ["Yes", "No"], "Yes"),
    ("Are you willing to work from the office(s) listed on the job description?", ["Yes", "No"], "Yes"),
    ("You're applying for an Hybrid role. Can you please confirm that you're willing and able to work from our NYC office?",
     ["Yes", "No"], "Yes"),
    ("Do you have:\na) any Personal/Familial Relationships (current Robinhood employees)", ["Yes", "No"], "No"),
    ("Robinhood adheres to applicable laws in relation to government officials. Have you held a position?", ["Yes", "No"], "No"),
    ("Have you ever worked for Robinhood as an employee, intern or contractor?",
     ["I currently work at Robinhood", "I have previously worked at Robinhood", "I have never worked at Robinhood"],
     "I have never worked at Robinhood"),
    ("Have you ever been employed by Robinhood or an affiliate?", ["Yes", "No"], "No"),
    ("Which state or province do you currently live in?", ["(US) New Jersey", "(US) New York"], "(US) New York"),
    ("What is your state of residence?", ["New Jersey", "New York"], "New York"),
    ("Please select the country where you currently reside.", ["Canada", "United States"], "United States"),
    ("Please select the country or countries you anticipate working in for the role.", ["Canada", "USA"], "USA"),
    ("Do you opt-in to receive WhatsApp messages from Stripe Recruiting?", ["Yes", "No"], "No"),
])
def test_personal_facts_answer_screening_questions(label, options, value):
    item = personal(label, options=options)
    assert (item.action, item.value) == ("fill", value)


@pytest.mark.parametrize("label,options,value", [
    ("Race", GREENHOUSE_RACES, "Asian"),
    ("Race/Ethnicity", ["South Asian", "Southeast Asian", "East Asian", "White"], "East Asian"),
    ("Ethnicity", ["Chinese", "Korean", "Japanese"], "Korean"),
    ("What is your race?", ["Asian or Pacific Islander", "White"], "Asian or Pacific Islander"),
    ("Are you Hispanic/Latino?", ["Yes", "No", "I don't wish to answer"], "No"),
    ("Ethnicity", ["Hispanic or Latino", "Not Hispanic or Latino", "Decline"], "Not Hispanic or Latino"),
    ("How fluent are you in Korean?", ["Conversational", "Fluent", "Native"], "Fluent"),
    ("Do you speak Korean?", ["Yes", "No"], "Yes"),
    ("Do you speak a language other than English?", ["Yes", "No"], "Yes"),
])
def test_race_and_language_answers(label, options, value):
    item = personal(label, options=options)
    assert (item.action, item.value) == ("fill", value)


DECLINE = "I don't wish to answer"


@pytest.mark.parametrize("label,options,value", [
    ("Gender", ["Male", "Female", DECLINE], "Female"),
    ("Gender", ["Decline To Self Identify", "Female", "Male"], "Female"),
    ("What is your gender or gender identity?", ["Woman", "Man", "Non-Conforming/Non Binary", DECLINE], "Woman"),
    ("What gender identity do you most closely identify with?", ["Agender", "Female", "Male", DECLINE], "Female"),
    ("What sexual orientation do you most closely identify with?", ["Bisexual", "Heterosexual", DECLINE], "Heterosexual"),
    ("Sexual orientation", ["Gay", "Straight", DECLINE], "Straight"),
    ("Do you identify as part of the LGBTQ+ community?", ["Yes", "No", "Questioning", DECLINE], "No"),
    ("Disability Status", ["Yes, I have a disability, or have a history/record of having a disability",
                           "No, I don't have a disability, or a history/record of having a disability",
                           "I am unsure of my disability status", DECLINE],
     "No, I don't have a disability, or a history/record of having a disability"),
    ("Do you have a disability or chronic condition?", ["Yes", "No", "I prefer to self-describe", DECLINE], "No"),
    ("Are you a person of transgender experience?", ["Yes", "No", DECLINE], "No"),
    ("Do you identify as transgender?", ["Yes", "No", DECLINE], "No"),
    ("Gender identity", ["Cisgender woman", "Cisgender man", "Non-binary", DECLINE], "Cisgender woman"),
    ("What are your pronouns?", ["She/her", "He/him", "They/them", DECLINE], "She/her"),
    # Ashby voluntary survey wording.
    ("How do you currently describe your gender identity?",
     ["Woman, female or feminine", "Transgender man, male, or masculine", "Man, male or masculine", DECLINE],
     "Woman, female or feminine"),
    ("Do you consider yourself a member of the Lesbian, Gay or Bisexual (LGB) community?", ["Yes", "No", DECLINE], "No"),
    ("Do you identify as a military veteran or service member?", ["Yes", "No", DECLINE], "No"),
    ("Which categories describe you? Select all that apply to you:",
     ["American Indian or Alaska Native", "Black/of African origin", "East Asian (For example - Chinese, Korean)",
      "Hispanic, Latinx or Spanish origin", "South Asian (For example, Indian)", "Non-Hispanic White or Caucasian",
      DECLINE], "East Asian (For example - Chinese, Korean)"),
])
def test_gender_orientation_and_disability(label, options, value):
    item = personal(label, options=options)
    assert (item.action, item.value) == ("fill", value)


def test_education_and_how_heard():
    item = personal("Education History", "education", (), required=False)
    assert (item.action, item.value) == (
        "fill", "University of California, Santa Barbara | Bachelor of Science | Computer Science | 2015-09 | 2019-06")
    mongodb = ["College Careers Page / Event", "Life at MongoDB Blog", "LinkedIn", "MongoDB Careers Page", "Other"]
    assert personal("How did you learn about this job?", options=mongodb).value == "MongoDB Careers Page"
    weave = ["LinkedIn", "University Campus Career Fair", "Indeed", "Social Media"]
    assert personal("How did you hear about us?", options=weave).action == "needs_you"
    trm = ["Glassdoor", "Job board (LinkedIn Jobs, Indeed, Wellfound, Builtin, etc.)", "TRM Labs Website",
           "University career fair or campus recruiting", "Other"]
    assert personal("How did you first learn about TRM or this role?", options=trm).value == "TRM Labs Website"
    assert personal("Where did you find us?", options=trm[:2]).value == trm[1]
    details = {**PERSONAL_FACTS, "how_heard_details": "I found this role on the {company} careers page."}
    asked = plan_question(Question("k", "Please share more details about how you found us.", "text", False, []),
                          details, False, False, "TRM Labs")
    assert (asked.action, asked.value) == ("fill", "I found this role on the TRM Labs careers page.")
    without = personal("Please share more details about how you found us.", "text", (), required=False)
    assert without.value == "Company careers page"


def test_ashby_survey_and_education_fields_are_read():
    entry = lambda path, kind: {"isRequired": True, "field": {"path": path, "title": path, "type": kind}}
    form = parse_ashby_form({"data": {"jobPosting": {
        "applicationForm": {"sections": [{"fieldEntries": [entry("_systemfield_education_history", "EducationHistory")]}]},
        "surveyForms": [{"sections": [{"fieldEntries": [entry("gh_quest_1", "ValueSelect")]}]}],
    }}})
    assert [(f.key, f.kind) for f in form.fields] == [("_systemfield_education_history", "education"),
                                                     ("gh_quest_1", "select")]


EDUCATION_PAGE = """<div data-field-path="edu">
<input role="combobox" oninput="document.getElementById('schools').hidden = false">
<div id="schools" hidden>
<div role="option" onclick="window.school = 'UCSB'">University of California, Santa Barbara<br>United States</div>
<div role="option" onclick="window.school = 'UCLA'">University of California, Los Angeles<br>United States</div></div>
<input id="_systemfield_education_history-degree"><input id="_systemfield_education_history-major">
<div id="_systemfield_education_history-startDate"><select><option value="">Month</option><option value="9">September</option></select>
<select><option value="">Year</option><option value="2015">2015</option></select></div>
<div id="_systemfield_education_history-endDate"><select><option value="">Month</option><option value="6">June</option></select>
<select><option value="">Year</option><option value="2019">2019</option></select></div></div>"""


def test_fill_education_picks_the_exact_school():
    item = {"key": "edu", "label": "Education", "kind": "education", "action": "fill",
            "value": "University of California, Santa Barbara | Bachelor of Science | Computer Science | 2015-09 | 2019-06"}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(EDUCATION_PAGE)
        failed = fill_page(page, [item], {})
        values = page.evaluate("""() => [window.school, ...[...document.querySelectorAll('input[id], select')]
            .map(e => e.value)]""")
        browser.close()
    assert failed == []
    assert values == ["UCSB", "Bachelor of Science", "Computer Science", "9", "2015", "6", "2019"]


def test_pronoun_text_and_transgender_without_fact():
    assert personal("Pronouns", "text", (), required=False).value == "She/her/hers"
    facts = {k: v for k, v in PERSONAL_FACTS.items() if k != "transgender"}
    item = plan_question(Question("k", "Are you transgender?", "select", True, ["Yes", "No", DECLINE]),
                         facts, False, False, "Robinhood")
    assert item.value == DECLINE


def test_language_questions_that_are_not_about_spoken_languages():
    assert personal("What languages do you speak?", "text", ()).value == "English and Korean, fluent"
    assert personal("Do you speak Spanish?").action == "needs_you"
    assert personal("Is English your first language?").action == "needs_you"
    assert personal("Which backend languages are you proficient in?", "multi", ["Go", "Java"]).action == "needs_you"
    assert personal("What languages are you proficient in?", "long", ()).action == "draft"
    # Without saved facts, demographics are still declined.
    assert plan("Race", "select", options=GREENHOUSE_RACES).value == "Decline To Self Identify"


@pytest.mark.parametrize("label", [
    "As part of a hybrid work arrangement, are you able to work on-site at our Menlo Park office 2-3 days per week?",
    "Are you located in San Francisco or able to relocate? We require 5 days a week in person.",
    "Do you acknowledge that this is a hybrid role based in San Francisco, New York and/or Chicago and you will be "
    "required to come into the office four days a week?",
    "If based in SF, NY, or Salt Lake City, are you comfortable with a hybrid schedule (3 days a week in office)?",
    "Working from the office at least 3 days per week is a requirement for this role. Will you be able to work from "
    "the Plaid office associated with this role at least 3 days per week, with or without a reasonable accommodation?",
    "In office attendance is an essential function for this role. Do you currently reside within commuting distance "
    "or are you open to relocation to the local Snowflake office(s) designated in this post?",
    "Are you currently located within, or planning to relocate to be within, a reasonable commute of Seattle, Washington",
    "This is an in-person position. If you are not currently living in the NYC metropolitan area, are you willing to relocate?",
    "Are you willing to relocate to our office?",
    "This role is in office 5 days a week. Are you comfortable with that?",
])
def test_office_and_relocation_questions_answer_yes(label):
    for kind, options in (("yesno", ()), ("select", ("Yes", "No"))):
        item = personal(label, kind, options)
        assert (item.action, item.value) == ("fill", "Yes"), label


def test_relocation_text_box_answers_yes():
    assert personal("Are you open to relocation for this role?", "text", ()).value == "Yes"
    # A text box that does not take a yes or no is not answered from the fact.
    assert personal("How many days a week can you work on-site?", "text", ()).action != "fill"


@pytest.mark.parametrize("label", [
    "What is the earliest you would want to start?",
    "When can you start?",
    "Desired start date",
    "If offered the role, how soon could you join?",
])
def test_start_date_questions_use_the_saved_answer(label):
    item = personal(label, "text", ())
    assert (item.action, item.value) == ("fill", "Two weeks after accepting an offer"), label
    choices = ("Immediately", "2 weeks", "1 month", "More than a month")
    assert personal(label, "select", choices).value == "2 weeks", label
    assert personal(label, "select", ("Immediately", "Within a month")).action == "needs_you", label


def test_start_date_without_a_saved_answer_is_drafted_as_before():
    no_start = {k: v for k, v in PERSONAL_FACTS.items() if k != "start_date"}
    asked = plan_question(Question("k", "When can you start?", "text", True, []), no_start, False, False, "X")
    assert asked.action == "draft"


def test_personal_fact_text_answers():
    assert personal("If located in the US, in what city and state do you reside?", "text", ()).value == "New York, NY"
    assert personal("Are you related to anyone who currently works at Weave? If so, list their name", "text", ()).value == "No"


@pytest.mark.parametrize("label,kind,options,value", [
    ("Do you currently possess an active U.S. Top Secret security clearance?", "yesno", (), "No"),
    ("If this role requires a security clearance, do you currently hold an active clearance? If yes, please select the "
     "highest level of active clearance you currently hold.", "select",
     ("None ", "Secret ", "Top Secret (TS) ", "Prefer not say"), "None "),
    ("Do you have a security clearance?", "select", ("Yes", "No", "No, but I am eligible"), "No, but I am eligible"),
    ("Do you have a security clearance?", "select", ("Yes, active", "No, not willing to obtain", "No"), "No"),
    ("Do you hold a Confidential, Secret, or Top Secret clearance?", "select", ("Yes", "No"), "No"),
    ("Clearance level", "select", ("Top Secret", "Not applicable", "None"), "None"),
    ("What is your security clearance level?", "text", (), "I have no security clearance of any level."),
    ("Please describe any active security clearance you hold", "long", (), "I have no security clearance of any level."),
])
def test_clearance_questions_say_none(label, kind, options, value):
    item = personal(label, kind, options)
    assert (item.action, item.value) == ("fill", value)
    unsaved = {k: v for k, v in PERSONAL_FACTS.items() if k != "security_clearance"}
    assert plan_question(Question("k", label, kind, True, list(options)), unsaved, False, False, "X").action == "needs_you"


@pytest.mark.parametrize("label", [
    "Are you able to obtain a security clearance?",
    "Are you eligible to obtain and maintain a U.S. government security clearance?",
    "Are you willing to be sponsored for a security clearance?",
    "This role requires a Secret clearance. Are you willing to get one?",
    "Do you have an active security clearance or the ability to get one?",
    "Do you have, or can you obtain, a Top Secret clearance?",
    "Are you a US citizen eligible for security clearance?",
])
def test_clearance_questions_about_getting_one_say_yes(label):
    assert personal(label, "yesno", ()).value == "Yes"
    assert personal(label, "select", ("Yes, I hold one", "No", "Yes")).value == "Yes"
    assert personal(label, "select", ("Yes, I currently hold one", "No, but willing to obtain", "No")).value == (
        "No, but willing to obtain")
    assert personal(label, "text", ()).value == answers.GET_CLEARANCE_TEXT
    unsaved = {k: v for k, v in PERSONAL_FACTS.items() if k != "can_get_clearance"}
    assert plan_question(Question("k", label, "yesno", True, []), unsaved, False, False, "X").action == "needs_you"


@pytest.mark.parametrize("label,fact,text", [
    ("Have you ever held a security clearance?", "ever_held_clearance", answers.NEVER_HELD_TEXT),
    ("Do you currently hold, or have you previously held, a security clearance?", "ever_held_clearance",
     answers.NEVER_HELD_TEXT),
    ("Has your security clearance ever been denied or revoked?", "ever_denied_clearance", answers.NEVER_DENIED_TEXT),
    ("Have you ever been denied a security clearance?", "ever_denied_clearance", answers.NEVER_DENIED_TEXT),
])
def test_clearance_history_questions_say_no(label, fact, text):
    assert personal(label, "yesno", ()).value == "No"
    assert personal(label, "select", ("Yes", "No")).value == "No"
    assert personal(label, "text", ()).value == text
    unsaved = {k: v for k, v in PERSONAL_FACTS.items() if k != fact}
    assert plan_question(Question("k", label, "yesno", True, []), unsaved, False, False, "X").action == "needs_you"


@pytest.mark.parametrize("label", [
    "Is there anything that would prevent you from obtaining a security clearance?",
    "Are you unable to obtain a security clearance?",
    "Do you hold dual citizenship that could limit your ability to get a security clearance?",
    "Do you have an active security clearance, and are you willing to maintain it?",
    "Are you able to obtain a security clearance, and have you ever been denied one?",
    "Are you willing to work on-site and obtain a Secret clearance?",
    "Are you willing to take a polygraph for a Top Secret clearance?",
    "Do you understand that this role requires an active security clearance?",
    "Have you worked on programs that required a security clearance?",
    "I certify that I hold an active security clearance",
])
def test_other_clearance_questions_go_to_the_user(label):
    for kind, options in (("yesno", ()), ("select", ("Yes", "No")), ("text", ())):
        assert personal(label, kind, options).action == "needs_you", (label, kind)


def test_clearance_options_that_say_more_go_to_the_user():
    options = ("Secret", "No, but previously held one", "Prefer not to answer")
    assert personal("What is your current security clearance?", "select", options).action == "needs_you"
    assert personal("Describe your experience building customs clearance software", "long", ()).action != "fill"


def test_personal_questions_stay_with_the_user_when_unsure():
    # A past employer, a skill question naming the company's product, and a missing fact all go to the user.
    assert personal("Have you ever worked at Acme before?", company="Acme").action == "needs_you"
    assert personal("Have you worked with MongoDB?", "yesno", (), company="MongoDB").action == "needs_you"
    assert personal("Describe a project related to payments", "long", ()).action == "draft"
    assert personal("Do you require relocation assistance?").action == "needs_you"
    assert personal("Will you need relocation support to join us?").action == "needs_you"
    no_relocate = {**PERSONAL_FACTS}
    del no_relocate["willing_to_relocate"]
    asked = plan_question(Question("k", "Are you willing to relocate?", "yesno", True, []), no_relocate, False, False, "X")
    assert asked.action == "needs_you"
    no_fact = plan_question(Question("k", "Are you a US Citizen?", "select", True, ["Yes", "No"]), FACTS, False, False, "X")
    assert no_fact.action == "needs_you"


def test_replan_keeps_drafts_and_hands_over_new_questions():
    plan = [Planned("a", "Why us?", "long", True, "draft"), Planned("b", "What excites you?", "long", True, "draft")]
    applications.carry_over_drafts(plan, [{"key": "a", "action": "draft", "value": "Because."}])
    assert (plan[0].action, plan[0].value) == ("draft", "Because.")
    assert plan[1].action == "needs_you"


def test_greenhouse_form_parsing():
    form = parse_greenhouse_form({
        "questions": [{"label": "Resume/CV", "required": True, "fields": [
            {"name": "resume", "type": "input_file", "values": []},
            {"name": "resume_text", "type": "textarea", "values": []}]}],
        "location_questions": [
            {"label": "Latitude", "required": True, "fields": [{"name": "latitude", "type": "input_hidden"}]},
            {"label": "Location", "required": True, "fields": [{"name": "location", "type": "input_text"}]}],
        "demographic_questions": {"questions": [{"id": 12, "label": "Gender", "required": True,
                                                 "answer_options": [{"label": "Decline"}]}]},
    })
    assert [(f.key, f.kind) for f in form.fields] == [("resume", "file"), ("candidate-location", "location"), ("12", "select")]


def test_ashby_form_parsing():
    form = parse_ashby_form({"data": {"jobPosting": {"applicationForm": {"sections": [{"fieldEntries": [
        {"isRequired": True, "field": {"path": "abc", "title": "Sponsorship?", "type": "Boolean"}},
        {"isRequired": False, "field": {"path": "def", "title": "Pick", "type": "ValueSelect",
                                        "selectableValues": [{"label": "One"}]}},
    ]}]}}}})
    assert [(f.key, f.kind, f.options) for f in form.fields] == [("abc", "yesno", []), ("def", "select", ["One"])]


def test_apply_urls():
    assert apply_url("greenhouse:acme:12", "x") == "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=12"
    assert apply_url("ashby:acme:12", "https://jobs.ashbyhq.com/acme/12") == "https://jobs.ashbyhq.com/acme/12/application"
    assert apply_url("lever:acme:12", "https://jobs.lever.co/acme/12/") == "https://jobs.lever.co/acme/12/apply"


def test_submission_pattern():
    assert SUBMISSION.search("https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiSubmitSingleApplicationFormAction")
    assert SUBMISSION.search("https://jobs.lever.co/acme/12/apply")
    assert not SUBMISSION.search("https://uploads.example.com/file")


PAGE = """<form onsubmit="event.preventDefault(); window.submitted = true">
<input id="first_name"><textarea id="why"></textarea>
<select id="pick"><option>Blank</option><option>Blue</option></select>
<input id="combo" role="combobox" oninput="document.getElementById('list').hidden = false">
<div id="list" hidden><div role="option" onclick="document.getElementById('combo').value = 'United Kingdom'">United Kingdom</div></div>
<div data-field-path="flag"><button type="button" data-option="yes">Yes</button>
<button type="button" data-option="no" onclick="window.flag = 'no'">No</button></div>
<div data-field-path="group"><label><input type="radio" name="group" value="a">Alpha</label>
<label><input type="radio" name="group" value="b">Beta</label></div>
<input id="resume" type="file"><button type="submit">Submit application</button></form>"""


def test_fill_page_fills_controls_and_never_submits(tmp_path):
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4")
    items = [
        {"key": "first_name", "label": "First", "kind": "text", "action": "fill", "value": "Test"},
        {"key": "why", "label": "Why", "kind": "long", "action": "draft", "value": "Because."},
        {"key": "pick", "label": "Pick", "kind": "select", "action": "fill", "value": "Blue"},
        {"key": "combo", "label": "Combo", "kind": "select", "action": "fill", "value": "United Kingdom"},
        {"key": "flag", "label": "Flag", "kind": "yesno", "action": "fill", "value": "No"},
        {"key": "group", "label": "Group", "kind": "select", "action": "fill", "value": "Beta"},
        {"key": "resume", "label": "Resume", "kind": "file", "action": "fill", "value": "@resume"},
        {"key": "legal", "label": "Legal", "kind": "yesno", "action": "needs_you", "value": ""},
        {"key": "missing", "label": "Missing", "kind": "text", "action": "fill", "value": "x"},
    ]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(PAGE)
        failed = fill_page(page, items, {"@resume": resume})
        values = page.evaluate("""() => ({first: first_name.value, why: why.value, pick: pick.value, combo: combo.value,
            flag: window.flag, group: document.querySelector('input[value=b]').checked,
            file: document.getElementById('resume').files.length, submitted: !!window.submitted})""")
        browser.close()
    assert values == {"first": "Test", "why": "Because.", "pick": "Blue", "combo": "United Kingdom", "flag": "no",
                      "group": True, "file": 1, "submitted": False}
    assert [item["label"] for item in failed] == ["Missing"]


def hours_ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="seconds")


def make_db(tmp_path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "test.db")
    for job_id, company, posted in (("a", "Acme", hours_ago(10)), ("b", "Beta", hours_ago(2)), ("c", "Core", hours_ago(5))):
        conn.execute(
            """INSERT INTO jobs (id, company, title, location, url, description, posted_at, first_seen, last_seen,
               status, location_rank, score) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, company, "Engineer", "NY", f"https://example.com/{job_id}", "d", posted, "x", "x", "scored", 1, 80),
        )
    conn.commit()
    return conn


def test_newest_jobs_are_prepared_first_and_only_once(tmp_path):
    conn = make_db(tmp_path)
    assert [r["id"] for r in applications.jobs_to_prepare(conn, 60, 5)] == ["b", "c", "a"]
    applications.record(conn, "b", "ready", "folder", [])
    assert [r["id"] for r in applications.jobs_to_prepare(conn, 60, 5)] == ["c", "a"]


def add_job(conn, job_id: str, posted: str) -> None:
    conn.execute(
        """INSERT INTO jobs (id, company, title, location, url, description, posted_at, first_seen, last_seen,
           status, location_rank, score) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (job_id, "Co", "Engineer", "NY", "https://example.com", "d", posted, "x", "x", "scored", 1, 80),
    )


def add_board(conn, key: str, slug: str, team_size: int | None, source: str = "yc") -> None:
    conn.execute("INSERT INTO boards (company_key, name, ats, slug, source, checked_at, team_size) VALUES (?,?,?,?,?,?,?)",
                 (key, key, "ashby", slug, source, "x", team_size))


def test_startups_and_fresh_postings_come_first(tmp_path):
    conn = make_db(tmp_path)
    add_job(conn, "ashby:tiny:1", hours_ago(20))
    add_job(conn, "ashby:old:1", hours_ago(30))
    add_board(conn, "tiny", "tiny", 20)
    add_board(conn, "old", "old", 20)
    assert db.mark_startups(conn, 500) == 2
    # The startup is first even though it is older, and the 30-hour-old posting is left out.
    assert [r["id"] for r in applications.jobs_to_prepare(conn, 60, 10)] == ["ashby:tiny:1", "b", "c", "a"]


def test_startup_rules(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    add_board(conn, "big", "big", 900)
    add_board(conn, "watch", "watch", 10, source="watchlist")
    add_board(conn, "unknown", "unknown", None)
    # A 2-person YC company whose board has 3 open jobs is a different company with the same name.
    add_board(conn, "namesake", "namesake", 2)
    for n in range(3):
        add_job(conn, f"ashby:namesake:{n}", hours_ago(1))
    add_board(conn, "real", "real", 5)
    add_job(conn, "ashby:real:1", hours_ago(1))
    assert db.mark_startups(conn, 500) == 1
    assert [r[0] for r in conn.execute("SELECT company_key FROM boards WHERE startup = 1")] == ["real"]


def test_connect_adds_new_columns_to_an_old_database(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE boards (company_key TEXT PRIMARY KEY, name TEXT NOT NULL, ats TEXT, slug TEXT, "
                "source TEXT NOT NULL, checked_at TEXT NOT NULL)")
    old.close()
    conn = db.connect(path)
    assert {"team_size", "startup"} <= {row["name"] for row in conn.execute("PRAGMA table_info(boards)")}


def test_undated_postings_count_from_first_seen(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    for job_id, first_seen in (("new", hours_ago(3)), ("old", hours_ago(40))):
        conn.execute(
            """INSERT INTO jobs (id, company, title, location, url, description, posted_at, first_seen, last_seen,
               status, location_rank, score) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, "Co", "Engineer", "NY", "https://example.com", "d", None, first_seen, first_seen, "scored", 1, 80),
        )
    assert [r["id"] for r in applications.jobs_to_prepare(conn, 60, 5)] == ["new"]


def test_connect_converts_old_posting_times_to_utc(tmp_path):
    path = tmp_path / "test.db"
    conn = db.connect(path)
    for job_id, posted in (("gh", "2026-11-20T13:00:00-05:00"), ("lever", "2026-11-20T18:00:00.123000+00:00"),
                           ("bad", "soon")):
        add_job(conn, job_id, posted)
    conn.commit()
    conn.close()
    conn = db.connect(path)
    stored = dict(conn.execute("SELECT id, posted_at FROM jobs").fetchall())
    assert stored == {"gh": "2026-11-20T18:00:00+00:00", "lever": "2026-11-20T18:00:00+00:00", "bad": "soon"}


def test_budget_counts_only_this_month(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    start = datetime.fromisoformat(db.month_start())
    for when, cost in ((start - timedelta(hours=1), 9.0), (start + timedelta(hours=1), 0.25)):
        conn.execute("INSERT INTO usage VALUES (?, ?, ?, ?, ?)", (when.isoformat(timespec="seconds"), "m", 1, 1, cost))
    assert scorer.spent(conn) == 0.25


def test_month_start_is_local_midnight_on_the_first():
    start = datetime.fromisoformat(db.month_start()).astimezone()
    assert (start.day, start.hour, start.minute) == (1, 0, 0)


@pytest.mark.parametrize("stored", [
    "ramp-engineer", r"C:\Users\someone\baddie\private\applications\ramp-engineer",
    "/Users/someone/baddie/private/applications/ramp-engineer",
])
def test_package_folder_works_across_computers(tmp_path, stored):
    assert applications.package_folder(tmp_path, stored) == tmp_path / "ramp-engineer"


def test_daily_list_sections(tmp_path):
    conn = make_db(tmp_path)
    applications.record(conn, "a", "needs_you", "folder", ["Form shows a CAPTCHA"])
    applications.record(conn, "b", "ready", "folder", [])
    applications.record(conn, "c", "ready", "folder", [])
    applications.mark(conn, "c", "applied")
    text = applications.daily_list(conn, datetime.now(UTC).astimezone().date())
    assert "1 applied today, 1 need you, 1 ready to review" in text
    assert "Form shows a CAPTCHA" in text and "uv run baddie fill b" in text
    applications.mark(conn, "b", "skipped")
    assert "## Skipped today (1)" in applications.daily_list(conn, datetime.now(UTC).astimezone().date())


def test_daily_list_shows_api_spend(tmp_path):
    conn = make_db(tmp_path)
    today = datetime.now(UTC)
    conn.execute("INSERT INTO usage VALUES (?, 'claude-haiku-5-5', 1, 1, 0.25)", (today.isoformat(),))
    conn.execute("INSERT INTO usage VALUES (?, 'claude-opus-5-5', 1, 1, 1.5)", (today.isoformat(),))
    earlier = datetime.fromisoformat(db.month_start()) + timedelta(minutes=1)
    if earlier.astimezone().date() != today.astimezone().date():
        conn.execute("INSERT INTO usage VALUES (?, 'claude-opus-5-5', 1, 1, 2.0)", (earlier.isoformat(),))
    last_month = datetime.fromisoformat(db.month_start()) - timedelta(days=1)
    conn.execute("INSERT INTO usage VALUES (?, 'claude-opus-5-5', 1, 1, 9.0)", (last_month.isoformat(),))
    month = 1.75 if earlier.astimezone().date() == today.astimezone().date() else 3.75
    text = applications.daily_list(conn, today.astimezone().date(), budget_usd=20)
    assert f"API spend: $1.75 today, ${month:.2f} this month of your $20.00 monthly budget." in text
    assert "API spend: $0.00 today" in applications.daily_list(make_db(tmp_path / "empty"))


def test_daily_list_separates_packages_below_the_cutoff(tmp_path):
    conn = make_db(tmp_path)
    conn.execute("UPDATE jobs SET score = 45 WHERE id = 'a'")
    applications.record(conn, "a", "ready", "folder", [])
    applications.record(conn, "b", "ready", "folder", [])
    text = applications.daily_list(conn, datetime.now(UTC).astimezone().date(), min_score=60)
    assert "1 ready to review, 1 below your cutoff" in text
    below = text.split("## Below your cutoff of 60 (1)")[1]
    assert "uv run baddie mark a skipped" in below and "fill b" not in below


def ashby_file_form(*entries):
    return parse_ashby_form({"data": {"jobPosting": {"applicationForm": {"sections": [{"fieldEntries": [
        {"field": {"title": title, "path": path, "type": "File"}, "isRequired": required, "descriptionHtml": note}
        for title, path, required, note in entries]}]}, "surveyForms": None}}})


ATTACHMENTS = ("Additional Attachments", "a1", False, "<p>Cover&nbsp;Letter, Portfolio, Projects, etc</p>")


def test_help_text_can_ask_for_a_cover_letter():
    form = ashby_file_form(("Resume", "_systemfield_resume", True, None), ATTACHMENTS)
    assert form.cover_letter == "optional"
    with_letter = plan_form(form.fields, FACTS, False, True)
    assert [item.value for item in with_letter] == ["@resume", "@cover_letter"]
    assert plan_form(form.fields, FACTS, False, False)[1].action == "skip"


def test_required_field_whose_help_text_asks_for_a_letter():
    form = ashby_file_form(("Attachments", "a1", True, "<p>Attach your cover letter</p>"))
    assert form.cover_letter == "required"
    assert plan_form(form.fields, FACTS, False, False)[0].action == "needs_you"


def test_a_labeled_cover_letter_field_wins_over_help_text():
    for entries in ((ATTACHMENTS, ("Cover Letter", "c1", True, None)), (("Cover Letter", "c1", True, None), ATTACHMENTS)):
        form = ashby_file_form(*entries)
        assert form.cover_letter == "required"
        letters = [item.key for item in plan_form(form.fields, FACTS, False, True) if item.value == "@cover_letter"]
        assert letters == ["c1"]


@pytest.mark.parametrize("title,path,note", [
    ("Resume", "_systemfield_resume", "Include a cover letter in the same file"),
    ("Attachments", "a1", "Please do not upload a cover letter"),
    ("Attachments", "a1", "Cover letters are not required"),
    ("Attachments", "a1", "A cover letter isn't needed"),
    ("Attachments", "a1", "Portfolio or projects"),
    ("Attachments", "a1", None),
])
def test_help_text_that_does_not_ask_for_a_letter(title, path, note):
    form = ashby_file_form((title, path, False, note))
    assert form.cover_letter is None
    assert not any(item.value == "@cover_letter" for item in plan_form(form.fields, FACTS, False, True))


def test_help_text_can_restrict_ai():
    assert forbids_ai("", ashby_file_form(("Work sample", "w1", False, "<p>Please do not use AI.</p>")))
    assert not forbids_ai("", ashby_file_form(ATTACHMENTS))
