"""Derive each weekly campaign's visible state from its awards, wave receipts and outstanding work."""

from __future__ import annotations

import sqlite3
from collections import defaultdict


def cohort_cards(
    awards: list[sqlite3.Row],
    steps: list[sqlite3.Row],
    events: list[sqlite3.Row],
    day: str,
) -> list[dict]:
    """Separate a future cohort, active deliveries and terminal outcomes without guessing completion."""
    members = defaultdict(list)
    envelopes = defaultdict(list)
    replies = defaultdict(int)
    for award in awards:
        members[award["campaign"]].append(award)
    for step in steps:
        envelopes[step["campaign"]].append(step)
    for event in events:
        if event["kind"] == "human":
            replies[event["campaign"]] += 1
    result = []
    for week, orgs in sorted(members.items()):
        rows = envelopes[week]
        waves = []
        for w in (1, 2, 3):
            group = [s for s in rows if s["wave"] == w]
            waves.append(
                dict(
                    wave=w,
                    sent=sum(bool(s["receipt"]) for s in group),
                    pending=sum(
                        not s["receipt"] and s["status"] != "Stopped" for s in group
                    ),
                    stopped=sum(s["status"] == "Stopped" for s in group),
                )
            )
        held = sum(a["status"] == "Research hold" for a in orgs)
        stopped = sum(a["status"] == "Stopped" for a in orgs)
        pending = any(w["pending"] for w in waves) or any(
            a["status"] == "Awaiting research" for a in orgs
        )
        if pending:
            status = "Upcoming" if week > day else "Active"
        elif waves[-1]["sent"]:
            status = "Complete"
        elif stopped:
            status = "Stopped"
        else:
            status = "Held"
        result.append(
            dict(
                week=week,
                status=status,
                organizations=len(orgs),
                held=held,
                stopped=stopped,
                replies=replies[week],
                waves=waves,
                updated_copy=sum(s["edition"] for s in rows),
            )
        )
    return result
