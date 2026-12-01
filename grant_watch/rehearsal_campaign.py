"""Research fictional funding, freeze three-wave campaigns and simulate a weekday send queue."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

from .rehearsal_api import Provider
from .rehearsal_data import SENDERS, after

DAILY_TARGET = 130
MAILBOX_LIMIT = 50
RESEARCH_LIMIT = 45


def initialize(db: sqlite3.Connection) -> None:
    """Store immutable subjects, research provenance, daily limits and settled receipts."""
    db.executescript("""
    CREATE TABLE IF NOT EXISTS awards (
      org INTEGER PRIMARY KEY, id TEXT UNIQUE, entity TEXT, sector TEXT, program TEXT, amount INTEGER,
      purpose TEXT, topic TEXT, domain TEXT, published TEXT, applicant TEXT, source TEXT,
      campaign TEXT, sender TEXT, status TEXT DEFAULT 'Awaiting research', researched TEXT, reason TEXT);
    CREATE TABLE IF NOT EXISTS contacts (
      id TEXT PRIMARY KEY, org INTEGER REFERENCES awards, rank INTEGER, name TEXT, role TEXT,
      email TEXT, verdict TEXT, why TEXT, UNIQUE(org,rank));
    CREATE TABLE IF NOT EXISTS steps (
      org INTEGER REFERENCES awards, wave INTEGER, recipient TEXT, cc TEXT, subject TEXT, body TEXT,
      due TEXT, sent TEXT, receipt TEXT UNIQUE, status TEXT, PRIMARY KEY(org,wave));
    CREATE TABLE IF NOT EXISTS ticks (day TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS responses (
      id TEXT PRIMARY KEY, org INTEGER REFERENCES awards, day TEXT, kind TEXT, contact TEXT, text TEXT);
    """)


def discover(db: sqlite3.Connection, api: Provider, day: date) -> None:
    """Read every award-feed page and assign awards to the next weekly campaign."""
    offset: int | None = 0
    monday = day + timedelta(days=7 - day.weekday())
    while offset is not None:
        page = api.request(f"/awards?day={day.isoformat()}&offset={offset}")
        for award in page["data"]:
            db.execute(
                """INSERT INTO awards(org,id,entity,sector,program,amount,purpose,topic,domain,
              published,applicant,source,campaign,sender) VALUES(:org,:id,:entity,:sector,:program,:amount,
              :purpose,:topic,:domain,:published,:applicant,:source,:campaign,:sender)
              ON CONFLICT(org) DO NOTHING""",
                {
                    **award,
                    "campaign": monday.isoformat(),
                    "sender": SENDERS[(award["org"] - 1) % len(SENDERS)],
                },
            )
        offset = page["next"]
    db.commit()


def draft(award: sqlite3.Row, contacts: list[dict], index: int) -> tuple[str, str]:
    """Use only fixture award details, and identify Monarch clearly on every touch."""
    first = contacts[index]["name"].split()[0]
    entity, number, topic = award["entity"], award["id"], award["topic"]
    sender = award["sender"].split("@")[0].title()
    subject = f"{entity} | {number} | {topic}"
    previous = contacts[0]["name"]
    if index == 0:
        lead = (
            f"Congratulations to {entity} on the ${award['amount']:,} {award['program']} award. "
            f"The award record lists {award['purpose']}."
        )
        if award["applicant"] == contacts[0]["name"]:
            lead += " It lists you as the applicant contact."
        question = f"Is your team evaluating options for {topic}, or is that decision further out?"
    elif index == 1:
        lead = (
            f"I wrote to {previous} about {entity}’s {award['program']} award ({number}). "
            f"The record mentions {award['purpose']}."
        )
        question = f"Are you the right person to ask about timing for {topic}?"
    else:
        lead = (
            f"I reached out to {previous} and {contacts[1]['name']} about {entity}’s "
            f"${award['amount']:,} award for {award['purpose']}."
        )
        question = (
            "Would a short conversation be useful, or should I close the loop here?"
        )
    return (
        subject,
        f"Hi {first},\n\n{lead}\n\n{question}\n\n{sender}\nMonarch Connected",
    )


def research(db: sqlite3.Connection, api: Provider, day: date) -> None:
    """Look up contacts via fake ZoomInfo, check fake NeverBounce, and queue complete teams."""
    # Count completed decisions as well as holds across restarts of the same date.
    used = db.execute(
        "SELECT count(*) FROM awards WHERE researched=?", (day.isoformat(),)
    ).fetchone()[0]
    for a in db.execute(
        "SELECT * FROM awards WHERE status='Awaiting research' ORDER BY published,org LIMIT ?",
        (max(0, RESEARCH_LIMIT - used),),
    ).fetchall():
        # Refresh the specific source record before paying for any contact in a live adapter.
        evidence = api.request(f"/records/{a['id']}")["data"]
        facts = (
            "id",
            "entity",
            "domain",
            "program",
            "amount",
            "purpose",
            "applicant",
            "source",
        )
        if not evidence or any(evidence.get(field) != a[field] for field in facts):
            with db:
                db.execute(
                    "UPDATE awards SET status='Research hold',reason=?,researched=? WHERE org=?",
                    (
                        "Award evidence changed after discovery",
                        day.isoformat(),
                        a["org"],
                    ),
                )
            continue
        picks = api.request(
            "/gtm/data/v1/contacts/search",
            {"entity": a["entity"], "domain": a["domain"]},
        )["data"]
        details = api.request(
            "/gtm/data/v1/contacts/enrich", {"ids": [p["id"] for p in picks]}
        )["data"]
        emails = {p["id"]: p["email"] for p in details}
        approved = []
        with db:
            for p in picks:
                email = emails.get(p["id"], "")
                verdict = (
                    api.request("/v4/single/check", {"email": email})["result"]
                    if email.rpartition("@")[2] == a["domain"]
                    else "unverified"
                )
                why = (
                    "Named applicant in award record"
                    if p["name"] == a["applicant"]
                    else ("Operational owner", "Department lead", "Executive sponsor")[
                        p["rank"]
                    ]
                )
                db.execute(
                    "INSERT INTO contacts VALUES(?,?,?,?,?,?,?,?)",
                    (
                        p["id"],
                        a["org"],
                        p["rank"],
                        p["name"],
                        p["role"],
                        email,
                        verdict,
                        why,
                    ),
                )
                if verdict == "valid" and email not in {
                    prior["email"] for prior in approved
                }:
                    approved.append({**p, "email": email})
            if len(approved) != 3:
                state, reason = (
                    "Research hold",
                    f"{len(approved)} of 3 distinct roles verified",
                )
            else:
                state, reason = "Queued", ""
                for idx, p in enumerate(approved):
                    subject, body = draft(a, approved, idx)
                    db.execute(
                        "INSERT INTO steps VALUES(?,?,?,?,?,?,?,NULL,NULL,?)",
                        (
                            a["org"],
                            idx + 1,
                            p["email"],
                            json.dumps([r["email"] for r in approved[:idx]]),
                            subject,
                            body,
                            a["campaign"] if idx == 0 else None,
                            "Queued" if idx == 0 else "Waiting for prior wave",
                        ),
                    )
            db.execute(
                "UPDATE awards SET status=?,reason=?,researched=? WHERE org=?",
                (state, reason, day.isoformat(), a["org"]),
            )


def collect_responses(db: sqlite3.Connection, api: Provider, day: date) -> None:
    """Ingest all inbound evidence before spending any capacity on follow-ups."""
    for reply in api.request(f"/mailbox/replies?day={day.isoformat()}")["data"]:
        with db:
            changed = db.execute(
                """INSERT INTO responses VALUES(:id,:org,:day,:kind,:contact,:text)
                                 ON CONFLICT(id) DO NOTHING""",
                reply,
            ).rowcount
            if changed:
                db.execute(
                    "UPDATE steps SET status='Stopped' WHERE org=? AND receipt IS NULL",
                    (reply["org"],),
                )
                db.execute(
                    "UPDATE awards SET status='Stopped',reason=? WHERE org=?",
                    (reply["kind"], reply["org"]),
                )


def deliver(db: sqlite3.Connection, api: Provider, day: date) -> None:
    """Settle follow-ups first, roll excess forward, and deduplicate uncertain sink receipts."""
    counts = dict(
        db.execute(
            """SELECT sender,count(*) FROM steps JOIN awards USING(org)
                              WHERE sent=? GROUP BY sender""",
            (day.isoformat(),),
        ).fetchall()
    )
    rows = db.execute(
        """SELECT s.*,a.sender FROM steps s JOIN awards a USING(org)
                        WHERE s.status IN ('Queued','Reserved') AND s.due<=? AND a.status='Queued'
                        ORDER BY (s.status='Reserved') DESC, (s.wave>1) DESC, s.due,s.org""",
        (day.isoformat(),),
    ).fetchall()
    for s in rows:
        sender = s["sender"]
        if sum(counts.values()) >= DAILY_TARGET:
            break
        if counts.get(sender, 0) >= MAILBOX_LIMIT:
            continue
        key = f"sim-{s['org']}-w{s['wave']}"
        with db:
            db.execute(
                "UPDATE steps SET status='Reserved' WHERE org=? AND wave=?",
                (s["org"], s["wave"]),
            )
        receipt = api.request(
            "/mailbox/send",
            {
                "id": key,
                "org": s["org"],
                "wave": s["wave"],
                "day": day.isoformat(),
                "sender": sender,
                "to": s["recipient"],
                "cc": json.loads(s["cc"]),
                "subject": s["subject"],
                "body": s["body"],
            },
        )
        if receipt != {"id": key, "simulated": True}:
            raise ValueError("Incomplete simulated mail receipt")
        with db:
            db.execute(
                "UPDATE steps SET status='Simulated sent', sent=?,receipt=? WHERE org=? AND wave=?",
                (day.isoformat(), key, s["org"], s["wave"]),
            )
            if s["wave"] < 3:
                due = after(day, s["wave"]).isoformat()
                db.execute(
                    "UPDATE steps SET status='Queued',due=? WHERE org=? AND wave=?",
                    (due, s["org"], s["wave"] + 1),
                )
            else:
                db.execute(
                    "UPDATE awards SET status='Completed' WHERE org=?", (s["org"],)
                )
        counts[sender] = counts.get(sender, 0) + 1
