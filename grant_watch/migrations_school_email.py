"""Durable district ownership, Slack approvals and native Gmail receipts."""

from __future__ import annotations

import sqlite3


def migration_50_school_email(conn: sqlite3.Connection) -> None:
    """Reserve one district per environment and one delivery per sequence step."""
    conn.execute("""CREATE TABLE school_research_holds(
        lead_id INTEGER PRIMARY KEY REFERENCES leads(id), retry_at TEXT NOT NULL, reason TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE school_sequences(
        id TEXT PRIMARY KEY, mode TEXT NOT NULL, district TEXT NOT NULL, lead_id INTEGER,
        event_id INTEGER, owner TEXT NOT NULL, sender TEXT NOT NULL, domain TEXT NOT NULL,
        entity TEXT NOT NULL, program TEXT NOT NULL, amount REAL, source_url TEXT NOT NULL,
        picks TEXT NOT NULL, contacts TEXT, created_at TEXT NOT NULL, state TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '', UNIQUE(mode,district))""")
    conn.execute("""CREATE TABLE school_steps(
        token TEXT PRIMARY KEY, sequence_id TEXT NOT NULL REFERENCES school_sequences(id),
        wave INTEGER NOT NULL, recipient TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
        channel TEXT NOT NULL, posted_ts TEXT, state TEXT NOT NULL, approved_by TEXT,
        approved_at TEXT, started_at TEXT, sent_at TEXT, message_id TEXT, thread_id TEXT,
        UNIQUE(sequence_id,wave))""")
    conn.execute("""CREATE TABLE school_suppressions(
        address TEXT PRIMARY KEY, reason TEXT NOT NULL, observed_at TEXT NOT NULL)""")


def migration_51_school_inbox_cursor(conn: sqlite3.Connection) -> None:
    """Resume completed district scans from their start, including after a reply."""
    conn.execute("ALTER TABLE school_sequences ADD COLUMN inbox_checked_at TEXT")
    conn.execute("ALTER TABLE school_sequences ADD COLUMN worker_checked_at TEXT")


def migration_52_school_notifications(conn: sqlite3.Connection) -> None:
    """Separate Slack delivery receipts from campaign state and mailbox cursor."""
    conn.execute("""CREATE TABLE school_notifications(
        mailbox TEXT NOT NULL, message_id TEXT NOT NULL, owner TEXT NOT NULL,
        sequence_id TEXT REFERENCES school_sequences(id), thread_id TEXT,
        summary TEXT, author TEXT, state TEXT NOT NULL DEFAULT 'pending',
        posted_ts TEXT, PRIMARY KEY(mailbox,message_id))""")
    conn.execute(
        "CREATE INDEX school_pending ON school_notifications(sequence_id,state)"
    )
    # An old unclassified reply is never proof of buying interest.
    conn.execute("UPDATE school_sequences SET state='stopped' WHERE state='reply'")
