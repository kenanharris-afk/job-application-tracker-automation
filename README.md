# Job Application Tracker Automation

Two small Python tools that keep a Google Sheets job application tracker up to date, built to replace a Zapier workflow that turned out to be unreliable for something running unattended twice a day.

## Why this exists

I was tracking job applications in a Google Sheet, with a Zapier automation reading confirmation/rejection emails out of Gmail and updating the sheet. It worked in principle, but failed silently often enough — a step would quietly stop firing, or a parse would come back wrong — that I stopped trusting it. Since the actual logic (read an email, figure out what it means, write it to a spreadsheet) isn't complicated, I rebuilt it as a direct integration against the Gmail API, Google Sheets API, and the Claude API instead. More visibility into what's happening, and no black-box automation platform in the middle.

## What's here

### `gmail_status_sync.py`

Pulls emails from a Gmail label, sends each one to Claude with a fixed schema (company name, role title, one of four status values), and syncs the result into the tracker:

- Matches an existing row by company name (case-insensitive) and updates its status
- Appends a new row for a genuinely new application
- Handles multiple separate applications to the same company (`Acme`, `Acme(2)`, ...) instead of colliding them into one row
- Backfills a missing role title from a later email, but never overwrites one that's already set
- Tracks which Gmail message IDs have already been processed, so re-running (or running on a schedule multiple times a day) never double-counts the same email
- Uses a simple lock file so an overlapping manual + scheduled run can't race each other

Designed to run unattended on a schedule (cron, Task Scheduler, etc.) after one interactive first run to authorize Gmail/Sheets access.

### `summarize_applications.py`

Reads the live tracker Sheet directly (same Google auth as `gmail_status_sync.py` — the two files must stay in the same folder, since this one imports its auth helpers from the other) and asks Claude for a short status summary, explicitly flagging any application that hasn't had a follow-up in more than 7 days.

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Google Cloud project (for `gmail_status_sync.py`)

1. Create a project at [console.cloud.google.com](https://console.cloud.google.com/)
2. Enable the **Gmail API** and **Google Sheets API** (APIs & Services → Library)
3. Configure the OAuth consent screen (APIs & Services → OAuth consent screen), External user type, and publish it to Production — while it's in "Testing" status, Google expires the login every 7 days, which will silently break a scheduled job
4. Create OAuth credentials: APIs & Services → Credentials → Create Credentials → OAuth client ID → Desktop app. Download the JSON and save it as `credentials.json` in this folder (never commit this file)

### 3. Anthropic API key

Get a key from [console.anthropic.com](https://console.anthropic.com/settings/keys) and set it as `ANTHROPIC_API_KEY`.

### 4. Environment variables

Copy `.env.example` to `.env` (or set these as real environment variables) and fill in your own values — see that file for the full list, including where to find your spreadsheet's ID and tab `gid` from its URL.

### 5. Gmail label

`gmail_status_sync.py` looks for a label named `Job Applications` by default (override with `GMAIL_LABEL_NAME`). Set up a Gmail filter so relevant emails get labeled automatically.

## Usage

```bash
python gmail_status_sync.py
python summarize_applications.py
```

First run of `gmail_status_sync.py` opens a browser for one-time Google sign-in; after that it runs unattended, which is what makes it safe to put on a schedule. `summarize_applications.py` reuses that same authorization, so run `gmail_status_sync.py` at least once first.

## Sheet layout expected

| Column | Field |
|---|---|
| A | Company |
| B | Role Title |
| C | Resume Version Used |
| D | Salary Range |
| E | Date Applied |
| F | Status |

`gmail_status_sync.py` only ever writes to columns A, B, E, and F — anything else in the sheet is left alone.
