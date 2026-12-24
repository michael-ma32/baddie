"""Decides how each application question is handled, and drafts the open-ended ones."""

import re
from dataclasses import asdict, dataclass

from .cover_letter import VOICE, letter_problems
from .forms import RESUME_FILE, Question
from .tailor import not_covered, request_json, resume_text, with_projects

MAX_OUTPUT_TOKENS = 6000
MAX_DESCRIPTION_CHARS = 20000

DEMOGRAPHIC = re.compile(
    r"\bgender\b|\brace\b|\bracial\b|ethnic|hispanic|veteran|disabilit|transgender|sexual orientation|pronouns|"
    r"lgbt", re.I)
DECLINE = re.compile(r"decline|don.?t wish|do not wish|prefer not|choose not|not to (?:say|answer|disclose)", re.I)
LEGAL = re.compile(
    r"acknowledg|attest|arbitration|\bi agree\b|\bconsent\b|certif|privacy|non-?compete|non-?solicit|"
    r"confidential|terms|by selecting|by submitting|redact|personal information", re.I)
MARKETING = re.compile(
    r"stay up to date|receive alerts|similar jobs|newsletter|talent community|text messages|whatsapp|"
    r"opt[- ]?in to receive", re.I)
MILITARY = re.compile(r"veteran|military|armed forces", re.I)
NOT_VETERAN = re.compile(r"never served|no military|not an? (?:protected )?veteran|^\s*no\b", re.I)
CITIZEN = re.compile(r"\bcitizen|permanent resident|green card|\bu\.?s\.? person\b", re.I)
# A government security clearance, not customs or medical clearance.
CLEARANCE = re.compile(
    r"(?:security|secret|sci|government|federal|do[de]|public trust|active|current)\b.{0,30}\bclearance|"
    r"\bclearance (?:level|status)|(?:level|type) of clearance|"
    r"\b(?:hold|held|possess|have|had|get|obtain|denied) (?:an?|any) (?:\w+ )?clearance|\btop secret\b|\bts/sci\b", re.I)
# Parts the saved clearance facts do not cover, and reversed questions such as "Would anything prevent you from
# getting a clearance?", where "Yes" would mean the opposite.
CLEARANCE_OTHER = re.compile(
    r"experience|\bworked\b|understand|aware|polygraph|relocat|on-?site|in[- ]office|hybrid|veteran|authori[sz]ed|"
    r"prevent|preclude|prohibit|barrier|\bissues?\b|\breasons?\b|concern|disqualif|ineligib|unable|unwilling|\bnot (?:able|willing|eligible)|"
    r"affect|impact|hinder|(?:do|will|would) you (?:\w+ )?(?:need|require)|(?:dual|foreign|another|other|non-?u\.?s\.?)\b.{0,20}citizen|"
    r"acknowledg|attest|certif|\bagree\b|\bconsent\b", re.I)
CLEARANCE_CITIZEN = re.compile(r"citizen|u\.?s\.? person", re.I)
GET_WORDS = (r"(?:eligib|obtain|\bget\b|acquir|willing|\bable\b|abilit|qualif|undergo|\bapply|sponsor|interested|"
             r"comfortable|\bopen to\b)")
CLEARANCE_GET = re.compile(GET_WORDS, re.I)
CLEARANCE_DENIED = re.compile(r"denied|denial|revoked|suspended|rejected", re.I)
CLEARANCE_PAST = re.compile(r"\bever\b|\bheld\b|\bhad\b|previous|\bpast\b|\bprior\b|formerly", re.I)
CLEARANCE_HAVE = re.compile(r"\b(?:hold|have|possess|active|current|level|status|type)\b|^\W*what\b", re.I)
CLEARANCE_HOLD_NOW = re.compile(
    r"(?<!to )\b(?:hold|have|possess)\s+(?:an?|any|active|current|security|your)\b|"
    r"\b(?:hold|have|possess),? or\b", re.I)
# "Do you have a clearance or the ability to get one?" is a yes. "Do you have one, and are you willing..." is not.
CLEARANCE_OR_GET = re.compile(rf"\bor\b(?:(?!\band\b)[^?.;]){{0,40}}{GET_WORDS}|\bor (?:can|could) you", re.I)
NOT_YES_NO = re.compile(r"^\W*(?:what|which|how|why|when)\b", re.I)
NO_CLEARANCE_TEXT = "I have no security clearance of any level."
NEVER_HELD_TEXT = "I have never held a security clearance."
NEVER_DENIED_TEXT = "I have never been denied a security clearance."
GET_CLEARANCE_TEXT = "Yes, I am able and willing to get a security clearance. I do not hold one now."
# Plain options first. A longer one must not claim more than the saved facts do.
NO_CLEARANCE_OPTIONS = (
    re.compile(r"^\s*(?:no|none)\s*[.!]?\s*$", re.I),
    re.compile(r"^\s*(?:no|none|never)\b|\bnever\b|(?:do not|don.?t)\b.{0,20}\b(?:have|hold|possess)|"
               r"\bno (?:active |current |security )*clearance", re.I),
    re.compile(r"^\s*(?:n/?a|not applicable)\b", re.I))
NO_CLEARANCE_EXTRA = re.compile(
    r"\bbut\b|expired|inactive|lapsed|previous|\bpast\b|(?<!never )\bheld\b|answer|\bsay\b|disclose", re.I)
YES_OPTION = re.compile(r"^\s*yes\s*[.!]?\s*$", re.I)
CONFLICT = re.compile(
    r"related to (?:any|some)one|\brelatives?\b|familial|family members?|outside business|government official|"
    r"conflicts? of interest", re.I)
NEVER_WORKED = re.compile(r"never worked|have not worked|^\s*no\b", re.I)
# Hybrid, in-office, or in-person work, however it is asked: "comfortable with hybrid", "on-site 3 days a week".
ONSITE = re.compile(
    r"hybrid|in[- ]office|on-?site|in[- ]person|office attendance|return to office|"
    r"\b(?:\d|one|two|three|four|five)\b[^.?]{0,20}days?\s+(?:a|per|each)\s+week|"
    r"work(?:ing)? (?:from|in|at) (?:the|our|an?)\b[^.?]{0,40}office", re.I)
RELOCATE = re.compile(r"relocat", re.I)
# Asking whether you need help moving is not asking whether you will move.
RELOCATION_HELP = re.compile(
    r"relocation (?:assistance|package|support|benefit|stipend|bonus|cost|expense)|"
    r"(?:need|require)\w*\b.{0,30}relocat", re.I)
ASKS_YES_NO = re.compile(r"^\s*(?:are|do|would|will|can|could|is|have)\b", re.I)
# "When can you start?", but not a bare "Start date" from a work history section.
START = re.compile(
    r"earliest.{0,40}\b(?:start|begin|join)|when (?:can|could|would) you (?:start|begin|join)|"
    r"(?:available|availability) to (?:start|begin|join)|how soon (?:can|could|would) you|"
    r"(?:desired|earliest|preferred|potential|anticipated|expected|possible|available|ideal) start(?:ing)? date", re.I)
TWO_WEEKS = re.compile(r"\b(?:2|two)\s*weeks?\b", re.I)
# Legal wording a work-arrangement question still goes to the user for. "Do you acknowledge this role is hybrid?" does not.
SERIOUS_LEGAL = re.compile(
    r"arbitration|\bconsent\b|privacy|non-?compete|non-?solicit|confidential|terms|redact|personal information|"
    r"interview", re.I)
STATE = re.compile(r"\bstate\b.{0,30}(?:resid|live)|(?:resid|live).{0,30}\bstate\b|which state", re.I)
COUNTRY = re.compile(
    r"countr(?:y|ies).{0,40}(?:resid|live|located|based|work)|(?:resid|live|located|based).{0,40}countr", re.I)
US_OPTION = re.compile(r"^\s*(?:united states(?: of america)?|usa|us)\s*$", re.I)
RACE = re.compile(r"\brace\b|racial|ethnic", re.I)
# A list such as "Which categories describe you?" is a race question when its options are races.
RACE_OPTION = re.compile(r"\basian\b|\bwhite\b|\bblack\b|pacific islander|alaska", re.I)
HISPANIC = re.compile(r"hispanic|latin[oax]", re.I)
NOT_HISPANIC = re.compile(r"^\s*no\b|not hispanic", re.I)
# "transgender" does not match \bgender\b, so it has its own fact.
GENDER = re.compile(r"\bgender\b", re.I)
TRANSGENDER = re.compile(r"transgender", re.I)
PRONOUNS = re.compile(r"pronoun", re.I)
GENDER_WORDS = {"male": "male|man", "female": "female|woman"}
ORIENTATION = re.compile(r"sexual orientation", re.I)
ORIENTATION_WORDS = {"heterosexual": "heterosexual|straight", "straight": "heterosexual|straight"}
LGBTQ = re.compile(r"\blgb|lesbian|\bgay\b|bisexual|queer", re.I)
DISABILITY = re.compile(r"disabilit", re.I)
STARTS_NO = re.compile(r"^\s*no\b", re.I)
STARTS_YES = re.compile(r"^\s*yes\b", re.I)
LANGUAGE_WORD = re.compile(r"languages?\b|bilingual|multilingual", re.I)
# Cues that a question is about spoken languages, not programming languages.
SPOKEN = re.compile(
    r"\bspeak|spoken|\bfluen|bilingual|multilingual|(?:another|foreign|other|second|additional|human) languages?|"
    r"languages? other than", re.I)
LANGUAGE_SKILL = re.compile(r"\bspeak|spoken|\bfluen|proficien|\bread|\bwrit|\blevel\b", re.I)
PROGRAMMING = re.compile(r"programming|backend|back-end|frontend|front-end|coding|\bcode\b|framework|stack", re.I)
# Which language came first is not something the saved facts say.
FIRST_LANGUAGE = re.compile(r"first language|native language|mother tongue|primary language", re.I)
ANY_OTHER_LANGUAGE = re.compile(r"bilingual|multilingual|(?:another|other|second|additional|foreign) language|"
                                r"languages? other than", re.I)
FLUENT_OPTION = (re.compile(r"\bfluent", re.I), re.compile(r"native|bilingual", re.I),
                 re.compile(r"full professional", re.I))
SPONSORSHIP = re.compile(r"sponsor", re.I)
AUTHORIZED = re.compile(r"(?:legally|currently)?\s*(?:work\s+)?authori[sz]ed\s+to\s+work|eligible to work", re.I)
PERSONAL = re.compile(
    r"u\.?s\.? person|citizen|clearance|government|military|relationship|relative|family|auditor|"
    r"(?:ever|previously|past|currently).{0,30}(?:work|employ)|worked (?:at|for)|criminal|convict|"
    r"\b18\b|years of age|date of birth|social security|postal code|zip code|\bgpa\b|undergraduate|"
    r"in[- ]office|relocat|willing|commut|on-?site|office location|have you used", re.I)
LOCATION_CHOICE = re.compile(r"location preference|preferred (?:office|location)|state or province", re.I)
NEW_YORK_OPTION = re.compile(r"^\s*(?:nyc|new york)", re.I)
SALARY = re.compile(r"salary|compensation|pay expectation|desired pay", re.I)
HEARD = re.compile(
    r"how did you (?:first )?(?:hear|learn|find|come across)|where did you (?:first )?(?:hear|find)|"
    r"how you (?:first )?(?:found|heard|learned|came across)", re.I)
# A follow-up such as "Please share more details about how you found us."
HEARD_DETAILS = re.compile(r"more details|details about|elaborate|tell us more", re.I)
# The careers page or company website before a job board, since BADDIE reads the company's own job board.
HEARD_OPTIONS = (re.compile(r"career|company (?:web)?site|website", re.I), re.compile(r"job board", re.I))
# A careers fair, campus event, or referral is not how BADDIE finds jobs.
NOT_HEARD_OPTION = re.compile(r"college|campus|universit|fair|event|employee|blog|social|communit", re.I)
CONDITIONAL = re.compile(r"^\s*if\b", re.I)
OPEN_ENDED = re.compile(r"\?\s*$|^\s*(?:why|what|how|describe|tell|share|explain|please describe)\b", re.I)
IDENTITY = (
    (re.compile(r"(?:current|most recent).{0,25}(?:job )?title", re.I), "most_recent_title"),
    (re.compile(r"(?:current|most recent).{0,25}(?:company|employer)", re.I), "most_recent_company"),
    (re.compile(r"preferred (?:first )?name|first name", re.I), "first_name"),
    (re.compile(r"last name|family name|surname", re.I), "last_name"),
    (re.compile(r"legal name|full name|^name\b", re.I), "full_name"),
    (re.compile(r"e-?mail", re.I), "email"),
    (re.compile(r"phone", re.I), "phone"),
    (re.compile(r"linkedin", re.I), "linkedin"),
    (re.compile(r"github", re.I), "github"),
    (re.compile(r"most recently worked|most recent employer", re.I), "most_recent_company"),
    (re.compile(r"location|\bcity\b|where .*(?:based|working from|located)", re.I), "location"),
)
# A long-answer box whose whole label names one saved fact, like "LinkedIn Profile". Essay questions never match.
FACT_FIELD = re.compile(
    r"\s*(?:please (?:enter|provide|share) )?(?:(?:link to )?your )?(?:personal )?(?:"
    r"(?:linked-?in|git-?hub)(?: (?:profile|account|page))?(?: (?:url|link|address|handle|username))?|"
    r"(?:preferred |legal )?(?:first |last |full )?name|e-?mail(?: address)?|phone(?: number)?|"
    r"(?:current )?(?:location|city)|(?:current|most recent) (?:company|employer|(?:job )?title)(?: name)?"
    r")\s*(?:\((?:url|link|optional|required)\))?\s*[:*]?\s*", re.I)
# A gap left for the user, like "[Describe the mistake]". Markdown links and indexes like list[i] are not gaps.
PLACEHOLDER = re.compile(r"(?<!\w)\[\s*[^\W\d_][^\[\]]*\](?!\()")
PLACEHOLDER_REASON = "Draft has a [bracketed] gap only you can fill"


def has_placeholder(text: str) -> bool:
    return bool(PLACEHOLDER.search(text))


SCHEMA = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"key": {"type": "string"}, "text": {"type": "string"}},
                "required": ["key", "text"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["answers"],
    "additionalProperties": False,
}

INSTRUCTIONS = f"""You draft answers to open-ended job application questions for one software engineer, who will review and edit them before submitting.

Answer each question directly in 50 to 130 words unless it asks for something shorter. Answer the question that was asked instead of restating the resume. When a question asks why this company, give one or two concrete reasons grounded in the posting, without restating its product or mission back to the reader. Return one answer per key.

{VOICE}"""


@dataclass
class Planned:
    key: str
    label: str
    kind: str
    required: bool
    action: str  # fill, draft, needs_you, or skip
    value: str = ""
    reason: str = ""


def pick_option(options: list[str], pattern: re.Pattern) -> str | None:
    return next((option for option in options if pattern.search(option)), None)


def yes_no(question: Question, yes: bool) -> str | None:
    wanted = "Yes" if yes else "No"
    if question.kind == "yesno":
        return wanted
    return pick_option(question.options, re.compile(rf"^\s*{wanted}\b", re.I))


def saved_yes_no(question: Question, facts: dict, fact: str) -> str | None:
    """Yes or No from a saved fact. A fact missing from answers.toml means the user answers."""
    value = facts.get(fact)
    return None if value is None else yes_no(question, bool(value))


def plan_arrangement(question: Question, facts: dict) -> str | None:
    """Yes or No to working hybrid or in office, or relocating, from saved facts. None leaves it to the other rules."""
    label = question.label
    if SERIOUS_LEGAL.search(label) or RELOCATION_HELP.search(label):
        return None
    fact = "willing_to_relocate" if RELOCATE.search(label) else "willing_to_work_onsite" if ONSITE.search(label) else None
    if fact is None or facts.get(fact) is None:
        return None
    # A text box asking "Are you open to relocation?" takes a plain Yes or No. "How many days can you come in?" does not.
    if question.kind in ("text", "long"):
        return ("Yes" if facts[fact] else "No") if ASKS_YES_NO.search(label) else None
    return saved_yes_no(question, facts, fact)


def plan_start(question: Question, facts: dict) -> str | None:
    """The saved start-date answer for "When can you start?". None leaves it to the other rules."""
    if not facts.get("start_date") or not START.search(question.label):
        return None
    if question.kind in ("text", "long"):
        return facts["start_date"]
    return pick_option(question.options, TWO_WEEKS)


def pick_can_get(options: list[str]) -> str | None:
    """An option saying you could or would get a clearance, such as "No, but willing to obtain one", that does not
    also claim you hold or held one."""
    return next((option for option in options if CLEARANCE_GET.search(option) and not CLEARANCE_OTHER.search(option)
                 and not CLEARANCE_PAST.search(option)
                 and not re.search(r"^\s*yes\b.*\b(?:hold|have|active|current)|\bcannot\b|\bcan.t\b", option, re.I)), None)


def plan_clearance(question: Question, facts: dict) -> str | None:
    """Security clearance answers from saved facts: whether you hold one, could get one, ever held one, or were ever
    denied one. None means you answer: a fact is not saved, or the question goes beyond them."""
    label, written = question.label, question.kind in ("text", "long")
    if CLEARANCE_OTHER.search(label) or facts.get("security_clearance") is not False:
        return None
    can_get = facts.get("can_get_clearance") is True
    asks_denied, asks_past = CLEARANCE_DENIED.search(label), CLEARANCE_PAST.search(label)
    if CLEARANCE_GET.search(label):
        # Being able to get one, asked together with your history or with holding one now, has no single true answer.
        if not can_get or asks_denied or asks_past:
            return None
        if CLEARANCE_CITIZEN.search(label) and facts.get("us_citizen") is not True:
            return None
        if CLEARANCE_HOLD_NOW.search(label) and not CLEARANCE_OR_GET.search(label):
            return None
        if written:
            return None if NOT_YES_NO.search(label) else GET_CLEARANCE_TEXT
        if question.kind == "yesno":
            return "Yes"
        return pick_option(question.options, YES_OPTION) or pick_can_get(question.options)
    if CLEARANCE_CITIZEN.search(label):
        return None
    if asks_denied:
        if facts.get("ever_denied_clearance") is not False:
            return None
        text = NEVER_DENIED_TEXT
        if re.search(r"\bheld\b|\bhad\b", label, re.I):
            if facts.get("ever_held_clearance") is not False:
                return None
            text = f"{NEVER_HELD_TEXT} {NEVER_DENIED_TEXT}"
    elif asks_past:
        if facts.get("ever_held_clearance") is not False:
            return None
        text = NEVER_HELD_TEXT
    elif CLEARANCE_HAVE.search(label) or CLEARANCE.fullmatch(label.strip(" :*?")):
        text = NO_CLEARANCE_TEXT
    else:
        return None
    if written:
        return text
    if question.kind == "yesno":
        return "No"
    if text == NO_CLEARANCE_TEXT and can_get and (choice := pick_can_get(question.options)):
        return choice
    options = [option for option in question.options
               if not NO_CLEARANCE_EXTRA.search(option) and not CLEARANCE_GET.search(option)]
    return next((choice for pattern in NO_CLEARANCE_OPTIONS if (choice := pick_option(options, pattern))), None)


def asks_about_past_work(label: str, company: str) -> bool:
    """'Have you worked at Acme?' but not 'Have you worked with MongoDB?' for a job at MongoDB."""
    if not company:
        return False
    name = re.escape(company)
    return re.search(rf"\b(?:worked|employed)\b[^.?]{{0,20}}\b(?:at|for|by)\s+(?:{name}|us|here)\b",
                     label, re.I) is not None


def was_employer(company: str, facts: dict) -> bool:
    lowered = company.lower()
    return any(past.lower() in lowered or lowered in past.lower() for past in facts.get("past_employers", []))


def pick_place(question: Question, place: str) -> str | None:
    """The option naming this place, allowing prefixes such as '(US) New York'."""
    pattern = re.compile(rf"^\s*(?:\([^)]*\)\s*)?{re.escape(place)}\s*$", re.I)
    return pick_option(question.options, pattern)


def pick_race(question: Question, facts: dict) -> str | None:
    """Most specific option first, so 'Korean' beats 'East Asian', which beats 'Asian'."""
    race, detail = facts.get("race"), facts.get("ethnicity_detail")
    if not race:
        return None
    if question.kind in ("text", "long"):
        return f"{race} ({detail})" if detail else race
    patterns = [re.compile(rf"\b{re.escape(detail)}\b", re.I)] if detail else []
    if race.lower() == "asian":
        patterns.append(re.compile(r"\beast asian\b", re.I))
    # "Asian" on its own, not "South Asian" or "Southeast Asian". A combined "Asian or Pacific Islander" is a last resort.
    patterns.append(re.compile(rf"^\s*{re.escape(race)}\b(?!.*pacific)", re.I))
    patterns.append(re.compile(rf"^\s*{re.escape(race)}\b", re.I))
    for pattern in patterns:
        choice = pick_option(question.options, pattern)
        if choice:
            return choice
    return None


def education_value(education: dict) -> str:
    """One readable line that the filler splits back into the school, degree, field, and dates."""
    return " | ".join(str(education.get(part, "")) for part in ("school", "degree", "field_of_study", "start", "end"))


def pick_identity(question: Question, facts: dict) -> str | None:
    """Gender, pronoun, orientation, transgender, LGBTQ+, and disability answers from saved facts. None means decline as before."""
    label = question.label
    if GENDER.search(label) and facts.get("gender"):
        words = GENDER_WORDS.get(facts["gender"].lower(), re.escape(facts["gender"]))
        # "Male", then "Cisgender man", then a longer label such as "Man, male or masculine".
        return (pick_option(question.options, re.compile(rf"^\s*(?:{words})\s*$", re.I))
                or pick_option(question.options, re.compile(rf"^\s*cis(?:gender)?[\s-]*(?:{words})\s*$", re.I))
                or pick_option(question.options, re.compile(rf"^\s*(?:{words})\b", re.I)))
    if PRONOUNS.search(label) and facts.get("pronouns"):
        if question.kind in ("text", "long"):
            return facts["pronouns"]
        first = re.split(r"\W+", facts["pronouns"].strip())[0]
        return pick_option(question.options, re.compile(rf"^\s*{re.escape(first)}\b", re.I))
    if ORIENTATION.search(label) and facts.get("sexual_orientation"):
        words = ORIENTATION_WORDS.get(facts["sexual_orientation"].lower(), re.escape(facts["sexual_orientation"]))
        return pick_option(question.options, re.compile(rf"^\s*(?:{words})\b", re.I))
    for pattern, fact in ((TRANSGENDER, "transgender"), (LGBTQ, "lgbtq"), (DISABILITY, "has_disability")):
        if pattern.search(label) and facts.get(fact) is not None:
            return pick_option(question.options, STARTS_YES if facts[fact] else STARTS_NO) or (
                yes_no(question, facts[fact]) if question.kind == "yesno" else None)
    return None


def plan_language(question: Question, facts: dict) -> str | None:
    """A spoken-language answer, or None when the question is not clearly about languages the user speaks.
    None lets the question continue to the other rules."""
    label = question.label
    if not facts.get("languages") or PROGRAMMING.search(label) or FIRST_LANGUAGE.search(label):
        return None
    named = any(re.search(rf"\b{re.escape(name)}\b", label, re.I) for name in facts.get("spoken_languages", []))
    if not ((LANGUAGE_WORD.search(label) and SPOKEN.search(label)) or (named and LANGUAGE_SKILL.search(label))):
        return None
    if question.kind in ("text", "long"):
        return facts["languages"]
    if not (named or ANY_OTHER_LANGUAGE.search(label)):
        return None
    for pattern in FLUENT_OPTION:
        choice = pick_option(question.options, pattern)
        if choice:
            return choice
    return yes_no(question, True)


def plan_question(question: Question, facts: dict, ai_restricted: bool, has_letter: bool,
                  company: str = "") -> Planned:
    label = question.label
    make = lambda action, value="", reason="": Planned(question.key, label, question.kind, question.required,
                                                        action, value, reason)
    needs = lambda reason: make("needs_you", reason=reason) if question.required else make("skip", reason=reason)
    filled = lambda choice, reason: make("fill", choice) if choice else needs(reason)

    if question.kind == "file":
        if RESUME_FILE.search(f"{question.key} {label}"):
            return make("fill", "@resume")
        if question.takes_letter or COVER_FILE.search(f"{question.key} {label}"):
            if has_letter:
                return make("fill", "@cover_letter")
            return needs("Cover letter needs your attention")
        return needs("Needs a file from you")
    if question.kind == "education":
        school = facts.get("education")
        return make("fill", education_value(school)) if school else needs("Education history")
    # Before the rules for military, sponsorship, and office work, whose words also appear in clearance questions.
    if CLEARANCE.search(label):
        return filled(plan_clearance(question, facts), "Security clearance question")
    if MILITARY.search(label) and facts.get("veteran") is False:
        choice = pick_option(question.options, NOT_VETERAN) or (yes_no(question, False) if question.kind == "yesno" else None)
        if choice:
            return make("fill", choice)
    asks_race = RACE.search(label) or sum(bool(RACE_OPTION.search(o)) for o in question.options) >= 3
    if asks_race:
        choice = pick_race(question, facts)
        if choice:
            return make("fill", choice)
    asks_hispanic = HISPANIC.search(label) or (RACE.search(label) and any(HISPANIC.search(o) for o in question.options))
    if asks_hispanic and facts.get("hispanic_or_latino") is not None:
        wanted = re.compile(r"^\s*(?:yes|hispanic)", re.I) if facts["hispanic_or_latino"] else NOT_HISPANIC
        choice = pick_option(question.options, wanted) or (
            yes_no(question, facts["hispanic_or_latino"]) if question.kind == "yesno" else None)
        if choice:
            return make("fill", choice)
    identity = pick_identity(question, facts)
    if identity:
        return make("fill", identity)
    if DEMOGRAPHIC.search(label):
        choice = pick_option(question.options, DECLINE)
        return make("fill", choice, "Voluntary question, declined") if choice else needs("Voluntary demographic question")
    arrangement = plan_arrangement(question, facts)
    if arrangement:
        return make("fill", arrangement)
    start = plan_start(question, facts)
    if start:
        return make("fill", start)
    if LEGAL.search(label):
        return needs("Legal agreement or attestation, read and answer yourself")
    if MARKETING.search(label):
        choice = yes_no(question, False)
        return make("fill", choice) if choice else make("skip")
    if SPONSORSHIP.search(label):
        choice = yes_no(question, bool(facts["needs_sponsorship"]))
        return make("fill", choice) if choice else needs("Sponsorship question with unusual options")
    if AUTHORIZED.search(label):
        choice = yes_no(question, bool(facts["authorized_to_work_in_us"]))
        return make("fill", choice) if choice else needs("Work authorization question with unusual options")
    if CITIZEN.search(label) and "clearance" not in label.lower():
        return filled(saved_yes_no(question, facts, "us_citizen"), "Citizenship question")
    if CONFLICT.search(label) and facts.get("has_conflicts_of_interest") is False:
        if question.kind == "text":
            return make("fill", "No")
        return filled(yes_no(question, False), "Conflict-of-interest question with unusual options")
    if asks_about_past_work(label, company):
        if was_employer(company, facts):
            return needs("You worked here before, so answer this yourself")
        choice = pick_option(question.options, NEVER_WORKED) or (yes_no(question, False) if question.kind == "yesno" else None)
        return filled(choice, "Past employment question with unusual options")
    if STATE.search(label) and facts.get("state"):
        if question.kind in ("text", "long"):
            return make("fill", facts["location"] if re.search(r"\bcity\b", label, re.I) else facts["state"])
        return filled(pick_place(question, facts["state"]), "Choose your state")
    if COUNTRY.search(label) and facts.get("country"):
        if question.kind in ("text", "long"):
            return make("fill", facts["country"])
        choice = pick_place(question, facts["country"])
        if not choice and facts["country"] == "United States":
            choice = pick_option(question.options, US_OPTION)
        return filled(choice, "Choose your country")
    language = plan_language(question, facts)
    if language:
        return make("fill", language)
    if LOCATION_CHOICE.search(label) and question.options:
        choice = pick_option(question.options, NEW_YORK_OPTION)
        return make("fill", choice) if choice else needs("Choose your preferred location")
    if PERSONAL.search(label):
        return needs("Personal fact only you can confirm")
    if HEARD.search(label):
        if question.options:
            choice = next((option for pattern in HEARD_OPTIONS for option in question.options
                           if pattern.search(option) and not NOT_HEARD_OPTION.search(option)), None)
            return make("fill", choice) if choice else needs("Choose how you found this job")
        if HEARD_DETAILS.search(label) and facts.get("how_heard_details"):
            return make("fill", facts["how_heard_details"].replace("{company}", company or "the company"))
        return make("fill", facts["how_heard"])
    if SALARY.search(label):
        if question.kind in ("text", "long"):
            return make("fill", facts["salary"])
        return needs("Salary question with fixed options")
    if question.kind in ("text", "location") or (question.kind == "long" and FACT_FIELD.fullmatch(label)):
        for pattern, fact in IDENTITY:
            if pattern.search(label):
                return make("fill", facts[fact])
    if CONDITIONAL.search(label):
        return needs("Depends on another answer")
    if question.kind == "long" or (question.kind == "text" and OPEN_ENDED.search(label)):
        if ai_restricted:
            return needs("This application restricts AI, so write this answer yourself")
        return make("draft", reason="Drafted, review and personalize")
    return needs("Question BADDIE cannot answer for you")


COVER_FILE = re.compile(r"cover[ _]letter", re.I)


def plan_form(fields: list[Question], facts: dict, ai_restricted: bool, has_letter: bool,
              company: str = "") -> list[Planned]:
    return [plan_question(question, facts, ai_restricted, has_letter, company) for question in fields]


def draft_answers(conn, client, model: str, limit_usd: float, plan: list[Planned], resume: dict, job,
                  lacking: set[str], projects: str = "") -> float:
    """Fills drafted answers into the plan. Anything that fails a check is handed to the user."""
    pending = [item for item in plan if item.action == "draft"]
    if not pending:
        return 0.0
    questions = "\n".join(f"- key {item.key}: {item.label}" for item in pending)
    content = (
        f"<job_posting>\nCompany: {job['company']}\nTitle: {job['title']}\n\n"
        f"{job['description'][:MAX_DESCRIPTION_CHARS]}\n</job_posting>\n\n"
        f"<resume>\n{resume_text(resume)}\n</resume>\n\n<questions>\n{questions}\n</questions>"
    )
    content = with_projects(content, projects)
    lacking = not_covered(lacking, projects)
    if lacking:
        content += f"\n\nThe candidate does not have: {', '.join(sorted(lacking))}."
    result, cost = request_json(conn, client, model, limit_usd, INSTRUCTIONS, content, SCHEMA, "medium",
                                MAX_OUTPUT_TOKENS)
    drafts = {answer["key"]: answer["text"].strip() for answer in result["answers"]}
    for item in pending:
        text = drafts.get(item.key, "")
        problems = letter_problems([text], resume, lacking, projects) if text else ["No draft was returned."]
        if problems:
            item.action, item.reason = "needs_you", f"Draft failed a check: {' '.join(problems)}"
        else:
            item.value = text
            if has_placeholder(text):
                item.action, item.reason = "needs_you", PLACEHOLDER_REASON
    return cost


def plan_to_dicts(plan: list[Planned]) -> list[dict]:
    return [asdict(item) for item in plan]
