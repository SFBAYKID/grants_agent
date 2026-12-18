"""Promote corroborated live school and nonprofit awards into Grant's native campaign queue."""

from __future__ import annotations

import argparse
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit

from dotenv import load_dotenv

from . import (
    db,
    free_sites,
    grant_feed,
    outreach_review as review,
    public_staff,
    school_directory as directory,
    school_drip,
    school_sequence,
)
from .school_prospects import ResearchHold
from .enrich import neverbounce


def candidates(
    conn: sqlite3.Connection, now: datetime, customers: tuple[set[str], set[str]]
) -> list[tuple[int, str, bool]]:
    """Take unseen verified awards newest first. Discovery URLs are hints, never authorization."""
    today = now.astimezone(school_drip.PACIFIC).date()
    sites = free_sites.saved(today)
    held = {
        r[0]
        for r in conn.execute(
            "SELECT lead_id FROM school_research_holds WHERE julianday(retry_at)>julianday(?)",
            (now.isoformat(),),
        )
    }
    retries = dict(conn.execute("SELECT lead_id,retry_at FROM school_research_holds"))
    domains = {
        r[0]
        for r in conn.execute(
            "SELECT domain FROM school_sequences WHERE mode='production'"
        )
    }
    starts = {**free_sites.school_sites(today), **free_sites.SEEDS}
    result = []
    for r in review.research(conn, today, *customers, limit=None):
        if r["id"] in held or r["source_item_id"] in directory.SITES:
            continue
        if r["source"] == public_staff.SUB:
            key = r["source"] + "|" + r["state"] + "|" + review._key(r["entity_name"])
            url = starts.get((r["state"], review._key(r["entity_name"]))) or sites.get(
                key, {}
            ).get("url", "")
        elif (
            r["source"] in public_staff.PRIME
            and r["nces_id"]
            and r["nces_website_status"] == "verified"
        ):
            url = db.get_lead(conn, r["id"])["nces_website"] or ""
        else:
            continue
        host = (urlsplit(url).hostname or "").removeprefix("www.")
        if not host or host in domains or school_drip.pilot_domain(host):
            continue
        domains.add(host)
        needs_lookup = (
            r["source"] == public_staff.SUB
            and (r["state"], review._key(r["entity_name"])) not in starts
        )
        result.append((r["id"], url, needs_lookup))
    # Stable sort preserves newest first among untried awards. Rotate
    # expired holds oldest retry first so one cohort cannot monopolize a batch.
    return sorted(result, key=lambda entry: retries.get(entry[0], ""))


def run(conn: sqlite3.Connection, now: datetime, limit: int, execute: bool) -> int:
    """Check a bounded batch, preserving earlier successes if a provider fails."""
    customers = review._customers()
    queue = candidates(conn, now, customers)
    print("Candidate domains", len(queue))
    if not queue:
        return 0
    grant_feed.load(now)
    if execute:
        neverbounce.ready()
    prepared = 0
    errors = 0
    paused = False
    attempted = 0
    for lead, url, needs_lookup in queue:
        if attempted >= limit:
            break
        if paused and needs_lookup:
            continue
        attempted += 1
        try:
            if directory.prepare(
                conn, lead, now, url=url, customers=customers, preview=not execute
            ):
                prepared += 1
                if execute:
                    seq = conn.execute(
                        "SELECT * FROM school_sequences WHERE lead_id=? AND mode='production'",
                        (lead,),
                    ).fetchone()
                    school_sequence.stage(conn, seq, now)
            continue
        except free_sites.SearchPause:
            print("Wikidata unavailable. Continuing with independent sites.")
            paused = True
            continue
        except neverbounce.VerificationHold:
            print("Check NeverBounce availability before continuing.")
            return 1
        except ResearchHold as exc:
            reason = str(exc)[:200]
        except Exception as exc:
            reason = type(exc).__name__
            errors += 1
        print("Held", lead, reason)
        if execute:
            with conn:
                conn.execute(
                    """INSERT INTO school_research_holds(lead_id,retry_at,reason)
                VALUES(?,?,?) ON CONFLICT(lead_id) DO UPDATE SET retry_at=excluded.retry_at,reason=excluded.reason""",
                    (
                        lead,
                        (now + timedelta(hours=24)).isoformat(),
                        "Qualification: " + reason,
                    ),
                )
    print("Enrolled" if execute else "Ready for verification", prepared)
    return int(bool(errors))


def main() -> int:
    """Use --preview for live free checks, --execute for bounded verification and enrollment."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--execute", action="store_true")
    parser.add_argument("--limit", type=int, choices=range(1, 51), default=20)
    args = parser.parse_args()
    if not (args.preview or args.execute):
        print("No calls. Use --preview for a read-only eligibility check.")
        return 0
    load_dotenv()
    if (
        os.getenv("GRANT_SCHOOL_EMAIL_MODE") != "production"
        or os.getenv("GRANT_SCHOOL_AUTOMATIC") != "1"
        or not os.getenv("GRANT_SITE_CACHE")
    ):
        raise ResearchHold("Missing production research configuration.")
    if args.execute and (
        not os.getenv("GRANT_SCHOOL_POSTAL_ADDRESS", "").strip()
        or os.getenv("OUTREACH_TEST_EMAIL", "").strip()
        or not 0 < int(os.getenv("GRANT_NEVERBOUNCE_MONTHLY_CREDITS", "0")) <= 500
    ):
        raise ResearchHold(
            "Check mailing address, redirect and monthly verification cap."
        )
    with closing((db.connect if args.execute else db.connect_readonly)()) as conn:
        return run(conn, datetime.now(timezone.utc), args.limit, args.execute)


if __name__ == "__main__":
    raise SystemExit(main())
