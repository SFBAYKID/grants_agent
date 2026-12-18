"""Publish real award research and three proposed messages. No mail transport or approval input."""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from . import db, google_sheets, school_awards
from .db_common import UNCLAIMED_LEAD_PREDICATE
from .enrich import salesforce
from .presentation import display_entity_name
from .reviewed_awards import PROACTIVE_SOURCE_PREDICATE

TABS = ("Research", "Wave 1", "Wave 2", "Wave 3", "Sent", "Responses")
LABEL = "Grant | Outreach review and email history"
QUERY = """SELECT Id,Name FROM Account WHERE Id IN (SELECT AccountId FROM Opportunity
 WHERE IsWon=true AND RecordType.DeveloperName IN ('Verkada','Cloud_Team_SLED'))"""
SECTORS = re.compile(
    r"\b(?:school[s]?|academy|academies|district|church|parish|cathedral|synagogue|temple|mosque|congregation|diocese|isd|usd|k-12)\b",
    re.I,
)
ROLES = ("Operations lead", "Department head", "Executive sponsor")
Row = list[str]
Grid = list[Row]


def tracker_id() -> str:
    """Use a local pin outside git. Never take a destination from Slack."""
    path = Path(__file__).resolve().parent.parent / "secrets" / "outreach_review.id"
    key = path.read_text().strip() if path.is_file() else ""
    return key if re.fullmatch(r"[A-Za-z0-9_-]{25,100}", key) else ""


def _key(name: str) -> str:
    """Ignore spacing, punctuation and common legal suffixes for conservative holds."""
    return re.sub(
        r"[^a-z0-9]",
        "",
        re.sub(
            r"\b(?:inc|incorporated|llc|corp|corporation|the)\b", "", name.casefold()
        ),
    )


def _customers() -> tuple[set[str], set[str]]:
    """Query customer accounts independently of website and contact availability."""
    records, _ = salesforce.readonly_soql(QUERY)
    if not records or any(not r.get("Id") or not r.get("Name") for r in records):
        raise ValueError("Incomplete customer snapshot")
    return {r["Id"][:15] for r in records}, {_key(r["Name"]) for r in records}


def research(
    conn: sqlite3.Connection,
    today: date,
    accounts: set[str],
    names: set[str],
    *,
    limit: int | None = 900,
) -> list[sqlite3.Row]:
    """Pick the newest verified funding event per organization; never clear for sending."""
    rows = conn.execute(
        f"""SELECT l.id,l.entity_name,l.state,l.program,l.nces_id,l.source_item_id,l.source,
        e.occurred_on,e.amount,coalesce(nullif(e.source_url,''),l.detail_url) AS url,
        e.source_locator,l.nces_website_status,l.funds_end,e.event_type,e.backfill,e.suppressed
        FROM leads l JOIN funding_events e ON e.id=l.current_event_id AND e.lead_id=l.id
        WHERE l.status IN ('new','surfaced') AND l.program IN ('NSGP','SVPP')
        AND e.verification_status='verified' AND e.event_type IN ('award_announced','award_obligated')
        AND e.date_precision='day'
        AND e.occurred_on BETWEEN ? AND ? AND (NULLIF(l.funds_end,'') IS NULL OR l.funds_end>=?)
        AND {PROACTIVE_SOURCE_PREDICATE} AND {UNCLAIMED_LEAD_PREDICATE}
        ORDER BY e.occurred_on DESC,l.id""",
        (
            (today - timedelta(days=school_awards.DISTRICT_DAYS)).isoformat(),
            today.isoformat(),
            today.isoformat(),
        ),
    )
    blocked = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT lead_id FROM outreach WHERE lead_id IS NOT NULL"
        )
    }
    # Manual Gmail receipts predate the native ledger. Do not propose these again.
    blocked.update({12360, 12364, 11683, 11682})
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='school_sequences'"
    ).fetchone():
        blocked.update(
            r[0]
            for r in conn.execute(
                "SELECT lead_id FROM school_sequences WHERE mode='production' AND lead_id IS NOT NULL"
            )
        )
    for lead, account in conn.execute(
        """SELECT lead_id,CASE WHEN sobject='Account' THEN record_id ELSE account_id END FROM salesforce_matches"""
    ):
        if account and account[:15] in accounts:
            blocked.add(lead)
    blocked_names = {
        _key(r[1])
        for r in conn.execute("SELECT id,entity_name FROM leads")
        if r[0] in blocked
    }
    chosen = []
    seen: set[str] = set()
    for r in rows:
        name = _key(r["entity_name"])
        keys = {name + "|" + str(r["state"])}
        if r["nces_id"]:
            keys.add("district:" + str(r["nces_id"]))
        if (
            not name
            or not SECTORS.search(r["entity_name"])
            or not r["state"]
            or keys & seen
        ):
            continue
        if (
            name in names
            or name in blocked_names
            or not school_awards.eligible(
                today,
                r["occurred_on"],
                r["source"],
                r["program"],
                r["event_type"],
                r["amount"],
                r["funds_end"],
                r["backfill"],
                r["suppressed"],
            )
        ):
            continue
        if not str(r["url"]).startswith("https://www.usaspending.gov/award/"):
            continue
        seen.update(keys)
        chosen.append(r)
        if limit is not None and len(chosen) >= limit:
            break
    return chosen


def copy_for(name: str, program: str, wave: int) -> tuple[str, str]:
    """Avoid asserting spending plans, deadlines, individual contacts or a prior reply."""
    grant = (
        "Nonprofit Security Grant Program"
        if program == "NSGP"
        else "School Violence Prevention Program"
    )
    subject, body = (
        (
            f"Security planning at {name}",
            f"I saw {name} listed under the {grant}. Who’s coordinating security planning? We help teams evaluate camera coverage and access control. I can send a short walkthrough checklist if that would help.",
        ),
        (
            f"Site priorities at {name}",
            f"Is your team comparing options for {name}? A useful first step is to map entrances, visitor traffic and areas with limited visibility. Would a sample site plan help you compare priorities before requesting quotes?",
        ),
        (
            f"Project review at {name}",
            f"Does {name} have a security project coming up for review? We can put equipment, installation and ongoing costs side by side so the team can compare options. Would a one-page example be useful?",
        ),
    )[wave - 1]
    return (
        subject,
        f"Hello,\n\n{body}\n\nMonarch Connected\nIf you’d prefer no more emails, please reply and let us know.",
    )


def report(
    conn: sqlite3.Connection,
    rows: list[sqlite3.Row],
    today: date,
    prior: dict[str, str],
    count: int,
) -> list[Grid]:
    """Retain eligible reviews and add two more per weekday, idempotently."""
    from .school_directory import SITES
    from .free_sites import saved

    sites = saved(today)
    holds = (
        {
            r[0]: r[1]
            for r in conn.execute(
                """SELECT lead_id,reason FROM school_research_holds
        WHERE reason LIKE 'Qualification: %' AND date(retry_at)>=?""",
                (today.isoformat(),),
            )
        }
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='school_research_holds'"
        ).fetchone()
        else {}
    )

    stamp = today.isoformat()
    new = (
        max(0, 2 - sum(d == stamp for d in prior.values()))
        if today.weekday() < 5
        else 0
    )
    research_tab = [
        [
            f"Grant  /  {stamp}",
            f"{len(rows)} organizations  •  {count} customer accounts checked  •  Research only. All sends held pending full clearance.",
        ],
        [
            "Organization",
            "State",
            "Award date",
            "Program",
            "Selected award",
            "Customer check",
            "Contact status",
            "Source • parent award",
            "Lead ID",
            "Source record",
        ],
    ]
    tabs = [research_tab]
    for i, timing in enumerate(
        (
            "Initial email",
            "1 sending weekday after Wave 1",
            "2 sending weekdays after Wave 2",
        ),
        1,
    ):
        tabs.append(
            [
                [
                    f"Wave {i}  /  Drafts",
                    f"{timing}  •  Queued rows show the actual draft. Role-only examples are for review.",
                ],
                [
                    "Organization",
                    "To • role",
                    "CC roles or queued sender",
                    "Subject",
                    "Proposed email",
                    "Review date",
                    "Lead ID",
                ],
            ]
        )
    for r in rows:
        name = display_entity_name(r["entity_name"])
        lead = str(r["id"])
        review = prior.get(lead, "")
        if not review and new:
            review = stamp
            new -= 1
        money = (
            f"\u0024{r['amount']:,.2f}"
            if isinstance(r["amount"], (float, int))
            else "Unknown"
        )
        entry = sites.get(r["source"] + "|" + r["state"] + "|" + _key(r["entity_name"]))
        research_tab.append(
            [
                name,
                r["state"],
                r["occurred_on"],
                r["program"],
                money,
                "Hold • verify aliases and parent account",
                (
                    holds.get(r["id"], entry["status"])
                    + (
                        " • candidate only " + entry["url"]
                        if entry["url"]
                        else " • hold"
                    )
                )
                if entry
                else holds[r["id"]]
                if r["id"] in holds
                else "Reviewed directory • pending checks"
                if r["source_item_id"] in SITES
                else "Needs verified nonprofit directory and staff"
                if r["source"] == "usaspending-subaward:97.008"
                else "Verify recipients"
                if r["nces_website_status"] == "verified"
                else "Verify site and contacts",
                r["url"],
                lead,
                str(r["source_locator"] or ""),
            ]
        )
        if review:
            for wave in range(1, 4):
                subject, body = copy_for(name, r["program"], wave)
                tabs[wave].append(
                    [
                        name,
                        ROLES[wave - 1],
                        ", ".join(ROLES[: wave - 1]) or "—",
                        subject,
                        body,
                        review,
                        lead,
                    ]
                )
    sent = [
        [
            "Sent  /  Grant",
            "Confirmed Gmail receipts only. Proposed emails stay in the Wave tabs.",
        ],
        [
            "Organization",
            "Wave",
            "Sent at",
            "From",
            "To",
            "Subject",
            "Sent body",
            "Gmail message ID",
        ],
    ]
    replies = [
        ["Responses  /  Grant", "Interested replies only. No raw inbox content."],
        ["Organization", "Status", "Mailbox", "Summary", "Open conversation"],
    ]
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if {"school_steps", "school_sequences"} <= tables:
        for row in conn.execute("""SELECT q.entity,s.wave,q.sender,s.recipient,s.subject,s.body,q.created_at,q.lead_id
            FROM school_steps s JOIN school_sequences q ON q.id=s.sequence_id
            WHERE q.mode='production' AND q.state='active' AND s.state='draft'
              AND q.district LIKE 'directory:%' AND s.wave BETWEEN 1 AND 3
            ORDER BY q.created_at"""):
            tabs[row[1]].insert(
                2,
                [
                    row[0],
                    row[3],
                    "Queued from " + row[2],
                    row[4],
                    row[5],
                    row[6][:10],
                    str(row[7]),
                ],
            )
        for row in conn.execute("""SELECT q.entity,s.wave,s.sent_at,q.sender,s.recipient,s.subject,s.body,s.message_id
            FROM school_steps s JOIN school_sequences q ON q.id=s.sequence_id
            WHERE q.mode='production' AND s.state='done' AND s.wave>0 AND s.sent_at IS NOT NULL
            AND s.message_id<>'' ORDER BY s.sent_at DESC"""):
            sent.append([str(x) for x in row])
    if {"school_notifications", "school_sequences"} <= tables:
        for row in conn.execute("""SELECT q.entity,n.state,n.mailbox,n.summary,n.thread_id FROM school_notifications n
            JOIN school_sequences q ON q.id=n.sequence_id WHERE q.mode='production' AND n.state='posted'"""):
            replies.append(
                [
                    row[0],
                    "Interested",
                    row[2],
                    row[3],
                    f"https://mail.google.com/mail/?authuser={row[2]}#all/{row[4]}",
                ]
            )
    for grid, table in ((sent, "school_steps"), (replies, "school_notifications")):
        if table not in tables:
            grid[0][1] = "Not connected. No production mailbox feed is available."
    return [*tabs, sent, replies]


def updates(grids: list[Grid]) -> list[dict]:
    """Replace six managed tabs together; typed strings cannot execute as formulas."""
    requests = []
    for i, grid in enumerate(grids):
        if len(grid) > 1000:
            raise ValueError("Expand the workbook before publishing more history")
        requests.append(
            {
                "updateCells": {
                    "range": {
                        "sheetId": i,
                        "startRowIndex": 0,
                        "endRowIndex": 1000,
                        "startColumnIndex": 0,
                        "endColumnIndex": len(grid[1]),
                    },
                    "fields": "userEnteredValue",
                    "rows": [
                        {
                            "values": [
                                {"userEnteredValue": {"stringValue": value}}
                                for value in row
                            ]
                        }
                        for row in grid
                    ],
                }
            }
        )
    return requests


def publish(conn: sqlite3.Connection, today: date) -> None:
    """Require the dedicated shared drive, exact file and managed tab identities."""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    key = tracker_id()
    path = google_sheets._key_path()
    drive_id = os.environ["GRANT_EXPORTS_DRIVE_ID"].strip()
    if not key or not path or not drive_id:
        raise ValueError("Missing tracker configuration")
    credentials = service_account.Credentials.from_service_account_file(
        str(path),
        scopes=[
            "https://www.googleapis.com/auth/drive.metadata.readonly",
            "https://www.googleapis.com/auth/spreadsheets",
        ],
    )
    drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
    file = (
        drive.files()
        .get(fileId=key, fields="driveId,name,trashed", supportsAllDrives=True)
        .execute()
    )
    if file["driveId"] != drive_id or file["name"] != LABEL or file["trashed"]:
        raise ValueError("Unexpected tracker")
    sheets = build(
        "sheets", "v4", credentials=credentials, cache_discovery=False
    ).spreadsheets()
    data = sheets.get(
        spreadsheetId=key, fields="sheets(properties(sheetId,title))"
    ).execute()
    titles = {
        s["properties"]["sheetId"]: s["properties"]["title"] for s in data["sheets"]
    }
    if any(titles.get(i) != name for i, name in enumerate(TABS)):
        raise ValueError("Unexpected managed tabs")
    values = (
        sheets.values()
        .get(spreadsheetId=key, range="'Wave 1'!F3:G1000")
        .execute()
        .get("values", [])
    )
    prior = {
        r[1]: date.fromisoformat(r[0]).isoformat()
        for r in values
        if len(r) == 2 and str(r[1]).isdigit()
    }
    accounts, names = _customers()
    conn.execute("BEGIN")
    rows = research(conn, today, accounts, names)
    grids = report(conn, rows, today, prior, len(accounts))
    conn.rollback()
    sheets.batchUpdate(spreadsheetId=key, body={"requests": updates(grids)}).execute()
    check = sheets.values().get(spreadsheetId=key, range="'Research'!A1:B1").execute()
    if check.get("values") != [grids[0][0]]:
        raise RuntimeError("Verify tracker publication")
    print(
        f"Review refreshed: {len(rows)} organizations, {len(grids[1]) - 2} sequences, {len(accounts)} customers screened. No delivery."
    )


def main() -> None:
    """Preview offline by default; production cron holds a single-writer flock."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    load_dotenv(".env")
    today = datetime.now(ZoneInfo("America/Los_Angeles")).date()
    with closing(db.connect_readonly()) as conn:
        if not args.execute:
            print(
                f"Offline preview before customer checks: {len(research(conn, today, set(), set()))} organizations"
            )
        else:
            publish(conn, today)


if __name__ == "__main__":
    main()
