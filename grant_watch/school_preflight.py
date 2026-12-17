"""Run python -m grant_watch.school_preflight to report holds without contacting providers or sending."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

from . import (
    grant_feed,
    school_customer_domains,
    school_drip,
    school_fleet,
    school_gmail,
)
from .enrich import neverbounce
from .paid_provider_authority import _private_file


def suppression_ready(now: datetime) -> None:
    """Reject stale or incomplete shared outreach history."""
    if os.getenv(grant_feed.ENV):
        grant_feed.load(now)
        if not os.getenv("GRANT_SCHOOL_SUPPRESSION_PATH"):
            return
    path = Path(os.environ["GRANT_SCHOOL_SUPPRESSION_PATH"])
    _private_file(path)
    data = json.loads(path.read_text())
    age = now - datetime.fromisoformat(data["checked_at"])
    if (
        not timedelta(0) <= age <= timedelta(hours=1)
        or data["complete"] is not True
        or any(
            not isinstance(data[k], list)
            for k in ("unsubscribes", "bounces", "contacted")
        )
    ):
        raise ValueError("Shared history unavailable")


def holds(now: datetime) -> list[str]:
    """List missing inputs without printing credentials, addresses or endpoint errors."""
    missing = []
    for name, check in (
        ("NeverBounce", neverbounce.ready),
        ("customer-domains", lambda: school_customer_domains.load_domains(now)),
        ("shared-history", lambda: suppression_ready(now)),
        (
            "gmail-files",
            lambda: [
                _private_file(school_gmail.token_path(address))
                for address in school_fleet.MAILBOXES
            ],
        ),
        (
            "fleet",
            lambda: school_fleet.check(
                Path(os.environ["GRANT_SCHOOL_FLEET_PATH"]), now
            ),
        ),
    ):
        try:
            result = check()
            if name == "fleet" and result:
                missing.append(name)
        except Exception:
            missing.append(name)
    if not os.getenv("GRANT_SCHOOL_POSTAL_ADDRESS", "").strip():
        missing.append("postal-address")
    if os.getenv("OUTREACH_TEST_EMAIL", "").strip():
        missing.append("test-redirect")
    if (
        os.getenv("GRANT_SCHOOL_EMAIL_MODE") != "production"
        or os.getenv("GRANT_SCHOOL_SEND_ENABLED") != "1"
        or os.getenv("GRANT_SCHOOL_AUTOMATIC") != "1"
    ):
        missing.append("automatic-disabled")
    return missing


def main() -> int:
    """Report a bounded, non-secret operational status."""
    load_dotenv()
    now = datetime.now(timezone.utc)
    missing = holds(now)
    print(
        "Pacific",
        now.astimezone(school_drip.PACIFIC).isoformat(),
        "window cap",
        school_drip.capacity(now),
        "holds",
        ",".join(missing) or "none",
    )
    return int(bool(missing))


if __name__ == "__main__":
    raise SystemExit(main())
