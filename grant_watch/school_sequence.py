"""Native school campaign enrollment and immutable approval cards for Grant."""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from slack_sdk import WebClient

from . import (
    db,
    roster,
    school_customer_domains,
    school_fleet,
    school_outreach as outreach,
    school_prospects as prospects,
)
from .enrich import neverbounce, zoominfo, zoominfo_credits
from .presentation import display_entity_name

WORKSPACE = "T01DFJLFKE3"


def channel(mode: str) -> str:
    """Require an explicit deployment mode and route it to one fixed Slack channel."""
    if mode not in {"playground", "production"}:
        raise prospects.ResearchHold("School outreach is disabled.")
    return outreach.PLAYGROUND if mode == "playground" else outreach.PRODUCTION


def fleet(now: datetime, *, ready: bool) -> list[dict]:
    """Use a single captured configuration for both validation and mailbox selection."""
    data = json.loads(Path(os.environ["GRANT_SCHOOL_FLEET_PATH"]).read_text())
    holds = school_fleet.evaluate(data, now)
    if ready and holds:
        raise prospects.ResearchHold(
            "The Grant fleet needs current DNS and 30-day warm-up evidence."
        )
    return data["mailboxes"]


def role(title: str) -> int:
    """Assign a distinct level to avoid sending multiple waves to one person."""
    title = title.lower()
    if "superintendent" in title:
        return (
            3
            if title.strip()
            in {
                "superintendent",
                "superintendent of schools",
                "district superintendent",
            }
            else 0
        )
    if re.search(r"\b(director|chief|head|cio|cto)\b", title):
        return 2
    return 1 if re.search(r"\b(manager|coordinator)\b", title) else 0


def enroll(conn: sqlite3.Connection, mode: str, lead_id: int, now: datetime) -> bool:
    """Freeze a bounded shortlist and a single owner before any paid contact lookup."""
    if mode == "playground":
        district, entity, domain = (
            "fixture",
            "Example School District",
            "district.example",
        )
        boxes = [{"email": "grant@example.invalid", "owner_slack": "U01DPJVURHU"}]
        event_id, program, amount, source = (
            0,
            "School Safety",
            130000,
            "fictional rehearsal",
        )
        picks = [
            {
                "id": "1",
                "name": "Debra Example",
                "first": "Debra",
                "title": "Technology Director",
            },
            {
                "id": "2",
                "name": "Sam Example",
                "first": "Sam",
                "title": "Superintendent",
            },
        ]
    elif mode == "production":
        school = prospects.school_for(conn, lead_id, now.date())
        row = db.get_lead(conn, lead_id)
        assert row is not None
        district = str(row["nces_id"])
        if conn.execute(
            "SELECT 1 FROM school_sequences WHERE mode=? AND district=?",
            (mode, district),
        ).fetchone():
            return False
        boxes = fleet(now, ready=False)
        neverbounce.ready()
        people = prospects.candidates(school)
        if not people:
            raise prospects.ResearchHold(
                "No named technology leader or superintendent was found."
            )
        first = people[0]
        is_super = "superintendent" in first.job_title.casefold()
        backup = next(
            (
                p
                for p in people[1:]
                if ("superintendent" in p.job_title.casefold()) != is_super
            ),
            None,
        )
        selected = [first, backup]
        if os.environ.get("GRANT_SCHOOL_AUTOMATIC") == "1":
            from .school_drip import pilot_domain

            if pilot_domain(school.domain):
                raise prospects.ResearchHold("Already contacted in the manual pilot.")
            selected = [
                next((p for p in people if role(p.job_title) == level), None)
                for level in (1, 2, 3)
            ]
            if not selected[0]:
                raise prospects.ResearchHold("No verified operational lead.")
            if not selected[1]:
                selected = selected[:1]
        picks = [
            {
                "id": p.person_id,
                "name": p.display_name,
                "first": p.first_name,
                "title": p.job_title,
            }
            for p in selected
            if p
        ]
        entity, domain, event_id = school.name, school.domain, school.event_id
        event = conn.execute(
            "SELECT amount FROM funding_events WHERE id=? AND lead_id=?",
            (event_id, lead_id),
        ).fetchone()
        program, amount, source = (
            row["program"] or "school funding",
            event["amount"],
            row["current_event_source_url"],
        )
    else:
        raise prospects.ResearchHold("Unknown school deployment mode.")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        loads = dict(
            conn.execute(
                "SELECT sender,count(*) FROM school_sequences WHERE mode=? GROUP BY sender",
                (mode,),
            ).fetchall()
        )
        box = min(boxes, key=lambda b: loads.get(b["email"], 0))
        changed = conn.execute(
            """INSERT INTO school_sequences
            (id,mode,district,lead_id,event_id,owner,sender,domain,entity,program,amount,source_url,picks,created_at,state)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active') ON CONFLICT(mode,district) DO NOTHING""",
            (
                secrets.token_hex(16),
                mode,
                district,
                lead_id,
                event_id,
                box["owner_slack"],
                box["email"],
                domain,
                entity,
                program,
                amount,
                source,
                json.dumps(picks),
                now.isoformat(),
            ),
        )
    return changed.rowcount == 1


def current_school(
    conn: sqlite3.Connection, seq: sqlite3.Row, now: datetime
) -> prospects.School:
    """Reject a stale award or changed school binding at every external boundary."""
    school = prospects.school_for(conn, seq["lead_id"], now.date())
    row = db.get_lead(conn, seq["lead_id"])
    if (
        not row
        or row["nces_id"] != seq["district"]
        or school.domain != seq["domain"]
        or school.event_id != seq["event_id"]
    ):
        raise prospects.ResearchHold("The district or award changed after preparation.")
    return school


def reviewed_school(
    conn: sqlite3.Connection, seq: sqlite3.Row, now: datetime
) -> prospects.School:
    """Recheck unpaid evidence before reserving the approved paid step."""
    picks = json.loads(seq["picks"])
    school = current_school(conn, seq, now)
    neverbounce.ready(len(picks))
    current = {p.person_id: p for p in prospects.candidates(school)}
    if any(
        p["id"] not in current
        or current[p["id"]].display_name != p["name"]
        or current[p["id"]].job_title != p["title"]
        for p in picks
    ):
        raise prospects.ResearchHold(
            "The shortlisted recipients changed; a new review is required."
        )
    return school


def hydrate(
    conn: sqlite3.Connection, seq: sqlite3.Row, school: prospects.School | None
) -> list[dict]:
    """Purchase only the approved IDs, then check current district identity and deliverability."""
    picks = json.loads(seq["picks"])
    if seq["mode"] == "playground":
        return [
            dict(p, email=p["first"].lower() + "@district.example", verdict="simulated")
            for p in picks
        ]
    if school is None:
        raise prospects.ResearchHold("The district needs a fresh identity check.")
    ids = [p["id"] for p in picks]

    def pull() -> tuple[list[zoominfo.ZoomInfoContactDetail], int]:
        """Account for every billed result, including mismatches that Grant discards."""
        details = zoominfo.enrich_contacts(ids)
        return details, zoominfo.billable_records(details)

    neverbounce.ready(len(ids))
    result = zoominfo_credits.spend(
        conn,
        request_key=f"school-contacts:{seq['id']}",
        credits=len(ids),
        work=pull,
        lead_id=seq["lead_id"],
        requested_by=seq["owner"],
    )
    details = {d.person_id: d for d in result if d.matched}
    contacts: list[dict] = []
    domains = school_customer_domains.load_domains()
    for p in picks:
        d = details.get(p["id"])
        if (
            not d
            or d.company_name.strip().casefold() != school.name.casefold()
            or d.display_name != p["name"]
            or d.job_title != p["title"]
        ):
            continue
        email = d.email.strip().lower()
        host = email.rpartition("@")[2]
        if host != school.domain and not host.endswith("." + school.domain):
            continue
        if any(c["email"] == email for c in contacts):
            continue
        if school_customer_domains.blocks(host, domains):
            continue
        verdict = neverbounce.verify(email)
        if verdict == "valid":
            contacts.append(dict(p, email=email, verdict=verdict))
    if os.getenv("GRANT_SCHOOL_AUTOMATIC") == "1":
        for index, person in enumerate(contacts):
            if person["verdict"] != "valid" or role(person["title"]) != index + 1:
                contacts = contacts[:index]
                break
    if not contacts:
        raise prospects.ResearchHold(
            "No selected contact passed identity and mailbox checks."
        )
    return contacts


def next_day(sent: datetime, days: int) -> datetime:
    """Count sending weekdays from a confirmed receipt, preserving its time of day."""
    while days > 0:
        sent += timedelta(days=1)
        if sent.weekday() < 5:
            days -= 1
    return sent


def stage(conn: sqlite3.Connection, seq: sqlite3.Row, now: datetime) -> None:
    """Freeze a research quote or the next due email before posting its approval."""
    prior = conn.execute(
        "SELECT * FROM school_steps WHERE sequence_id=? ORDER BY wave DESC LIMIT 1",
        (seq["id"],),
    ).fetchone()
    wave = prior["wave"] + 1 if prior else 0
    if prior and prior["state"] != "done":
        return
    picks = json.loads(seq["picks"])
    if wave == 0:
        names = "\n".join(p["name"] + " — " + p["title"] for p in picks)
        subject = "Review school contacts"
        body = f"{names}\n\nApprove up to {len(picks)} ZoomInfo enrichment credits and {len(picks)} NeverBounce checks."
        recipient = ""
    else:
        contacts = json.loads(seq["contacts"])
        automatic = (
            seq["mode"] == "production" and os.getenv("GRANT_SCHOOL_AUTOMATIC") == "1"
        )
        if wave > (len(contacts) if automatic else (3 if len(contacts) > 1 else 2)):
            return
        if wave >= 2 and now < next_day(
            datetime.fromisoformat(prior["sent_at"]), wave - 1
        ):
            return
        person = contacts[wave - 1 if automatic else (1 if wave == 3 else 0)]
        recipient = person["email"]
        school = display_entity_name(seq["entity"])
        subject = f"{seq['program']} at {school}"
        body = outreach.intro(school, seq["program"], seq["amount"], person["first"])
        if wave == 1 and automatic and person.get("evidence"):
            body = (
                f"Hi {person['first']},\n\nI saw {school} listed for the {seq['program']} program. "
                "I’m with Monarch Connected. Is your team still evaluating access control or camera upgrades?\n\n"
                "If you’d prefer no further emails from Monarch Connected, just reply and let me know."
            )
        if wave == 2:
            body = (
                f"Hi {person['first']},\n\nWho coordinates campus technology planning for {school}’s {seq['program']} award?\n\n"
                "If you’d prefer no further emails from Monarch Connected, just reply and let me know."
            )
        if automatic and wave > 1:
            question = (
                "Would it help to compare access control options for the project?"
                if wave == 2
                else "Who should we speak with about your organization’s security priorities?"
            )
            body = f"Hi {person['first']},\n\nI’m following up with your team about the {seq['program']} award at {school}. {question}\n\nIf you’d prefer no further emails from Monarch Connected, just reply and let me know."
        signer = next(r.name for r in roster.identities() if r.slack_id == seq["owner"])
        address = (
            "Internal rehearsal"
            if seq["mode"] == "playground"
            else os.getenv("GRANT_SCHOOL_POSTAL_ADDRESS", "").strip()
        )
        if not address:
            raise prospects.ResearchHold(
                "Configure Monarch’s verified business mailing address."
            )
        body += f"\n\n{signer}\nMonarch Connected\n{address}"
    with conn:
        conn.execute(
            """INSERT INTO school_steps(token,sequence_id,wave,recipient,subject,body,channel,state)
            VALUES(?,?,?,?,?,?,?,'draft') ON CONFLICT(sequence_id,wave) DO NOTHING""",
            (
                secrets.token_urlsafe(24),
                seq["id"],
                wave,
                recipient,
                subject,
                body,
                channel(seq["mode"]),
            ),
        )


def post_card(
    conn: sqlite3.Connection, client: WebClient, seq: sqlite3.Row, step: sqlite3.Row
) -> None:
    """Post one immutable Slack approval, withholding retries after an uncertain post."""
    with conn:
        if (
            conn.execute(
                "UPDATE school_steps SET state='posting' WHERE token=? AND state='draft'",
                (step["token"],),
            ).rowcount
            != 1
        ):
            return
    simulated = "Playground rehearsal · " if seq["mode"] == "playground" else ""
    title = simulated + display_entity_name(seq["entity"]) + " · " + step["subject"]
    text = step["body"]
    if step["wave"]:
        contact = next(
            c for c in json.loads(seq["contacts"]) if c["email"] == step["recipient"]
        )
        verdict = contact["verdict"]
        if verdict == "catchall":
            verdict = "catch-all domain (individual mailbox unconfirmed)"
        text = f"From {seq['sender']}\nTo {step['recipient']} · {contact['title']} · {verdict}\n\n{text}"
    text += "\n\nAward source · " + seq["source_url"]
    blocks = [
        {"type": "section", "text": {"type": "plain_text", "text": title}},
        {"type": "section", "text": {"type": "plain_text", "text": text}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": "grant_school_approve",
                    "text": {
                        "type": "plain_text",
                        "text": "Approve research"
                        if not step["wave"]
                        else "Approve this email",
                    },
                    "value": step["token"],
                },
                {
                    "type": "button",
                    "action_id": "grant_school_stop",
                    "text": {"type": "plain_text", "text": "Stop this district"},
                    "value": step["token"],
                },
            ],
        },
    ]
    if step["wave"]:
        blocks[-1]["elements"].insert(
            1,
            {
                "type": "button",
                "action_id": "grant_school_edit",
                "text": {"type": "plain_text", "text": "Edit email"},
                "value": step["token"],
            },
        )
    parent = conn.execute(
        "SELECT posted_ts FROM school_steps WHERE sequence_id=? AND wave=0",
        (seq["id"],),
    ).fetchone()
    response = client.chat_postMessage(
        channel=step["channel"],
        thread_ts=parent["posted_ts"] if parent else None,
        text=f"<@{seq['owner']}> {title}",
        blocks=[
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"<@{seq['owner']}>"},
            },
            *blocks,
        ],
    )
    if response.get("channel") != step["channel"] or not response.get("ts"):
        raise prospects.ResearchHold("Slack post needs reconciliation.")
    with conn:
        conn.execute(
            "UPDATE school_steps SET state='review',posted_ts=? WHERE token=?",
            (response["ts"], step["token"]),
        )


def action(
    conn: sqlite3.Connection,
    token: str,
    workspace: str,
    room: str,
    ts: str,
    user: str,
    stop: bool,
) -> str:
    """Bind a real Slack button to its exact posted message, owner and deployment."""
    mode = os.getenv("GRANT_SCHOOL_EMAIL_MODE", "off")
    if (
        workspace != WORKSPACE
        or channel(mode) != room
        or not roster.email_for_slack(user)
    ):
        raise prospects.ResearchHold(
            "This school action is outside the configured workspace or channel."
        )
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        step = conn.execute(
            """SELECT s.*,q.state AS campaign_state FROM school_steps s JOIN school_sequences q
             ON q.id=s.sequence_id WHERE s.token=? AND s.channel=? AND s.posted_ts=? AND q.owner=? AND q.mode=?""",
            (token, room, ts, user, mode),
        ).fetchone()
        if not step or step["campaign_state"] != "active":
            return "This action is no longer available for this owner."
        if stop:
            conn.execute(
                "UPDATE school_sequences SET state='stopped',reason='Owner stopped' WHERE id=?",
                (step["sequence_id"],),
            )
            if conn.execute(
                "SELECT 1 FROM school_steps WHERE sequence_id=? AND state='sending'",
                (step["sequence_id"],),
            ).fetchone():
                return "Future emails stopped. A send already in progress may still arrive."
            return "Stopped future outreach to this district."
        changed = conn.execute(
            "UPDATE school_steps SET state='approved',approved_at=?,approved_by=? WHERE token=? AND state='review'",
            (datetime.now(timezone.utc).isoformat(), user, token),
        )
        return (
            "Approved." if changed.rowcount else "This action has already been handled."
        )
