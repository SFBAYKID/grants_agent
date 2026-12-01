"""Run Grant's isolated, repeatable autonomous outreach rehearsal for actual or accelerated dates."""

from __future__ import annotations

import argparse
import fcntl
import json
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from uuid import uuid4

from . import rehearsal_campaign as campaign
from .rehearsal_api import serve
from .rehearsal_copy import upgrade
from .rehearsal_data import CAMPAIGN_ID, PROVIDER_ID, connect, seed

PACIFIC = ZoneInfo("America/Los_Angeles")


def run(db: Path, through: date, *, start: date | None = None) -> int:
    """Serialize clock advancement and replay interrupted work at its original simulated date."""
    if start and start > through:
        raise ValueError("The rehearsal start must precede its last day.")
    if db.name != "campaign.sqlite3" or db.parent.is_symlink() or db.is_symlink():
        raise ValueError("Use a dedicated rehearsal database.")
    db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = db.parent / "campaign.lock"
    if lock.is_symlink():
        raise ValueError("Unexpected rehearsal lock path.")
    with lock.open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        with closing(connect(db, CAMPAIGN_ID, create=True)) as conn:
            campaign.initialize(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS timeline (id INTEGER PRIMARY KEY CHECK(id=1),start TEXT)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS rehearsal_identity (singleton INTEGER PRIMARY KEY CHECK(singleton=1), publication_id TEXT NOT NULL UNIQUE)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS open_tick (id INTEGER PRIMARY KEY CHECK(id=1), day TEXT NOT NULL)"
            )
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO rehearsal_identity VALUES(1,?)",
                    (str(uuid4()),),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO timeline VALUES(1,?)",
                    ((start or through).isoformat(),),
                )
            first = date.fromisoformat(
                conn.execute("SELECT start FROM timeline").fetchone()[0]
            )
            if start and first != start:
                raise ValueError(
                    "Resume the existing timeline without a different start date."
                )
            previous = conn.execute("SELECT max(day) FROM ticks").fetchone()[0]
            cursor = (
                date.fromisoformat(previous) + timedelta(days=1) if previous else first
            )
            upgraded = conn.execute(
                "SELECT 1 FROM copy_upgrade WHERE version=2"
            ).fetchone()
            if cursor > through and upgraded:
                return 0
            provider_db = db.with_name("providers.sqlite3")
            unfinished = conn.execute("SELECT day FROM open_tick").fetchone()
            if (previous or unfinished) and not provider_db.exists():
                raise ValueError("Missing provider history for an existing rehearsal.")
            advanced = 0
            with (
                serve(provider_db) as api,
                closing(connect(provider_db, PROVIDER_ID)) as fixture,
            ):
                upgrade(conn, api)
                while cursor <= through:
                    if cursor.weekday() < 5:
                        with conn:
                            conn.execute(
                                "INSERT OR IGNORE INTO open_tick VALUES(1,?)",
                                (cursor.isoformat(),),
                            )
                            if (
                                conn.execute("SELECT day FROM open_tick").fetchone()[0]
                                != cursor.isoformat()
                            ):
                                raise ValueError(
                                    "An earlier rehearsal day needs reconciliation."
                                )
                        seed(fixture, cursor, not bool(previous))
                        campaign.discover(conn, api, cursor)
                        campaign.collect_responses(conn, api, cursor)
                        campaign.research(conn, api, cursor)
                        campaign.deliver(conn, api, cursor)
                        with conn:
                            conn.execute(
                                "INSERT INTO ticks VALUES(?)", (cursor.isoformat(),)
                            )
                            conn.execute("DELETE FROM open_tick WHERE id=1")
                        previous = cursor.isoformat()
                        advanced += 1
                    cursor += timedelta(days=1)
            return advanced


def main() -> None:
    """Advance only fictional time; real reporting is always a separately selected operation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument(
        "--through", type=date.fromisoformat, default=datetime.now(PACIFIC).date()
    )
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect the plan without database or network writes.",
    )
    args = parser.parse_args()
    if args.dry_run:
        print(
            f"Simulation preview through {args.through}: fictional providers, 130 messages/day, 50/mailbox."
        )
        return
    days = run(args.db, args.through, start=args.start)
    from .rehearsal_report import build_report

    report = build_report(args.db)
    print(
        json.dumps(
            {
                "advanced_weekdays": days,
                "simulation": True,
                "summary": report["summary"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
