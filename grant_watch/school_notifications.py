"""Private inbox introductions and concise, deduplicated interest alerts."""

from __future__ import annotations

import re
import sqlite3
from html import escape

from slack_sdk import WebClient

from . import roster, school_fleet, school_outreach
from .school_inbox import Signal
from .school_prospects import ResearchHold


def _owner(mailbox: str, boxes: list[dict]) -> str:
    """Require the actual receiving account and its current roster assignment."""
    for box in boxes:
        if box["email"] == mailbox and mailbox in school_fleet.MAILBOXES:
            owner = box["owner_slack"]
            if roster.email_for_slack(owner) == school_fleet.MAILBOXES[mailbox][0]:
                return owner
    raise ResearchHold("Check the Grant mailbox owner.")


def enqueue(
    conn: sqlite3.Connection, seq: sqlite3.Row, boxes: list[dict], signals: list[Signal]
) -> None:
    """Queue positive evidence in the same transaction as stops and suppressions."""
    conn.execute("""UPDATE school_notifications SET state='cancelled'
        WHERE state='pending' AND author IN (SELECT address FROM school_suppressions)""")
    if not conn.execute(
        "SELECT 1 FROM school_steps WHERE sequence_id=? AND wave>0 AND state='done'",
        (seq["id"],),
    ).fetchone():
        return
    for signal in signals:
        if not (
            signal.summary and signal.author and signal.message_id and signal.thread
        ):
            continue
        conn.execute(
            """INSERT OR IGNORE INTO school_notifications
         (mailbox,message_id,owner,sequence_id,thread_id,summary,author)
         SELECT ?,?,?,?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM school_suppressions WHERE address=?)""",
            (
                signal.mailbox,
                signal.message_id,
                _owner(signal.mailbox, boxes),
                seq["id"],
                signal.thread,
                signal.summary,
                signal.author,
                signal.author,
            ),
        )


def _post(
    conn: sqlite3.Connection,
    client: WebClient,
    row: sqlite3.Row,
    channel: str,
    text: str,
    parent: str | None = None,
) -> None:
    """Claim before posting. Leave ambiguous receipts for reconciliation without replay."""
    key = (row["mailbox"], row["message_id"])
    with conn:
        if not conn.execute(
            """UPDATE school_notifications SET state='posting'
          WHERE mailbox=? AND message_id=? AND state='pending'
          AND NOT EXISTS(SELECT 1 FROM school_suppressions WHERE address=school_notifications.author)""",
            key,
        ).rowcount:
            return
    response = client.chat_postMessage(
        channel=channel,
        text=text,
        thread_ts=parent,
        unfurl_links=False,
        unfurl_media=False,
    )
    if not response.get("ts"):
        raise ResearchHold("Verify the Slack receipt before retrying.")
    with conn:
        conn.execute(
            "UPDATE school_notifications SET state='posted',posted_ts=? WHERE mailbox=? AND message_id=?",
            (response["ts"], *key),
        )


def introduce(conn: sqlite3.Connection, client: WebClient, boxes: list[dict]) -> None:
    """DM each assigned rep a sign-in link once per mailbox and owner."""
    for box in boxes:
        mailbox = box["email"]
        owner = _owner(mailbox, boxes)
        key = (mailbox, "welcome-" + owner)
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO school_notifications(mailbox,message_id,owner) VALUES (?,?,?)",
                (*key, owner),
            )
        row = conn.execute(
            "SELECT * FROM school_notifications WHERE mailbox=? AND message_id=?", key
        ).fetchone()
        if row["state"] == "pending":
            _post(
                conn,
                client,
                row,
                owner,
                f"Your Grant inbox · <https://mail.google.com/mail/?authuser={mailbox}#inbox|Open Gmail>\nSign in as {mailbox}. I’ll flag interested replies here in Slack.",
            )


def notify(
    conn: sqlite3.Connection, client: WebClient, seq: sqlite3.Row, boxes: list[dict]
) -> None:
    """Link the receiving mailbox and exact thread, without exposing the raw reply."""
    parent = conn.execute(
        "SELECT posted_ts FROM school_steps WHERE sequence_id=? AND wave=0",
        (seq["id"],),
    ).fetchone()
    for row in conn.execute(
        "SELECT * FROM school_notifications WHERE sequence_id=? AND state='pending'",
        (seq["id"],),
    ).fetchall():
        mailbox = row["mailbox"]
        owner = _owner(mailbox, boxes)
        if owner != row["owner"] or not re.fullmatch(
            r"[A-Za-z0-9_-]+", row["thread_id"]
        ):
            raise ResearchHold("Check the Grant inbox link and owner.")
        url = f"https://mail.google.com/mail/?authuser={mailbox}#all/{row['thread_id']}"
        name = escape(" ".join(seq["entity"].split())[:110], quote=False)
        text = f"<@{owner}> {name} replied. {row['summary']} <{url}|Open reply>"
        _post(
            conn,
            client,
            row,
            school_outreach.PRODUCTION,
            text,
            parent[0] if parent else None,
        )
