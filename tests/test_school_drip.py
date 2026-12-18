"""Offline simulations of shared reservations and escalation across three roles."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from grant_watch import (
    db,
    school_drip as drip,
    school_worker as worker,
    school_sequence as seq,
    school_gmail as gmail,
)
from tests.test_school_campaign import _campaign, _step

START = datetime(2026, 12, 21, 16, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "days,limit",
    [
        (-3, 0),
        (0, 20),
        (4, 20),
        (5, 0),
        (6, 0),
        (7, 30),
        (11, 30),
        (13, 0),
        (14, 40),
        (18, 40),
        (19, 0),
        (21, 50),
        (28, 50),
        (105, 50),
    ],
)
def test_shared(tmp_path: Path, days: int, limit: int) -> None:
    """Mix three mailboxes, all waves and uncertain attempts in one shared budget."""
    conn = db.connect(tmp_path / "grant.db")
    now = (START.astimezone(drip.PACIFIC) + timedelta(days=days)).astimezone(
        timezone.utc
    )
    assert drip.capacity(now) == limit
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for i in range(3):
            conn.execute(
                """INSERT INTO school_sequences(id,mode,district,owner,sender,domain,entity,program,source_url,picks,created_at,state)
            VALUES(?,'production',?,'owner',?,'example.org','test','program','test','[]',?,'active')""",
                (str(i), str(i), str(i), now.isoformat()),
            )
        if not limit:
            assert not drip.available(conn, now)
        for i in range(limit):
            if i >= 3:
                conn.execute(
                    """INSERT INTO school_sequences(id,mode,district,owner,sender,domain,entity,program,source_url,picks,created_at,state)
                SELECT ?,mode,?,owner,sender,domain,entity,program,source_url,picks,created_at,state FROM school_sequences WHERE id=?""",
                    (str(i), str(i), str(i % 3)),
                )
            assert drip.available(conn, now)
            conn.execute(
                """INSERT INTO school_steps(token,sequence_id,wave,recipient,subject,body,channel,state,started_at)
             VALUES(?,?,?,'a','b','c','d','sending',?)""",
                (str(i), str(i), 1 + i % 3, now.isoformat()),
            )
            assert not drip.available(conn, now + timedelta(seconds=32400 // limit - 1))
            now += timedelta(seconds=32400 // limit)
        if limit:
            assert not drip.available(conn, now)
            conn.execute(
                "UPDATE school_steps SET started_at=?",
                ((now - timedelta(hours=2)).isoformat(),),
            )
            assert not drip.available(conn, now - timedelta(minutes=1))
    conn.close()


def test_auto_waves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate receipt-driven automatic sends with no fake owner clicks."""
    conn = db.connect(tmp_path / "grant.db")
    seq.enroll(conn, "playground", 0, START)
    campaign = _campaign(conn)
    seq.stage(conn, campaign, START)
    people = [
        dict(title=t, email=f"p{i}@district.example", verdict="valid", first="Pat")
        for i, t in enumerate(
            ["Technology Coordinator", "IT Director", "Superintendent"]
        )
    ]
    with conn:
        conn.execute(
            "UPDATE school_sequences SET mode='production',contacts=?",
            (json.dumps(people),),
        )
        conn.execute(
            "UPDATE school_steps SET state='done',approved_by=?", (campaign["owner"],)
        )
    campaign = _campaign(conn)
    monkeypatch.setenv("GRANT_SCHOOL_AUTOMATIC", "1")
    monkeypatch.setenv("GRANT_SCHOOL_SEND_ENABLED", "1")
    monkeypatch.setenv("GRANT_SCHOOL_POSTAL_ADDRESS", "Example")
    monkeypatch.delenv("OUTREACH_TEST_EMAIL", raising=False)
    monkeypatch.setattr(
        seq,
        "fleet",
        Mock(
            return_value=[
                {"email": campaign["sender"], "owner_slack": campaign["owner"]}
            ]
        ),
    )
    monkeypatch.setattr(seq, "current_school", Mock())
    monkeypatch.setattr(worker.prospects, "clear_customer_check", Mock())
    monkeypatch.setattr(worker, "suppression", Mock())
    monkeypatch.setattr(worker.neverbounce, "cached", Mock(return_value="valid"))
    monkeypatch.setattr(worker, "check_inbox", Mock(return_value=""))
    monkeypatch.setattr(gmail, "headers_for", Mock())
    send = Mock(return_value=("message", "thread"))
    monkeypatch.setattr(gmail, "deliver", send)
    for i, days in enumerate((0, 1, 3)):
        now = (START.astimezone(drip.PACIFIC) + timedelta(days=days)).astimezone(
            timezone.utc
        )
        monkeypatch.setattr(worker, "clock", lambda: now)
        seq.stage(conn, campaign, now)
        step = _step(conn)
        assert step["recipient"] == people[i]["email"]
        worker.execute_step(conn, campaign, step, now)
        assert send.call_count == i + 1
        assert send.call_args.args[-1] == tuple(p["email"] for p in people[:i])
        assert _step(conn)["approved_by"] is None
        with conn:
            conn.execute(
                "UPDATE school_steps SET sent_at=? WHERE wave=?",
                (now.isoformat(), i + 1),
            )
    assert _campaign(conn)["state"] == "monitoring"
    conn.close()


def test_protect_pilot() -> None:
    """Do not enroll a duplicate from an alternative school address."""
    assert drip.pilot_domain("another@sub.paasda.org")
    assert not drip.pilot_domain("examplepaasda.org")


@pytest.mark.parametrize(
    "hour,minute,limit", [(14, 59, 0), (15, 0, 50), (23, 59, 50), (0, 0, 0)]
)
def test_summer_pacific_boundary(hour: int, minute: int, limit: int) -> None:
    """Continue at 50 at the daylight saving boundary hours in July."""
    assert (
        drip.capacity(datetime(2027, 7, 7, hour, minute, tzinfo=timezone.utc)) == limit
    )


def test_provider_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check authorization and capacity before paid enrichment without consuming credits."""
    from tests.test_school_campaign import _verify_env
    from grant_watch.enrich import neverbounce
    from grant_watch import school_preflight

    _verify_env(tmp_path, monkeypatch)
    neverbounce.ready(2)
    with pytest.raises(neverbounce.VerificationHold):
        neverbounce.ready(3)
    monkeypatch.delenv(neverbounce.KEY)
    monkeypatch.delenv("GRANT_SCHOOL_SUPPRESSION_PATH", raising=False)
    held = school_preflight.holds(START)
    assert "NeverBounce" in held and "shared-history" in held


@pytest.mark.parametrize("days,limit", [(0, 20), (7, 30), (14, 40), (21, 50)])
def test_five_minute_ticks(tmp_path: Path, days: int, limit: int) -> None:
    """Allow each shared slot on real worker ticks, including small delivery jitter."""
    conn = db.connect(tmp_path / "ticks.db")
    sent = []
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for tick in range(109):
            now = START + timedelta(
                days=days, minutes=5 * tick, seconds=(tick * 11) % 40
            )
            if not drip.available(conn, now):
                continue
            key = str(tick)
            conn.execute(
                """INSERT INTO school_sequences(id,mode,district,owner,sender,domain,entity,program,source_url,picks,created_at,state)
                VALUES(?,'production',?,'owner',?,'example.org','test','program','test','[]',?,'active')""",
                (key, key, str(tick % 3), now.isoformat()),
            )
            conn.execute(
                """INSERT INTO school_steps(token,sequence_id,wave,recipient,subject,body,channel,state,started_at)
                VALUES(?,?,1,'a','b','c','d','sending',?)""",
                (key, key, now.isoformat()),
            )
            sent.append(now)
            assert not drip.available(conn, now)
    assert len(sent) == limit
    assert all(
        (b - a).total_seconds() >= 32400 // limit - 300 for a, b in zip(sent, sent[1:])
    )
    conn.close()
