"""Refresh Grant's private customer-domain list daily; research reads only the saved list."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from dotenv import load_dotenv

from .campaign.policy import PERSONAL_EMAIL_DOMAINS
from .enrich import salesforce
from . import grant_feed

WON = "SELECT AccountId FROM Opportunity WHERE IsWon=true AND RecordType.DeveloperName IN ('Verkada','Cloud_Team_SLED')"
EXCLUDED = PERSONAL_EMAIL_DOMAINS | {
    "mail.com",
    "monarchconnected.com",
    "monarchconnectedus.com",
    "monarchconnectedhq.com",
    "verkada.com",
    "samsara.com",
}
HOST = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)


class CustomerListHold(ValueError):
    """The saved list cannot safely clear a candidate for research or sending."""


def _path() -> Path:
    """Use an explicit snapshot in the Grant tenant."""
    path = Path(os.environ.get("GRANT_SCHOOL_CUSTOMER_DOMAINS_PATH", ""))
    if not path.is_absolute():
        raise CustomerListHold("Configure Grant’s customer-domain file.")
    return path


def _read(path: Path) -> tuple[datetime, dict[str, str]]:
    """Validate one complete snapshot without a second, potentially inconsistent read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        domains = data["domains"]
        stamp = datetime.fromisoformat(data["refreshed_at"])
        if not isinstance(domains, dict) or not domains or stamp.tzinfo is None:
            raise ValueError()
        if any(
            not HOST.fullmatch(host) or not isinstance(account, str) or not account
            for host, account in domains.items()
        ):
            raise ValueError()
        return stamp, domains
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise CustomerListHold("Grant needs a complete customer-domain list.") from exc


def load_domains(now: datetime | None = None) -> set[str] | dict:
    """Return the proven domain set for one research or delivery boundary."""
    if os.getenv(grant_feed.ENV):
        result = grant_feed.load(now or datetime.now(timezone.utc))
        if not os.getenv("GRANT_SCHOOL_CUSTOMER_DOMAINS_PATH"):
            return result
    stamp, domains = _read(_path())
    age = (now or datetime.now(timezone.utc)) - stamp
    if not timedelta(0) <= age <= timedelta(hours=36):
        raise CustomerListHold("Grant needs a fresh customer-domain list.")
    if os.getenv(grant_feed.ENV):
        result["domains"] = list(
            set(result["domains"])
            | {grant_feed.digest(result["key"], d) for d in domains}
        )
        return result
    return set(domains)


def blocks(host: str, domains: set[str] | dict) -> bool:
    """Match the exact domain or a descendant, without suppressing sibling domains."""
    host = host.casefold().rstrip(".")
    if not HOST.fullmatch(host):
        raise CustomerListHold("The school or recipient domain needs review.")
    if isinstance(domains, dict):
        return grant_feed.blocked(domains, [host])
    parts = host.split(".")
    return any(".".join(parts[i:]) in domains for i in range(len(parts) - 1))


def _collect() -> dict[str, str]:
    """Read won-account websites and staff email domains using the existing CRM reader."""
    found: dict[str, str] = {}
    queries = (
        (f"SELECT Id, Website FROM Account WHERE Id IN ({WON})", "Website", "Id"),
        (
            f"SELECT Email, AccountId FROM Contact WHERE Email != null AND AccountId IN ({WON})",
            "Email",
            "AccountId",
        ),
    )
    for query, field, owner_field in queries:
        rows, _ = salesforce.readonly_soql(query)
        for row in rows:
            account = row.get(owner_field)
            if not isinstance(account, str) or not account or field not in row:
                raise CustomerListHold(
                    "Salesforce returned incomplete customer evidence."
                )
            value = (row[field] or "").strip().casefold()
            if field == "Website":
                host = (
                    urlsplit(value if "://" in value else "//" + value).hostname or ""
                ).removeprefix("www.")
            else:
                host = value.partition("@")[2]
            host = host.rstrip(".")
            if HOST.fullmatch(host) and host not in EXCLUDED:
                found.setdefault(host, account)
    return found


def refresh() -> int:
    """Publish atomically, keeping the prior snapshot on a failed or suspicious rebuild."""
    path = _path()
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prior = _read(path)[1] if path.exists() else {}
        started = datetime.now(timezone.utc)
        domains = _collect()
        if not domains or len(domains) * 2 < len(prior):
            raise CustomerListHold(
                "Customer-domain count fell unexpectedly. The previous list was kept."
            )
        data = {
            "refreshed_at": started.isoformat(),
            "source": WON,
            "accounts": len(set(domains.values())),
            "domains": domains,
        }
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as tmp:
            tmp_path = Path(tmp.name)
            try:
                json.dump(data, tmp, sort_keys=True)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp_path, path)
            finally:
                tmp_path.unlink(missing_ok=True)
        return len(domains)


def main(argv: list[str] | None = None) -> int:
    """Preview by default; execute only the scheduled read-only CRM refresh."""
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--execute", action="store_true")
    modes.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.execute:
        print("Preview: refresh won-customer website and contact domains.")
        return 0
    load_dotenv()
    try:
        count = refresh()
    except Exception as exc:
        print(f"Customer-domain refresh failed ({type(exc).__name__}).")
        return 1
    print(f"Refreshed {count} customer domains.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
