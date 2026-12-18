"""Shared Pacific sending schedule for all three Grant mailboxes and all waves."""

import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
PILOT = {"parkcitychurch.org", "slcuu.org", "damascuscc.org", "paasda.org"}


def capacity(now: datetime) -> int:
    """Start on Dec 21 with no carryover or overnight catch-up."""
    if now.tzinfo is None:
        raise ValueError("Timezone required")
    local = now.astimezone(PACIFIC)
    if (
        local.weekday() >= 5
        or not 8 <= local.hour < 17
        or local.date() < date(2026, 12, 21)
    ):
        return 0
    week = (local.date() - date(2026, 12, 21)).days // 7
    return min(50, 20 + 10 * week)


def pilot_domain(address: str) -> bool:
    """Protect manual pilot threads outside the campaign database."""
    host = address.rpartition("@")[2].lower().strip(".")
    return any(host == domain or host.endswith("." + domain) for domain in PILOT)


def available(conn: sqlite3.Connection, now: datetime) -> bool:
    """Check under BEGIN IMMEDIATE, charging uncertain attempts and follow-ups."""
    if not conn.in_transaction:
        raise RuntimeError("Reserve under the campaign write lock")
    limit = capacity(now)
    if not limit:
        return False
    start = now.astimezone(PACIFIC).replace(hour=0, minute=0, second=0, microsecond=0)
    used, last = conn.execute(
        """SELECT count(*),max(julianday(s.started_at)) FROM school_steps s
          JOIN school_sequences q ON q.id=s.sequence_id
          WHERE q.mode='production' AND s.wave>0 AND s.started_at IS NOT NULL
          AND (julianday(s.started_at)>=julianday(?) OR julianday(s.started_at) IS NULL)""",
        (start.isoformat(),),
    ).fetchone()
    if used >= limit or (used and last is None):
        return False
    # Anchor each release to 8am. Rounding each 27-minute gap up to the
    # next five-minute worker tick would otherwise lose two sends per day.
    period = 9 * 3600 // limit
    opening = start.replace(hour=8)
    if now < opening + timedelta(seconds=used * period):
        return False
    # Permit one tick of jitter without letting missed slots cause a burst.
    cutoff = now - timedelta(seconds=period - 300)
    return (
        not used
        or last
        <= conn.execute("SELECT julianday(?)", (cutoff.isoformat(),)).fetchone()[0]
    )
