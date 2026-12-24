# B.A.D.D.I.E.

**Backend Applicant Desperately Demanding Income & Employment**

BADDIE is the LLM agent pipeline I built for my own job search, and I run it every day. Twice a day it scans hundreds of company job boards (Ashby, Greenhouse, Lever, Workable), YC's job board, and Hacker News "Who is hiring?" threads for software engineering jobs posted in the last 24 hours. Claude scores each one against my profile. For the best matches, a stronger model tailors my resume and drafts a cover letter, the application answers, or a short email to the founder. BADDIE then fills the application in a real browser and stops. I review everything and click Submit myself.

**How it's built**

- **Deterministic filters before the model.** Title, location, age, and salary rules drop most postings for free, so Claude only scores jobs that could fit. A cheap model scores and a stronger model writes (Haiku and Opus, set in `config.toml`). Every response uses structured JSON output against a schema.
- **Model output is checked in code.** Resume rewrites that change a metric or add a skill I don't have are rejected. Cover letters and founder emails are checked for numbers or experience not on the resume, and for scripted phrasing. When a check fails, the model gets the specific problems back and tries again. If it still fails, nothing is used.
- **It never submits.** Playwright fills the form, but a network rule blocks any request that would submit the application, so a stray click can't send it. Legal attestations, and personal questions without a saved answer, go to a list for me to handle.
- **Built to run unattended.** The OS scheduler starts it (Task Scheduler on Windows, launchd on Mac), and it exits when the run is done. A lock prevents overlapping runs, missed runs catch up after sign-in, and token spend is tracked against a monthly budget. When credits run out or the API key fails, it stops cleanly and sends a notification.
- **Python, SQLite, asyncio + httpx for concurrent board scans, and 300+ tests.**

The rest of this README is the operating manual I wrote for myself. Personal data (my profile, saved answers, and generated applications) lives in gitignored folders and isn't in the repo.

## Daily workflow

BADDIE only looks at postings from the last 24 hours. Once the schedule is installed, it finds, scores, and prepares new jobs on its own at 9 AM and 9 PM. It also finds startups to contact directly and drafts a message to each founder. A notification tells you when applications or messages are ready. The schedule works on Windows and Mac.

```powershell
uv run baddie schedule install # Once: run on its own at 9 AM and 9 PM
uv run baddie today            # 1. See what is ready and what needs you
uv run baddie fill JOB_ID      # 2. Fill a form, then review it and click Submit
                               # 3. Edit and send each founder message yourself, then:
uv run baddie mark LEAD_ID contacted
```

Copy each `JOB_ID` from the output of `top` or `today`. It looks like `ashby:ramp:415997bf-a1c2-472d-ad54-04bd0d95259b`. A `LEAD_ID` starts with `hn:` or `yc:`, like `yc:tire-swing`.

### YC's job board

Many YC companies post jobs only on YC's own job board, Work at a Startup, not on a careers page BADDIE can scan. YC numbers its jobs in order, so each run checks only the numbers above the newest one it has seen. Any job found there was posted since the last run. It reads one page at a time, about every 1.5 seconds, because YC refuses quick requests. Numbers that were missing are checked once more on the next run, in case the job was published late.

The first run only finds where the numbers end and saves no jobs, because the page gives no date. You apply with your YC account, so BADDIE cannot fill the form. For each match it prepares the tailored resume and `note.md`, a short note to the founder for the form's message box. The daily list links to the job. After you apply, run `uv run baddie mark JOB_ID applied`. Set `search.yc_job_board = false` to turn it off.

### Reaching founders directly

Applying through a job board puts you in the same pile as everyone else. These leads go to the founder instead, often before a job is posted.

- **Hacker News "Who is hiring?"** A new thread opens on the first weekday of each month. Founders post roles there, often with their email. Posts get the same 24-hour window, title, location, and salary filters as jobs.
- **New YC companies.** BADDIE watches the newest 3 YC batches. A company with a job board joins the regular scan, so its postings show up as jobs. With `yc_messages = true`, a company with no board becomes a lead for a cold message to its founders. It is off in your config, because there is no job posting behind these.

Each lead is scored against your profile. For the best ones, BADDIE drafts a short email in `private/outreach/COMPANY/message.md` with the contact, links, why it fits, and a subject line. It follows the same rules as cover letters: no numbers or experience that are not on your resume. If a Hacker News post asks people to write their own message, or not to use AI, BADDIE drafts nothing. It quotes the request in `today` and leaves the contact and fit notes for you. Other requests in the post, such as a resume format, are quoted at the top of the draft. It can miss an unusual wording, so read the post before you send. BADDIE never sends anything. BADDIE also tailors a resume to each lead and saves it next to the draft, with `resume_review.md` listing what changed. When a Hacker News post gives no email, BADDIE checks the poster's HN profile. The post's own date never counts: companies post every month, mostly for jobs that are months old. BADDIE drafts a Hacker News lead only when the post links to an Ashby, Greenhouse, Lever, or Workable careers page and the job is an engineering role posted in the last 24 hours. If the post links to specific jobs, only those count, so another new job at the company does not make an old post look new. If it links only to the careers page, the newest engineering job there counts. The draft names that job, and the daily list links to it so you can apply there. A post with no such page is dropped before scoring, even if it gives a direct email, because BADDIE cannot tell how old the job is. A company whose jobs are all old is checked again each run, in case it posts a new one. Find the founder's email if it is still not listed, attach the resume, send it yourself, and mark it contacted. Each run drafts every lead that scores high enough, best first.

### Scheduled runs

Nothing stays running between runs. The OS scheduler (Task Scheduler on Windows, launchd on a Mac) starts `uv run baddie auto`, which scans, scores, prepares a package for every new match, finds and scores leads, drafts a message for every good lead, and exits. It runs in the background with no window, so it does not interrupt a game. During a full-screen game, Windows holds the notification until you are done.

- A sleeping PC wakes for the run. If the PC was shut down, the missed run happens 2 minutes after you sign in. Signing in again does nothing if a run already finished since the last 9 AM or 9 PM. That record is in `data/last_run.txt`. A failed run does not count, so it is retried.
- You must be signed in. A locked screen is fine.
- Windows keeps a history of each start, skip, and failure. Open Task Scheduler, select BADDIE, and choose the History tab.
- Every run is logged in `private/logs/YEAR-MONTH.log`. A failed run sends a notification.
- If your Anthropic credits run out or the API key stops working, the run stops and a notification says what to fix, at most once a day per problem. Each run starts with a tiny Claude call to check this before it scans. A package cut off partway is removed, so no half-finished one is left behind. A stopped run does not count, so after you fix the problem, the next sign-in or scheduled time runs as usual. To run sooner, use `uv run baddie auto`.
- `uv run baddie schedule` shows the last and next run. `uv run baddie schedule remove` turns it off.
- To run it now by hand, use `uv run baddie auto`. That always runs, even if a scheduled run just finished.
- Only one run works at a time. If a missed run catches up close to the next one, the second is skipped.

#### On a Mac

The same commands work. Instead of Task Scheduler, BADDIE uses launchd, the Mac's built-in scheduler. `schedule install` writes `~/Library/LaunchAgents/com.baddie.auto.plist` and loads it with `launchctl`. The differences:

- A sleeping Mac does not wake for the run. The missed run happens as soon as the Mac wakes. If several were missed, it runs once.
- After you log in, a missed run starts right away, with no 2-minute wait.
- There is no History tab. Errors from before BADDIE's own log opens go to `private/logs/launchd.log`.
- `schedule` shows the last finished run from `data/last_run.txt` and the next 9 AM or 9 PM.
- The first notification may ask you to allow notifications for Script Editor in System Settings.

#### Checking that it ran

Run `uv run baddie schedule`. On Windows, the result number comes from Windows:

| Result | Meaning |
|---|---|
| `0` | The last run finished. |
| `267011` | It has not run yet since it was installed. |
| `1` | The last run failed, or stopped because of your Anthropic account. The log says why. |

Most runs find nothing worth preparing, because few postings in a single day are engineering roles that score 60 or higher for you. When a run finds nothing, it sends no notification. To see what it found, read the newest section of the log. It looks like this:

```
===== 2026-11-25 21:00 =====
Scanned 485 boards (1 failed), 15713 open jobs, 204 new, 5 worth scoring.
Scored 5 jobs, 0 failed. Spent $2.5202 of $20.00 this month.
No new matches to prepare.
Run finished: 0 new matches, 0 packages prepared. Spent $2.5202 of $20.00 this month.
```

A run also sends a notification when less than $1 of the monthly budget is left.

### Running it by hand

Without the schedule, run each step yourself:

```powershell
uv run baddie run              # 1. Find and score new jobs
uv run baddie prepare          # 2. Build packages for every match, startups and newest first
uv run baddie today            # 3. See what is ready and what needs you
uv run baddie fill JOB_ID      # 4. Fill a form, then review it and click Submit
```

## How it works

```mermaid
flowchart TB
    sched["OS scheduler<br/>Task Scheduler or launchd<br/>9 AM and 9 PM"] --> auto["baddie auto<br/>one run at a time<br/>skips if already ran"]

    subgraph jobs["Jobs"]
        direction TB
        boards["Board list<br/>config.toml watchlist<br/>+ YC companies with a board"]
        ats[/"Job boards<br/>Ashby · Greenhouse · Lever"/]
        scan["Scan"]
        filter["Filter<br/>title · location · last 24h · salary"]
        score["Score against profile<br/>Claude Haiku"]
        prepare["Prepare package<br/>tailored resume PDF · cover letter · form answers<br/>Claude Opus"]
        pkgs[("private/applications")]
        ats --> scan
        boards --> scan --> filter --> score --> prepare --> pkgs
    end

    subgraph leads["Founder leads"]
        direction TB
        hn[/"HN Who is hiring?"/]
        yc[/"Newest YC batches"/]
        find["Find leads"]
        lscore["Filter and score<br/>Claude Haiku"]
        draft["Draft founder message<br/>Claude Opus"]
        msgs[("private/outreach")]
        hn --> find
        yc --> find
        find -- "no job board" --> lscore --> draft --> msgs
    end

    auto --> scan
    auto --> find
    find -- "has a job board" --> boards

    auto -.-> notify["Desktop notification"] -.-> you(["You"])
    pkgs --> fill["baddie fill<br/>Playwright fills the form<br/>you click Submit"]
    msgs --> send["Send the message yourself<br/>then baddie mark"]
    you --> today["baddie today<br/>daily list"]
    you --> fill
    you --> send
```

Everything is stored in one SQLite file, `data/baddie.db`. It has tables for boards, jobs, applications, leads, and the API usage that the budget cap counts. Leads have their own table, so a lead can never reach `prepare` or `fill`. Nothing runs between scheduled runs. Each run starts, does its work, and exits.

| Module | Role |
|---|---|
| `cli.py` | Commands, and `auto`, which runs the whole pipeline |
| `sources.py` | Finds job boards for YC companies and scans every board |
| `filters.py` | Title, location, age, and salary rules |
| `account.py` | Stops a run when credits are out or the API key fails |
| `scorer.py` | Scores jobs and leads with Claude, and tracks spending |
| `tailor.py` | Rewrites resume bullets, and rejects any change to a metric or skill |
| `resume_doc.py` | Renders the resume and cover letter PDFs |
| `forms.py` | Reads each platform's application questions |
| `answers.py` | Answers from `answers.toml`, drafts the rest, and flags what needs you |
| `cover_letter.py` | Drafts the letter and checks its claims and voice |
| `applications.py` | Puts a package together, and builds the daily list |
| `filler.py` | Fills the form in a real browser and blocks submission |
| `leads.py` | Reads HN and new YC batches |
| `outreach.py` | Drafts founder messages |
| `scheduler.py` | Lock, run record, logs, and notifications |
| `windows_tasks.py`, `launchd.py` | The Windows and Mac schedulers |

## Commands

### Find jobs

| Command | What it does | Claude cost |
|---|---|---|
| `uv run baddie discover` | Finds job boards for YC companies that are hiring. Run it about once a week. | Free |
| `uv run baddie discover --limit 50` | Checks only 50 companies. | Free |
| `uv run baddie scan` | Fetches open jobs and applies the free filters. | Free |
| `uv run baddie refilter` | Reapplies the filters to saved jobs after you change `config.toml`. | Free |
| `uv run baddie score` | Scores up to 100 waiting jobs. | Under $0.001 per job |
| `uv run baddie rescore` | Scores current matches again after you edit `profile.md`. Applied and skipped jobs are left alone. | Under $0.001 per job |
| `uv run baddie run` | Runs scan and score, then shows the best matches. | Scoring only |
| `uv run baddie run --count 25` | Does the same and shows 25 matches. | Scoring only |
| `uv run baddie top` | Shows saved matches from the last 24 hours: YC startups first, then the newest postings. | Free |
| `uv run baddie top --count 40` | Shows 40 saved matches. | Free |

### Prepare applications

| Command | What it does | Claude cost |
|---|---|---|
| `uv run baddie prepare` | Prepares every match that has no package yet: YC startups first, then the newest. | About $0.12 to $0.16 per job |
| `uv run baddie prepare --limit 10` | Prepares at most 10 matches. | Same per job |
| `uv run baddie prepare JOB_ID` | Prepares one job. Running it again creates a new version. | Same |
| `uv run baddie prepare JOB_ID --track fullstack` | Uses a specific base resume, `backend` or `fullstack`. | Same |
| `uv run baddie tailor JOB_ID` | Same as preparing one job. | Same |

Each package is saved in `private/applications/COMPANY-ROLE/`:

- `Michael_Ma_Resume.pdf`: the tailored one-page resume
- `Michael_Ma_Cover_Letter.pdf`: included only when the application has a cover letter field
- `review.md`: resume changes, keywords, drafted answers, and anything that needs you
- `application.json`: the data BADDIE uses to fill the form

### Apply and track

| Command | What it does | Claude cost |
|---|---|---|
| `uv run baddie fill JOB_ID` | Opens the form and fills it in. You review it, handle any CAPTCHA, click Submit, and close the browser. BADDIE then asks whether you submitted. | Free |
| `uv run baddie replan` | Reapplies `answers.toml` to prepared applications after you add or change an answer. Drafted answers are kept. | Free |
| `uv run baddie mark JOB_ID applied` | Records an application you submitted. | Free |
| `uv run baddie mark JOB_ID skipped` | Removes a job from your to-do list. | Free |

### Reach founders

| Command | What it does | Claude cost |
|---|---|---|
| `uv run baddie leads` | Finds Hacker News and new YC leads, scores them, and drafts a founder message and a tailored resume for every lead that scores high enough. `auto` runs this too. | Under $0.001 per lead scored, about $0.14 to $0.20 per message and resume |
| `uv run baddie leads --limit 10` | Drafts at most 10 messages. | Same per message |
| `uv run baddie mark LEAD_ID contacted` | Records a message you sent. | Free |
| `uv run baddie mark LEAD_ID skipped` | Removes a lead from your list. | Free |

`today` lists waiting drafts under "Reach out" and the ones you sent under "Contacted today".
| `uv run baddie today` | Shows jobs applied to today, what needs you, what is ready, and what was skipped. It also saves the list to `private/daily/`. | Free |

### Schedule

| Command | What it does | Claude cost |
|---|---|---|
| `uv run baddie schedule install` | Runs `auto` every day at 9 AM and 9 PM local time, and after you sign in if one of those was missed. | Same as `auto` |
| `uv run baddie schedule` | Shows the last run, its result, and the next run. | Free |
| `uv run baddie schedule remove` | Stops the scheduled runs. | Free |
| `uv run baddie auto` | Scans, scores, and prepares every new match, logs the run, and notifies you. | Scoring plus about $0.12 to $0.16 per package |
| `uv run baddie auto --limit 10` | Prepares at most 10. | Same per package |

Run `uv run baddie --help` or `uv run baddie COMMAND --help` for the built-in help.

## What BADDIE will not do

- **Click Submit or solve a CAPTCHA.** You do both.
- **Invent experience.** Code rejects resume rewrites that change a metric or add a technology you have not listed.
- **Answer legal questions or guess personal facts.** Agreements and attestations always go to your review list. Personal questions such as citizenship, security clearance, state, past employment at the company, office work, veteran status, conflicts of interest, education history, and demographics such as race, gender, and pronouns are answered only from facts you saved in `answers.toml`. Remove a fact to have BADDIE ask you instead. Security clearance uses four facts: `security_clearance = false` (you hold none), `can_get_clearance = true` (you could get one and are willing to), `ever_held_clearance = false`, and `ever_denied_clearance = false`. Clearance questions that go beyond these, such as polygraphs or certifications, still go to you.
- **Guess demographics.** Any demographic question not covered by `answers.toml` is declined when that option exists.
- **Draft answers when a company restricts AI.** Those answers are flagged for you to write.

On Ashby, BADDIE also fills the education history section and the voluntary self-identification survey. Some platforms, including Ashby, save typed answers and uploaded files as the form is filled, before you click Submit.

## Setup

1. Install [uv](https://docs.astral.sh/uv/).
2. Install the project and its browser:

   ```
   uv sync
   uv run playwright install chromium
   ```

3. Copy `.env.example` to `.env` and add your Anthropic API key.
4. In the Claude Console, buy $10 to $20 of prepaid credits and leave auto-reload off.
5. Add your personal files, which are never stored in git:

   ```
   private/profile.md            Background used for job scoring
   private/resumes/backend.json  Backend base resume
   private/resumes/fullstack.json Full-stack base resume
   private/answers.toml          Standard application answers
   ```

6. Find job boards, then turn on the schedule:

   ```
   uv run baddie discover
   uv run baddie schedule install
   ```

If Windows says "An Application Control policy has blocked this file" when you run BADDIE, Smart App Control is blocking Python. Scheduled runs fail the same way, so fix that first.

If Windows says `uv` is not recognized, run this in the terminal first:

```powershell
$env:Path += ";$env:LOCALAPPDATA\Microsoft\WinGet\Packages\astral-sh.uv_Microsoft.Winget.Source_8wekyb3d8bbwe"
```

### Moving to a Mac

1. Clone the repo from GitHub, then follow the setup steps above.
2. Securely copy `.env`, `private/`, and `data/` from your PC. GitHub does not store them, and `data/` remembers which jobs you have seen and applied to.
3. Use one computer at a time so you do not apply to the same job twice.

## Settings

Edit `config.toml`, then run `uv run baddie refilter` if you changed a search setting.

| Setting | Current value | Meaning |
|---|---|---|
| `budget.monthly_limit_usd` | `20.00` | BADDIE stops making Claude calls once this month's spending reaches this. It resets on the 1st. |
| `search.max_job_age_hours` | `24` | Ignores older postings when scanning, scoring, showing, and preparing. A posting with no date counts from when BADDIE first saw it. |
| `search.startup_max_team_size` | `500` | A YC company this size or smaller counts as a startup and is handled first |
| `search.max_scores_per_run` | `100` | Maximum jobs scored per run |
| `search.min_score_to_show` | `60` | Lowest score shown or prepared |
| `search.min_salary` | `160000` | Skips jobs whose posted range tops out below this. Jobs with no posted pay are kept. |
| `search.skip_companies` | `[]` | Companies whose job boards are not scanned, by name or board slug. |
| `application.cover_letters` | `"any"` | `"any"` drafts for any cover letter field, `"required"` only when it is mandatory |
| `leads.hacker_news` | `true` | Reads Hacker News' "Who is hiring?" thread |
| `leads.yc_batches` | `3` | How many of the newest YC batches to watch. Companies with a job board join the regular scan. `0` turns this off. |
| `leads.yc_messages` | `false` in your config | Cold messages to new YC companies with no job board BADDIE can read |
| `search.yc_job_board` | `true` | Reads new jobs on YC's own job board each run |
| `leads.min_score` | `60` | Lowest lead score that gets a drafted message |
| `watchlist` | 41 companies | Extra companies to scan. Each needs a name, `ats`, and `slug`. |

To add a company you found on Wellfound or elsewhere, find its job board URL and add it to `watchlist`:

```toml
{ name = "Ramp", ats = "ashby", slug = "ramp" },
```

`ats` is `ashby`, `greenhouse`, or `lever`, and `slug` is the company's name in the job board URL.

Prepaid credits with auto-reload off are your real spending limit. `monthly_limit_usd` is a second, local stop.

## Not built yet

- Phone alerts
- LinkedIn message drafts. Founder emails are drafted; LinkedIn messages are not.
- Finding founders' email addresses. Hacker News posts often list one. For YC companies, look them up from the YC page.
- Direct Wellfound scanning
- Direct scanning of bank and other private career portals

## Privacy

`.env`, `private/`, `data/`, and PDF and Word files are ignored by git.

## Tests

```
uv run pytest -q
```
