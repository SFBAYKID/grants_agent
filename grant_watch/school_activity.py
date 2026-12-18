"""Pair Smartlead-tagged incoming Gmail activity with independent automated Sent evidence."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv import load_dotenv

from . import school_fleet as fleet, school_gmail as gmail
from .paid_provider_authority import _private_file
from .school_drip import PACIFIC


def sample(
    address: str, headers: dict[str, str], day: date, sent: bool, now: datetime
) -> datetime | None:
    """Read server dates and labels without saving subjects, bodies or correspondent addresses."""
    start = datetime.combine(day, datetime.min.time(), PACIFIC)
    end = start + timedelta(days=1)
    query = (
        f"in:sent from:{address}"
        if sent
        else 'in:anywhere -in:sent -in:drafts "local-write"'
    )
    query += f" after:{int(start.timestamp()) - 1} before:{int(end.timestamp())}"
    time.sleep(0.32)
    page = gmail.get(
        "messages", headers, q=query, maxResults="4", includeSpamTrash="true"
    )
    for item in page.get("messages", []):
        msg = gmail.get(
            "messages/" + item["id"],
            headers,
            format="metadata",
            fields="internalDate,labelIds,payload/headers",
        )
        stamp = datetime.fromtimestamp(int(msg["internalDate"]) / 1000, timezone.utc)
        labels = set(msg["labelIds"])
        fields = {h["name"].lower(): h["value"] for h in msg["payload"]["headers"]}
        sender = parseaddr(fields.get("from", ""))[1].lower()
        if (
            not start <= stamp < end
            or stamp > now
            or labels & {"DRAFT", "SPAM", "TRASH"}
        ):
            continue
        if sent:
            if (
                sorted(
                    map(
                        len,
                        fields.get("message-id", "")
                        .lstrip("<")
                        .partition("@")[0]
                        .split("-"),
                    )
                )
                not in ([4, 4, 4, 8, 12, 14], [4, 4, 4, 8, 10, 12])
                or "SENT" not in labels
                or sender != address
                or fields.get("x-auto-response-suppress") != "OOF"
                or not re.fullmatch(
                    r"<[a-f0-9]+(?:-[a-f0-9]+){5}@monarchconnectedhq\.com>",
                    fields.get("message-id", ""),
                    re.I,
                )
            ):
                continue
        elif (
            "SENT" in labels or "@" not in sender or sender.endswith("@" + fleet.DOMAIN)
        ):
            continue
        return stamp
    return None


def observe(box: dict[str, object], now: datetime) -> dict[str, object]:
    """Reuse completed paired days only for this mailbox. Never bridge a missing day."""
    address = str(box["email"])
    headers = gmail.headers_for(address)
    previous = box.get("gmail_activity", {})
    old = (
        previous.get("days", {})
        if isinstance(previous, dict) and previous.get("address") == address
        else {}
    )
    days: dict[str, list[str]] = {}
    today = now.astimezone(PACIFIC).date()
    for offset in range(32):
        day = today - timedelta(days=offset)
        key = day.isoformat()
        if offset and key in old:
            days[key] = old[key]
            continue
        incoming = sample(address, headers, day, False, now)
        outgoing = sample(address, headers, day, True, now) if incoming else None
        if incoming and outgoing:
            days[key] = [incoming.isoformat(), outgoing.isoformat()]
        elif offset:
            break
    return {"address": address, "days": days, "observed_at": now.isoformat()}


def refresh(path: Path, now: datetime) -> int:
    """Replace one private snapshot atomically. A failed read explicitly holds that box."""
    _private_file(path)
    with path.open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = lock.read()
        data = json.loads(original)
        fleet.evaluate(data, now)
        failures = 0
        for box in data["mailboxes"]:
            try:
                activity = observe(box, now)
                print(box["smartlead_mailbox_id"], len(activity["days"]), "paired days")
            except Exception as exc:
                failures += 1
                print(box["smartlead_mailbox_id"], type(exc).__name__)
                activity = {}
            box["gmail_activity"] = activity
        holds = fleet.evaluate(data, now)
        print("Mailbox holds", len(holds))
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
            target = Path(tmp.name)
            try:
                json.dump(data, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                if path.read_text() != original:
                    raise ValueError("Fleet changed during scan")
                os.replace(target, path)
            finally:
                target.unlink(missing_ok=True)
        return int(bool(failures))


def main() -> int:
    """Run as python -m grant_watch.school_activity --execute under a single scheduler lock."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if not args.execute:
        print("Preview only. Read paired Gmail activity for the three Grant mailboxes.")
        return 0
    load_dotenv()
    return refresh(
        Path(os.environ["GRANT_SCHOOL_FLEET_PATH"]), datetime.now(timezone.utc)
    )


if __name__ == "__main__":
    raise SystemExit(main())
