"""Publish or receive keyed exclusion snapshots. See docs/grant_feed.md."""

from __future__ import annotations

import fcntl
import hmac
import json
import os
import re
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

ENV = "GRANT_SCHOOL_BEEP_FEED"
FIELDS = ("unsubscribes", "bounces", "contacted", "domains")
HEX = re.compile("[a-f0-9]{64}")
MAX_BYTES = 8_000_000


def digest(key: str, value: str) -> str:
    """Match case-insensitive normalized addresses or domains offline."""
    return hmac.digest(
        bytes.fromhex(key), value.strip().casefold().encode(), "sha256"
    ).hex()


def build(folder: Path, now: datetime) -> dict:
    """Collect every active source or fail before emitting any bytes."""

    def read(name: str) -> dict:
        """Fail closed on missing, partial or invalid JSON."""
        return json.loads((folder / (name + ".json")).read_bytes())

    customers = read("customer_domains")
    if (
        customers["source"]
        != "Salesforce Opportunity IsWon = true, record types Verkada, Cloud_Team_SLED"
    ):
        raise ValueError("Unexpected customer source")
    sources = [
        read("unsubscribes")["entries"],
        read("bounced_recipients")["recipients"],
        read("prospect_history")["prospects"],
        customers["domains"],
    ]
    if not all(isinstance(v, dict) and v for v in sources):
        raise ValueError("Incomplete source")
    values = [set(v) for v in sources]
    outbox = read("beep_outbox")["items"]
    if not isinstance(outbox, list) or not outbox:
        raise ValueError("Missing delivery history")
    for item in outbox:
        if item["status"] == "cancelled":
            continue
        values[2].add(item["recipient"])
        for field in ("cc", "delivered_cc"):
            if not isinstance(item[field], list):
                raise ValueError("Incomplete copy history")
            values[2].update(item[field])
        if item.get("delivered_to"):
            values[2].add(item["delivered_to"])
    key = secrets.token_hex(32)
    data = {
        "version": 1,
        "checked_at": now.isoformat(),
        "customer_at": customers["refreshed_at"],
        "key": key,
    }
    for field, items in zip(FIELDS, values, strict=True):
        if any(
            not v.strip() or ("." not in v if field == "domains" else "@" not in v)
            for v in items
        ):
            raise ValueError("Malformed source")
        data[field] = sorted({digest(key, v) for v in items})
    validate(data, now)
    return data


def validate(data: dict, now: datetime) -> None:
    """Require fresh complete snapshots with no extra fields or raw address content."""
    if (
        set(data) != {*FIELDS, "version", "checked_at", "customer_at", "key"}
        or data["version"] != 1
        or not HEX.fullmatch(data["key"])
    ):
        raise ValueError("Unsupported feed")
    for field, age in (
        ("checked_at", timedelta(minutes=15)),
        ("customer_at", timedelta(hours=36)),
    ):
        if not timedelta(0) <= now - datetime.fromisoformat(data[field]) <= age:
            raise ValueError("Expired feed")
    for field in FIELDS:
        items = data[field]
        if (
            not isinstance(items, list)
            or not items
            or not all(HEX.fullmatch(v) for v in items)
            or len(set(items)) != len(items)
        ):
            raise ValueError("Incomplete digest list")


def receive(path: Path, raw: bytes, now: datetime) -> None:
    """Publish atomically after checking freshness, continuity and private permissions."""
    if (
        len(raw) > MAX_BYTES
        or not path.is_absolute()
        or path.parent.stat().st_mode & 0o077
    ):
        raise ValueError("Invalid receiver destination or size")
    data = json.loads(raw)
    validate(data, now)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            old = json.loads(path.read_bytes())
            if datetime.fromisoformat(data["checked_at"]) <= datetime.fromisoformat(
                old["checked_at"]
            ) or datetime.fromisoformat(data["customer_at"]) < datetime.fromisoformat(
                old["customer_at"]
            ):
                raise ValueError("Replay")
            for field in FIELDS:
                if len(data[field]) < len(old[field]) * (
                    1 if field in FIELDS[:2] else 0.8
                ):
                    raise ValueError("Source shrank unexpectedly")
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
            json.dump(data, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, path)


def load(now: datetime | None = None) -> dict:
    """Read a private fresh snapshot for a decision on Grant."""
    from .paid_provider_authority import _private_file

    path = Path(os.environ[ENV])
    _private_file(path)
    data = json.loads(path.read_bytes())
    # A long qualification job may span multiple atomic publisher refreshes.
    # Read the clock after the snapshot, independently of batch creation.
    validate(data, now if now is not None else datetime.now(timezone.utc))
    return data


def blocked(data: dict, addresses: list[str]) -> bool:
    """Block matches for every To and CC address, including customer subdomains."""
    people = set().union(*(data[k] for k in FIELDS[:3]))
    domains = set(data["domains"])
    for address in addresses:
        host = address.rpartition("@")[2].lower().rstrip(".")
        if "@" in address and digest(data["key"], address) in people:
            return True
        parts = host.split(".")
        if len(parts) < 2 or any(
            digest(data["key"], ".".join(parts[i:])) in domains
            for i in range(len(parts) - 1)
        ):
            return True
    return False


def main() -> None:
    """Only the source host reads Beep files. No interactive command or arbitrary remote path."""
    os.umask(0o077)
    if sys.argv[1:] == ["export"]:
        from dotenv import load_dotenv

        load_dotenv(".env")
        from core import paths

        print(
            json.dumps(
                build(paths.DATA_DIR, datetime.now(timezone.utc)), separators=(",", ":")
            )
        )
    elif len(sys.argv) == 3 and sys.argv[1] == "receive":
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        receive(Path(sys.argv[2]), raw, datetime.now(timezone.utc))
        print("accepted")
    else:
        raise SystemExit("Expected export or receive PATH")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit("Exclusion feed held: " + type(exc).__name__) from None
