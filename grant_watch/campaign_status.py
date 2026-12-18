"""One live Grant campaign card, independent of delivery. Preview unless explicitly launched or refreshed."""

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

    def line(self, number: int) -> str:
        """Keep the two most recent delivery dates and roll up earlier sends."""
        parts = []
        dates = sorted(self.sent)
        if len(dates) > 2:
            parts.append(f"{sum(self.sent[d] for d in dates[:-2])} sent earlier")
        parts.extend(f"{d:%a %b} {d.day} · {self.sent[d]} sent" for d in dates[-2:])
        for count, label in (
            (self.drafts, "queued"),
            (self.held, "held"),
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
    conn: sqlite3.Connection, pilot_counts: tuple[int, int]
) -> tuple[list[Wave], int]:
    """Read only production directory activity. Research rows and examples never count."""
    waves = [Wave() for _ in range(3)]
    waves[0].sent[date(2026, 12, 17)] = pilot_counts[0]
    for row in conn.execute("""SELECT s.wave,s.state,s.sent_at,s.message_id,q.state AS campaign,q.reason
      FROM school_steps s JOIN school_sequences q ON q.id=s.sequence_id
      WHERE q.mode='production' AND q.district LIKE 'directory:%' AND s.wave BETWEEN 1 AND 3"""):
        wave = waves[row["wave"] - 1]
        if row["state"] == "done" and row["sent_at"] and row["message_id"]:
            when = datetime.fromisoformat(row["sent_at"])
            if when.tzinfo is None:
                raise ValueError("Unknown send timezone")
            wave.sent[when.astimezone(school_drip.PACIFIC).date()] += 1
        elif row["state"] in {"sending", "done"}:
            wave.uncertain += 1
        elif row["campaign"] == "active":
            if row["state"] == "draft" and not row["reason"]:
                wave.drafts += 1
            else:
                wave.held += 1
    positive = conn.execute("""SELECT count(DISTINCT n.thread_id) FROM school_notifications n
       JOIN school_sequences q ON q.id=n.sequence_id WHERE q.mode='production'
       AND q.district LIKE 'directory:%' AND n.state='posted' AND n.posted_ts IS NOT NULL""").fetchone()[
        0
    ]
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
    waves: list[Wave], positive: int, holds: list[str], now: datetime, sheet: str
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
    lines = [f"{light} · *School & nonprofit security grants*", ""]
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
    if holds and not any(w.drafts for w in waves):
        lines.append("Automatic sends paused.")
    lines.append(
        f"<https://docs.google.com/spreadsheets/d/{sheet}|Sheet>  ·  <https://docs.google.com/spreadsheets/d/{sheet}/edit#gid=17|Pilot>"
    )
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
            "color": "#ECB22E" if text.startswith(":large_yellow") else "#2EB67D",
            "fallback": "Grant · School and nonprofit security grants",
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


def main() -> None:
    """Preview, launch once, or refresh from the same private production environment."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("threads", "replies", "receipt"):
        parser.add_argument(name, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--launch", action="store_true")
    mode.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    load_dotenv()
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
