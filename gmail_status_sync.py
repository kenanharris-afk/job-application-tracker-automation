"""
Pulls emails from a Gmail label, classifies each with Claude (company name +
role + status), and syncs the result into a Google Sheet tracker -- matches
an existing row by company name (case-insensitive) and updates its status,
or appends a new row if it's a new application. Handles multiple separate
applications to the same company (numbered automatically), backfills a
missing role title without ever overwriting one that's already set, and
tracks which emails have already been processed so nothing is double-counted
across runs.

Originally built as a Zapier workflow (Gmail -> AI parsing -> Sheets), which
turned out to fail silently often enough that it wasn't trustworthy for a
twice-daily unattended job. Rebuilt as a direct integration against the
Gmail, Sheets, and Claude APIs instead.

SETUP: see README.md for Google Cloud / OAuth setup and required environment
variables.

FIRST RUN requires a one-time interactive Google sign-in in your browser.
After that it runs unattended, which is what makes it safe to schedule.

Usage:
    python gmail_status_sync.py
"""

import base64
import json
import os
import re
import sys
import time
from email.utils import parsedate_to_datetime
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
import anthropic

SCRIPT_DIR = Path(__file__).resolve().parent
CREDENTIALS_PATH = SCRIPT_DIR / "credentials.json"
TOKEN_PATH = SCRIPT_DIR / "token.json"
LOCK_PATH = SCRIPT_DIR / "sync.lock"
STALE_LOCK_SECONDS = 30 * 60  # a lock older than this is presumed left by a crashed run
PROCESSED_IDS_PATH = SCRIPT_DIR / "processed_message_ids.json"

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]

GMAIL_LABEL_NAME = os.environ.get("GMAIL_LABEL_NAME", "Job Applications")
GMAIL_QUERY = "newer_than:1d"

# Required: the spreadsheet these updates get written to, and the gid (tab)
# within it. Find both in the sheet's URL:
#   https://docs.google.com/spreadsheets/d/<SPREADSHEET_ID>/edit?gid=<SHEET_GID>
SPREADSHEET_ID = os.environ.get("TRACKER_SPREADSHEET_ID")
SHEET_GID = int(os.environ.get("TRACKER_SHEET_GID", "0"))

COMPANY_COLUMN = "A"
ROLE_COLUMN = "B"  # backfilled if blank, never overwritten once set
DATE_APPLIED_COLUMN = "E"  # only set on brand-new rows, never overwritten on updates
STATUS_COLUMN = "F"
LAST_COLUMN = "F"  # new rows are written across A..F

STATUS_OPTIONS = [
    "Application received, pending",
    "Application received, rejected",
    "Application received, next steps",
    "Hired",
]
DEFAULT_STATUS = "Application received, pending"

CLAUDE_MODEL = "claude-opus-5"


# --------------------------------------------------------------------------
# Google auth (Gmail + Sheets share one OAuth token)
# --------------------------------------------------------------------------

def get_google_credentials() -> Credentials:
    creds = None
    if TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CREDENTIALS_PATH.exists():
                print(f"Missing {CREDENTIALS_PATH}.")
                print("See README.md to download your OAuth credentials.")
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
            creds = flow.run_local_server(port=0)
        TOKEN_PATH.write_text(creds.to_json())

    return creds


# --------------------------------------------------------------------------
# Gmail
# --------------------------------------------------------------------------

def find_label_id(gmail, label_name: str) -> str:
    labels = gmail.users().labels().list(userId="me").execute().get("labels", [])
    for label in labels:
        if label["name"].lower() == label_name.lower():
            return label["id"]
    raise RuntimeError(f'No Gmail label named "{label_name}" found on this account.')


def list_recent_label_messages(gmail, label_id: str) -> list[dict]:
    messages = []
    page_token = None
    while True:
        resp = gmail.users().messages().list(
            userId="me",
            labelIds=[label_id],
            q=GMAIL_QUERY,
            pageToken=page_token,
        ).execute()
        messages.extend(resp.get("messages", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return messages


def _header(headers: list[dict], name: str) -> str:
    for h in headers:
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def _extract_plain_text(payload: dict) -> str:
    """Recursively walk a Gmail message payload looking for a text body."""
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")

    for part in payload.get("parts", []) or []:
        text = _extract_plain_text(part)
        if text:
            return text

    if payload.get("mimeType") == "text/html" and payload.get("body", {}).get("data"):
        html = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
        return re.sub(r"<[^>]+>", " ", html)

    return ""


def _format_received_date(headers: list[dict]) -> str:
    """Parse the email's Date header into M/D/YYYY, matching the sheet's date format."""
    raw_date = _header(headers, "Date")
    if not raw_date:
        return ""
    try:
        parsed = parsedate_to_datetime(raw_date)
    except (TypeError, ValueError):
        return ""
    return f"{parsed.month}/{parsed.day}/{parsed.year}"


def get_message_details(gmail, message_id: str) -> dict:
    msg = gmail.users().messages().get(userId="me", id=message_id, format="full").execute()
    headers = msg["payload"].get("headers", [])
    body = _extract_plain_text(msg["payload"])
    return {
        "subject": _header(headers, "Subject"),
        "sender": _header(headers, "From"),
        "body": body.strip()[:8000],  # cap what we send to Claude per email
        "received_date": _format_received_date(headers),
    }


# --------------------------------------------------------------------------
# Claude classification
# --------------------------------------------------------------------------

def classify_email(claude_client, subject: str, sender: str, body: str) -> tuple[str, str, str]:
    prompt = f"""You are classifying an email related to a job application.

Email subject: {subject}
Email sender: {sender}
Email body:
{body}

Extract:
1. "company": the name of the hiring company this email is from or about.
2. "role": the job title / position this application is for, e.g. "Senior
   Software Engineer". If the email doesn't clearly state a specific role,
   use an empty string -- don't guess.
3. "status": exactly one of these four strings, copied verbatim:
   - "Application received, pending"
   - "Application received, rejected"
   - "Application received, next steps"
   - "Hired"

If the email is ambiguous about status, use "Application received, pending".
"""

    response = claude_client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=256,
        output_config={
            "effort": "low",
            "format": {
                "type": "json_schema",
                "schema": {
                    "type": "object",
                    "properties": {
                        "company": {"type": "string"},
                        "role": {"type": "string"},
                        "status": {"type": "string", "enum": STATUS_OPTIONS},
                    },
                    "required": ["company", "role", "status"],
                    "additionalProperties": False,
                },
            },
        },
        messages=[{"role": "user", "content": prompt}],
    )

    text = next(block.text for block in response.content if block.type == "text")
    data = json.loads(text)
    company = (data.get("company") or "").strip()
    role = (data.get("role") or "").strip()
    status = data.get("status") or DEFAULT_STATUS
    if status not in STATUS_OPTIONS:
        status = DEFAULT_STATUS
    return company, role, status


# --------------------------------------------------------------------------
# Sheets
# --------------------------------------------------------------------------

DUPLICATE_SUFFIX_PATTERN = re.compile(r"\s*\((\d+)\)$")


def base_company_key(company: str) -> str:
    """Lowercased company name with any trailing '(N)' duplicate-application marker stripped."""
    return DUPLICATE_SUFFIX_PATTERN.sub("", company).strip().lower()


def get_sheet_title(sheets, spreadsheet_id: str, gid: int) -> str:
    meta = sheets.spreadsheets().get(spreadsheetId=spreadsheet_id, fields="sheets.properties").execute()
    for sheet in meta["sheets"]:
        if sheet["properties"]["sheetId"] == gid:
            return sheet["properties"]["title"]
    raise RuntimeError(f"No tab with gid {gid} found in this spreadsheet.")


def load_company_rows(sheets, spreadsheet_id: str, sheet_title: str) -> tuple[dict, dict, int]:
    """Returns:
      - {base company key: [1-indexed sheet rows, in sheet order]} -- multiple rows
        can share a base company (separate applications to the same company);
        callers use the count to decide the '(N)' suffix for a new one.
      - {1-indexed sheet row: True if Column B (Role Title) already has a value}
      - next free row number
    """
    result = sheets.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!{COMPANY_COLUMN}:{ROLE_COLUMN}",
    ).execute()
    values = result.get("values", [])

    company_rows: dict[str, list[int]] = {}
    role_filled: dict[int, bool] = {}
    for i, row in enumerate(values):
        if i == 0:
            continue  # header row
        row_number = i + 1
        raw_company = (row[0] if len(row) > 0 else "").strip()
        raw_role = (row[1] if len(row) > 1 else "").strip()
        if raw_company:
            key = base_company_key(raw_company)
            company_rows.setdefault(key, []).append(row_number)
        role_filled[row_number] = bool(raw_role)

    return company_rows, role_filled, len(values) + 1


def update_status(sheets, spreadsheet_id: str, sheet_title: str, row: int, status: str):
    sheets.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!{STATUS_COLUMN}{row}",
        valueInputOption="USER_ENTERED",
        body={"values": [[status]]},
    ).execute()


def update_role_title(sheets, spreadsheet_id: str, sheet_title: str, row: int, role: str):
    sheets.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!{ROLE_COLUMN}{row}",
        valueInputOption="USER_ENTERED",
        body={"values": [[role]]},
    ).execute()


def append_row(sheets, spreadsheet_id: str, sheet_title: str, row: int, company: str, role: str, status: str, date_applied: str):
    # Row is A..F: Company, Role Title, Resume Version Used, Salary Range, Date Applied, Status
    sheets.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!{COMPANY_COLUMN}{row}:{LAST_COLUMN}{row}",
        valueInputOption="USER_ENTERED",
        body={"values": [[company, role, "", "", date_applied, status]]},
    ).execute()


# --------------------------------------------------------------------------
# Lock file (prevents two runs -- e.g. a manual run overlapping a scheduled
# one -- from reading the sheet at the same time and both thinking a company
# isn't tracked yet, which produces a spurious duplicate row)
# --------------------------------------------------------------------------

def acquire_lock() -> None:
    if LOCK_PATH.exists():
        age_seconds = time.time() - LOCK_PATH.stat().st_mtime
        if age_seconds < STALE_LOCK_SECONDS:
            print(f"Another run appears to be in progress (lock file is {int(age_seconds)}s old). Exiting.")
            print(f"If you're sure nothing else is running, delete {LOCK_PATH} and try again.")
            sys.exit(1)
        print(f"Found a stale lock ({int(age_seconds)}s old) -- assuming a previous run crashed. Continuing.")

    LOCK_PATH.write_text(str(os.getpid()))


def release_lock() -> None:
    try:
        LOCK_PATH.unlink()
    except FileNotFoundError:
        pass


# --------------------------------------------------------------------------
# Processed-message tracking (idempotency)
#
# The Gmail query looks back 1 day, and this can run more than once a day --
# so the same email may be seen by multiple runs. Without this, an email
# that's still genuinely "pending" gets read as a brand-new application every
# time it's re-seen, creating a spurious duplicate row each run. Tracking
# message IDs means each real email is only ever acted on once, no matter
# how many runs see it.
# --------------------------------------------------------------------------

def load_processed_ids() -> set[str]:
    if PROCESSED_IDS_PATH.exists():
        try:
            return set(json.loads(PROCESSED_IDS_PATH.read_text()))
        except (json.JSONDecodeError, OSError):
            return set()
    return set()


def save_processed_ids(ids: set[str]) -> None:
    PROCESSED_IDS_PATH.write_text(json.dumps(sorted(ids)))


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    if not SPREADSHEET_ID:
        print("TRACKER_SPREADSHEET_ID is not set. See README.md.")
        sys.exit(1)

    acquire_lock()
    try:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            print("ANTHROPIC_API_KEY is not set. See README.md.")
            sys.exit(1)

        creds = get_google_credentials()
        gmail = build("gmail", "v1", credentials=creds)
        sheets = build("sheets", "v4", credentials=creds)
        claude_client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from the environment

        label_id = find_label_id(gmail, GMAIL_LABEL_NAME)
        messages = list_recent_label_messages(gmail, label_id)
        print(f'Found {len(messages)} email(s) labeled "{GMAIL_LABEL_NAME}" from the last day.')

        if not messages:
            return

        sheet_title = get_sheet_title(sheets, SPREADSHEET_ID, SHEET_GID)
        company_rows, role_filled, next_row = load_company_rows(sheets, SPREADSHEET_ID, sheet_title)
        processed_ids = load_processed_ids()

        skipped_already_processed = 0
        for msg_ref in messages:
            if msg_ref["id"] in processed_ids:
                skipped_already_processed += 1
                continue  # already handled in a previous run

            details = get_message_details(gmail, msg_ref["id"])
            company, role, status = classify_email(claude_client, details["subject"], details["sender"], details["body"])

            if not company:
                print(f"  Skipped (no company extracted): {details['subject']!r}")
                processed_ids.add(msg_ref["id"])
                save_processed_ids(processed_ids)
                continue

            key = base_company_key(company)
            existing = company_rows.get(key, [])

            # A fresh "pending" classification for a company that's already tracked
            # means a *separate* application (a real status-progression email for an
            # existing application won't come back around to "pending" again) --
            # give it its own numbered row rather than overwriting the earlier one.
            is_new_application = not existing or status == DEFAULT_STATUS

            if is_new_application:
                row = next_row
                display_name = company if not existing else f"{company}({len(existing) + 1})"
                append_row(sheets, SPREADSHEET_ID, sheet_title, row, display_name, role, status, details["received_date"])
                company_rows.setdefault(key, []).append(row)
                role_filled[row] = bool(role)
                next_row += 1
                print(f"  Added row {row}: {display_name} ({role or 'role unknown'}) -> {status} "
                      f"(applied {details['received_date'] or 'unknown'})")
            else:
                row = existing[-1]  # most recent application to this company
                update_status(sheets, SPREADSHEET_ID, sheet_title, row, status)
                if role and not role_filled.get(row):
                    update_role_title(sheets, SPREADSHEET_ID, sheet_title, row, role)
                    role_filled[row] = True
                    print(f"  Updated row {row}: {company} -> {status} (backfilled role: {role})")
                else:
                    print(f"  Updated row {row}: {company} -> {status}")

            processed_ids.add(msg_ref["id"])
            save_processed_ids(processed_ids)

        if skipped_already_processed:
            print(f"Skipped {skipped_already_processed} email(s) already processed in a previous run.")
    finally:
        release_lock()


if __name__ == "__main__":
    main()
