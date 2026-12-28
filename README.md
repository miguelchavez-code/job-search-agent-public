# Job search agent (Docker on Mac)

> **About this public version:** Built by Miguel Chavez. Personal data in this copy (email addresses, phone number, home location and local file paths) was replaced with sample data. The configuration, code and tests are otherwise the same as the version I run. Secrets, the job database and resumes are never included.

Finds senior Solutions Architect, Solutions Engineer and Product Manager roles near Philadelphia, PA and remote in the US. It verifies each posting in the employer's own hiring system, scores it, drafts a tailored resume with Claude, shows everything on a private review page, builds PDFs for the roles you tick, and emails you when the page is ready.

## How it works

| Stage | When | What it does |
| --- | --- | --- |
| `discover` | Monday 6:45 AM | Pulls postings from Greenhouse, Lever, Ashby, Workday, SmartRecruiters and amazon.jobs boards, plus employer career sites read with a browser (plus optional Google Jobs leads), runs validation gates 1 to 8, scores ATS match, asks Claude for a recruiter review of the top 30, then picks up to 10 local, 10 remote and 10 New York City and New Jersey roles by score (different roles at one company all compete), checking each apply link (gate 5). |
| `draft` | Monday 12:45 PM | Rechecks every shortlisted posting (gate 9), writes a tailored Markdown resume and gap analysis per role, runs the accuracy guard, and emails you the review link. |
| `pdf` | When you click **Build ticked PDFs** | Rechecks each ticked posting, then renders the PDF (two page executive template by default, one page for consulting firms). |

The two Monday sessions are split to stay inside Claude Pro usage limits.

### The nine validation gates

A posting reaches the review page only if all pass. Failures go to the "Filtered out" table with the reason. No gate is relaxed to fill the list.

1. **Source of record**: comes from the employer's applicant tracking system, never a job board copy.
2. **Open in the ATS**: the ATS API still returns the job, or (Workday fallback) a real browser finds an apply form.
3. **Freshness**: first published 30 days ago or less.
4. **Not evergreen**: open 60 days or less, not reposted more than twice, no talent pool wording.
5. **Working apply link**: lands on this job with an apply action, not a generic careers page.
6. **Location**: in the United States and in one of three lists of 10: **Local** (places near Philadelphia, any arrangement: on site, hybrid or remote), **Remote** (remote in the US without excluding Pennsylvania), or **New York City and New Jersey** (on site, hybrid, or remote when every listed location is in NYC or New Jersey; set `require_hybrid: true` under `nynj` to keep only hybrid roles). A role matching more than one list goes to the first in that order.
7. **Hard filters**: base pay $160K or more when posted, no clearance, travel 50% or less.
8. **Dedup**: by job ID only. A job is dropped if you already marked that job ID Applied or Reject, or if the same job ID shows up twice in one run. Different job IDs at the same company always compete on score.
9. **Revalidation**: gates 2 and 5 again before the page publishes and before any PDF.

### Three views of your background

| View | What it is | Used by |
| --- | --- | --- |
| Master resume (`master_resume.md`) | Every role, task, metric and rule; the source of truth | The writer (picks facts) and the accuracy guard |
| Skills index (`data/skills_index.md`) | Each skill, tool, domain and certification with recency, depth and a quote from the master | Discovery ATS score (recency weighted) and the ATS loop's "is this supported" check |
| Profile card | Short summary: role families, years, top wins, known gaps | The recruiter review |

The index and card are rebuilt with one Claude call only when the master changes. An index entry whose quote is not found in the master is dropped, so it cannot add experience. Run `docker compose run --rm agent profile` to rebuild now and review `data/skills_index.md`.

### Caching

Job details fetched in the last 14 days are reused (`scoring.detail_cache_days`), so the weekly run only opens new job pages. Open or closed status is never cached. Recruiter reviews are reused while the job text, profile and model are unchanged.

## One time setup

1. **Install Docker Desktop for Mac** (Apple silicon) and start it.
2. **Get a Claude token** (uses your Claude Pro plan, valid for one year). In Terminal:
   ```bash
   curl -fsSL https://claude.ai/install.sh | bash   # skip if Claude Code is already installed
   claude setup-token
   ```
   Copy the token it prints.
3. **Create `.env`** in this folder:
   ```bash
   cp .env.example .env
   open -e .env
   ```
   Paste the token into `CLAUDE_CODE_OAUTH_TOKEN`, and set `MASTER_RESUME_DIR` to the folder that holds `master_resume.md`. With Google Drive for desktop that is usually
   `/Users/you/Library/CloudStorage/GoogleDrive-you@example.com/My Drive/<your folder>`.
4. **Add your master resume**. Start from `examples/master_resume.example.md`, correct anything out of date, add your phone and LinkedIn, and save it as `master_resume.md` in that Drive folder. It is the only source of facts the writer may use.
5. **Gmail (OAuth, send only)**:
   1. In [Google Cloud Console](https://console.cloud.google.com/), create a project, enable the **Gmail API**, and set up the OAuth consent screen as **External**, in Testing mode, with your Gmail address as a test user.
   2. Create credentials: **OAuth client ID**, type **Desktop app**. Download the JSON and save it as `secrets/gmail_client_secret.json`.
   3. Authorize once:
      ```bash
      docker compose build
      docker compose run --rm -p 127.0.0.1:8765:8765 agent auth-gmail
      ```
      Open the printed link, approve, and the token is saved to `secrets/gmail_token.json`.
      Note: while the consent screen stays in Testing mode, Google expires the refresh token after 7 days, so the Monday email would stop after a week. Set the app's publishing status to **In production** and rerun `auth-gmail`; Google shows an "unverified app" warning that you can accept for your own account.
6. **Check the job boards respond**:
   ```bash
   docker compose run --rm agent check-sources
   ```
   Fix or remove any line marked FAIL in `config/config.yaml`.
7. **Start the review page and run once by hand**:
   ```bash
   docker compose up -d web
   docker compose run --rm agent discover
   docker compose run --rm agent draft
   open http://localhost:8787
   ```
8. **Schedule it** (every Monday 6:45 AM and 12:45 PM; if the Mac is asleep, it runs on wake):
   ```bash
   bash scripts/install-schedule.sh
   ```

## Everyday use

- Open http://localhost:8787 after the Monday email.
- Each card shows when and how the posting was verified, scores, recruiter notes, gap analysis and the tailored resume.
- Tick **Make a PDF** and click **Build ticked PDFs**. PDFs land in `data/output/` and get a download link on the card.
- Mark **Applied** or **Reject** so the role never comes back. **Later** keeps it eligible.
- Change minimum pay, posting age or travel in **Filters for the next run**.

## Adding companies

Edit `companies` in `config/config.yaml`:

```yaml
- {name: Example, type: greenhouse, slug: example}      # boards.greenhouse.io/example
- {name: Example, type: lever, slug: example}           # jobs.lever.co/example
- {name: Example, type: ashby, slug: example}           # jobs.ashbyhq.com/example
- name: Example
  type: workday
  host: example.wd5.myworkdayjobs.com                   # from the careers site address
  tenant: example
  site: External_Careers
  search: [solution architect, product manager]
- {name: Amazon, type: amazon, search: [solutions architect]}   # amazon.jobs (Amazon and AWS)
```

Workday and Amazon boards are large, so the agent only fetches full details for titles that match `search.target_titles`.

Two more types:

```yaml
- {name: ServiceNow, type: smartrecruiters, company_id: ServiceNow, search: [architect]}
- name: Google                       # career site with no public feed, read with a real browser
  type: web
  search_url: "https://www.google.com/about/careers/applications/jobs/results?q={q}&location=United%20States"
  job_link: '/jobs/results/(?P<id>\d+)-'     # regex for job page links; (?P<id>...) is the job id
  search: [solutions architect, product manager]
  max_jobs: 30                       # job pages opened per run (default 30)
```

`web` sites are slower (a browser opens each job page) and can break when a site is redesigned; `check-sources` shows FAIL when no job links match. When a site shows no posting date, the agent dates each job by the day it first saw it. The first crawl of such a site only records a baseline, so its existing roles are never shown as new.

Then run `check-sources`. For Google Jobs leads, add `SERPAPI_KEY` to `.env` (free plan, 250 searches a month); leads are only kept if they point to one of these hiring systems.

## Notes and limits

- **Workday** (Comcast, Merck, SAP and others) has no official public API. The agent reads the JSON its career sites load, slowly and in small volume, and falls back to a real browser check when that is blocked.
- **Resume PDFs** use templates that mirror the executive and Jake's Resume designs from the Claude Design canvas. Claude Design itself can't be driven from Docker; use it by hand when you want to restyle one resume.
- **Claude usage**: about 30 recruiter reviews, then 2 calls per drafted resume each week. Lower `scoring.recruiter_top_n` if you hit Pro limits.
- **Tests**: `docker compose run --rm --entrypoint pytest -v ./tests:/app/tests agent -q` runs offline tests (no network, fake Claude).

## Files

```
agent/            pipeline code (sources, validate, ats_score, recruiter, writer, pdf, web, notify)
config/           config.yaml (search, filters, companies) and skills.yaml (ATS vocabulary)
data/             agent.db, logs, output PDFs (created on first run)
secrets/          Gmail OAuth files (never commit)
scripts/          run-stage.sh and install-schedule.sh (launchd)
```
