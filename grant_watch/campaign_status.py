"""Live campaign cards for Grant. Only the scheduled sync can launch new batch cards."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv import load_dotenv
from slack_sdk import WebClient

from . import db, outreach_review, school_drip, school_preflight
from .config import configured_channel_ids
from .paid_provider_authority import _private_file
from .school_outreach import PRODUCTION
from .school_sequence import WORKSPACE

# The one native sequence already included in the original four-receipt pilot card.
PILOT_SEQUENCE = "9acbf6ee26b7032cb010d66f827397cc"
BOT = "U0BH0ESRJ4W"
# Digest of the four distinct Gmail thread IDs reconciled against the Dec 17 send receipts.
PILOT_DIGEST = "642b8ef86d44c8be379a5e44dbcf49d4b04a287965760b84a7bc0989a8f661f0"
STAMP = re.compile(r"[0-9]{10,}\.[0-9]{6}")


@dataclass
class Wave:
    """Keep confirmed deliveries, open drafts and uncertain submissions separate."""

    sent: Counter[date] = field(default_factory=Counter)
    drafts: int = 0
    uncertain: int = 0
    held: int = 0
    review: int = 0
    planned: int = 0

    def line(self, number: int) -> str:
        """Keep the two most recent delivery dates and roll up earlier sends."""
        parts = []
        dates = sorted(self.sent)
        if len(dates) > 2:
            parts.append(f"{sum(self.sent[d] for d in dates[:-2])} sent earlier")
        parts.extend(f"{d:%a %b} {d.day} · {self.sent[d]} sent" for d in dates[-2:])
        for count, label in (
            (self.drafts, "queued"),
            (self.planned, "planned if no reply"),
            (self.held, "held"),
            (self.review, "awaiting approval"),
            (self.uncertain, "unconfirmed"),
        ):
            if count:
                parts.append(f"{count} {label}")
        return f"*Wave {number}* · " + ("  |  ".join(parts) or "Not scheduled")


def pilot(threads: Path, state: Path) -> tuple[int, int]:
    """Read the fixed pilot receipts and count only confirmed interested handoffs."""
    _private_file(threads)
    _private_file(state)
    ids = sorted(r["thread"] for r in json.loads(threads.read_text()))
    if (
        len(set(ids)) != 4
        or hashlib.sha256(" ".join(ids).encode()).hexdigest() != PILOT_DIGEST
    ):
        raise ValueError("Pilot receipts changed")
    with closing(db.connect_readonly(state)) as conn:
        positive = {
            thread
            for thread, status in conn.execute("SELECT thread,status FROM replies")
            if thread in ids and STAMP.fullmatch(status or "")
        }
    return len(ids), len(positive)


def snapshot(
    conn: sqlite3.Connection,
    pilot_counts: tuple[int, int],
    members: tuple[str, ...] = (PILOT_SEQUENCE,),
) -> tuple[list[Wave], int]:
    """Read only this production cohort. No cross-campaign receipts or example waves."""
    waves = [Wave() for _ in range(3)]
    if pilot_counts[0]:
        waves[0].sent[date(2026, 12, 17)] = pilot_counts[0]
    ids = json.dumps(members)
    for row in conn.execute(
        """SELECT s.wave,s.state,s.sent_at,s.message_id,q.state AS campaign,q.reason
      FROM school_steps s JOIN school_sequences q ON q.id=s.sequence_id
      WHERE q.mode='production' AND q.id IN (SELECT value FROM json_each(?)) AND s.wave BETWEEN 1 AND 3""",
        (ids,),
    ):
        wave = waves[row["wave"] - 1]
        if row["state"] == "done" and row["sent_at"] and row["message_id"]:
            when = datetime.fromisoformat(row["sent_at"])
            if when.tzinfo is None:
                raise ValueError("Unknown send timezone")
            wave.sent[when.astimezone(school_drip.PACIFIC).date()] += 1
        elif row["state"] in {"sending", "done"}:
            wave.uncertain += 1
        elif row["campaign"] == "active":
            if row["state"] in {"review", "posting"}:
                wave.review += 1
            elif row["state"] in {"approved", "draft"} and not row["reason"]:
                wave.drafts += 1
            else:
                wave.held += 1
    # An enrolled contact is not a queued email. Follow-ups become drafts
    # only after the prior receipt, delay and reply checks.
    for row in conn.execute(
        """SELECT json_array_length(q.contacts) AS roles, max(s.wave) AS latest
        FROM school_sequences q JOIN school_steps s ON s.sequence_id=q.id
        WHERE q.mode='production' AND q.state='active' AND q.district LIKE 'directory:%'
        AND q.id IN (SELECT value FROM json_each(?)) AND json_valid(q.contacts)
        AND s.wave BETWEEN 1 AND 3 GROUP BY q.id""",
        (ids,),
    ):
        for index in range(row["latest"], min(3, row["roles"])):
            waves[index].planned += 1
    positive = conn.execute(
        """SELECT count(*) FROM (
      SELECT DISTINCT n.mailbox,n.thread_id FROM school_notifications n
      JOIN school_sequences q ON q.id=n.sequence_id WHERE q.mode='production'
      AND q.id IN (SELECT value FROM json_each(?)) AND n.state='posted'
      AND n.posted_ts<>'' AND n.thread_id<>'')""",
        (ids,),
    ).fetchone()[0]
    return waves, positive + pilot_counts[1]


def window(now: datetime) -> str:
    """Show a possible sending window, never a promised delivery time."""
    local = now.astimezone(school_drip.PACIFIC)
    if school_drip.capacity(local):
        return "Send window · 8am–5pm PT"
    start = local.replace(hour=8, minute=0, second=0, microsecond=0)
    for offset in range(8):
        at = start + timedelta(days=offset)
        if at > local and school_drip.capacity(at):
            return f"Next window · {at:%a %b} {at.day}, 8am–5pm PT"
    return "No window this week"


def render(
    waves: list[Wave],
    positive: int,
    holds: list[str],
    now: datetime,
    sheet: str,
    *,
    title: str = "",
    phase: str = "",
) -> str:
    """Use a short status and the pinned Grant sheet. No names or inbox data."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{25,100}", sheet):
        raise ValueError("Grant tracker missing")
    paused = bool(holds or any(w.uncertain or w.held for w in waves))
    light = (
        ":large_yellow_circle: *Sending on hold*"
        if paused
        else (
            ":large_green_circle: *Active*"
            if any(w.drafts for w in waves)
            else ":large_green_circle: *Monitoring replies*"
        )
    )
    if holds == ["fleet"] and not any(w.uncertain or w.held for w in waves):
        light = ":large_green_circle: *Pilot active*"
    if title:
        if any(w.uncertain for w in waves):
            light = ":large_yellow_circle: *Confirming delivery*"
        elif phase == "Stopped":
            light = ":red_circle: *Stopped*"
        elif phase == "Monitoring replies":
            light = ":large_green_circle: *Monitoring replies*"
        elif any(w.review for w in waves):
            light = ":large_yellow_circle: *Awaiting approval*"
        elif paused:
            light = ":large_yellow_circle: *Sending on hold*"
        else:
            light = f":large_green_circle: *{phase}*"
    lines = [f"{light} · *{title or 'School & nonprofit security grants'}*", ""]
    lines.extend(w.line(i) for i, w in enumerate(waves, 1))
    lines += ["", f"*Interested replies* · {positive or 'None yet'}"]
    if any(w.drafts for w in waves):
        note = (
            "Automatic sends paused for mailbox checks. "
            if holds == ["fleet"]
            else "Checks pending · "
            if holds
            else ""
        )
        lines.append(note + window(now))
    if holds and not title and not any(w.drafts for w in waves):
        lines.append("Automatic sends paused.")
    links = f"<https://docs.google.com/spreadsheets/d/{sheet}|Sheet>"
    if not title:
        links += (
            f"  ·  <https://docs.google.com/spreadsheets/d/{sheet}/edit#gid=17|Pilot>"
        )
    lines.append(links)
    return "\n".join(lines)


def save(path: Path, stamp: str, digest: str) -> None:
    """Persist the first-post reservation before Slack and each receipt atomically."""
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        json.dump(dict(channel=PRODUCTION, ts=stamp, digest=digest), tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


def publish(client: WebClient, path: Path, text: str, launch: bool) -> str:
    """Never retry a lost first receipt. Refresh can only edit the recorded message."""
    if (
        not path.is_absolute()
        or path.is_symlink()
        or PRODUCTION not in configured_channel_ids()
    ):
        raise ValueError("Invalid status destination")
    digest = hashlib.sha256(text.encode()).hexdigest()
    with path.with_suffix(".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stamp = ""
        if path.exists():
            _private_file(path)
            record = json.loads(path.read_text())
            stamp = record["ts"]
            if not STAMP.fullmatch(stamp) or record["channel"] != PRODUCTION:
                raise RuntimeError("Reconcile first post before retry")
            if record["digest"] == digest:
                return stamp
        elif not launch:
            raise RuntimeError("No live card receipt")
        identity = client.auth_test()
        if identity.get("team_id") != WORKSPACE or identity.get("user_id") != BOT:
            raise ValueError("Expected Grant")
        attachment = {
            "color": "#E01E5A"
            if text.startswith(":red_circle:")
            else "#ECB22E"
            if text.startswith(":large_yellow")
            else "#2EB67D",
            "fallback": "Grant · " + text.splitlines()[0].split(" · ", 1)[-1].strip("*")
            if " · " in text.splitlines()[0]
            else "Grant campaign",
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}],
        }
        if stamp:
            result = client.chat_update(
                channel=PRODUCTION,
                ts=stamp,
                text="",
                blocks=[],
                attachments=[attachment],
            )
        else:
            save(path, "", "")
            result = client.chat_postMessage(
                channel=PRODUCTION,
                attachments=[attachment],
                unfurl_links=False,
                unfurl_media=False,
            )
        ts = result.get("ts", "")
        if (
            not STAMP.fullmatch(ts)
            or (stamp and ts != stamp)
            or result.get("channel") != PRODUCTION
        ):
            raise RuntimeError("Missing campaign card receipt")
        save(path, ts, digest)
        return ts


@dataclass(frozen=True)
class Batch:
    """A single production enrollment run for one funding program."""

    program: str
    created: str
    members: tuple[str, ...]
    phase: str

    def receipt(self, parent: Path) -> Path:
        """Use immutable run identity, never list position or membership count."""
        key = hashlib.sha256(
            json.dumps([self.created, self.program]).encode()
        ).hexdigest()
        return parent.with_name(f"{parent.stem}-batch-{key}.json")

    def title(self) -> str:
        """Render a Pacific launch label without injecting external markup into Slack."""
        moment = datetime.fromisoformat(self.created)
        if moment.tzinfo is None:
            raise ValueError("Enrollment timestamp needs timezone")
        local = moment.astimezone(school_drip.PACIFIC)
        name = (
            " ".join(re.sub(r"[^a-zA-Z0-9 /()-]", " ", self.program).split())[:65]
            or "Security grants"
        )
        return f"{name} · {local:%b} {local.day}, {local:%Y · %I:%M%p} PT"


def batches(conn: sqlite3.Connection) -> list[Batch]:
    """Both enrollment loops pass one exact UTC instant to every member of a run."""
    groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for row in conn.execute(
        """SELECT q.id,q.program,q.created_at,q.state,
       CASE WHEN json_valid(q.contacts) THEN json_array_length(q.contacts)>0 ELSE 0 END AS ready,
       EXISTS(SELECT 1 FROM school_steps s WHERE s.sequence_id=q.id AND s.wave>0) AS started
       FROM school_sequences q WHERE q.mode='production' AND q.id<>?
       ORDER BY q.created_at,q.program,q.id""",
        (PILOT_SEQUENCE,),
    ):
        groups.setdefault((row["program"], row["created_at"]), []).append(row)
    result = []
    for (program, created), rows in groups.items():
        active = [
            r for r in rows if r["state"] == "active" and (r["started"] or r["ready"])
        ]
        # Mere research quotes and generated sheet examples aren't live launches.
        if not any(r["started"] or r["ready"] for r in rows):
            continue
        if active:
            phase = "Active" if any(r["started"] for r in active) else "Preparing"
        else:
            phase = (
                "Stopped"
                if all(
                    r["state"] == "stopped" for r in rows if r["started"] or r["ready"]
                )
                else "Monitoring replies"
            )
        result.append(Batch(program, created, tuple(r["id"] for r in rows), phase))
    return result


def sync(threads: Path, replies: Path, receipt: Path) -> None:
    """Isolate failures per campaign. Keep the pilot on its existing message forever."""
    if not receipt.is_absolute():
        raise ValueError("Use a private absolute receipt path")
    with receipt.with_suffix(".sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = datetime.now(timezone.utc)
        holds = school_preflight.holds(now)
        sheet = outreach_review.tracker_id()
        client = WebClient(token=os.environ["SLACK_BOT_TOKEN"], retry_handlers=[])
        cards: list[tuple[Path, str]] = []
        errors = 0
        with closing(db.connect_readonly()) as conn:
            conn.execute("BEGIN")
            try:
                waves, count = snapshot(conn, pilot(threads, replies))
                cards.append((receipt, render(waves, count, holds, now, sheet)))
            except Exception as exc:
                print("Pilot status unavailable", type(exc).__name__)
                errors += 1
            for group in batches(conn):
                try:
                    path = group.receipt(receipt)
                    waves, count = snapshot(conn, (0, 0), group.members)
                    cards.append(
                        (
                            path,
                            render(
                                waves,
                                count,
                                holds,
                                now,
                                sheet,
                                title=group.title(),
                                phase=group.phase,
                            ),
                        )
                    )
                except Exception as exc:
                    print("Campaign status unavailable", type(exc).__name__)
                    errors += 1
        for path, text in cards:
            try:
                print("Grant card", publish(client, path, text, launch=path != receipt))
            except Exception as exc:
                print("Check card", path.name, type(exc).__name__)
                errors += 1
        if errors:
            raise RuntimeError(f"{errors} campaign status errors")


def main() -> None:
    """Preview, launch once, or refresh from the same private production environment."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("threads", "replies", "receipt"):
        parser.add_argument(name, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--launch", action="store_true")
    mode.add_argument("--refresh", action="store_true")
    mode.add_argument(
        "--sync",
        action="store_true",
        help="Publish new production batches and update existing cards.",
    )
    args = parser.parse_args()
    load_dotenv()
    if args.sync:
        sync(args.threads, args.replies, args.receipt)
        return
    now = datetime.now(timezone.utc)
    with closing(db.connect_readonly()) as conn:
        conn.execute("BEGIN")
        waves, replies = snapshot(conn, pilot(args.threads, args.replies))
    text = render(
        waves, replies, school_preflight.holds(now), now, outreach_review.tracker_id()
    )
    if not (args.launch or args.refresh):
        print(text)
        return
    client = WebClient(token=os.environ["SLACK_BOT_TOKEN"], retry_handlers=[])
    print("Grant card", publish(client, args.receipt, text, args.launch))


if __name__ == "__main__":
    main()
