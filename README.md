# Job Application & Cold Outreach Engine

A modular, config-driven, local-first Job Application and Anti-Ban Cold Outreach Engine built in Python 3.11+ for Windows.

It attaches safely to your live Chrome session over CDP, extracts and deduplicates job postings across open tabs and configured boards, matches each JD against your 4 resumes, fills applications via accessibility-tree DOM inspection, discovers and verifies HR contacts, and sends drip-paced plain-text Gmail outreach with strict bounce and reply guards.

---

## Architecture Overview

```text
job-outreach-engine/
├── config/                  # Zero-hardcode YAML customization layer
│   ├── profile.yaml         # Canonical candidate facts, CTC, notice period, Q&A bank
│   ├── resumes.yaml         # 4+ PDF resumes mapped to archetypes, keywords & pitch angles
│   ├── sources.yaml         # Toggleable sources, Chrome tab URL patterns, daily caps
│   ├── outreach.yaml        # draft_only/auto_send, caps, jitter, IST window, bounce breaker
│   ├── rules.yaml           # min_fit_score (75), max_yoe, 90d cooldown, 1 HR thread/company
│   └── blacklist.yaml       # Excluded company domains and names
├── resumes/                 # Drop your 4 PDF resumes here
├── secrets/                 # Gmail OAuth2 client_secret.json & token.json (gitignored)
├── data/                    # SQLite database (job_engine.db) + resume_cache.json
├── artifacts/screenshots/   # Confirmation, review & NEEDS_HUMAN blocker screenshots
├── reports/                 # Daily Markdown digests (YYYY-MM-DD.md)
├── src/job_engine/
│   ├── config.py            # Strict Pydantic v2 validation for .env and YAML configs
│   ├── db.py                # Async SQLAlchemy + aiosqlite schema and persistence queries
│   ├── browser_bridge.py    # Module A: Chrome CDP connector + Login/OTP/CAPTCHA detector
│   ├── scraper.py           # Module B: Job extraction, URL canonicalization, dedupe, cooldown
│   ├── matcher.py           # Module C: PDF parser cache + 4-resume 0–100 scorer & fit gate
│   ├── applier.py           # Module D: Accessibility-tree form filler + review queue
│   ├── hr_finder.py         # Module E: Recruiter/HM discovery + syntax/MX/SMTP/API verifier
│   ├── mailer.py            # Module F: Gmail API OAuth2 engine + anti-ban drip/bounce guards
│   ├── reporter.py          # Preflight `doctor` checks + daily Markdown reporter
│   ├── orchestrator.py      # End-to-end pipeline coordinator
│   ├── cli.py               # Typer CLI (`job-engine`)
│   └── dashboard/           # FastAPI + dark-mode local review & approval dashboard
└── tests/                   # Unit test suite (dedupe, matching, rate limits, verifier, config)
```

---

## Exact Windows Setup Guide

### 1. Run `setup.ps1` (Install `uv` & Sync Dependencies)

Open PowerShell inside `job-outreach-engine`:

```powershell
.\setup.ps1
```

This checks/installs `uv`, creates the `.venv` using Python 3.11+, installs all dependencies from `pyproject.toml`, creates runtime folders, and copies `.env.example` to `.env`.

### 2. Launch Chrome with Remote Debugging (CDP)

You have two options on Windows:

#### Option A: Dedicated Persistent Automation Profile (Recommended)
Run:

```powershell
.\setup.ps1 -LaunchChrome
```

Or run Chrome directly from PowerShell:

```powershell
& "C:\Program Files\Google\Chrome\Application\chrome.exe" `
  --remote-debugging-port=9222 `
  --user-data-dir="$env:LOCALAPPDATA\Google\Chrome\AutomationProfile"
```

> **Why `--user-data-dir`?** Chrome 136+ blocks `--remote-debugging-port=9222` on the default `User Data` directory for security. Using `AutomationProfile` persists all logins/cookies across sessions safely without storing passwords in `.env` or YAML.

Log in once inside that Chrome window to LinkedIn, Naukri, Wellfound, Instahyre, Cutshort, etc., and keep job tabs open.

#### Option B: Existing Chrome Session (`chrome://inspect/#remote-debugging`)
1. Open Chrome and navigate to `chrome://inspect/#remote-debugging`.
2. Enable remote debugging on port `9222` (or verify `http://localhost:9222/json/version` responds in browser).

### 3. Configure Gmail API OAuth2 (`secrets/gmail_credentials.json`)

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create/select a project.
2. Enable **Gmail API** under *APIs & Services -> Library*.
3. Configure the **OAuth consent screen** (External -> Testing -> add your Gmail address as a Test User).
4. Create **Credentials -> OAuth client ID -> Desktop app** and download the JSON file.
5. Save it to `.\secrets\gmail_credentials.json`.
6. Set `GMAIL_SENDER_EMAIL=your.email@gmail.com` in `.env`.
7. Run the one-time interactive consent flow:

```powershell
uv run job-engine gmail-auth
```

This creates `.\secrets\gmail_token.json` with narrow scopes (`gmail.compose` and `gmail.readonly`).

### 4. Add Your 4 Resumes & Customize `/config/*.yaml`

1. Drop your 4 PDF resumes into `.\resumes\`:
   - `.\resumes\resume_backend.pdf`
   - `.\resumes\resume_ai_ml.pdf`
   - `.\resumes\resume_fullstack.pdf`
   - `.\resumes\resume_general_sde.pdf`
2. Edit `config\profile.yaml` with your real name, contact details, CTC, notice period, education, and Q&A bank.
3. Adjust keywords/paths in `config\resumes.yaml`, source toggles/URLs in `config\sources.yaml`, outreach caps/window in `config\outreach.yaml`, thresholds in `config\rules.yaml`, and excluded companies in `config\blacklist.yaml`.

---

## Verification & Safe Dry-Run Workflow

### 1. Run Unit Tests

```powershell
uv run pytest -v
```

### 2. Run Preflight Health Check (`doctor`)

```powershell
uv run job-engine doctor
```

Verifies YAML schemas, profile customization, PDF resume parsing, SQLite DB health, Chrome CDP connectivity (`http://localhost:9222`), and Gmail OAuth2 files.

### 3. Safe Dry-Run / Draft Mode

```powershell
# Safe discovery dry-run (reads open matching Chrome tabs, dedupes, scores 4 resumes)
uv run job-engine run-discovery --dry-run

# Full pipeline in safe draft mode:
# - Applications fill forms & queue for 1-click approval (review_before_submit)
# - Outreach creates Gmail drafts only (never auto-sends)
# - Generates /reports/YYYY-MM-DD.md
uv run job-engine run-all --mode=draft
```

### 4. Launch Local Dark-Mode Dashboard

```powershell
uv run job-engine dashboard
```

Open `http://127.0.0.1:8765` in your browser to review queued applications (with screenshots & grounded answers), resolve `NEEDS_HUMAN` blockers (Login/OTP/CAPTCHA), inspect 4-resume match scores, approve Gmail drafts, and view daily Markdown reports.

### 5. Live Mode (Only After Reviewing Drafts)

```powershell
uv run job-engine run-all --mode=live
```

---

## CLI Reference

| Command | Description |
| --- | --- |
| `uv run job-engine doctor` | Checks configs, PDFs, SQLite DB, Chrome CDP, and Gmail OAuth |
| `uv run job-engine run-discovery [--source ...] [--limit N] [--dry-run]` | Scrapes matching Chrome tabs / configured boards, dedupes, scores |
| `uv run job-engine run-apply --mode=draft\|live [--limit N]` | Fills matched jobs via accessibility tree; queues or submits |
| `uv run job-engine run-outreach --mode=draft\|live` | Discovers/verifies HRs, checks replies/bounces, drafts or drip-sends |
| `uv run job-engine run-all --mode=draft\|live` | Runs full pipeline + writes daily Markdown report |
| `uv run job-engine report [--date YYYY-MM-DD]` | Generates `/reports/YYYY-MM-DD.md` |
| `uv run job-engine gmail-auth` | Runs interactive OAuth2 login to save Gmail token |
| `uv run job-engine dashboard` | Starts FastAPI dark-mode dashboard on `127.0.0.1:8765` |
