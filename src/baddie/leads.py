"""Finds startups to contact directly: posts in Hacker News' monthly "Who is hiring?" thread and
companies in the newest Y Combinator batches that have no job board yet. Free: no Claude calls here."""

import asyncio
import html
import json
import re
from datetime import UTC, datetime

import httpx

from . import filters, sources
from .db import fresh_cutoff, now

YC_META_URL = "https://yc-oss.github.io/api/meta.json"
HN_SEARCH_URL = "https://hn.algolia.com/api/v1/search_by_date"
HN_ITEM_URL = "https://hn.algolia.com/api/v1/items/{id}"
HN_POST_URL = "https://news.ycombinator.com/item?id={id}"
HN_USER_URL = "https://hacker-news.firebaseio.com/v0/user/{id}.json"
HN_THREAD_TITLE = "Ask HN: Who is hiring?"
SEASONS = {"winter": 1, "spring": 2, "summer": 3, "fall": 4}
STATUSES = ("contacted", "skipped")
YC_TITLE = "Early engineer (no posting yet)"

# "jo@acme.com", "jo [at] acme [dot] com", "jo (at) acme.com". A plain " at " counts only with " dot ",
# because "I work at acme.com" is ordinary prose.
DOT = r"(?:\.|\s*\[dot\]\s*|\s*\(dot\)\s*|\s*\{dot\}\s*|\s+dot\s+)"
EMAIL = re.compile(
    rf"(?<![\w.+-])([a-z0-9._%+-]+)\s*(?:@|\[at\]|\(at\)|\{{at\}}|<at>)\s*([a-z0-9-]+(?:{DOT}[a-z0-9-]+)+)"
    rf"|(?<![\w.+-])([a-z0-9._%+-]+)\s+at\s+([a-z0-9-]+(?:\s+dot\s+[a-z0-9-]+)+)",
    re.I,
)
DOT_FORM = re.compile(DOT, re.I)
TLD = re.compile(r"\.[a-z]{2,24}$")
LINK = re.compile(r'href="([^"]+)"')
DETAIL = re.compile(
    r"\b(remote|onsite|on-site|hybrid|in[- ]person|in[- ]office|\d+ days|full[- ]?time|part[- ]?time|contract|intern(ship)?|"
    r"visa|equity|salary|relocation|anywhere|worldwide|timezone|utc|gmt|[ep]st)\b|https?://|www\.|[$€£]\s?\d",
    re.I,
)
PLACE_SEPARATORS = re.compile(r"\s*(?:\||;|/|&|\bor\b)\s*", re.I)
REMOTE = re.compile(r"remote|anywhere", re.I)
US_WIDE = re.compile(r"\b(us|usa|u\.s\.|united states|north america|americas|worldwide|global|anywhere)\b", re.I)
# Not "or": "Senior or Lead Backend Engineer" is one role.
# Careers pages BADDIE can read, found in a post's links. Each gives the board's slug.
BOARD_LINKS = (
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.-]+)", re.I)),
    ("greenhouse", re.compile(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)", re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/([\w.-]+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/(?!j/|api/)([\w-]+)", re.I)),
    ("workable", re.compile(r"//(?!apply\.)([\w-]+)\.workable\.com", re.I)),
)
# What follows the board's slug when a link goes to one job, and the "..." where Hacker News cut the link.
JOB_IN_LINK = re.compile(r"(?:/jobs|/j)?/(?!(?:jobs|j)?/?(?:[\s?#]|$))([\w-]*)(\.\.\.)?", re.I)
ROLE_SEPARATORS = re.compile(r"\s*(?:,|;|/|&|\band\b|\n)\s*", re.I)
BODY_ROLE_CHARS = 600


def emails(text: str) -> list[str]:
    found = []
    for match in EMAIL.finditer(text):
        local, domain = (match.group(1), match.group(2)) if match.group(1) else (match.group(3), match.group(4))
        address = f"{local}@{DOT_FORM.sub('.', domain)}".lower().strip(".")
        if TLD.search(address) and address not in found:
            found.append(address)
    return found


def hn_header(text_html: str) -> list[str]:
    """The first line of a post, split on "|": company, roles, locations, and so on."""
    first = re.split(r"<p>", text_html or "", maxsplit=1)[0]
    return [part.strip() for part in sources.strip_html(first).split("|") if part.strip()]


def is_role(part: str) -> bool:
    return bool(filters.INCLUDE.search(part) or filters.MTS.search(part))


def is_detail(part: str) -> bool:
    """Header parts that are not the company: roles, places, work arrangements, pay, and links."""
    return bool(is_role(part) or DETAIL.search(part) or filters.is_foreign(part)
                or filters.location_rank(part) in (1, 2, 3) or filters.US.search(part))


def split_roles(part: str) -> list[str]:
    return [role.strip() for role in ROLE_SEPARATORS.split(part) if role.strip()]


def clean_company(name: str) -> str:
    """Drops links from a company name: "Taskade ( https://www.taskade.com )" is "Taskade", and
    "Zoo -- https://zoo.dev/ -- Los Angeles" is "Zoo". A name that is only a link is kept as it was."""
    text = re.sub(r"\(\s*\)", "", re.sub(r"https?://\S+|www\.\S+", "", name))
    first = re.split(r"\s+(?:--|[-–—])\s+", text.strip(), maxsplit=1)[0]
    cleaned = " ".join(first.split()).strip(" -–—:,")
    return cleaned or name


def hn_company(header: list[str]) -> tuple[str, list[str]]:
    """The company is usually first, but some posts open with a role or a city."""
    company = next((part for part in header if not is_detail(part)), header[0])
    return clean_company(company), [part for part in header if part is not company]


def us_rank(place: str) -> int | None:
    """1 NY, 2 SF, 3 South Bay, 4 elsewhere in the US, or None when the place is not in the US."""
    if filters.is_foreign(place):
        return None
    if filters.NEW_YORK.search(place) or place.strip().lower() == "ny":
        return 1
    if filters.SAN_FRANCISCO.search(place):
        return 2
    if filters.SOUTH_BAY.search(place):
        return 3
    return 4 if filters.US.search(place) else None


def hn_location(details: list[str], include_non_us: bool) -> int | None:
    """Ranks the best US place in the header. Remote counts as US when it says so, or names no foreign place.
    A header with no place at all is kept, so the scorer can read the post."""
    places = [p.strip() for part in details for p in PLACE_SEPARATORS.split(part) if p.strip()]
    # "New York, NY" is one place, but "NY, SF, London" is three.
    pieces = places + [s.strip() for p in places for s in p.split(",") if s.strip()]
    ranks = [rank for p in pieces if (rank := us_rank(p))]
    if ranks:
        return min(ranks)
    remote = [p for p in places if REMOTE.search(p)]
    foreign = any(filters.is_foreign(p) for p in places)
    if any(US_WIDE.search(p) for p in remote) or (remote and not foreign):
        return 4
    if foreign:
        return 5 if include_non_us else None
    return 4


def hn_roles(details: list[str], body: str) -> tuple[list[str], str | None]:
    """Roles that pass the same title filter as job postings, or why none did. A post that names no role in
    its first line often lists them in the opening of its body."""
    named = [role for part in details if is_role(part) for role in split_roles(part) if is_role(role)]
    if not named:
        named = [role for role in split_roles(body[:BODY_ROLE_CHARS]) if is_role(role)][:5]
    if not named:
        return [], "not_swe"
    named = list({role.lower(): role for role in reversed(named)}.values())[::-1]  # Drop repeats, keep order.
    passing = [role for role in named if filters.title_rejection(role) is None]
    return passing, None if passing else filters.title_rejection(named[0])


def parse_hn_post(item: dict, search: dict, profile: str = "") -> dict | None:
    """Turns one top-level comment into a lead, with filter_reason set when it is out of scope.
    profile is the author's HN "about" text: many posts say "email in profile" and put the address only there."""
    text_html = item.get("text")
    if not text_html:
        return None  # Deleted or flagged.
    header = hn_header(text_html)
    if not header:
        return None
    description = sources.strip_html(text_html)
    company, details = hn_company(header)
    body = sources.strip_html("".join(re.split(r"<p>", text_html, maxsplit=1)[1:]))
    roles, role_reason = hn_roles(details, body)
    posted_at = filters.to_utc(item.get("created_at"))
    found = emails(description)
    links = [url for url in map(html.unescape, LINK.findall(text_html)) if not url.startswith("mailto:")]
    in_profile = [] if found else emails(sources.strip_html(profile))
    author = item.get("author")
    contact = "; ".join(part for part in (
        ", ".join(found),
        f"{', '.join(in_profile)} (from their HN profile)" if in_profile else "",
        f"Apply link: {links[0]}" if links and not found else "",
        f"HN user {author}" if author else "",
    ) if part)

    rank = hn_location(details, search["include_non_us"])
    # The post's own age says nothing: companies post every month, mostly for old jobs. Only the job's date counts,
    # and check_postings reads that from the careers page.
    if role_reason:
        reason = role_reason
    elif rank is None:
        reason = "location"
    elif filters.below_salary(description, search["min_salary"]):
        reason = "salary"
    else:
        reason = None
    return {
        "id": f"hn:{item['id']}", "source": "hn", "company": company[:120], "title": ", ".join(roles)[:200] or "Engineer",
        "location": " | ".join(p for p in details if not is_role(p))[:300], "url": HN_POST_URL.format(id=item["id"]),
        "website": links[0] if links else None,
        "contact": contact, "description": description, "posted_at": posted_at,
        "status": "filtered" if reason else "pending", "filter_reason": reason, "location_rank": rank,
    }


def batch_order(key: str) -> tuple[int, int]:
    """'fall-2026' sorts after 'summer-2026'. Unknown names sort first."""
    season, _, year = key.partition("-")
    return (int(year) if year.isdigit() else 0, SEASONS.get(season, 0))


def newest_batches(meta: dict, count: int) -> list[dict]:
    batches = meta.get("batches") or {}
    return [batches[key] for key in sorted(batches, key=batch_order, reverse=True)[:count]]


def yc_lead(company: dict, search: dict) -> dict:
    """A company from a new batch. Its age counts from launch, but YC leads are kept by batch, not by age."""
    location = company.get("all_locations") or ""
    rank = filters.location_rank(location, search["include_non_us"])
    launched = company.get("launched_at")
    description = "\n".join(part for part in (
        company.get("one_liner"), company.get("long_description"),
        f"Batch: {company.get('batch')}. Team size: {company.get('team_size') or 'unknown'}.",
        f"Industries: {', '.join(company.get('industries') or [])}. Tags: {', '.join(company.get('tags') or [])}.",
    ) if part)
    if company.get("status") != "Active" or company.get("nonprofit"):
        reason = "inactive"
    elif rank is None:
        reason = "location"
    else:
        reason = None
    return {
        "id": f"yc:{company['slug']}", "source": "yc", "company": company.get("name") or company["slug"],
        "title": YC_TITLE, "location": location, "url": company.get("url") or "", "website": company.get("website") or None,
        "contact": f"Founders are listed at {company.get('url')}" if company.get("url") else "",
        "description": description,
        "posted_at": datetime.fromtimestamp(launched, UTC).isoformat(timespec="seconds") if launched else None,
        "status": "filtered" if reason else "pending", "filter_reason": reason, "location_rank": rank,
    }


async def fetch_json(http: httpx.AsyncClient, url: str, **params):
    response = await http.get(url, params=params or None)
    response.raise_for_status()
    return response.json()


async def fetch_hn(http: httpx.AsyncClient) -> tuple[str | None, list[dict]]:
    """The newest "Who is hiring?" thread and its top-level posts."""
    found = await fetch_json(http, HN_SEARCH_URL, tags="story,author_whoishiring", hitsPerPage=6)
    story = next((hit for hit in found.get("hits", []) if (hit.get("title") or "").startswith(HN_THREAD_TITLE)), None)
    if story is None:
        return None, []
    thread = await fetch_json(http, HN_ITEM_URL.format(id=story["objectID"]))
    return story["title"], [child for child in thread.get("children", []) if child.get("type") == "comment"]


async def fetch_yc(http: httpx.AsyncClient, count: int) -> list[dict]:
    meta = await fetch_json(http, YC_META_URL)
    companies = []
    for batch in newest_batches(meta, count):
        companies += await fetch_json(http, batch["api"])
    return [c for c in companies if c.get("slug")]


async def find_boards(http: httpx.AsyncClient, companies: list[dict]) -> list:
    gate = asyncio.Semaphore(sources.CONCURRENCY)
    return await asyncio.gather(*(sources.discover_company(http, c, gate) for c in companies))


def insert(conn, lead: dict) -> None:
    stamp = now()
    conn.execute(
        """INSERT OR IGNORE INTO leads (id, source, company, title, location, url, website, contact, description,
           posted_at, first_seen, status, filter_reason, location_rank, updated_at)
           VALUES (:id, :source, :company, :title, :location, :url, :website, :contact, :description,
           :posted_at, :stamp, :status, :filter_reason, :location_rank, :stamp)""",
        {**lead, "stamp": stamp},
    )


def known_ids(conn, prefix: str) -> set[str]:
    return {row[0] for row in conn.execute("SELECT id FROM leads WHERE id LIKE ?", (f"{prefix}:%",))}


def settled_hn_ids(conn) -> set[str]:
    """Saved posts that need no new look. One dropped only for the post's own age is looked at again,
    because that age no longer counts."""
    return known_ids(conn, "hn") - {row[0] for row in conn.execute(
        "SELECT id FROM leads WHERE source = 'hn' AND status = 'filtered' AND filter_reason = 'stale'")}


def authors_to_look_up(conn, items: list[dict], search: dict) -> list[str]:
    """Authors of new, in-scope posts that give no email address, whose HN profile may hold one."""
    known = settled_hn_ids(conn)
    wanted = []
    for item in items:
        if f"hn:{item.get('id')}" in known or not item.get("author"):
            continue
        lead = parse_hn_post(item, search)
        if lead and lead["status"] == "pending" and not emails(lead["description"]) and item["author"] not in wanted:
            wanted.append(item["author"])
    return wanted


async def fetch_profiles(http: httpx.AsyncClient, authors: list[str]) -> dict[str, str]:
    """Each author's HN "about" text. A profile that cannot be read is left out, so the post's own contact is used."""
    gate = asyncio.Semaphore(sources.CONCURRENCY)

    async def one(author: str) -> str:
        async with gate:
            try:
                return (await fetch_json(http, HN_USER_URL.format(id=author)) or {}).get("about") or ""
            except (httpx.HTTPError, ValueError):
                return ""

    found = await asyncio.gather(*(one(author) for author in authors))
    return {author: about for author, about in zip(authors, found) if about}


def add_hn(conn, items: list[dict], search: dict, profiles: dict[str, str] | None = None) -> tuple[int, int]:
    """Saves new posts. A post once dropped only for the post's own age is checked again, because that age no
    longer counts."""
    known = settled_hn_ids(conn)
    new = worth = 0
    for item in items:
        if f"hn:{item.get('id')}" in known:
            continue
        lead = parse_hn_post(item, search, (profiles or {}).get(item.get("author"), ""))
        if lead is None:
            continue
        conn.execute("DELETE FROM leads WHERE id = ? AND filter_reason = 'stale'", (lead["id"],))
        insert(conn, lead)
        new += 1
        worth += lead["status"] == "pending"
    conn.commit()
    return new, worth


def add_yc(conn, companies: list[dict], found: list, already: set[str], search: dict,
           messages: bool = True) -> tuple[int, int, int]:
    """found holds (company, ats, slug) from checking each company for a job board, and already the slugs
    with a board on file. A company with a board joins the regular scan, because its postings show up there.
    With messages off, a company with no board is saved but never scored or written to."""
    board_for = {company["slug"]: (ats, slug) for company, ats, slug in found}
    new = worth = joined = 0
    for company in companies:
        lead = yc_lead(company, search)
        ats, slug = board_for.get(company["slug"], (None, None))
        if ats:
            conn.execute(
                """INSERT OR REPLACE INTO boards (company_key, name, ats, slug, source, checked_at, team_size)
                   VALUES (?, ?, ?, ?, 'yc', ?, ?)""",
                (company["slug"], lead["company"], ats, slug, now(), company.get("team_size")),
            )
        if ats or company["slug"] in already:
            lead.update(status="filtered", filter_reason="has_board")
            joined += 1
        elif not messages and lead["status"] == "pending":
            lead.update(status="filtered", filter_reason="messages_off")
        insert(conn, lead)
        new += 1
        worth += lead["status"] == "pending"
    conn.commit()
    return new, worth, joined


def refresh_yc(conn, companies: list[dict]) -> None:
    """Saves whether YC lists each company as hiring, and its team size. Both change over time, so this runs
    on every fetch, for companies already saved too."""
    conn.executemany("UPDATE leads SET hiring = ?, team_size = ? WHERE id = ?",
                     [(int(bool(c.get("isHiring"))), c.get("team_size"), f"yc:{c['slug']}") for c in companies])
    conn.commit()


def has_board(conn, slug: str) -> bool:
    return conn.execute("SELECT 1 FROM boards WHERE company_key = ? AND ats IS NOT NULL", (slug,)).fetchone() is not None


def board_link(*texts: str) -> tuple[str, str] | None:
    """The first careers page in the post that BADDIE can read, as (ats, slug)."""
    for text in texts:
        for ats, pattern in BOARD_LINKS:
            if text and (match := pattern.search(text)):
                return ats, match.group(1)
    return None


def linked_jobs(board: tuple[str, str], jobs: list, *texts: str) -> list | None:
    """The jobs on this board that the post links to, or None when it links only to the board as a whole.
    Hacker News cuts long links short ("...4bbf-403..."), so a cut link counts only when it fits exactly one job."""
    named, found = False, {}
    for text in texts:
        for ats, pattern in BOARD_LINKS:
            for match in pattern.finditer(text or ""):
                link = JOB_IN_LINK.match(text, match.end())
                if (ats, match.group(1).lower()) != (board[0], board[1].lower()) or not link:
                    continue
                named = True
                job_id, cut = link.group(1).lower(), link.group(2)
                ids = {job.id.rsplit(":", 1)[-1].lower(): job for job in jobs}
                fits = [key for key in ids if key.startswith(job_id)] if cut else [key for key in ids if key == job_id]
                if len(fits) == 1:
                    found[fits[0]] = ids[fits[0]]
    return list(found.values()) if named else None


def newest_role(jobs: list, include_non_us: bool = False):
    """The newest in-scope engineering job with a date, or None."""
    dated = [job for job in jobs if job.posted_at and filters.title_rejection(job.title) is None
             and filters.location_rank(job.location, include_non_us) is not None]
    return max(dated, key=lambda job: filters.to_utc(job.posted_at), default=None)


async def check_postings(conn, http: httpx.AsyncClient, max_age_hours: float,
                         include_non_us: bool = False) -> tuple[int, int]:
    """Only the job's own posting date counts, never the Hacker News post's. For each in-scope Hacker News lead,
    reads the careers page its post links to and finds the newest in-scope engineering job among the ones the post
    links to. Another job on that page never makes the post look new. A post that links only to the page as a whole
    counts by the newest such job there. That job's title, link, and date are saved, so the draft is about that job.
    A lead is drafted only once that date is confirmed and under max_age_hours old (see to_draft).
    A post that links to no careers page BADDIE can read can never be confirmed, so it is dropped before scoring,
    even when it gives a direct email address.
    A lead whose jobs are all old is dropped too, but checked again each run, since the company may post a new job.
    A careers page that cannot be read this run is left for the next run. Returns (old, no readable page)."""
    rows = conn.execute(
        "SELECT id, website, description, contact, score FROM leads WHERE source = 'hn' AND (status IN ('pending', 'scored') "
        "OR (status = 'filtered' AND filter_reason = 'old_posting'))").fetchall()
    boards = {row["id"]: board_link(row["website"] or "", row["description"] or "") for row in rows}
    wanted = sorted({board for board in boards.values() if board})
    gate = asyncio.Semaphore(sources.CONCURRENCY)

    async def one(board):
        async with gate:
            return await sources.fetch_board(http, *board, board[1])

    found = dict(zip(wanted, await asyncio.gather(*(one(board) for board in wanted))))
    old = unreadable = 0
    for row in rows:
        board = boards[row["id"]]
        if board is None:
            drop(conn, row["id"], "no_job_date")
            unreadable += 1
            continue
        jobs = found.get(board)
        if jobs is None:
            continue  # The careers page could not be read this run.
        linked = linked_jobs(board, jobs, row["website"], row["description"])
        role = newest_role(jobs if linked is None else linked, include_non_us)
        posted = filters.to_utc(role.posted_at) if role else None
        conn.execute("UPDATE leads SET job_board = ?, job_posted = ?, job_url = ?, title = COALESCE(?, title) "
                     "WHERE id = ?", (board[0], posted, role.url if role else None, role.title if role else None,
                                      row["id"]))
        if posted is None or filters.is_stale(posted, max_age_hours):
            drop(conn, row["id"], "old_posting")
            old += 1
        else:  # A new job, so the lead is back in play: scored again only if it never was.
            conn.execute("UPDATE leads SET status = ?, filter_reason = NULL, updated_at = ? WHERE id = ? "
                         "AND status = 'filtered'", ("pending" if row["score"] is None else "scored", now(), row["id"]))
    conn.commit()
    return old, unreadable


def drop(conn, lead_id: str, reason: str) -> None:
    conn.execute("UPDATE leads SET status = 'filtered', filter_reason = ?, updated_at = ? WHERE id = ?",
                 (reason, now(), lead_id))


def job_date_line(lead) -> str:
    """When the job behind a Hacker News post was posted, for the draft and the daily list."""
    if lead["source"] != "hn" or not lead["job_board"] or not lead["job_posted"]:
        return ""
    line = f"Job posted: {lead['job_posted'][:10]} on their {lead['job_board'].title()} careers page"
    return f"{line}. Apply there: {lead['job_url']}" if lead["job_url"] else line


def find(conn, config: dict) -> list[str]:
    """Fetches both sources and saves new leads. Returns one line per source for the run log."""
    settings, search = config.get("leads", {}), config["search"]
    lines = []

    async def collect():
        async with sources.client() as http:
            if settings.get("hacker_news", True):
                try:
                    title, items = await fetch_hn(http)
                    profiles = await fetch_profiles(http, authors_to_look_up(conn, items, search))
                    new, worth = add_hn(conn, items, search, profiles)
                    old, unreadable = await check_postings(conn, http, search["max_job_age_hours"],
                                                           search["include_non_us"])
                    lines.append(f"Hacker News: {title or 'no thread found'}, {len(items)} posts, {new} new. "
                                 f"Dropped {old} whose job is over {search['max_job_age_hours']:g} hours old "
                                 f"and {unreadable} that link to no careers page BADDIE can date.")
                except (httpx.HTTPError, ValueError) as error:
                    lines.append(f"Hacker News could not be read this run: {error}")
            if settings.get("yc_batches", 3):
                try:
                    companies = await fetch_yc(http, settings.get("yc_batches", 3))
                    known = known_ids(conn, "yc")
                    fresh = [c for c in companies if f"yc:{c['slug']}" not in known]
                    already = {c["slug"] for c in fresh if has_board(conn, c["slug"])}
                    found = await find_boards(http, [c for c in fresh if c["slug"] not in already])
                    new, worth, joined = add_yc(conn, fresh, found, already, search,
                                                settings.get("yc_messages", True))
                    refresh_yc(conn, companies)
                    lines.append(f"YC: {len(companies)} companies in the newest batches, {new} new, {worth} worth "
                                 f"scoring, {joined} have a job board and joined the regular scan.")
                except (httpx.HTTPError, ValueError) as error:
                    lines.append(f"YC could not be read this run: {error}")

    asyncio.run(collect())
    return lines


def to_draft(conn, min_score: int, limit: int | None, max_age_hours: float, min_team_size: int = 0,
             min_score_not_hiring: int = 0) -> list:
    """Scored leads worth a message: live Hacker News posts, then companies YC lists as hiring, then the rest.
    A Hacker News lead needs a confirmed job on its careers page newer than max_age_hours (check_postings drops
    the rest). The post's date never counts. A YC company not listed as hiring must reach min_score_not_hiring and have at least min_team_size people. One with no team size on file is kept."""
    return conn.execute(
        """SELECT * FROM leads WHERE status = 'scored' AND score >= ? AND (source != 'hn' OR job_posted >= ?)
           AND (source != 'yc' OR hiring = 1
                OR (score >= ? AND (COALESCE(team_size, 0) = 0 OR team_size >= ?)))
           ORDER BY source = 'hn' DESC, COALESCE(hiring, 0) DESC, score DESC, location_rank LIMIT ?""",
        (min_score, fresh_cutoff(max_age_hours), min_score_not_hiring, min_team_size, -1 if limit is None else limit),
    ).fetchall()


def record(conn, lead_id: str, status: str, folder: str | None, problems: list[str]) -> None:
    conn.execute("UPDATE leads SET status=?, folder=?, problems=?, updated_at=? WHERE id=?",
                 (status, folder, json.dumps(problems), now(), lead_id))
    conn.commit()


def mark(conn, lead_id: str, status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"A lead can be marked {' or '.join(STATUSES)}.")
    updated = conn.execute("UPDATE leads SET status=?, updated_at=? WHERE id=?", (status, now(), lead_id))
    if updated.rowcount == 0:
        raise ValueError(f"No saved lead with id {lead_id}.")
    conn.commit()


def is_lead(item_id: str) -> bool:
    return item_id.startswith(("hn:", "yc:"))


def kind(lead) -> str:
    if lead["source"] == "hn":
        return "Hacker News post"
    return "YC company, listed as hiring" if lead["hiring"] else "YC company, not listed as hiring"


def daily_lines(conn, is_today) -> tuple[list[str], int, int]:
    """The daily list's outreach sections, and how many are waiting and were contacted today."""
    rows = conn.execute(
        "SELECT * FROM leads WHERE status IN ('drafted', 'needs_you', 'contacted') ORDER BY score DESC"
    ).fetchall()
    waiting = [r for r in rows if r["status"] in ("drafted", "needs_you")]
    contacted = [r for r in rows if r["status"] == "contacted" and is_today(r["updated_at"])]
    lines = ["", f"## Reach out ({len(waiting)})", ""]
    if waiting:
        lines += ["Drafts to founders, each with a tailored resume in its folder. Edit, attach the resume, and send them yourself.", ""]
    for row in waiting:
        lines.append(f"- **{row['company']}**, {row['title']} ({kind(row)}, score {row['score']}): {row['url']}")
        lines.append(f"  - Contact: {row['contact'] or 'not listed'}")
        if posted := job_date_line(row):
            lines.append(f"  - {posted}")
        if row["status"] == "needs_you":
            lines += [f"  - Write this one yourself: {p}" for p in json.loads(row["problems"] or "[]")]
        if row["folder"]:
            label = "Notes" if row["status"] == "needs_you" else "Draft"
            lines.append(f"  - {label}: private/outreach/{row['folder']}/message.md")
            lines.append(f"  - Resume to attach: private/outreach/{row['folder']}/ (the PDF)")
        lines.append(f"  - Sent it: `uv run baddie mark {row['id']} contacted`. "
                     f"Not interested: `uv run baddie mark {row['id']} skipped`")
    lines += ["", f"## Contacted today ({len(contacted)})", ""]
    lines += [f"- **{row['company']}**, {row['title']}: {row['url']}" for row in contacted]
    return lines, len(waiting), len(contacted)
