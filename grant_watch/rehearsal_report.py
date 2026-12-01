"""Build one evidence-based view of Grant's fictional campaign for Docs, Sheets and Slack."""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

from .rehearsal_cohorts import cohort_cards
from .rehearsal_data import CAMPAIGN_ID, SENDERS, connect


def build_report(db: Path) -> dict:
    """Read a consistent snapshot; delivery counts come only from synthetic provider receipts."""
    with closing(connect(db, CAMPAIGN_ID)) as conn:
        conn.execute("BEGIN")
        if conn.execute("SELECT 1 FROM open_tick").fetchone():
            raise ValueError("Finish the interrupted rehearsal day before publishing.")
        if not conn.execute("SELECT 1 FROM copy_upgrade WHERE version=2").fetchone():
            raise ValueError("Finish the rehearsal copy upgrade before publishing.")
        day = conn.execute("SELECT max(day) FROM ticks").fetchone()[0]
        if not day:
            raise ValueError("Run at least one sending weekday before publishing.")
        awards = conn.execute(
            """SELECT a.*,e.site,e.work,e.context,e.milestone,e.comparison_site FROM awards a LEFT JOIN project_evidence e USING(org) ORDER BY published DESC,org"""
        ).fetchall()
        people = conn.execute("""SELECT c.*,a.entity,a.id AS award FROM contacts c JOIN awards a USING(org)
                                ORDER BY c.org,rank""").fetchall()
        steps = conn.execute("""SELECT s.*,a.entity,a.id AS award,a.campaign,a.sender,(p.org IS NOT NULL) AS edition FROM steps s
                               JOIN awards a USING(org) LEFT JOIN personalized_steps p ON p.org=s.org AND p.wave=s.wave
                               ORDER BY CASE WHEN p.org IS NOT NULL AND s.status IN ('Queued','Waiting for prior wave') THEN 0 ELSE 1 END, a.campaign DESC,s.org,s.wave""").fetchall()
        events = conn.execute("""SELECT r.*,a.entity,a.sender,a.campaign,outcome.cancelled FROM responses r JOIN awards a USING(org) LEFT JOIN response_actions outcome ON outcome.id=r.id
                             ORDER BY day,r.id""").fetchall()
        receipt_count = sum(bool(s["receipt"]) for s in steps)
        new = sum(a["published"] == day for a in awards)
        today = sum(s["sent"] == day for s in steps)
        dates = [r[0] for r in conn.execute("SELECT day FROM ticks ORDER BY day DESC")]
        messages = dict(
            ((r["sent"], r["sender"]), r["n"])
            for r in conn.execute(
                "SELECT sent,sender,count(*) n FROM steps JOIN awards USING(org) WHERE receipt IS NOT NULL GROUP BY sent,sender"
            )
        )
        # Prefer a full revised example. Old settled envelopes remain inspectable in the ledger.
        editions = {}
        for step in steps:
            if step["edition"]:
                editions[step["org"]] = editions.get(step["org"], 0) + 1
        complete = next(
            (org for org, n in editions.items() if n == 3),
            steps[0]["org"] if steps else None,
        )
        mix = [
            sum(s["sent"] == day and s["wave"] == w for s in steps) for w in (1, 2, 3)
        ]
        cohort = next((a["campaign"] for a in awards if a["published"] == day), "")
        summary = (
            f"{new} fictional awards added to the week of {cohort}. "
            f"{today} simulated emails on {day} (Wave 1: {mix[0]}, Wave 2: {mix[1]}, Wave 3: {mix[2]}). "
            f"{len(awards)} awards and {receipt_count} simulated emails to date."
        )
        overview = [
            ["Measure", "Value"],
            ["Last simulated weekday", day],
            ["Data", "Fictional awards, contacts, verification and mail receipts"],
            ["New awards today", new],
            ["Messages today", today],
            ["Planning target / day", 130],
            ["Maximum / sender / day", 50],
            ["Daily research limit (organizations)", 45],
            ["Salesforce", "Excluded from rehearsal"],
            ["Real emails", 0],
            [
                "Cohorts",
                "Awards enter the following Monday’s campaign. Unused capacity is not carried forward.",
            ],
            [
                "Follow-ups",
                "Wave 2 one weekday after Wave 1. Wave 3 two weekdays after Wave 2.",
            ],
            [
                "Reply handling",
                "Any human response stops the organization. Bounces, opt-outs and automatic replies also pause outreach.",
            ],
        ]
        for status in (
            "Awaiting research",
            "Queued",
            "Research hold",
            "Stopped",
            "Completed",
        ):
            overview.append([status, sum(a["status"] == status for a in awards)])
        wave_headers = [
            "Campaign week",
            "Award ID",
            "Organization",
            "Wave",
            "Sender",
            "To",
            "CC",
            "Earliest send",
            "Simulated sent",
            "Status",
            "Receipt",
            "Subject",
            "Email body",
            "Copy edition",
        ]
        tabs = {
            "Overview": overview,
            "Awards": [
                [
                    "Award ID",
                    "Organization",
                    "Entity type",
                    "Award date",
                    "Award amount ($)",
                    "Program",
                    "Purpose",
                    "Applicant named by source",
                    "Fixture source",
                    "Campaign week",
                    "Research date",
                    "Status",
                    "Reason",
                    "Project site",
                    "Proposed work",
                    "Operating detail",
                    "Planning milestone",
                    "Comparison site (if specified)",
                ]
            ]
            + [
                [
                    a["id"],
                    a["entity"],
                    a["sector"],
                    a["published"],
                    a["amount"],
                    a["program"],
                    a["purpose"],
                    a["applicant"] or "",
                    a["source"],
                    a["campaign"],
                    a["researched"] or "",
                    a["status"],
                    a["reason"] or "",
                    a["site"] or "",
                    a["work"] or "",
                    a["context"] or "",
                    a["milestone"] or "",
                    a["comparison_site"] or "",
                ]
                for a in awards
            ],
            "Research": [
                [
                    "Award ID",
                    "Organization",
                    "Fixture ZoomInfo ID",
                    "Contact",
                    "Role",
                    "Address",
                    "Fixture NeverBounce result",
                    "Selection reason",
                ]
            ]
            + [
                [
                    p["award"],
                    p["entity"],
                    p["id"],
                    p["name"],
                    p["role"],
                    p["email"],
                    p["verdict"],
                    p["why"],
                ]
                for p in people
            ],
        }
        examples = []
        for wave in (1, 2, 3):
            tabs[f"Wave {wave}"] = [list(wave_headers)]
        for s in steps:
            cc = ", ".join(json.loads(s["cc"]))
            tabs[f"Wave {s['wave']}"].append(
                [
                    s["campaign"],
                    s["award"],
                    s["entity"],
                    s["wave"],
                    s["sender"],
                    s["recipient"],
                    cc,
                    s["due"] or "After prior receipt",
                    s["sent"] or "",
                    s["status"],
                    s["receipt"] or "",
                    s["subject"],
                    s["body"],
                    "Award-specific" if s["edition"] else "Original rehearsal",
                ]
            )
            if s["org"] == complete:
                examples.append(
                    dict(
                        entity=s["entity"],
                        wave=s["wave"],
                        sender=s["sender"],
                        to=s["recipient"],
                        cc=cc,
                        subject=s["subject"],
                        body=s["body"],
                        status=s["status"],
                        date=s["sent"] or s["due"] or "After prior receipt",
                    )
                )
        tabs["Capacity"] = [
            ["Simulated date", *SENDERS, "Total messages", "Daily target"]
        ] + [
            [
                d,
                *[messages.get((d, sender), 0) for sender in SENDERS],
                sum(messages.get((d, sender), 0) for sender in SENDERS),
                130,
            ]
            for d in dates
        ]
        tabs["Responses"] = [
            [
                "Date",
                "Organization",
                "Contact",
                "Sender mailbox",
                "Type",
                "Simulated inbound",
                "Action",
            ]
        ] + [
            [
                r["day"],
                r["entity"],
                r["contact"],
                r["sender"],
                r["kind"],
                r["text"],
                "No waves to cancel" if r["cancelled"] == 0 else "Stopped future waves",
            ]
            for r in events
        ]
        replies = [
            dict(
                id=r["id"],
                entity=r["entity"],
                sender=r["sender"],
                contact=r["contact"],
                text=r["text"],
                date=r["day"],
                week=r["campaign"],
            )
            for r in events
            if r["kind"] == "human"
        ]
        return dict(
            as_of=day,
            simulation=True,
            title="Grant outreach rehearsal",
            summary=summary,
            tabs=tabs,
            examples=sorted(examples, key=lambda ex: ex["wave"]),
            campaigns=cohort_cards(awards, steps, events, day),
            replies=replies,
        )
