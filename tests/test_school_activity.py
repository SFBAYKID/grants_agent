"""Paired activity is evidence only within the observed interval and never an API status."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
import pytest
from grant_watch import school_activity as activity, school_fleet as fleet

NOW = datetime(2026, 12, 21, 18, tzinfo=timezone.utc)
ADDRESS = next(iter(fleet.MAILBOXES))


def test_pairing() -> None:
    """Every day and both directions must be present, fresh and identity-bound."""
    days = {
        (NOW - timedelta(days=i)).date().isoformat(): [
            (NOW - timedelta(days=i)).isoformat()
        ]
        * 2
        for i in range(31)
    }
    data = dict(observed_at=NOW.isoformat(), address=ADDRESS, days=days)
    assert fleet.paired(data, ADDRESS, NOW)
    assert not fleet.paired(data, "another", NOW)
    assert not fleet.paired(data, ADDRESS, NOW + timedelta(hours=25))
    days.pop("2026-12-01")
    assert not fleet.paired(data, ADDRESS, NOW)
    assert not fleet.paired({}, ADDRESS, NOW)


@pytest.mark.parametrize("segment", ["abcdefab123456", "abcdefab12"])
def test_sent(monkeypatch: pytest.MonkeyPatch, segment: str) -> None:
    """A Grant campaign or incoming tag cannot independently qualify the mailbox."""
    fields = {
        "From": ADDRESS,
        "X-Auto-Response-Suppress": "OOF",
        "Message-ID": f"<12345678-1234-1234-1234-{segment}-123456789012@monarchconnectedhq.com>",
    }
    monkeypatch.setattr(activity.time, "sleep", lambda _: None)
    for expected in (NOW, None):
        get = Mock(
            side_effect=[
                {"messages": [{"id": "one"}]},
                {
                    "internalDate": NOW.timestamp() * 1000,
                    "labelIds": ["SENT"],
                    "payload": {
                        "headers": [dict(name=k, value=v) for k, v in fields.items()]
                    },
                },
            ]
        )
        monkeypatch.setattr(activity.gmail, "get", get)
        assert activity.sample(ADDRESS, {}, NOW.date(), True, NOW) == expected
        fields["Message-ID"] = "<grant.test@monarchconnectedhq.com>"
