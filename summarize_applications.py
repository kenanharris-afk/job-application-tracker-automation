"""
Reads a job application tracker CSV (exported from Google Sheets) and uses
Claude to generate a plain-English summary, including a flag for any
application that hasn't been followed up on in over a week.

Usage:
    python summarize_applications.py
    python summarize_applications.py "/path/to/your/export.csv"

Requires the ANTHROPIC_API_KEY environment variable to be set.
See README.md for how to get a key and set it up.
"""

import csv
import os
import sys
from datetime import datetime

import anthropic

DEFAULT_CSV_PATH = "job_applications.csv"
FOLLOWUP_THRESHOLD_DAYS = 7

# Statuses that mean the application is no longer "in flight" -- we don't
# flag these for follow-up even if the dates are old.
CLOSED_STATUS_KEYWORDS = ["rejected", "not yet applied", "withdrawn", "declined", "offer"]


def parse_date(value: str):
    """Parse an M/D/YYYY-style date from the sheet. Returns None if blank/unparseable."""
    value = (value or "").strip()
    if not value:
        return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def load_applications(csv_path: str) -> list[dict]:
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return [row for row in reader]


def compute_followup_flags(applications: list[dict], today: datetime) -> list[dict]:
    """Adds 'needs_followup' and 'days_since_activity' to each application dict."""
    enriched = []
    for app in applications:
        status = (app.get("Status") or "").strip().lower()
        is_closed = any(keyword in status for keyword in CLOSED_STATUS_KEYWORDS)

        followup_date = parse_date(app.get("Follow-up Date", ""))
        applied_date = parse_date(app.get("Date Applied", ""))
        reference_date = followup_date or applied_date

        days_since = None
        needs_followup = False
        if reference_date is not None:
            days_since = (today - reference_date).days
            if not is_closed and days_since >= FOLLOWUP_THRESHOLD_DAYS:
                needs_followup = True

        app_copy = dict(app)
        app_copy["days_since_activity"] = days_since
        app_copy["needs_followup"] = needs_followup
        enriched.append(app_copy)
    return enriched


def build_prompt(applications: list[dict], today: datetime) -> str:
    lines = [f"Today's date: {today.strftime('%Y-%m-%d')}", "", "Application data (CSV rows as records):"]
    for app in applications:
        lines.append(
            "- Company: {company} | Role: {role} | Status: {status} | "
            "Date Applied: {applied} | Follow-up Date: {followup} | "
            "Days since last activity: {days} | Notes: {notes}".format(
                company=app.get("Company", "").strip() or "(unknown)",
                role=app.get("Role Title", "").strip() or "(unknown)",
                status=app.get("Status", "").strip() or "(unknown)",
                applied=app.get("Date Applied", "").strip() or "(blank)",
                followup=app.get("Follow-up Date", "").strip() or "(blank)",
                days=app.get("days_since_activity"),
                notes=(app.get("Contact / Notes", "") or app.get("Fit Notes", "")).strip() or "(none)",
            )
        )

    flagged = [a for a in applications if a["needs_followup"]]
    lines.append("")
    lines.append(
        f"{len(flagged)} application(s) meet the flag criteria: status is still active "
        f"(not rejected/withdrawn/not-yet-applied) AND it has been {FOLLOWUP_THRESHOLD_DAYS}+ days "
        "since the follow-up date (or date applied, if no follow-up date is set)."
    )

    lines.append(
        "\nWrite a short, plain-English summary of my job search for a quick daily check-in. Include:\n"
        "1. A one-line overview (total applications, how many active/pending/rejected).\n"
        "2. A clearly labeled 'Needs Follow-Up' section listing every flagged application by company, "
        "role, and how many days it's been.\n"
        "3. Any notable patterns worth knowing (e.g. several stalled applications, strong-fit roles "
        "still pending).\n"
        "Keep it concise -- this is a quick status check, not a report."
    )
    return "\n".join(lines)


def main():
    csv_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_CSV_PATH

    if not os.path.exists(csv_path):
        print(f"Couldn't find the CSV file at: {csv_path}")
        print("Pass the correct path as an argument, e.g.:")
        print('  python summarize_applications.py "/path/to/your/export.csv"')
        sys.exit(1)

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY is not set. See README.md for how to get a key and set it up.")
        sys.exit(1)

    today = datetime.now()
    applications = load_applications(csv_path)
    applications = compute_followup_flags(applications, today)

    prompt = build_prompt(applications, today)

    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from the environment
    response = client.messages.create(
        model="claude-opus-5",
        max_tokens=1024,
        messages=[{"role": "user", "content": prompt}],
    )

    summary_text = next((block.text for block in response.content if block.type == "text"), "")
    print(summary_text)


if __name__ == "__main__":
    main()
