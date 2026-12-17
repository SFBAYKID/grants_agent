"""Prepare school-award outreach inside Grant, including a provider-free rehearsal.

Run python -m grant_watch.school_outreach --help for research and verification.
This entrypoint produces copy for review. Grant's native worker owns the Slack approvals and Gmail transport.
"""

from __future__ import annotations

import argparse
import html
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from . import db, school_fleet, school_prospects as prospects
from .enrich import neverbounce
from .presentation import display_entity_name, plain_fragment

PLAYGROUND = "C0B02721MNK"
PRODUCTION = "C0BSDPM2KPB"


def native_lead(row: sqlite3.Row, channel: str) -> bool:
    """Route school awards away from the legacy Persequor path in Grant venues."""
    from .enrich.finder import _SCHOOL_NAME_RE

    return (channel.startswith("D") or channel in {PLAYGROUND, PRODUCTION}) and (
        bool(row["nces_id"])
        or "school" in str(row["entity_type"] or "").lower()
        or bool(_SCHOOL_NAME_RE.search(str(row["entity_name"])))
    )


def request_native(
    conn: sqlite3.Connection, lead_id: int, channel: str, user: str
) -> str:
    """Enroll a school through Grant after a rostered rep asks for a draft."""
    from . import roster, school_sequence

    if not roster.email_for_slack(user):
        return "A Grant roster member must request school outreach."
    try:
        mode = os.getenv("GRANT_SCHOOL_EMAIL_MODE", "off")
        if mode == "off" or school_sequence.channel(mode) != channel:
            return "School outreach is disabled in this channel."
        created = school_sequence.enroll(
            conn, mode, lead_id, datetime.now(timezone.utc)
        )
        return (
            "Grant queued this district for its owner's review."
            if created
            else "Grant already has a school campaign for this district."
        )
    except Exception as exc:
        return (
            str(exc)
            if isinstance(exc, prospects.ResearchHold)
            else f"School research is on hold ({type(exc).__name__})."
        )


def intro(entity: str, program: str, amount: float | None, first: str) -> str:
    """Compose the first review draft from a verified event and named professional."""
    school = display_entity_name(entity)
    award = f"${amount:,.0f} " if amount and amount > 0 else ""
    return (
        f"Hi {plain_fragment(first)},\n\nCongratulations to {school} on the "
        f"{award}{plain_fragment(program)} award. I’m with Monarch Connected. "
        "Are you considering campus access control or other technology upgrades?\n\n"
        "If you’d prefer no further emails from us, just reply and let me know."
    )


def rehearsal() -> str:
    """Render an explicitly fictional playground example without opening a database."""
    return (
        "Grant school outreach rehearsal · fictional award and recipient\n\n"
        + intro("Example School District", "School Safety", 130_000, "Debra")
        + "\n\nReview only. No prospect email was sent."
    )


def research(conn: sqlite3.Connection, lead_id: int, person_id: str = "") -> str:
    """Quote school decision-makers or verify one previously purchased licensed record."""
    school = prospects.school_for(conn, lead_id, datetime.now(timezone.utc).date())
    people = prospects.candidates(school)
    if not person_id:
        lines = [
            f"{p.display_name} — {p.job_title} (ZoomInfo {p.person_id})" for p in people
        ]
        return (
            "\n".join(lines)
            or "ZoomInfo returned no matching school decision-maker with an email on file."
        )
    person = next((p for p in people if p.person_id == person_id), None)
    if person is None:
        raise prospects.ResearchHold(
            "The selected person is outside the current school shortlist."
        )
    rows = conn.execute(
        """SELECT DISTINCT lower(trim(email)) AS email FROM contacts WHERE lead_id=?
           AND vendor_person_id=? AND contact_status='vendor_licensed'
           AND lower(trim(name))=lower(trim(?)) AND lower(trim(title))=lower(trim(?))""",
        (lead_id, person_id, person.display_name, person.job_title),
    ).fetchall()
    if len(rows) != 1:
        raise prospects.ResearchHold(
            "Use Grant’s existing ZoomInfo quote and approved pull for this exact person first."
        )
    email = str(rows[0]["email"] or "")
    host = email.rpartition("@")[2]
    if host != school.domain and not host.endswith("." + school.domain):
        raise prospects.ResearchHold(
            "The vendor email does not match the district’s official domain."
        )
    prospects.clear_customer_check(school, email)
    verdict = neverbounce.verify(email)
    if verdict not in {"valid", "catchall"}:
        return f"Hold this contact. NeverBounce returned {verdict}."
    # Use the event-specific amount. The lead projection may contain a later
    # program total or another observation's value.
    event = conn.execute(
        "SELECT amount FROM funding_events WHERE id=? AND lead_id=?",
        (school.event_id, lead_id),
    ).fetchone()
    row = db.get_lead(conn, lead_id)
    if event is None or row is None or row["current_event_id"] != school.event_id:
        raise prospects.ResearchHold(
            "The award changed during research. Refresh the shortlist."
        )
    label = (
        "catchall (individual mailbox unconfirmed)"
        if verdict == "catchall"
        else "valid"
    )
    return (
        f"Review draft · ZoomInfo contact · NeverBounce {label}\n\n{row['current_event_source_url']}\n\n"
        + intro(
            school.name,
            str(row["program"] or "school funding"),
            event["amount"],
            person.first_name,
        )
    )


def slack_preview(conn: sqlite3.Connection, lead_id: int, channel: str) -> str:
    """Keep playground rehearsals synthetic and run free school research only in production."""
    if channel == PLAYGROUND:
        return rehearsal()
    if channel != PRODUCTION:
        return "School outreach research runs in Grant’s production channel."
    try:
        return html.escape(research(conn, lead_id))
    except prospects.ResearchHold as exc:
        return str(exc)
    except Exception as exc:
        return f"Research is on hold. The provider check failed ({type(exc).__name__})."


def main(argv: list[str] | None = None) -> int:
    """Run the provider-free demo, a free shortlist, or one authorized verification."""
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument(
        "--authorize-mailbox",
        help="Run Google user OAuth for one configured Grant mailbox.",
    )
    action.add_argument("--rehearse", action="store_true")
    action.add_argument(
        "--check-fleet",
        type=Path,
        help="Check operator-recorded DNS and 30-day mailbox evidence.",
    )
    action.add_argument("--init-verification-ledger", action="store_true")
    action.add_argument("--lead-id", type=int)
    parser.add_argument(
        "--verify-person",
        default="",
        help="Authorize at most one NeverBounce credit for this ZoomInfo ID.",
    )
    parser.add_argument("--db", type=Path, default=db.DEFAULT_DB_PATH)
    args = parser.parse_args(argv)
    if args.verify_person and args.lead_id is None:
        parser.error("--verify-person requires --lead-id")
    try:
        if args.rehearse:
            print(rehearsal())
        elif args.authorize_mailbox:
            from . import school_gmail, school_sequence

            boxes = school_sequence.fleet(datetime.now(timezone.utc), ready=False)
            if args.authorize_mailbox not in {box["email"] for box in boxes}:
                raise prospects.ResearchHold("This address is not in the Grant fleet.")
            school_gmail.authorize(args.authorize_mailbox)
            print("Verified the Google identity and stored its private token.")
        elif args.check_fleet:
            holds = school_fleet.check(args.check_fleet, datetime.now(timezone.utc))
            print(
                "\n".join(holds)
                if holds
                else "The recorded evidence meets the three-mailbox warm-up requirements."
            )
            return 2 if holds else 0
        elif args.init_verification_ledger:
            neverbounce.initialize()
            print("Created the private NeverBounce ledger.")
        else:
            with closing(db.connect_readonly(args.db)) as conn:
                print(research(conn, args.lead_id, args.verify_person))
    except (prospects.ResearchHold, neverbounce.VerificationHold) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"School outreach held ({type(exc).__name__}).", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
