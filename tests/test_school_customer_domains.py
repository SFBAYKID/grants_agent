"""Exercise Grant's offline customer screening and the isolated Salesforce refresh."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from grant_watch import school_customer_domains as customers

NOW = datetime(2026, 11, 25, tzinfo=timezone.utc)


def test_refresh_isolated_and_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken contact page or suspicious shrink preserves the previous domain list and age."""
    path = tmp_path / "domains.json"
    monkeypatch.setenv("GRANT_SCHOOL_CUSTOMER_DOMAINS_PATH", str(path))
    accounts = (
        [
            {"Id": "a", "Website": "HTTPS://WWW.DISTRICT.EDU/"},
            {"Id": "b", "Website": "other.edu"},
        ],
        "",
    )
    people = (
        [
            {"AccountId": "a", "Email": "p@staff.district.edu"},
            {"AccountId": "a", "Email": "x@gmail.com"},
            {"AccountId": "a", "Email": "x@verkada.com"},
        ],
        "",
    )
    read = Mock(
        side_effect=[
            accounts,
            people,
            accounts,
            RuntimeError("missing page"),
            ([{"Id": "a", "Website": "district.edu"}], ""),
            ([], ""),
        ]
    )
    monkeypatch.setattr(customers.salesforce, "readonly_soql", read)
    assert customers.main(["--dry-run"]) == 0
    read.assert_not_called()
    assert customers.refresh() == 3
    previous = path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600
    assert customers.load_domains() == {
        "district.edu",
        "other.edu",
        "staff.district.edu",
    }
    for call in read.call_args_list:
        assert (
            "IsWon=true" in call.args[0]
            and "'Verkada','Cloud_Team_SLED'" in call.args[0]
        )
    with pytest.raises(RuntimeError, match="missing page"):
        customers.refresh()
    assert previous == path.read_bytes()
    with pytest.raises(customers.CustomerListHold, match="count"):
        customers.refresh()
    assert previous == path.read_bytes()


@pytest.mark.parametrize(
    "stamp, domains",
    [
        (NOW - timedelta(hours=36, seconds=1), {"a.edu": "account"}),
        (NOW + timedelta(seconds=1), {"a.edu": "account"}),
        (NOW.replace(tzinfo=None), {"a.edu": "account"}),
        (NOW, {}),
        (NOW, {"invalid_domain": "account"}),
    ],
)
def test_incomplete_or_stale_snapshot_holds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stamp: datetime,
    domains: dict[str, str],
) -> None:
    """Missing or unusable evidence never clears a prospect."""
    path = tmp_path / "domains.json"
    monkeypatch.setenv("GRANT_SCHOOL_CUSTOMER_DOMAINS_PATH", str(path))
    with pytest.raises(customers.CustomerListHold):
        customers.load_domains(NOW)
    path.write_text(json.dumps(dict(refreshed_at=stamp.isoformat(), domains=domains)))
    with pytest.raises(customers.CustomerListHold):
        customers.load_domains(NOW)


def test_refresh_after_approval_blocks_recipient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A newly listed staff domain blocks its subdomains without excluding the neighboring school."""
    from grant_watch import school_prospects as prospects

    path = tmp_path / "domains.json"
    monkeypatch.setenv("GRANT_SCHOOL_CUSTOMER_DOMAINS_PATH", str(path))
    school = prospects.School("Example district", "CA", "district.edu", 1)
    stamp = datetime.now(timezone.utc).isoformat()
    path.write_text(json.dumps(dict(refreshed_at=stamp, domains={"other.edu": "b"})))
    prospects.clear_customer_check(school, "p@office.staff.district.edu")
    path.write_text(
        json.dumps(dict(refreshed_at=stamp, domains={"staff.district.edu": "a"}))
    )
    with pytest.raises(prospects.ResearchHold, match="existing"):
        prospects.clear_customer_check(school, "p@office.staff.district.edu")
    prospects.clear_customer_check(school, "p@otherstaff.district.edu")
