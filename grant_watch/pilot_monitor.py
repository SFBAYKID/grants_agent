"""Run python -m grant_watch.pilot_monitor TOKEN THREADS STATE [--notify] for Brett's four pilot threads. Gmail reads only."""

import argparse
import base64
import json
import os
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from email import policy, message_from_bytes
from email.utils import parseaddr
from html import escape
from pathlib import Path

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from slack_sdk import WebClient

from .paid_provider_authority import _private_file
from .roster import slack_for_email
from .school_inbox import classify

BOX = "brett@monarchconnectedhq.com"
ROOM = "C0BSDPM2KPB"


def scan(
    get: Callable[..., dict],
    row: dict,
    db: sqlite3.Connection,
    client: WebClient | None,
) -> int:
    """Verify the originating envelope and classify only messages in the same thread."""
    thread = row["thread"]
    if not re.fullmatch("[a-f0-9]{12,22}", thread):
        raise ValueError("Invalid thread")
    messages = get("threads/" + thread, format="metadata")["messages"]
    origin = messages[0]

    def unpack(item: dict) -> bytes:
        """Reject Gmail mismatches before decoding."""
        if item["threadId"] != thread:
            raise ValueError("Wrong thread")
        return base64.urlsafe_b64decode(
            get("messages/" + item["id"], format="raw")["raw"] + "==="
        )

    mail = message_from_bytes(unpack(origin), policy=policy.default)
    address = row["to"]
    if (
        origin["id"] != thread
        or "SENT" not in origin["labelIds"]
        or parseaddr(mail["From"])[1] != BOX
        or parseaddr(mail["To"])[1] != address
    ):
        raise ValueError("Pilot receipt mismatch")
    found = []
    for item in messages[1:]:
        labels = set(item.get("labelIds", []))
        if labels & {"DRAFT", "SENT"}:
            continue
        signal = classify(
            unpack(item), address.split("@")[1], [address], linked_thread=True
        )
        if signal:
            found.append((item["id"], signal, labels))
    if not client or not found:
        return len(found)
    owner = slack_for_email("brett@monarchconnected.com")
    if not owner:
        raise ValueError("Unassigned inbox")
    with db:
        db.executemany(
            "INSERT OR IGNORE INTO replies VALUES(?,?,?,?,?)",
            [
                (mid, thread, sig.reason, sig.suppress, "silent")
                for mid, sig, _ in found
            ],
        )
    if (
        any(sig.suppress for _, sig, _ in found)
        or db.execute(
            "SELECT 1 FROM replies WHERE thread=? AND blocked<>''", (thread,)
        ).fetchone()
    ):
        return len(found)
    for mid, sig, labels in found:
        if not sig.summary or sig.author != address or labels & {"SPAM", "TRASH"}:
            continue
        with db:
            if not db.execute(
                "UPDATE replies SET status='posting' WHERE message=? AND status='silent'",
                (mid,),
            ).rowcount:
                continue
        link = f"https://mail.google.com/mail/?authuser={BOX}#all/{thread}"
        text = f"<@{owner}> {escape(row['org'])} replied. {sig.summary} <{link}|Open reply>"
        result = client.chat_postMessage(
            channel=ROOM, text=text, unfurl_links=False, unfurl_media=False
        )
        if not result.get("ts"):
            raise RuntimeError("Reconcile Slack alert")
        with db:
            db.execute(
                "UPDATE replies SET status=? WHERE message=?", (result["ts"], mid)
            )
    return len(found)


def main() -> None:
    """Use private receipt data and an independent ledger, never the research database."""
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("token", "threads", "state"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--notify", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    for file in (args.token, args.threads):
        _private_file(file)
    rows = json.loads(args.threads.read_text())
    if len(rows) != 4 or len({r["thread"] for r in rows}) != 4:
        raise ValueError("Expected four pilot receipts")
    creds = Credentials.from_authorized_user_file(str(args.token))
    creds.refresh(Request())

    def get(path: str, **params: str) -> dict:
        """Read Gmail without logging credentials or message content."""
        response = requests.get(
            "https://gmail.googleapis.com/gmail/v1/users/me/" + path,
            headers={"Authorization": "Bearer " + str(creds.token)},
            params=params,
            timeout=20,
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise RuntimeError(f"Gmail read failed {response.status_code}")
        return response.json()

    if get("profile")["emailAddress"] != BOX:
        raise ValueError("Wrong mailbox")
    client = None
    if args.notify:
        client = WebClient(token=os.environ["SLACK_BOT_TOKEN"], retry_handlers=[])
        if client.auth_test()["user_id"] != "U0BH0ESRJ4W":
            raise ValueError("Wrong bot")
        if args.state.exists():
            _private_file(args.state)
    with closing(sqlite3.connect(args.state if args.notify else ":memory:")) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS replies(message TEXT PRIMARY KEY,thread TEXT,reason TEXT,blocked TEXT,status TEXT)"
        )
        errors = total = 0
        for row in rows:
            try:
                total += scan(get, row, db, client)
            except Exception as exc:
                print("Held", row["id"], type(exc).__name__)
                errors += 1
        print("Verified", len(rows) - errors, "threads. Inbound", total)
        if (
            errors
            or db.execute("SELECT 1 FROM replies WHERE status='posting'").fetchone()
        ):
            raise RuntimeError("Review monitor failures or uncertain Slack receipts")


if __name__ == "__main__":
    main()
