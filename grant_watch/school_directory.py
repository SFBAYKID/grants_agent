"""Qualify Grant recipients through pinned or independently corroborated public directories."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import unquote

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from . import (
    db,
    public_staff,
    grant_feed,
    outreach_review,
    school_drip,
    school_prospects as prospects,
    school_sequence as sequence,
)
from .enrich import neverbounce
from . import school_gmail


@dataclass(frozen=True)
class Directory:
    """Reviewed identity and role boundary. Contact details come only from live publication."""

    name: str
    state: str
    domain: str
    url: str
    location: str
    titles: tuple[str, ...]


SITES = {
    "ASST_NON_EMW-2024-UA-05254_070:5293001": Directory(
        "LORETTO ACADEMY",
        "TX",
        "loretto.org",
        "https://www.loretto.org/contact/employee-directory",
        "El Paso, TX 79903",
        ("IT Manager",),
    ),
}


def directory_for(row: sqlite3.Row, url: str = "") -> Directory:
    """Do not let a shared parent award or guessed NCES district stand in for a subaward."""
    item = row["source_item_id"]
    site = SITES.get(item)
    if not site and url:
        domain = public_staff.candidate_domain(row, url)
        return Directory(row["entity_name"], row["state"], domain, url, "", ())
    if not (
        site
        and row["source"] == "usaspending-subaward:97.008"
        and row["program"] == "NSGP"
        and not row["nces_id"]
        and row["state"] == site.state
        and row["entity_name"] == site.name
        and row["current_event_source_locator"] == item.split(":")[1]
        and row["current_event_source_url"]
        == "https://www.usaspending.gov/award/" + item.split(":")[0]
        and row["current_event_date_precision"] == "day"
        and row["current_event_type"] == "award_obligated"
    ):
        raise prospects.ResearchHold("Unverified private school identity.")
    return site


def parse(site: Directory, html: str) -> list[dict[str, str]]:
    """Require one current same-domain published mailbox per exact role and campus."""
    soup = BeautifulSoup(html, "html.parser")
    if (
        not soup.title
        or site.name not in soup.title.get_text().upper()
        or site.location not in " ".join(soup.stripped_strings)
    ):
        raise prospects.ResearchHold("Directory identity changed.")
    contacts = []
    for level, title in enumerate(site.titles, 1):
        matches = []
        for tr in soup.select("tr"):
            cells = tr.find_all("td", recursive=False)
            if len(cells) >= 4 and cells[2].get_text(strip=True) == title:
                matches.append(cells)
        if len(matches) != 1 or sequence.role(title) != level:
            raise prospects.ResearchHold("Missing or ambiguous directory role.")
        cells = matches[0]
        name = cells[0].get_text(strip=True)
        # Only inspect literal mailto values. Never evaluate embedded page scripts.
        emails = re.findall(r"""mailto:([^'"\s<>]+)""", unquote(str(cells[1])))
        if (
            cells[3].get_text(strip=True) != "All Academy"
            or not re.fullmatch(r"[A-Za-z'-]+, [A-Za-z'-]+", name)
            or len(emails) != 1
            or not re.fullmatch(r"[a-z0-9._+-]+@" + re.escape(site.domain), emails[0])
            or any(c["email"] == emails[0] for c in contacts)
        ):
            raise prospects.ResearchHold("Unverified directory mailbox.")
        contacts.append(
            dict(name=name, first=name.split(", ")[1], email=emails[0], title=title)
        )
    if not contacts:
        raise prospects.ResearchHold("No operational contact.")
    return contacts


def screen(
    conn: sqlite3.Connection,
    lead: int,
    now: datetime,
    url: str = "",
    customers: tuple[set[str], set[str]] | None = None,
) -> tuple[prospects.School, list[dict[str, str]], Directory]:
    """Recheck award, customers, site, activity and mailbox exclusions before verification and send."""
    row = db.get_lead(conn, lead)
    if not row:
        raise prospects.ResearchHold("Missing award.")
    site = directory_for(row, url)
    school = prospects.school_for(conn, lead, now.date(), site=site)
    prospects.clear_customer_check(school)
    accounts, names = customers or outreach_review._customers()
    key = outreach_review._key(site.name)
    if (
        school_drip.pilot_domain(site.domain)
        or any(key in name or (len(name) >= 6 and name in key) for name in names)
        or conn.execute(
            """SELECT 1 FROM leads l JOIN outreach o ON l.id=o.lead_id WHERE upper(l.entity_name)=?""",
            (site.name.upper(),),
        ).fetchone()
        or any(
            str(a or "")[:15] in accounts
            for (a,) in conn.execute(
                """SELECT CASE WHEN sobject='Account' THEN record_id ELSE account_id END FROM salesforce_matches m JOIN leads l ON l.id=m.lead_id WHERE upper(l.entity_name)=?""",
                (site.name.upper(),),
            )
        )
    ):
        raise prospects.ResearchHold("Customer or prior outreach needs review.")
    if site.titles:
        response = requests.get(site.url, timeout=15, allow_redirects=False)
        if response.status_code != 200 or response.url != site.url:
            raise prospects.ResearchHold("Directory unavailable.")
        people = parse(site, response.text)
    else:
        people = public_staff.staff(row, site.url, site.domain)
    addresses = [p["email"] for p in people]
    if grant_feed.blocked(grant_feed.load(now), addresses) or any(
        conn.execute(
            "SELECT 1 FROM school_suppressions WHERE address=?", (address,)
        ).fetchone()
        for address in addresses
    ):
        raise prospects.ResearchHold("Suppressed directory contact.")
    return school, people, site


def receipt(seq: sqlite3.Row) -> str:
    """Bind the public research receipt to one assignment and immutable contact list."""
    fields = [
        seq[k]
        for k in (
            "id",
            "lead_id",
            "event_id",
            "district",
            "source_url",
            "owner",
            "sender",
            "entity",
            "domain",
            "program",
            "amount",
            "contacts",
        )
    ]
    return "directory:" + hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def prior_mail(domain: str) -> None:
    """Check all three dedicated mailboxes for prior correspondence before first contact."""
    for address in school_gmail.MAILBOXES:
        result = school_gmail.get(
            "messages",
            school_gmail.headers_for(address),
            q="in:anywhere {to:" + domain + " from:" + domain + " cc:" + domain + "}",
            includeSpamTrash="true",
            maxResults="1",
        )
        if (
            result.get("messages")
            or result.get("resultSizeEstimate") != 0
            or result.get("nextPageToken")
        ):
            raise prospects.ResearchHold("Prior mail or incomplete mailbox history.")


def duplicate(conn: sqlite3.Connection, row: sqlite3.Row, site: Directory) -> bool:
    """Keep one sequence across repeat grants, recipient domains and district IDs."""
    return bool(
        conn.execute(
            """SELECT 1 FROM school_sequences q LEFT JOIN leads l ON q.lead_id=l.id
    WHERE q.mode='production' AND (q.domain=? OR q.lead_id=? OR (l.nces_id=? AND l.nces_id!='')
    OR (upper(q.entity)=upper(?) AND l.state=?))""",
            (site.domain, row["id"], row["nces_id"], site.name, site.state),
        ).fetchone()
    )


def prepare(
    conn: sqlite3.Connection,
    lead: int,
    now: datetime,
    *,
    url: str = "",
    customers: tuple[set[str], set[str]] | None = None,
    preview: bool = False,
) -> bool:
    """Record a completed public lookup atomically with enrollment, never an owner approval."""
    boxes = sequence.fleet(now, ready=False)
    school, people, site = screen(conn, lead, now, url, customers)
    row = db.get_lead(conn, lead)
    if duplicate(conn, row, site):
        return False
    if not site.titles and row["program"] not in {"SVPP", "NSGP"}:
        raise prospects.ResearchHold("Unexpected funding program.")
    prior_mail(site.domain)
    if preview:
        print("Eligible for NeverBounce", lead, [p["title"] for p in people])
        return True
    for p in people:
        if neverbounce.verify(p["email"]) != "valid":
            raise prospects.ResearchHold("Directory mailbox did not pass NeverBounce.")
        p["verdict"] = "valid"
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if duplicate(conn, row, site):
            return False
        loads = dict(
            conn.execute(
                "SELECT sender,count(*) FROM school_sequences WHERE mode='production' GROUP BY sender"
            )
        )
        box = min(boxes, key=lambda b: loads.get(b["email"], 0))
        token = secrets.token_hex(16)
        conn.execute(
            """INSERT INTO school_sequences
        (id,mode,district,lead_id,event_id,owner,sender,domain,entity,program,amount,source_url,picks,contacts,created_at,state)
        VALUES (?,'production',?,?,?,?,?,?,?,?,NULL,?,'[]',?,?,'active')""",
            (
                token,
                "directory:" + site.domain,
                lead,
                school.event_id,
                box["owner_slack"],
                box["email"],
                site.domain,
                site.name,
                row["program"],
                row["current_event_source_url"],
                json.dumps(people),
                now.isoformat(),
            ),
        )
        seq = conn.execute(
            "SELECT * FROM school_sequences WHERE id=?", (token,)
        ).fetchone()
        conn.execute(
            """INSERT INTO school_steps(token,sequence_id,wave,recipient,subject,body,channel,state,started_at,message_id)
        VALUES(?,?,0,'','Official directory',?,?,'done',?,?)""",
            (
                secrets.token_hex(16),
                token,
                site.url,
                sequence.channel("production"),
                now.isoformat(),
                receipt(seq),
            ),
        )
    return True


def recheck(
    conn: sqlite3.Connection, seq: sqlite3.Row, now: datetime
) -> prospects.School:
    """Stop on any changed recipient, role, event, source or sender."""
    contacts = json.loads(seq["contacts"])
    school, people, site = screen(
        conn, seq["lead_id"], now, contacts[0].get("origin", "")
    )
    step = conn.execute(
        "SELECT * FROM school_steps WHERE sequence_id=? AND wave=0 AND state='done'",
        (seq["id"],),
    ).fetchone()
    if not (
        step
        and step["body"] == site.url
        and site.name == seq["entity"]
        and seq["district"] == "directory:" + site.domain
        and step["message_id"] == receipt(seq)
        and school.event_id == seq["event_id"]
        and school.domain == seq["domain"]
        and [dict(p, verdict="valid") for p in people] == json.loads(seq["contacts"])
    ):
        raise prospects.ResearchHold("Directory assignment changed.")
    if not conn.execute(
        "SELECT 1 FROM school_steps WHERE sequence_id=? AND wave>0 AND state='done'",
        (seq["id"],),
    ).fetchone():
        prior_mail(school.domain)
    return school


def main() -> int:
    """Execute only for reviewed sources, independently of delivery. Default preview makes no calls."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    execute = parser.parse_args().execute
    load_dotenv()
    if not execute:
        print(len(SITES), "reviewed directory bindings. Preview only.")
        return 0
    if (
        os.getenv("GRANT_SCHOOL_EMAIL_MODE") != "production"
        or os.getenv("GRANT_SCHOOL_AUTOMATIC") != "1"
    ):
        raise prospects.ResearchHold("Directory automation disabled.")
    now = datetime.now(timezone.utc)
    errors = 0
    with closing(db.connect()) as conn:
        for item, site in SITES.items():
            row = conn.execute(
                """SELECT id FROM leads WHERE source='usaspending-subaward:97.008' AND source_item_id=?
            AND NOT EXISTS(SELECT 1 FROM school_sequences WHERE mode='production' AND domain=?)""",
                (item, site.domain),
            ).fetchone()
            if not row:
                continue
            try:
                print("Lead", row[0], "prepared", prepare(conn, row[0], now))
            except Exception as exc:
                print(
                    "Lead",
                    row[0],
                    "held",
                    str(exc)
                    if isinstance(exc, prospects.ResearchHold)
                    else type(exc).__name__,
                )
                errors += 1
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
