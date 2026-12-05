"""Reads YC's public hiring list, public Ashby, Greenhouse, Lever, and Workable job APIs, and new jobs on YC's
own job board (Work at a Startup), where many YC companies post jobs that appear nowhere else."""

import asyncio
import html
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlparse

import httpx

YC_HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"
USER_AGENT = "baddie-job-monitor/0.1"
CONCURRENCY = 8
TAGS = re.compile(r"<[^>]+>")

# YC's job board numbers its jobs in order, so a number above the last one seen is a job posted since.
# About 1 number in 10 is a public job. The rest are closed or not yet published, and answer "not found".
WAAS_ATS = "waas"
WAAS_JOB_URL = "https://www.workatastartup.com/jobs/{number}"
WAAS_SEED = 125711  # A real job from late November 2026, where the first walk starts.
WAAS_MISS_STREAK = 80  # This many "not found" in a row means the newest job has been passed.
WAAS_MAX_CHECKS = 1500  # A cap on one run, so a run never walks for hours.
# The site says "too many requests" after a few dozen quick ones, so pages are read one at a time.
WAAS_GAP_SECONDS = 1.5
WAAS_ATTEMPTS = 4
PAGE_DATA = re.compile(r'data-page="([^"]+)"')


@dataclass
class Job:
    id: str
    company: str
    title: str
    location: str
    url: str
    description: str
    posted_at: str | None
    contact: str | None = None  # A person to greet, when the board names one.


def strip_html(value: str | None) -> str:
    text = html.unescape(html.unescape(value or ""))
    return re.sub(r"\s+", " ", TAGS.sub(" ", text)).strip()


def parse_ashby(company: str, slug: str, data: dict) -> list[Job]:
    jobs = []
    for item in data.get("jobs", []):
        if item.get("isListed") is False:
            continue
        places = [item.get("location") or ""]
        places += [s.get("location", "") for s in item.get("secondaryLocations") or []]
        if item.get("isRemote"):
            places.append("Remote")
        jobs.append(Job(
            id=f"ashby:{slug}:{item['id']}",
            company=company,
            title=(item.get("title") or "").strip(),
            location=" | ".join(p for p in places if p),
            url=item.get("jobUrl") or item.get("applyUrl") or "",
            description=item.get("descriptionPlain") or strip_html(item.get("descriptionHtml")),
            posted_at=item.get("publishedAt"),
        ))
    return jobs


def parse_greenhouse(company: str, slug: str, data: dict) -> list[Job]:
    return [
        Job(
            id=f"greenhouse:{slug}:{item['id']}",
            company=company,
            title=(item.get("title") or "").strip(),
            location=(item.get("location") or {}).get("name") or "",
            url=item.get("absolute_url") or "",
            description=strip_html(item.get("content")),
            # updated_at changes on any edit, so an old posting would look new. Undated counts from first seen.
            posted_at=item.get("first_published"),
        )
        for item in data.get("jobs", [])
    ]


def parse_lever(company: str, slug: str, data: list) -> list[Job]:
    jobs = []
    for item in data:
        categories = item.get("categories") or {}
        places = list(categories.get("allLocations") or [])
        if categories.get("location") and categories["location"] not in places:
            places.insert(0, categories["location"])
        if item.get("workplaceType") == "remote":
            places = [f"Remote {p}" for p in places] or ["Remote"]
        sections = " ".join(
            f"{s.get('text', '')} {strip_html(s.get('content'))}" for s in item.get("lists") or []
        )
        created = item.get("createdAt")
        jobs.append(Job(
            id=f"lever:{slug}:{item['id']}",
            company=company,
            title=(item.get("text") or "").strip(),
            location=" | ".join(places),
            url=item.get("hostedUrl") or item.get("applyUrl") or "",
            description=" ".join(
                part for part in (item.get("descriptionPlain"), sections, item.get("additionalPlain")) if part
            ),
            posted_at=datetime.fromtimestamp(created / 1000, UTC).isoformat() if created else None,
        ))
    return jobs


def parse_workable(company: str, slug: str, data: dict) -> list[Job]:
    jobs = []
    for item in data.get("jobs", []):
        places = [", ".join(p for p in (item.get("city"), item.get("state"), item.get("country")) if p)]
        if item.get("telecommuting"):
            places.append("Remote")
        jobs.append(Job(
            id=f"workable:{slug}:{item['shortcode']}",
            company=company,
            title=(item.get("title") or "").strip(),
            location=" | ".join(p for p in places if p),
            url=item.get("url") or item.get("shortlink") or "",
            description=strip_html(item.get("description")),
            # Workable gives only the day. Counting from the end of it keeps a job posted this morning from looking
            # a day old tonight. It can let a job through up to a day late, never drop a new one.
            posted_at=f"{item['published_on']}T23:59:59+00:00" if item.get("published_on") else None,
        ))
    return jobs


class Throttle:
    """Spaces requests to one site so they start at least gap seconds apart."""

    def __init__(self, gap: float):
        self.gap, self.next_at = gap, 0.0

    async def wait(self) -> None:
        delay = self.next_at - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self.next_at = time.monotonic() + self.gap


def waas_contact(company: dict) -> str | None:
    """Every founder YC lists, joined by "; ". YC's apply box names one founder to reach out to, but only when
    signed in, and it is not always the first one listed, so the note greets them all."""
    names = [(f.get("name") or "").strip() for f in company.get("founders") or [] if isinstance(f, dict)]
    return "; ".join(name for name in names if name) or None


def parse_waas_job(number: int, props: dict) -> Job | None:
    item, company = props.get("job") or {}, props.get("company") or {}
    if not item.get("title") or not company.get("slug"):
        return None
    facts = [f"Pay: {item['salaryRange']}." if item.get("salaryRange") else "",
             f"Experience: {item['minExperience']}." if item.get("minExperience") else "",
             f"Visa: {item['sponsorsVisa']}." if item.get("sponsorsVisa") else "",
             f"Skills: {', '.join(item['skills'])}." if item.get("skills") else "",
             f"Team size: {company['team_size']}." if company.get("team_size") else ""]
    return Job(
        id=f"{WAAS_ATS}:{company['slug']}:{number}",
        company=company.get("name") or company["slug"],
        title=item["title"].strip(),
        location=item.get("location") or "",
        url=WAAS_JOB_URL.format(number=number),
        description=" ".join(part for part in (strip_html(item.get("descriptionHtml")), *facts) if part),
        posted_at=None,  # The page gives no date. The job counts from when BADDIE first saw it.
        contact=waas_contact(company),
    )


async def fetch_waas_job(http: httpx.AsyncClient, number: int, throttle: Throttle) -> tuple[str, Job | None]:
    """("job", job), ("missing", None) when there is no public job with this number, or ("error", None)."""
    for attempt in range(WAAS_ATTEMPTS):
        await throttle.wait()
        try:
            response = await http.get(WAAS_JOB_URL.format(number=number), headers={"Accept": "text/html"})
        except httpx.HTTPError:
            return "error", None
        if response.status_code == 404:
            return "missing", None
        if response.status_code == 429:
            await asyncio.sleep(15 * (attempt + 1))
            continue
        if response.status_code != 200:
            return "error", None
        match = PAGE_DATA.search(response.text)
        try:
            job = parse_waas_job(number, json.loads(html.unescape(match.group(1)))["props"]) if match else None
        except (ValueError, KeyError, TypeError, AttributeError):
            job = None
        return ("job", job) if job else ("missing", None)
    return "error", None


async def scan_waas(last_found: int, recheck: list[int]) -> dict:
    """Checks the numbers that were missing last time, once more, then walks forward from last_found until
    WAAS_MISS_STREAK numbers in a row are missing. Stops at the first error, so nothing is skipped: the next run
    starts where this one stopped."""
    throttle = Throttle(WAAS_GAP_SECONDS)
    jobs, missed, checked, error = [], [], 0, False
    async with client() as http:
        for number in recheck:
            kind, job = await fetch_waas_job(http, number, throttle)
            checked += 1
            if kind == "job":
                jobs.append(job)
            elif kind == "error":
                error = True
                break
        number, streak, walked = last_found, [], []
        while not error and len(streak) < WAAS_MISS_STREAK and checked < WAAS_MAX_CHECKS:
            number += 1
            kind, job = await fetch_waas_job(http, number, throttle)
            checked += 1
            if kind == "error":
                error = True
                break
            if kind == "job":
                jobs.append(job)
                walked += streak
                streak, last_found = [], number
            else:
                streak.append(number)
        missed = walked  # Gaps behind the newest job, which may be published later. The trailing streak is
        # walked again next run anyway, because the next walk starts after last_found.
    return {"jobs": jobs, "last_found": last_found, "missed": missed, "checked": checked, "error": error}


ENDPOINTS = {
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{slug}", parse_ashby),
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true", parse_greenhouse),
    "lever": ("https://api.lever.co/v0/postings/{slug}?mode=json", parse_lever),
    "workable": ("https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true", parse_workable),
}


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        timeout=30,
        follow_redirects=True,
        limits=httpx.Limits(max_connections=CONCURRENCY),
    )


async def fetch_board(http: httpx.AsyncClient, ats: str, slug: str, company: str) -> list[Job] | None:
    """Return jobs, or None when the board is missing or temporarily unavailable."""
    url, parser = ENDPOINTS[ats]
    try:
        response = await http.get(url.format(slug=slug))
        if response.status_code != 200:
            return None
        return parser(company, slug, response.json())
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return None


def slug_candidates(company: dict) -> list[str]:
    name = company.get("name") or ""
    candidates = [company.get("slug") or "", re.sub(r"[^a-z0-9]", "", name.lower())]
    host = urlparse(company.get("website") or "").netloc.lower().removeprefix("www.")
    if host:
        candidates.append(host.split(".")[0])
    return list(dict.fromkeys(c for c in candidates if c))


def board_belongs_to(company: dict, jobs: list[Job]) -> bool:
    """Guard against another company that happens to use the same board slug."""
    name = (company.get("name") or "").lower()
    host = urlparse(company.get("website") or "").netloc.lower().removeprefix("www.")
    text = " ".join(j.description for j in jobs[:5]).lower()
    if host and host in text:
        return True
    return bool(name) and re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", text) is not None


async def discover_company(http, company: dict, gate: asyncio.Semaphore):
    async with gate:
        for slug in slug_candidates(company):
            for ats in ENDPOINTS:
                jobs = await fetch_board(http, ats, slug, company["name"])
                if jobs and board_belongs_to(company, jobs):
                    return company, ats, slug
    return company, None, None


async def discover(known: set[str], limit: int | None = None):
    async with client() as http:
        response = await http.get(YC_HIRING_URL)
        response.raise_for_status()
        hiring = response.json()
        companies = [c for c in hiring if c.get("slug") and c["slug"] not in known]
        if limit:
            companies = companies[:limit]
        gate = asyncio.Semaphore(CONCURRENCY)
        return hiring, await asyncio.gather(*(discover_company(http, c, gate) for c in companies))


async def scan(boards: list[tuple[str, str, str]]) -> tuple[list[Job], int]:
    """Fetch all boards. Returns jobs and the number of boards that failed."""
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(http, board):
        name, ats, slug = board
        async with gate:
            return await fetch_board(http, ats, slug, name)

    async with client() as http:
        results = await asyncio.gather(*(one(http, b) for b in boards))
    jobs = [job for result in results if result for job in result]
    return jobs, sum(result is None for result in results)
