"""Scheduled Grant school campaigns. Dry-run is the default and performs no I/O with providers."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from slack_sdk import WebClient

from . import (
    db,
    grant_feed,
    school_drip as drip,
    school_gmail as gmail,
    school_notifications as notices,
    school_prospects as prospects,
    school_sequence as sequence,
)
from .enrich import neverbounce

PACIFIC = ZoneInfo("America/Los_Angeles")


def in_sending_window(now: datetime) -> bool:
    """Allow weekday sends from 8 a.m. until 5 p.m. Pacific."""
    local = now.astimezone(PACIFIC)
    return local.weekday() < 5 and 8 <= local.hour < 17


def suppression(
    conn: sqlite3.Connection, seq: sqlite3.Row, addresses: list[str], now: datetime
) -> None:
    """Honor permanent Grant blocks and a fresh Monarch-wide suppression/history export."""
    if os.getenv(grant_feed.ENV):
        feed = grant_feed.load(now)
        if grant_feed.blocked(feed, addresses) or any(
            conn.execute(
                "SELECT 1 FROM school_suppressions WHERE address=?", (address,)
            ).fetchone()
            for address in addresses
        ):
            raise prospects.ResearchHold(
                "A customer, opt-out, bounce or prior outreach blocks this sequence."
            )
        if not os.getenv("GRANT_SCHOOL_SUPPRESSION_PATH"):
            return
    data = json.loads(Path(os.environ["GRANT_SCHOOL_SUPPRESSION_PATH"]).read_text())
    stamp = datetime.fromisoformat(data["checked_at"])
    if stamp.tzinfo is None or not timedelta(0) <= now - stamp <= timedelta(hours=1):
        raise prospects.ResearchHold("Monarch's suppression feed needs a fresh export.")
    if data.get("complete") is not True:
        raise prospects.ResearchHold(
            "Monarch's suppression/history export is incomplete."
        )
    blocked: set[str] = set()
    confirmed = {
        (row["recipient"], row["message_id"])
        for row in conn.execute(
            "SELECT recipient,message_id FROM school_steps WHERE sequence_id=? AND state='done' AND wave>0",
            (seq["id"],),
        )
    }
    for key in ("unsubscribes", "bounces", "contacted"):
        values = data[key]
        if not isinstance(values, list):
            raise prospects.ResearchHold("The shared suppression feed needs review.")
        normalized: set[str] = set()
        for item in values:
            address = item
            if key == "contacted" and isinstance(item, dict):
                address = item.get("address")
                # A bare address or another sender's touch always blocks. Only a
                # receipt from this exact Grant mailbox and campaign permits follow-up.
                if (
                    isinstance(address, str)
                    and item.get("sender") == seq["sender"]
                    and item.get("sequence_id") == seq["id"]
                    and (address.strip().casefold(), item.get("message_id"))
                    in confirmed
                ):
                    continue
            if not isinstance(address, str) or "@" not in address:
                raise prospects.ResearchHold(
                    "The shared suppression feed needs review."
                )
            normalized.add(address.strip().casefold())
        blocked.update(normalized)
        if key in {"unsubscribes", "bounces"}:
            with conn:
                conn.executemany(
                    "INSERT OR IGNORE INTO school_suppressions VALUES (?,?,?)",
                    [(address, key, stamp.isoformat()) for address in normalized],
                )
    if any(
        address in blocked
        or conn.execute(
            "SELECT 1 FROM school_suppressions WHERE address=?", (address,)
        ).fetchone()
        for address in addresses
    ):
        raise prospects.ResearchHold(
            "A recipient is suppressed or already in Monarch's outreach history."
        )


def check_inbox(conn: sqlite3.Connection, seq: sqlite3.Row, boxes: list[dict]) -> str:
    """Check district correspondence in every mailbox and each known sender thread."""
    people = json.loads(seq["contacts"])
    addresses = [c["email"] for c in people]
    sent = conn.execute(
        "SELECT DISTINCT thread_id FROM school_steps WHERE sequence_id=? AND thread_id IS NOT NULL",
        (seq["id"],),
    ).fetchall()
    threads = {str(r["thread_id"]) for r in sent}
    since = seq["inbox_checked_at"] or seq["created_at"]
    started = datetime.now(timezone.utc)
    signals = gmail.inbound_signals(
        [b["email"] for b in boxes],
        addresses,
        seq["domain"],
        threads,
        int(datetime.fromisoformat(since).timestamp()),
        seq["sender"],
        active=seq["state"] in {"active", "monitoring"},
    )
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO school_suppressions VALUES(?,?,?)",
            [
                (s.suppress, s.reason, started.isoformat())
                for s in signals
                if s.suppress
            ],
        )
        # Save the cursor only after every mailbox was read. Persist the pause
        # atomically so a crash cannot advance past the first inbound evidence.
        if signals:
            conn.execute(
                "UPDATE school_sequences SET state='stopped',reason=? WHERE id=? AND state IN ('active','monitoring')",
                (signals[0].reason, seq["id"]),
            )
        notices.enqueue(conn, seq, boxes, signals)
        conn.execute(
            "UPDATE school_sequences SET inbox_checked_at=? WHERE id=? AND COALESCE(inbox_checked_at,'')<?",
            (started.isoformat(), seq["id"], started.isoformat()),
        )
    return signals[0].reason if signals else ""


def claim_send(
    conn: sqlite3.Connection,
    seq: sqlite3.Row,
    step: sqlite3.Row,
    now: datetime,
    cap: int,
) -> bool:
    """Reserve capacity and the exact approved message once, including uncertain sends."""
    if not 1 <= cap <= 30:
        raise prospects.ResearchHold(
            "The per-mailbox daily limit must be between 1 and 30."
        )
    start = (
        now.astimezone(PACIFIC)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc)
        .isoformat()
    )
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if seq["mode"] == "production":
            if drip.pilot_domain(seq["domain"]) or drip.pilot_domain(step["recipient"]):
                raise prospects.ResearchHold(
                    "This organization is in the manual pilot."
                )
            if not drip.available(conn, now):
                return False
        if conn.execute(
            "SELECT 1 FROM school_suppressions WHERE address=?", (step["recipient"],)
        ).fetchone():
            raise prospects.ResearchHold("This recipient is suppressed.")
        overlap = conn.execute(
            """SELECT 1 FROM school_steps s JOIN school_sequences q ON q.id=s.sequence_id
            WHERE q.mode=? AND s.token<>? AND (q.mode='production' OR q.id<>?) AND lower(s.recipient)=lower(?) AND s.state IN ('sending','done') LIMIT 1""",
            (seq["mode"], step["token"], seq["id"], step["recipient"]),
        ).fetchone()
        if overlap:
            raise prospects.ResearchHold("Grant already contacted this recipient.")
        used = conn.execute(
            """SELECT COUNT(*) FROM school_steps s JOIN school_sequences q ON q.id=s.sequence_id
            WHERE q.sender=? AND s.wave>0 AND s.started_at>=?""",
            (seq["sender"], start),
        ).fetchone()[0]
        if used >= cap:
            return False
        if step["state"] == "draft" and autonomous(conn, seq, step):
            return (
                conn.execute(
                    """UPDATE school_steps SET state='sending',started_at=? WHERE token=? AND sequence_id=? AND wave=? AND state='draft' AND approved_by IS NULL AND posted_ts IS NULL AND recipient=? AND subject=? AND body=? AND EXISTS(SELECT 1 FROM school_sequences WHERE id=? AND state='active' AND contacts=? AND sender=?)""",
                    (
                        now.isoformat(),
                        step["token"],
                        seq["id"],
                        step["wave"],
                        step["recipient"],
                        step["subject"],
                        step["body"],
                        seq["id"],
                        seq["contacts"],
                        seq["sender"],
                    ),
                ).rowcount
                == 1
            )
        return (
            conn.execute(
                """UPDATE school_steps SET state='sending',started_at=? WHERE token=?
            AND state='approved' AND approved_by=? AND EXISTS (SELECT 1 FROM school_sequences
            WHERE id=? AND state='active')""",
                (now.isoformat(), step["token"], seq["owner"], seq["id"]),
            ).rowcount
            == 1
        )


def autonomous(conn: sqlite3.Connection, seq: sqlite3.Row, step: sqlite3.Row) -> bool:
    """Allow fresh Grant drafts only after authorized research. Never adopt a posted card."""
    if not (
        os.getenv("GRANT_SCHOOL_AUTOMATIC") == "1"
        and seq["mode"] == "production"
        and step["state"] == "draft"
        and step["wave"] in (1, 2, 3)
        and step["sequence_id"] == seq["id"]
        and not step["posted_ts"]
        and not step["approved_by"]
        and seq["contacts"]
    ):
        return False
    prior = conn.execute(
        "SELECT * FROM school_steps WHERE sequence_id=? AND wave=? AND state='done'",
        (seq["id"], step["wave"] - 1),
    ).fetchone()
    if seq["district"].startswith("directory:") and step["wave"] == 1:
        from .school_directory import receipt

        if not prior or prior["approved_by"] or prior["message_id"] != receipt(seq):
            return False
    people = json.loads(seq["contacts"])
    index = step["wave"] - 1
    if (
        seq["district"].startswith("directory:")
        and people
        and people[0].get("evidence")
    ):
        from .public_staff import level

        ranks = [(level(p["title"]) or ("", 0, 0))[1] for p in people]
        roles_valid = ranks in ([1], [2], [1, 2], [1, 3], [2, 3], [1, 2, 3])
    else:
        roles_valid = all(
            sequence.role(p["title"]) == i + 1 for i, p in enumerate(people)
        )
    return bool(
        prior
        and (
            prior["message_id"]
            if index or seq["district"].startswith("directory:")
            else prior["approved_by"] == seq["owner"]
        )
        and len(people) > index
        and roles_valid
        and all(
            p["verdict"] == "valid" and not drip.pilot_domain(p["email"])
            for p in people
        )
        and people[index]["email"] == step["recipient"]
        and people[index]["verdict"] == "valid"
        and len({p["email"].casefold() for p in people}) == len(people)
    )


def clock() -> datetime:
    """Read the actual dispatch time independently from the scheduler tick."""
    return datetime.now(timezone.utc)


def execute_step(
    conn: sqlite3.Connection, seq: sqlite3.Row, step: sqlite3.Row, now: datetime
) -> None:
    """Run an approved step or a qualifying automatic draft. Indeterminate remote writes stay reserved."""
    automatic = step["state"] == "draft" and autonomous(conn, seq, step)
    if not automatic and (
        step["state"] != "approved" or step["approved_by"] != seq["owner"]
    ):
        raise prospects.ResearchHold("The approval owner did not match.")
    if step["wave"] == 0:
        school = (
            sequence.reviewed_school(conn, seq, now)
            if seq["mode"] == "production"
            else None
        )
        with conn:
            claimed = conn.execute(
                "UPDATE school_steps SET state='researching' WHERE token=? AND state='approved' AND EXISTS (SELECT 1 FROM school_sequences WHERE id=? AND state='active')",
                (step["token"], seq["id"]),
            ).rowcount
        if claimed:
            people = sequence.hydrate(conn, seq, school)
            with conn:
                conn.execute(
                    "UPDATE school_sequences SET contacts=? WHERE id=?",
                    (json.dumps(people), seq["id"]),
                )
                conn.execute(
                    "UPDATE school_steps SET state='done' WHERE token=?",
                    (step["token"],),
                )
        return
    real = seq["mode"] == "production"
    if real:
        if os.getenv("OUTREACH_TEST_EMAIL", "").strip():
            raise prospects.ResearchHold(
                "Prospect delivery is blocked while the test recipient is configured."
            )
        if os.getenv("GRANT_SCHOOL_SEND_ENABLED") != "1":
            raise prospects.ResearchHold("Native Gmail sending is disabled.")
        # Limit to business hours in the configured service region. Unknown exact
        # district timezone is not presented as the recipient's local time.
        if not in_sending_window(now):
            return
        boxes = sequence.fleet(now, ready=True)
        if not any(
            b["email"] == seq["sender"] and b["owner_slack"] == seq["owner"]
            for b in boxes
        ):
            raise prospects.ResearchHold("The approved sender or owner changed.")
        if not automatic and now - datetime.fromisoformat(
            step["approved_at"]
        ) > timedelta(days=7):
            raise prospects.ResearchHold(
                "The approval expired. Owner review is required."
            )
        if seq["district"].startswith("directory:"):
            from .school_directory import recheck

            if not automatic:
                raise prospects.ResearchHold(
                    "Directory research requires automatic mode."
                )
            school = recheck(conn, seq, now)
        else:
            school = sequence.current_school(conn, seq, now)
        prospects.clear_customer_check(school, step["recipient"])
        suppression(
            conn, seq, [c["email"] for c in json.loads(seq["contacts"])], clock()
        )
        # Verification was purchased at research approval. Never recharge on send:
        # a fresh cached verdict is mandatory even when an approval was delayed.
        # Each wave goes to its new recipient only. Prior recipients have
        # already received their one message, even when a role was skipped.
        copies: tuple[str, ...] = ()
        if neverbounce.cached(step["recipient"]) != "valid":
            raise prospects.ResearchHold("The mailbox verification has expired.")
        if check_inbox(conn, seq, boxes):
            return
        headers = gmail.headers_for(seq["sender"])
        # Re-read the clock after provider calls, including at the Pacific cutoff.
        now = clock()
    if not claim_send(
        conn, seq, step, now, int(os.getenv("GRANT_SCHOOL_DAILY_LIMIT", "20"))
    ):
        return
    if real:
        prior = (
            conn.execute(
                "SELECT * FROM school_steps WHERE sequence_id=? AND wave=1 AND state='done'",
                (seq["id"],),
            ).fetchone()
            if step["wave"] == 2 and not automatic
            else None
        )
        message, thread = (
            gmail.deliver(headers, seq["sender"], step, prior, copies)
            if automatic
            else gmail.deliver(headers, seq["sender"], step, prior)
        )
        received = datetime.now(timezone.utc)
    else:
        message, thread, received = (
            "simulated-" + step["token"],
            "simulated-" + seq["id"],
            now,
        )
    with conn:
        conn.execute(
            "UPDATE school_steps SET state='done',sent_at=?,message_id=?,thread_id=? WHERE token=? AND state='sending'",
            (received.isoformat(), message, thread, step["token"]),
        )
        if step["wave"] == (
            len(json.loads(seq["contacts"]))
            if automatic
            else (3 if len(json.loads(seq["contacts"])) > 1 else 2)
        ):
            conn.execute(
                "UPDATE school_sequences SET state='monitoring' WHERE id=? AND state='active'",
                (seq["id"],),
            )


def candidates(
    conn: sqlite3.Connection, mode: str, now: datetime, limit: int
) -> list[int]:
    """Find fresh districts independent of existing card delivery and outreach runs."""
    if mode == "playground":
        return [0]
    from .scoring import card_award_cutoff

    rows = conn.execute(
        """SELECT l.id FROM leads l JOIN funding_events e ON e.id=l.current_event_id AND e.lead_id=l.id
        WHERE l.source!='usaspending-subaward:97.008' AND l.nces_id IS NOT NULL AND l.nces_website_status='verified' AND l.status IN ('new','surfaced')
        AND l.source NOT LIKE 'reviewed-school-award:%' AND e.verification_status='verified'
        AND e.event_type IN ('award_announced','award_obligated') AND e.backfill=0 AND e.suppressed=0
        AND e.occurred_on BETWEEN ? AND ? AND (l.funds_end IS NULL OR l.funds_end='' OR l.funds_end>=?)
        AND NOT EXISTS (SELECT 1 FROM school_sequences q WHERE q.mode=? AND q.district=l.nces_id)
        AND NOT EXISTS (SELECT 1 FROM school_research_holds h WHERE h.lead_id=l.id AND h.retry_at>?)
        ORDER BY e.occurred_on DESC,l.id LIMIT ?""",
        (
            card_award_cutoff(now.date()).isoformat(),
            now.date().isoformat(),
            now.date().isoformat(),
            mode,
            now.isoformat(),
            limit,
        ),
    )
    return [r["id"] for r in rows]


def process(
    conn: sqlite3.Connection,
    client: WebClient,
    seq: sqlite3.Row,
    now: datetime,
    *,
    monitor_only: bool = False,
) -> None:
    """Advance one sequence or route a newly observed inbound to its mailbox owner."""
    if seq["mode"] == "production" and seq["contacts"]:
        boxes = sequence.fleet(now, ready=False)
        check_inbox(conn, seq, boxes)
        notices.notify(conn, client, seq, boxes)
    if monitor_only:
        return
    seq = conn.execute(
        "SELECT * FROM school_sequences WHERE id=?", (seq["id"],)
    ).fetchone()
    if seq["state"] == "reply_notifying":
        raise prospects.ResearchHold(
            "Confirm the prior Slack notification before retrying."
        )
    if seq["state"] != "active":
        return
    sequence.stage(conn, seq, now)
    step = conn.execute(
        "SELECT * FROM school_steps WHERE sequence_id=? ORDER BY wave DESC LIMIT 1",
        (seq["id"],),
    ).fetchone()
    if step["state"] in {"researching", "posting", "sending"}:
        raise prospects.ResearchHold(
            f"The {step['state']} attempt needs a receipt before retry."
        )
    if step["state"] == "draft" and autonomous(conn, seq, step):
        # Avoid another public-site, history and Salesforce pass when a slot
        # is already used. The final atomic reservation still runs after checks.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not drip.available(conn, now):
                return
        execute_step(conn, seq, step, now)
    elif step["state"] == "draft":
        if (
            seq["mode"] == "production"
            and step["wave"] > 0
            and os.getenv("GRANT_SCHOOL_AUTOMATIC") == "1"
        ):
            raise prospects.ResearchHold("Automatic recipient or draft needs review.")
        sequence.post_card(conn, client, seq, step)
    elif step["state"] == "approved":
        execute_step(conn, seq, step, now)


def main(argv: list[str] | None = None) -> int:
    """Run one scheduled pass; preview mode never creates state or calls providers."""
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--execute", action="store_true")
    group.add_argument("--dry-run", action="store_true")
    parser.add_argument("--db", type=Path, default=db.DEFAULT_DB_PATH)
    parser.add_argument(
        "--prepared-only",
        action="store_true",
        help="Only run preverified directory sequences, without paid research cards or welcome DMs.",
    )
    parser.add_argument(
        "--monitor-only",
        action="store_true",
        help="Only check replies on attempted directory deliveries. Implies --prepared-only.",
    )
    parser.add_argument("--limit", type=int, default=3)
    args = parser.parse_args(argv)
    if args.monitor_only:
        args.prepared_only = True
    mode = os.getenv("GRANT_SCHOOL_EMAIL_MODE", "off")
    if mode == "off":
        print("Grant school campaigns are disabled.")
        return 0
    now = datetime.now(timezone.utc)
    room = sequence.channel(mode)
    if not 1 <= args.limit <= 25:
        parser.error("--limit must be between 1 and 25")
    with closing(
        (db.connect if args.execute else db.connect_readonly)(args.db)
    ) as conn:
        ids = [] if args.prepared_only else candidates(conn, mode, now, args.limit)
        if args.prepared_only:
            if mode != "production" or os.getenv("GRANT_SCHOOL_AUTOMATIC") != "1":
                raise prospects.ResearchHold("Directory automation disabled.")
            count = conn.execute(
                """SELECT count(*) FROM school_sequences WHERE mode=? AND district LIKE 'directory:%' AND contacts IS NOT NULL
                AND (?=0 OR EXISTS (SELECT 1 FROM school_steps s WHERE s.sequence_id=school_sequences.id AND s.wave>0 AND s.state IN ('sending','done')))""",
                (mode, int(args.monitor_only)),
            ).fetchone()[0]
            print(count, "directory sequence(s)")
            if not count or not args.execute:
                return 0
        if not args.execute:
            print(f"{len(ids)} candidate award(s) for {room}. Preview only.")
            return 0
        from .config import configured_channel_ids

        if room not in configured_channel_ids():
            raise prospects.ResearchHold(
                "The school channel is outside Grant’s configured channels."
            )
        client = WebClient(token=os.environ["SLACK_BOT_TOKEN"], retry_handlers=[])
        if client.auth_test().get("team_id") != sequence.WORKSPACE:
            raise prospects.ResearchHold("The Grant Slack workspace did not match.")
        errors = 0
        if (
            not args.prepared_only
            and mode == "production"
            and (
                ids
                or conn.execute(
                    "SELECT 1 FROM school_sequences WHERE mode='production' AND state IN ('active','monitoring')"
                ).fetchone()
            )
        ):
            try:
                notices.introduce(conn, client, sequence.fleet(now, ready=False))
            except Exception as exc:
                print(f"Inbox introduction held ({type(exc).__name__}).")
                errors += 1
        for lead_id in ids[: args.limit]:
            try:
                sequence.enroll(conn, mode, lead_id, now)
            except prospects.ResearchHold as exc:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO school_research_holds VALUES(?,?,?)",
                        (
                            lead_id,
                            (now + timedelta(days=1)).isoformat(),
                            str(exc)[:240],
                        ),
                    )
                print(f"Research hold for lead {lead_id}: {exc}")
            except Exception as exc:
                if mode == "production":
                    with conn:
                        conn.execute(
                            "INSERT OR REPLACE INTO school_research_holds VALUES(?,?,?)",
                            (
                                lead_id,
                                (now + timedelta(minutes=30)).isoformat(),
                                type(exc).__name__,
                            ),
                        )
                print(
                    f"Research unavailable for lead {lead_id} ({type(exc).__name__})."
                )
                errors += 1
        for seq in conn.execute(
            """SELECT * FROM school_sequences WHERE mode=? AND
               (?=0 OR (district LIKE 'directory:%' AND contacts IS NOT NULL)) AND
               (?=0 OR EXISTS (SELECT 1 FROM school_steps s WHERE s.sequence_id=school_sequences.id AND s.wave>0 AND s.state IN ('sending','done'))) AND
               (state IN ('active','monitoring','reply','reply_notifying')
                OR (state='stopped' AND contacts IS NOT NULL AND EXISTS (
                    SELECT 1 FROM school_steps s WHERE s.sequence_id=school_sequences.id
                    AND s.wave>0 AND s.state IN ('sending','done'))))
               ORDER BY CASE WHEN ? AND state='active' AND EXISTS (
                   SELECT 1 FROM school_steps s WHERE s.sequence_id=school_sequences.id
                   AND s.wave>0 AND s.state='draft') THEN 0 ELSE 1 END,
                   COALESCE(worker_checked_at,created_at),id LIMIT ?""",
            (
                mode,
                int(args.prepared_only),
                int(args.monitor_only),
                int(args.prepared_only and not args.monitor_only),
                args.limit,
            ),
        ).fetchall():
            try:
                with conn:
                    conn.execute(
                        "UPDATE school_sequences SET worker_checked_at=? WHERE id=?",
                        (now.isoformat(), seq["id"]),
                    )
                process(conn, client, seq, now, monitor_only=args.monitor_only)
            except Exception as exc:
                reason = (
                    str(exc)
                    if isinstance(exc, prospects.ResearchHold)
                    else type(exc).__name__
                )
                with conn:
                    conn.execute(
                        "UPDATE school_sequences SET reason=? WHERE id=?",
                        (reason[:240], seq["id"]),
                    )
                print(f"Sequence {seq['id']} held: {reason}")
                errors += 1
        return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
