"""Synthetic coverage for Beep's one-way customer and suppression export."""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from grant_watch import (
    grant_feed as feed,
    school_worker,
    school_preflight,
    school_customer_domains as customers,
)
from grant_watch.school_prospects import ResearchHold

NOW = datetime(2026, 12, 17, 22, tzinfo=timezone.utc)


def fixture(folder: Path) -> dict:
    """Build synthetic source files inside the isolated test directory."""
    records = {
        "customer_domains": {
            "source": "Salesforce Opportunity IsWon = true, record types Verkada, Cloud_Team_SLED",
            "refreshed_at": NOW.isoformat(),
            "domains": {"customer.edu": "fake"},
        },
        "unsubscribes": {"entries": {"stop@school.edu": {}}},
        "bounced_recipients": {"recipients": {"bounce@school.edu": {}}},
        "prospect_history": {"prospects": {"prior@school.edu": {}}},
        "beep_outbox": {
            "items": [
                {
                    "recipient": "queue@school.edu",
                    "cc": ["copy@school.edu"],
                    "delivered_to": "real@school.edu",
                    "delivered_cc": ["realcc@school.edu"],
                    "status": "uncertain",
                }
            ]
        },
    }
    for name, data in records.items():
        (folder / (name + ".json")).write_text(json.dumps(data))
    return feed.build(folder, NOW)


def test_pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply hashed blocks to To, CC, customer hierarchy and previous Grant opt-outs."""
    data = fixture(tmp_path)
    raw = json.dumps(data).encode()
    assert b"@" not in raw and b"customer.edu" not in raw
    target = tmp_path / "snapshot.json"
    feed.receive(target, raw, NOW)
    monkeypatch.setenv(feed.ENV, str(target))
    monkeypatch.delenv("GRANT_SCHOOL_SUPPRESSION_PATH", raising=False)
    monkeypatch.delenv("GRANT_SCHOOL_CUSTOMER_DOMAINS_PATH", raising=False)
    school_preflight.suppression_ready(NOW)
    assert customers.blocks("staff.customer.edu", customers.load_domains(NOW))
    assert not customers.blocks("othercustomer.edu", customers.load_domains(NOW))
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE school_suppressions(address TEXT)")
    db.execute("INSERT INTO school_suppressions VALUES('internal@school.edu')")
    row = db.execute("SELECT 1").fetchone()
    school_worker.suppression(db, row, ["new@school.edu"], NOW)
    for local in (
        "STOP",
        "bounce",
        "prior",
        "queue",
        "copy",
        "real",
        "realcc",
        "internal",
    ):
        with pytest.raises(ResearchHold):
            school_worker.suppression(
                db, row, ["new@school.edu", local + "@school.edu"], NOW
            )
    db.close()
    with pytest.raises(ValueError):
        feed.receive(target, raw, NOW)
    with pytest.raises(ValueError):
        feed.load(NOW + timedelta(minutes=16))
    with pytest.raises(ValueError):
        feed.receive(target, json.dumps(dict(data, bounces=[])).encode(), NOW)
    assert feed.load(NOW) == data


def test_missing_source(tmp_path: Path) -> None:
    """Partial source data must never clear a recipient."""
    with pytest.raises(FileNotFoundError):
        feed.build(tmp_path, NOW)
    bad = fixture(tmp_path)
    bad["customer_at"] = (NOW - timedelta(hours=37)).isoformat()
    with pytest.raises(ValueError):
        feed.validate(bad, NOW)


def test_refresh_mid_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """After a refresh, reject stale and future snapshots relative to the read time."""
    from unittest.mock import Mock

    target = tmp_path / "snapshot.json"
    checked = NOW + timedelta(minutes=5)
    data = dict(fixture(tmp_path), checked_at=checked.isoformat())
    feed.receive(target, json.dumps(data).encode(), checked)
    monkeypatch.setenv(feed.ENV, str(target))
    clock = Mock(wraps=datetime)
    monkeypatch.setattr(feed, "datetime", clock)
    with pytest.raises(ValueError, match="Expired feed"):
        feed.load(NOW)
    clock.now.return_value = checked + timedelta(seconds=1)
    assert feed.blocked(feed.load(), ["stop@school.edu"])
    clock.now.return_value = checked + timedelta(minutes=15, seconds=1)
    with pytest.raises(ValueError, match="Expired feed"):
        feed.load()
