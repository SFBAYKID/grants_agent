"""Render and upsert each weekly rehearsal card, its wave highlights and human replies."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from datetime import date
from typing import Any

from openpyxl.utils import get_column_letter

from .rehearsal_publication_guard import PublicationHold

LOOK = {
    "Active": ("#2EB67D", ":large_green_circle:"),
    "Complete": ("#9E9E9E", ":checkered_flag:"),
    "Stopped": ("#E01E5A", ":red_circle:"),
    "Upcoming": ("#9E9E9E", ":calendar:"),
    "Held": ("#9E9E9E", ":double_vertical_bar:"),
}


def digest(value: object) -> str:
    """Use the existing receipt hash format for stable alert identities."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def safe(value: object) -> str:
    """Escape Slack control characters, including mention and link markup."""
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def label(week: str) -> str:
    """Format a stable date without a leading zero."""
    day = date.fromisoformat(week)
    return f"{day:%b} {day.day}, {day.year}"


def validate(report: dict) -> None:
    """Validate every route, status, wave and count before any remote change."""
    weeks = set()
    for cohort in report["campaigns"]:
        week = cohort["week"]
        if (
            date.fromisoformat(week).weekday() != 0
            or week in weeks
            or cohort["status"] not in LOOK
        ):
            raise PublicationHold("The weekly campaign identity or status is invalid.")
        weeks.add(week)
        if [w["wave"] for w in cohort["waves"]] != [1, 2, 3]:
            raise PublicationHold(
                "Expected one row for each of the three campaign waves."
            )
        counts = [
            cohort[k]
            for k in ("organizations", "held", "stopped", "replies", "updated_copy")
        ]
        counts.extend(
            w[k] for w in cohort["waves"] for k in ("sent", "pending", "stopped")
        )
        if any(type(v) is not int or v < 0 for v in counts):
            raise PublicationHold("The weekly campaign counts are invalid.")
        if cohort["status"] == "Complete" and any(
            w["pending"] for w in cohort["waves"]
        ):
            raise PublicationHold("A complete campaign still has pending wave work.")
    if any(reply.get("week") not in weeks for reply in report["replies"]):
        raise PublicationHold("A simulated reply is missing its weekly campaign.")


def links_for_weeks(
    sheet: str, tab: int, rows: list[list], weeks: list[str]
) -> dict[str, str]:
    """Link directly to the published Awards selection using the provider's tab ID."""
    col = rows[0].index("Campaign week")
    matches: dict[str, list[int]] = {}
    for num, row in enumerate(rows[1:], 2):
        matches.setdefault(str(row[col]), []).append(num)
    result = {}
    for week in weeks:
        positions = matches.get(week) or []
        if not positions or positions[-1] - positions[0] + 1 != len(positions):
            raise PublicationHold(
                "Cannot link a contiguous range of awards to its campaign."
            )
        result[week] = (
            f"{sheet}#gid={tab}&range=A{positions[0]}:{get_column_letter(len(rows[0]))}{positions[-1]}"
        )
    return result


def count_text(count: int, singular: str, plural: str) -> str:
    """Use exact singular or plural wording, including zero counts."""
    return f"{count} {singular if count == 1 else plural}"


def wave_text(wave: dict) -> str:
    """Render a cumulative wave highlight from provider-backed counts."""
    return (
        f"*Wave {wave['wave']}*\n\n{count_text(wave['sent'], 'simulated email', 'simulated emails')} · "
        f"{wave['pending']} pending · {wave['stopped']} stopped"
    )


def card_text(cohort: dict, url: str) -> str:
    """Render Beep's status light, short progress summary and exact cohort link."""
    state = cohort["status"]
    sent = sum(w["sent"] for w in cohort["waves"])
    lines = [
        f"{LOOK[state][1]} *{state}* · *Week of {label(cohort['week'])}*",
        " · ".join(
            (
                count_text(cohort["organizations"], "organization", "organizations"),
                count_text(sent, "simulated email", "simulated emails"),
                count_text(cohort["replies"], "human reply", "human replies"),
            )
        ),
    ]
    if cohort["held"] or cohort["stopped"]:
        lines.append(f"{cohort['held']} on hold · {cohort['stopped']} stopped")
    lines.append(f"<{url}|Campaign data> · Playground simulation")
    return "\n\n".join(lines)


class CampaignChannel:
    """Use the existing receipt protocol for weekly roots and the messages under them."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        remote: Any,
        sync: Callable[..., str],
        marker: str,
        as_of: str,
    ) -> None:
        """Bind one publication to its already authenticated workspace and durable ledger."""
        self.conn, self.remote, self.sync = conn, remote, sync
        self.marker, self.as_of = marker, as_of

    def message(
        self,
        key: str,
        text: str,
        *,
        thread: str = "",
        color: str = "",
        immutable: bool = False,
        discover: bool = True,
        former_thread: str = "",
    ) -> str:
        """Reconcile by exact owner, marker and parent. Never move a confirmed historical reply."""
        marker = (
            f"{self.marker}:{self.remote.owner}:{key}"
            if key.startswith("campaign:")
            else f"{self.marker}:{key}"
        )
        fingerprint = digest([text, color])

        def find() -> str:
            """Find a receipt in its correct thread or in the previously published index."""
            found = self.remote.find_message(marker, thread)
            if former_thread and former_thread != thread and not found:
                return self.remote.find_message(marker, former_thread)
            return found

        def write(ts: str) -> str:
            """Verify the exact remote message before editing after an update or ambiguous write."""
            if ts:
                self.remote.verify_message(marker, thread, ts, self.as_of, fingerprint)
            return self.remote.write_message(
                marker, text, ts, thread, color=color, content_digest=fingerprint
            )

        return self.sync(
            self.conn,
            key,
            fingerprint,
            find=find,
            write=write,
            discover=discover,
            immutable=immutable,
        )

    def cards(self, report: dict, ranges: Mapping[str, str]) -> dict[str, str]:
        """Create or edit one root per cohort and one highlight per wave that has activity."""
        parents = {}
        for cohort in report["campaigns"]:
            week = cohort["week"]
            key = f"campaign:{week}"
            parent = self.message(
                key, card_text(cohort, ranges[week]), color=LOOK[cohort["status"]][0]
            )
            # Even an unchanged local card must still belong to Grant before
            # adding a wave or reply to its thread.
            self.remote.verify_message(
                f"{self.marker}:{self.remote.owner}:{key}",
                "",
                parent,
                self.as_of,
                digest([card_text(cohort, ranges[week]), LOOK[cohort["status"]][0]]),
            )
            parents[week] = parent
            for wave in cohort["waves"]:
                if wave["sent"] or wave["stopped"]:
                    self.message(
                        f"{key}:wave:{wave['wave']}", wave_text(wave), thread=parent
                    )
        return parents

    def alerts(
        self,
        report: dict,
        parents: Mapping[str, str],
        campaign_urls: Mapping[str, str],
        index: str,
        first_day: str,
        adopted: bool,
    ) -> int:
        """Post only new human responses. Earlier V1 alerts retain their original receipts."""
        past: dict[str, int] = {}
        count = 0
        legacy = self.conn.execute(
            "SELECT provider_id,pending FROM rehearsal_publication WHERE key='history'"
        ).fetchone()
        if legacy and not legacy[0] and legacy[1]:
            if not self.remote.find_message(self.marker + ":history", index):
                raise PublicationHold("The legacy alert summary needs reconciliation.")
        for reply in report["replies"]:
            week = reply["week"]
            if reply["date"] < first_day:
                past[week] = past.get(week, 0) + 1
                continue
            text = (
                f"*Simulated human reply · {safe(reply['entity'])}*\n\n{safe(reply['contact'])} replied to "
                f"{safe(reply['sender'])}.\n\n{safe(reply['text'])}\n\n<{campaign_urls[week]}|Campaign card>"
            )
            self.message(
                "reply-" + digest(str(reply["id"])),
                text,
                thread=parents[week],
                immutable=True,
                discover=adopted,
                former_thread=index,
            )
            count += 1
        legacy_covered = bool(legacy) or (
            adopted and bool(self.remote.find_message(self.marker + ":history", index))
        )
        if not legacy_covered:
            for week, n in past.items():
                text = f"*Playground simulation*\n\n{n} earlier human {'reply' if n == 1 else 'replies'} recorded. <{campaign_urls[week]}|Campaign card>"
                self.message(
                    f"campaign:{week}:history",
                    text,
                    thread=parents[week],
                    immutable=True,
                    discover=adopted,
                )
                count += 1
        return count


def index_text(report: dict, urls: Mapping[str, str], sheet: str, doc: str) -> str:
    """Keep the index compact as the ledger accumulates years of weekly campaigns."""
    latest = sorted(report["campaigns"], key=lambda c: c["week"], reverse=True)[:8]
    listing = "\n".join(
        f"<{urls[c['week']]}|Week of {label(c['week'])}> · {c['status']}"
        for c in latest
    )
    parts = [f"*Grant outreach rehearsal · {report['as_of']}*", safe(report["summary"])]
    if listing:
        parts.append(listing)
    parts.append(f"<{sheet}|Campaign ledger> · <{doc}|Email examples>")
    return "\n\n".join(parts)
