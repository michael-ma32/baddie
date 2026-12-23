"""Free, deterministic filters that run before any paid model call."""

import re
from datetime import UTC, datetime, timedelta

MTS = re.compile(r"member of (the )?technical staff", re.I)
INCLUDE = re.compile(
    r"software (engineer|developer)|\bswe\b|back[- ]?end|full[- ]?stack|"
    r"platform engineer|product engineer|founding engineer|application engineer|java\b|"
    r"front[- ]?end|web (engineer|developer)|infrastructure engineer|\bai engineer\b|"
    r"forward[- ]deployed|data engineer|site reliability|\bsre\b|devops|engineer,? platform|"
    r"\b(react|golang|go|python|node|typescript|kotlin|spring|rails) (engineer|developer)",
    re.I,
)
CORE_SWE = re.compile(r"software (engineer|developer)|back[- ]?end|full[- ]?stack", re.I)
SENIOR = re.compile(r"\bsenior\b|\bsr\b", re.I)
SENIOR_OR_STAFF = re.compile(r"\b(senior|sr\.?)\s*(/|or)\s*staff\b", re.I)
JUNIOR_NUMBER = re.compile(r"\b(engineer|swe),? (i|1)\b", re.I)
HARD_FIELD = re.compile(
    r"\bios\b|\bandroid\b|\bmobile\b|\bembedded\b|\bfirmware\b|\bhardware\b|\bmechanical\b|"
    r"\belectrical\b|\brobotics\b|\bfpga\b|\basic\b|\bin test\b",
    re.I,
)
EXCLUDE_LEVEL = re.compile(
    r"\bstaff\b|\bprincipal\b|\bdistinguished\b|\blead\b|"
    r"\bdirector\b|\bhead of\b|\bvp\b|\bvice president\b|\bchief\b|\bcto\b|\bintern\b|"
    r"\binternship\b|new grad|\bgraduate\b|\bjunior\b|\bjr\.?\b|\bentry\b|\bassociate\b|"
    r"\bapprentice\b",
    re.I,
)
MANAGER = re.compile(r"\bmanager\b", re.I)
# "Software Engineer, Ads Manager" names a product. These name a people-management job.
PEOPLE_MANAGER = re.compile(
    r"\b(engineering|development|delivery)\s+manager\b|\bmanager\b.*\b(engineering|software)\b", re.I
)
EXCLUDE_FIELD = re.compile(
    r"\bsales\b|\bsolutions?\b|\bsupport\b|\bcustomer\b|\bqa\b|\bsdet\b|\btest\b|"
    r"data scientist|\bresearch|\bios\b|\bandroid\b|\bmobile\b|\bembedded\b|\bfirmware\b|"
    r"\bhardware\b|\bmechanical\b|\belectrical\b|\brobotics\b|\bfpga\b|\basic\b",
    re.I,
)

NEW_YORK = re.compile(r"new york|\bnyc\b|\bbrooklyn\b|\bmanhattan\b|,\s*ny\b", re.I)
SAN_FRANCISCO = re.compile(r"san francisco|\bsf\b", re.I)
SOUTH_BAY = re.compile(
    r"south bay|bay area|san jose|santa clara|sunnyvale|mountain view|palo alto|"
    r"cupertino|menlo park|redwood city|milpitas|los gatos|los altos|campbell,\s*ca",
    re.I,
)
NON_US = re.compile(
    r"canada|toronto|vancouver|montreal|mexico|brazil|argentina|colombia|chile|costa rica|"
    r"united kingdom|\buk\b|london|england|ireland|dublin|germany|berlin|munich|france|paris|"
    r"spain|madrid|barcelona|portugal|lisbon|netherlands|amsterdam|sweden|stockholm|poland|"
    r"warsaw|switzerland|zurich|italy|romania|ukraine|europe|\bemea\b|\bapac\b|\blatam\b|"
    r"india|bangalore|bengaluru|hyderabad|mumbai|delhi|pune|singapore|japan|tokyo|korea|seoul|"
    r"china|hong kong|taiwan|australia|sydney|melbourne|new zealand|israel|tel aviv|dubai|"
    r"\buae\b|nigeria|kenya|south africa|philippines|vietnam|indonesia|pakistan|"
    r"european union|latin america|south america|s[aã]o paulo|kuwait|bogot[aá]|medell[ií]n",
    re.I,
)
US = re.compile(
    r"united states|north america|\busa\b|\bu\.s\.?\b|\bus\b|\bamericas\b|(?-i:,\s*(AL|AK|AZ|AR|CA|CO|CT|DC|DE|FL|GA|HI|ID|IL|IN|"
    r"IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|"
    r"VA|WA|WV|WI|WY)\b)|seattle|austin|boston|chicago|denver|los angeles|atlanta|miami",
    re.I,
)
BARE_REMOTE = re.compile(r"^(fully )?remote$", re.I)
# Some boards leave the location blank. Keep those jobs so the scorer can read the posting.
UNKNOWN_LOCATION = re.compile(r"^(na|n/a|tbd)?$", re.I)
# ", CO" means Colorado almost everywhere, except after these Colombian cities.
COLOMBIAN_CITY = re.compile(r"bogot[aá]|medell[ií]n", re.I)


def is_foreign(place: str) -> bool:
    # A US state wins for names like "Dublin, CA" and "Vancouver, WA".
    return bool(COLOMBIAN_CITY.search(place) or (NON_US.search(place) and not US.search(place)))
SEPARATORS = re.compile(r"\s*(?:\||;|/|\bor\b|\n)\s*", re.I)
MIN_ANNUAL_PAY = 40_000
MAX_ANNUAL_PAY = 2_000_000
SALARY_RANGE = re.compile(
    r"\$\s?(?P<low>\d{2,3}(?:,\d{3})?(?:\.\d+)?)\s*(?P<low_k>k\b)?(?![\d,]*\s*(?:m\b|b\b|million|billion))"
    r"(?:\s*(?:USD|per year|/yr))?\s*(?:-|–|—|to)\s*(?:USD\s*)?\$?\s?"
    r"(?P<high>\d{2,3}(?:,\d{3})?(?:\.\d+)?)\s*(?P<high_k>k\b)?"
    r"(?!\s*(?:m\b|b\b|million|billion|/\s*(?:hr|hour)|per hour|an hour))",
    re.I,
)


def title_rejection(title: str) -> str | None:
    """Return why a title is out of scope, or None when it should continue."""
    is_mts = bool(MTS.search(title))
    cleaned = SENIOR_OR_STAFF.sub("Senior", MTS.sub(" ", title))
    if EXCLUDE_LEVEL.search(cleaned):
        return "level"
    if MANAGER.search(cleaned) and (PEOPLE_MANAGER.search(cleaned) or not CORE_SWE.search(cleaned)):
        return "level"
    if JUNIOR_NUMBER.search(cleaned) and not SENIOR.search(cleaned):
        return "level"
    # A real SWE title can mention a business area, like "Full Stack Engineer, Customer Experience".
    field_filter = HARD_FIELD if CORE_SWE.search(cleaned) else EXCLUDE_FIELD
    if field_filter.search(cleaned):
        return "field"
    if not is_mts and not INCLUDE.search(cleaned):
        return "not_swe"
    return None


def location_rank(location: str, include_non_us: bool = False) -> int | None:
    """1 NY, 2 SF, 3 South Bay, 4 other US or remote, 5 non-US if allowed, else None."""
    if UNKNOWN_LOCATION.match((location or "").strip()):
        return 4
    best = None
    segments =[s.strip() for s in SEPARATORS.split(location or "") if s.strip()]
    places = [s for s in segments if not BARE_REMOTE.match(s)]
    # "Berlin | Remote" means remote from Berlin's region, so plain "Remote" needs a US place or none.
    remote_is_us = not places or any(
        (US.search(p) or NEW_YORK.search(p) or SAN_FRANCISCO.search(p) or SOUTH_BAY.search(p))
        and not is_foreign(p)
        for p in places
    )
    for segment in segments:
        if BARE_REMOTE.match(segment) and not remote_is_us:
            rank = 5 if include_non_us else None
        elif is_foreign(segment):
            rank = 5 if include_non_us else None
        elif NEW_YORK.search(segment):
            rank = 1
        elif SAN_FRANCISCO.search(segment):
            rank = 2
        elif SOUTH_BAY.search(segment):
            rank = 3
        elif US.search(segment) or "remote" in segment.lower() or "anywhere" in segment.lower():
            rank = 4
        else:
            rank = 5 if include_non_us else None
        if rank is not None and (best is None or rank < best):
            best = rank
    return best


def salary_ranges(description: str) -> list[tuple[int, int]]:
    """Annual USD pay ranges in a posting, ignoring hourly rates, bonuses, and funding amounts."""
    ranges = []
    for match in SALARY_RANGE.finditer(description or ""):
        low = pay_amount(match["low"], match["low_k"] or match["high_k"])
        high = pay_amount(match["high"], match["high_k"])
        if MIN_ANNUAL_PAY <= low <= high <= MAX_ANNUAL_PAY:
            ranges.append((low, high))
    return ranges


def pay_amount(number: str, thousands: str | None) -> int:
    value = float(number.replace(",", ""))
    return int(value * 1000) if thousands or value < 1000 else int(value)


def below_salary(description: str, minimum: int) -> bool:
    """True only when a posted range cannot reach the minimum. Unposted pay is not a rejection."""
    ranges = salary_ranges(description)
    return bool(ranges) and max(high for _, high in ranges) < minimum


def parse_time(stamp: str | None) -> datetime | None:
    """Reads a board's timestamp, with or without an offset. A missing offset means UTC."""
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def to_utc(stamp: str | None) -> str | None:
    """Stores every posting time in one UTC format, so the database can compare them as text.
    A value that cannot be read is kept as it is."""
    moment = parse_time(stamp)
    return moment.astimezone(UTC).isoformat(timespec="seconds") if moment else stamp


def is_stale(posted_at: str | None, max_age_hours: float, now: datetime | None = None) -> bool:
    """An undated posting is not stale here. BADDIE then measures its age from when it first saw it."""
    posted = parse_time(posted_at)
    if posted is None:
        return False
    return posted < (now or datetime.now(UTC)) - timedelta(hours=max_age_hours)
