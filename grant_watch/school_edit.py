"""Owner-only revision of the native email before a fresh Slack review."""

from __future__ import annotations

import os
import secrets
import sqlite3

from .school_prospects import ResearchHold
from .school_sequence import WORKSPACE, channel


def editable(
    conn: sqlite3.Connection, token: str, owner: str, room: str, ts: str, workspace: str
) -> sqlite3.Row:
    """Require the exact current revision, active campaign, message, owner and mode."""
    mode = os.getenv("GRANT_SCHOOL_EMAIL_MODE", "off")
    if workspace != WORKSPACE or channel(mode) != room:
        raise ResearchHold("This edit belongs to another channel.")
    row = conn.execute(
        """SELECT s.* FROM school_steps s JOIN school_sequences q ON s.sequence_id=q.id
        WHERE token=? AND q.owner=? AND s.channel=? AND s.posted_ts=? AND q.mode=? AND q.state='active'
        AND s.state='review' AND s.wave>0""",
        (token, owner, room, ts, mode),
    ).fetchone()
    if not row:
        raise ResearchHold("Only the owner can edit this pending review.")
    return row


def save(
    conn: sqlite3.Connection,
    token: str,
    owner: str,
    room: str,
    ts: str,
    workspace: str,
    copy: str,
) -> None:
    """Replace the editable copy and invalidate every previous button for this email."""
    copy = copy.strip()
    if not 1 <= len(copy) <= 1400 or any(ord(ch) < 32 and ch != "\n" for ch in copy):
        raise ResearchHold("Enter 1–1,400 characters of email text.")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = editable(conn, token, owner, room, ts, workspace)
        _, separator, footer = row["body"].partition(
            "\n\nIf you’d prefer no further emails"
        )
        if not separator:
            raise ResearchHold("The approved footer is missing.")
        conn.execute(
            "UPDATE school_steps SET token=?,body=?,state='draft',posted_ts=NULL WHERE token=?",
            (secrets.token_urlsafe(24), copy + separator + footer, token),
        )
