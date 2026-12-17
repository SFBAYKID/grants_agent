"""Behavioral checks for native school outreach, paid reservations and mailbox isolation."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
from slack_sdk import WebClient

from grant_watch import (
    db,
    school_fleet,
    school_gmail,
    school_outreach,
    school_prospects,
    school_sequence as seq,
    school_worker as worker,
)
from grant_watch.enrich import neverbounce, salesforce
from grant_watch.paid_provider_authority import initialize_authority_file
from tests.test_rich_preparation import _eligible_conn

NOW = datetime(2026, 11, 24, 17, tzinfo=timezone.utc)


def _step(conn: sqlite3.Connection) -> sqlite3.Row:
    """Return the most recently staged approval."""
    return conn.execute(
        "SELECT * FROM school_steps ORDER BY wave DESC LIMIT 1"
    ).fetchone()


def _campaign(conn: sqlite3.Connection) -> sqlite3.Row:
    """Reload durable campaign state after transitions."""
    return conn.execute("SELECT * FROM school_sequences").fetchone()


def _client() -> WebClient:
    """Provide a fake Slack endpoint with distinct message timestamps."""
    client = Mock(spec=WebClient)
    client.chat_postMessage.side_effect = [
        {"channel": school_outreach.PLAYGROUND, "ts": f"123.{i}"} for i in range(5)
    ]
    return client


def _approve(conn: sqlite3.Connection, step: sqlite3.Row) -> str:
    """Perform exactly the production approval check using the fixture's owner."""
    return seq.action(
        conn,
        step["token"],
        seq.WORKSPACE,
        step["channel"],
        step["posted_ts"],
        "U01DPJVURHU",
        False,
    )


def test_playground_complete_and_duplicate_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run three approved waves and prove alternate-contact and delayed-receipt ordering."""
    monkeypatch.setenv("GRANT_SCHOOL_EMAIL_MODE", "playground")
    monkeypatch.setattr(
        school_gmail,
        "deliver",
        Mock(side_effect=AssertionError("live Gmail in rehearsal")),
    )
    conn = db.connect(tmp_path / "g.db")
    client = _client()
    assert seq.enroll(conn, "playground", 0, NOW)
    assert not seq.enroll(conn, "playground", 0, NOW)
    for wave, at in enumerate(
        [NOW, NOW + timedelta(days=2), NOW + timedelta(days=3), NOW + timedelta(days=7)]
    ):
        worker.process(conn, client, _campaign(conn), at)
        step = _step(conn)
        assert step["wave"] == wave and step["state"] == "review"
        assert seq.action(
            conn,
            step["token"],
            seq.WORKSPACE,
            step["channel"],
            "wrong-ts",
            "U01DPJVURHU",
            False,
        ).startswith("This action")
        assert seq.action(
            conn,
            step["token"],
            seq.WORKSPACE,
            step["channel"],
            step["posted_ts"],
            "U01DFJWQQJ3",
            False,
        ).startswith("This action")
        with pytest.raises(school_prospects.ResearchHold):
            seq.action(
                conn,
                step["token"],
                seq.WORKSPACE,
                school_outreach.PRODUCTION,
                step["posted_ts"],
                "U01DPJVURHU",
                False,
            )
        assert _approve(conn, step).startswith("Approved")
        assert _approve(conn, step).startswith("This action")
        worker.process(conn, client, _campaign(conn), at)
        if wave == 1:
            worker.process(conn, client, _campaign(conn), at)
            assert _step(conn)["wave"] == 1
        if wave:
            assert _step(conn)["message_id"].startswith("simulated-")
    assert _campaign(conn)["state"] == "monitoring"
    assert [
        r[0]
        for r in conn.execute(
            "SELECT recipient FROM school_steps WHERE wave>0 ORDER BY wave"
        )
    ] == ["debra@district.example", "debra@district.example", "sam@district.example"]


def test_customer_and_award_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop customer domains before any ZoomInfo call, including won customers with a CRM alias."""
    conn = _eligible_conn(tmp_path / "grants.db")
    conn.execute("UPDATE funding_events SET occurred_on='2026-11-12'")
    conn.execute("UPDATE leads SET last_confirmed_at=?", (NOW.isoformat(),))
    school = school_prospects.school_for(conn, 1, NOW.date())
    from grant_watch import school_customer_domains

    snapshot = tmp_path / "customer-domains.json"
    monkeypatch.setenv("GRANT_SCHOOL_CUSTOMER_DOMAINS_PATH", str(snapshot))
    snapshot.write_text(
        json.dumps(
            {
                "domains": {school.domain: "customer"},
                "refreshed_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    )
    query = Mock(
        side_effect=AssertionError("Salesforce called during local domain screening")
    )
    monkeypatch.setattr(salesforce, "lookup", query)
    monkeypatch.setattr(salesforce, "readonly_soql", query)
    search = Mock(return_value=[])
    monkeypatch.setattr(school_prospects.zoominfo, "search_contacts", search)
    with pytest.raises(school_prospects.ResearchHold, match="existing"):
        school_prospects.candidates(school)
    search.assert_not_called()
    snapshot.write_text(
        json.dumps(
            {
                "domains": {"staff." + school.domain: "customer"},
                "refreshed_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    )
    assert school_prospects.candidates(school) == []
    assert search.called
    with pytest.raises(school_prospects.ResearchHold, match="existing"):
        school_prospects.clear_customer_check(school, "person@staff." + school.domain)
    assert not school_customer_domains.blocks(
        "district.example.edu", {"other.example.edu"}
    )
    query.assert_not_called()
    conn.execute("UPDATE funding_events SET suppressed=1")
    with pytest.raises(school_prospects.ResearchHold):
        school_prospects.school_for(conn, 1, NOW.date())


def test_malformed_salesforce_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A truncated Salesforce envelope cannot clear an account or contact domain."""
    monkeypatch.setattr(salesforce, "_auth", lambda: ("token", "https://test.example"))
    monkeypatch.setattr(salesforce, "_readonly_get", Mock(return_value={"records": []}))
    with pytest.raises(RuntimeError, match="incomplete"):
        salesforce.readonly_soql("SELECT Id FROM Contact")


def _verify_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Install synthetic host capability and initialize one private verification ledger."""
    cap = tmp_path / "cap.json"
    initialize_authority_file(cap, {"neverbounce": "test-account"})
    monkeypatch.setenv("GRANT_PAID_PROVIDER_AUTHORITY_FILE", str(cap))
    monkeypatch.setenv("GRANT_PAID_PROVIDER_MODE", "authority")
    monkeypatch.setenv("GRANT_NEVERBOUNCE_LEDGER_PATH", str(tmp_path / "ledger.sqlite"))
    monkeypatch.setenv("GRANT_NEVERBOUNCE_API_KEY", "fixture")
    monkeypatch.setenv("GRANT_NEVERBOUNCE_MONTHLY_CREDITS", "2")
    neverbounce.initialize()


def test_verification_receipt_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only one HTTP call per fresh verdict; uncertain spends remain held after restart."""
    _verify_env(tmp_path, monkeypatch)
    reply = Mock(status_code=200)
    reply.json.return_value = {"status": "success", "result": "valid"}
    get = Mock(side_effect=[reply, requests.Timeout()])
    monkeypatch.setattr(neverbounce.requests, "get", get)
    assert neverbounce.verify("Person@district.example") == "valid"
    assert neverbounce.verify("person@district.example") == "valid"
    assert neverbounce.cached("person@district.example") == "valid"
    with pytest.raises(neverbounce.VerificationHold, match="receipt"):
        neverbounce.verify("other@district.example")
    with pytest.raises(neverbounce.VerificationHold, match="prior"):
        neverbounce.verify("other@district.example")
    with pytest.raises(neverbounce.VerificationHold, match="ceiling"):
        neverbounce.verify("another@district.example")
    assert get.call_count == 2
    assert get.call_args_list[0].kwargs["params"]["email"] == "person@district.example"


def test_thirty_full_days_and_mailbox_binding(tmp_path: Path) -> None:
    """A new mailbox cannot inherit its peer's warm-up or the primary business domain."""
    boxes = [
        {
            "email": f"{name}@monarchconnectedhq.com",
            "owner_slack": owner,
            "smartlead_mailbox_id": provider,
            "warmup_active": True,
            "aligned_seed_passed": True,
            "continuous_warmup_started_at": (NOW - timedelta(days=30)).isoformat(),
            "checked_at": NOW.isoformat(),
        }
        for name, owner, provider in [
            ("kerry", "U01E908206M", "26890875"),
            ("anthony", "U01DFJWQQJ3", "26890834"),
            ("brett", "U08C1NBH875", "26890860"),
        ]
    ]
    data = {"domain": "monarchconnectedhq.com", "mailboxes": boxes}
    path = tmp_path / "fleet.json"
    path.write_text(json.dumps(data))
    assert school_fleet.check(path, NOW) == []
    boxes[1]["continuous_warmup_started_at"] = (
        NOW - timedelta(days=30) + timedelta(seconds=1)
    ).isoformat()
    assert len(school_fleet.evaluate(data, NOW)) == 1
    boxes[1]["continuous_warmup_started_at"] = None
    assert len(school_fleet.evaluate(data, NOW)) == 1
    for key in ("owner_slack", "smartlead_mailbox_id"):
        boxes[0][key], boxes[1][key] = boxes[1][key], boxes[0][key]
        with pytest.raises(ValueError, match="assigned fleet"):
            school_fleet.evaluate(data, NOW)
        boxes[0][key], boxes[1][key] = boxes[1][key], boxes[0][key]
    for domain in ("monarchconnected.com", "monarchconnectedus.com", "other.com"):
        data["domain"] = domain
        with pytest.raises(ValueError, match="sending domain"):
            school_fleet.evaluate(data, NOW)


def test_unassigned_mailbox_cannot_start_oauth() -> None:
    """A direct OAuth call for Beep's mailbox fails before accessing credentials."""
    with pytest.raises(school_prospects.ResearchHold, match="outside Grant"):
        school_gmail.authorize("kerry@monarchconnectedus.com")


def test_wrong_oauth_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject an apparently valid token that belongs to someone else's mailbox."""
    monkeypatch.setenv("GRANT_GMAIL_TOKEN_DIR", str(tmp_path))
    address = "kerry@monarchconnectedhq.com"
    path = school_gmail.token_path(address)
    path.touch(mode=0o600)
    monkeypatch.setattr(school_gmail.Credentials, "from_authorized_user_file", Mock())
    monkeypatch.setattr(
        school_gmail, "get", Mock(return_value={"emailAddress": "other@example.org"})
    )
    with pytest.raises(school_prospects.ResearchHold, match="different mailbox"):
        school_gmail.headers_for(address)


def test_paid_research_retries_only_before_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed read is retryable. Missing evidence after a paid claim needs review."""
    conn = db.connect(tmp_path / "grant.db")
    seq.enroll(conn, "playground", 0, NOW)
    sequence = _campaign(conn)
    seq.stage(conn, sequence, NOW)
    with conn:
        conn.execute("UPDATE school_sequences SET mode='production'")
        conn.execute(
            "UPDATE school_steps SET state='approved',approved_by=?",
            (sequence["owner"],),
        )
    check = Mock(
        side_effect=[school_prospects.ResearchHold("Snapshot unavailable"), Mock()]
    )
    purchase = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(seq, "reviewed_school", check)
    monkeypatch.setattr(seq, "hydrate", purchase)
    client = _client()
    with pytest.raises(school_prospects.ResearchHold, match="Snapshot"):
        worker.process(conn, client, _campaign(conn), NOW)
    assert _step(conn)["state"] == "approved"
    purchase.assert_not_called()
    with pytest.raises(TimeoutError):
        worker.process(conn, client, _campaign(conn), NOW)
    with pytest.raises(school_prospects.ResearchHold, match="receipt"):
        worker.process(conn, client, _campaign(conn), NOW)
    purchase.assert_called_once()


def test_followup_history_requires_own_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A district's own confirmed send permits follow-up. Other touches and opt-outs block it."""
    conn = db.connect(tmp_path / "grant.db")
    seq.enroll(conn, "playground", 0, NOW)
    campaign = _campaign(conn)
    email = "debra@district.example"
    with conn:
        conn.execute(
            """INSERT INTO school_steps(token,sequence_id,wave,recipient,subject,body,channel,state,message_id)
            VALUES ('token',?,1,?,'subject','body','channel','done','receipt')""",
            (campaign["id"], email),
        )
    path = tmp_path / "feed.json"
    monkeypatch.setenv("GRANT_SCHOOL_SUPPRESSION_PATH", str(path))
    own = dict(
        address=email,
        sender=campaign["sender"],
        sequence_id=campaign["id"],
        message_id="receipt",
    )
    feed = dict(
        checked_at=NOW.isoformat(),
        complete=True,
        contacted=[own],
        bounces=[],
        unsubscribes=[],
    )
    path.write_text(json.dumps(feed))
    worker.suppression(conn, campaign, [email], NOW)
    for entry in [email, dict(own, message_id="different"), dict(own, sender="other")]:
        path.write_text(json.dumps(dict(feed, contacted=[own, entry])))
        with pytest.raises(school_prospects.ResearchHold, match="suppressed"):
            worker.suppression(conn, campaign, [email], NOW)
    path.write_text(json.dumps(dict(feed, unsubscribes=[email])))
    with pytest.raises(school_prospects.ResearchHold, match="suppressed"):
        worker.suppression(conn, campaign, [email], NOW)


def test_late_opt_out_and_bounce_persist_after_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Record both later suppressions without reopening the stopped district or posting again."""
    conn = db.connect(tmp_path / "grant.db")
    seq.enroll(conn, "playground", 0, NOW)
    contacts = [{"email": "a@district.example"}, {"email": "b@district.example"}]
    with conn:
        conn.execute(
            "UPDATE school_sequences SET mode='production',state='stopped',contacts=?",
            (json.dumps(contacts),),
        )
    monkeypatch.setattr(
        seq, "fleet", Mock(return_value=[{"email": "grant@example.invalid"}])
    )
    monkeypatch.setattr(
        school_gmail,
        "inbound_signals",
        Mock(
            return_value=[
                school_gmail.Signal("District reply"),
                school_gmail.Signal("Opt-out", contacts[0]["email"]),
                school_gmail.Signal("Hard bounce", contacts[1]["email"]),
            ]
        ),
    )
    client = _client()
    worker.process(conn, client, _campaign(conn), NOW)
    assert _campaign(conn)["state"] == "stopped"
    assert _campaign(conn)["inbox_checked_at"]
    assert {
        row[0] for row in conn.execute("SELECT address FROM school_suppressions")
    } == {c["email"] for c in contacts}
    client.chat_postMessage.assert_not_called()


def test_native_test_override_blocks_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legacy internal test recipient must never allow a real school delivery."""
    conn = db.connect(tmp_path / "grant.db")
    seq.enroll(conn, "playground", 0, NOW)
    campaign = _campaign(conn)
    seq.stage(conn, campaign, NOW)
    with conn:
        conn.execute("UPDATE school_sequences SET mode='production'")
        conn.execute(
            "UPDATE school_steps SET wave=1,state='approved',approved_by=?",
            (campaign["owner"],),
        )
    monkeypatch.setenv("OUTREACH_TEST_EMAIL", "seed@example.invalid")
    deliver = Mock()
    monkeypatch.setattr(school_gmail, "deliver", deliver)
    with pytest.raises(school_prospects.ResearchHold, match="test recipient"):
        worker.execute_step(conn, _campaign(conn), _step(conn), NOW)
    deliver.assert_not_called()


def test_worker_entrypoints_keep_preview_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preview is read-only and an executed playground pass posts exactly one fixture approval."""
    path = tmp_path / "grant.db"
    db.connect(path).close()
    client = _client()
    client.auth_test.return_value = {"team_id": seq.WORKSPACE}
    factory = Mock(return_value=client)
    monkeypatch.setattr(worker, "WebClient", factory)
    monkeypatch.setenv("SLACK_CHANNEL_ID", school_outreach.PLAYGROUND)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "fixture")
    monkeypatch.setenv("GRANT_SCHOOL_EMAIL_MODE", "playground")
    assert worker.main(["--dry-run", "--db", str(path)]) == 0
    factory.assert_not_called()
    conn = db.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM school_sequences").fetchone()[0] == 0
    assert worker.main(["--execute", "--limit", "1", "--db", str(path)]) == 0
    assert _step(conn)["state"] == "review"
    client.chat_postMessage.assert_called_once()


def test_send_timeout_and_concurrent_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hold an uncertain Gmail attempt through a stop and a worker retry."""
    NOW = datetime(2026, 12, 21, 17, tzinfo=timezone.utc)
    monkeypatch.setattr(worker, "clock", lambda: NOW)
    conn = db.connect(tmp_path / "grant.db")
    seq.enroll(conn, "playground", 0, NOW)
    campaign = _campaign(conn)
    seq.stage(conn, campaign, NOW)
    email = "person@district.example"
    with conn:
        conn.execute(
            "UPDATE school_sequences SET mode='production', contacts=?",
            (json.dumps([{"email": email}]),),
        )
        conn.execute(
            """UPDATE school_steps SET wave=1,state='approved',approved_by=?,approved_at=?,channel=?,posted_ts='123.4',recipient=?""",
            (campaign["owner"], NOW.isoformat(), school_outreach.PRODUCTION, email),
        )
    campaign, step = _campaign(conn), _step(conn)
    monkeypatch.setenv("GRANT_SCHOOL_EMAIL_MODE", "production")
    monkeypatch.setenv("GRANT_SCHOOL_SEND_ENABLED", "1")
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
    monkeypatch.setattr(school_prospects, "clear_customer_check", Mock())
    monkeypatch.setattr(worker, "suppression", Mock())
    monkeypatch.setattr(neverbounce, "cached", Mock(return_value="valid"))
    monkeypatch.setattr(worker, "check_inbox", Mock(return_value=""))
    monkeypatch.setattr(school_gmail, "headers_for", Mock())

    def stop_then_timeout(*args: object) -> None:
        """Stop from another database connection after the Gmail attempt was reserved."""
        other = db.connect(tmp_path / "grant.db")
        try:
            answer = seq.action(
                other,
                step["token"],
                seq.WORKSPACE,
                step["channel"],
                step["posted_ts"],
                campaign["owner"],
                True,
            )
            assert "may still arrive" in answer
        finally:
            other.close()
        raise requests.Timeout()

    send = Mock(side_effect=stop_then_timeout)
    monkeypatch.setattr(school_gmail, "deliver", send)
    with pytest.raises(requests.Timeout):
        worker.execute_step(conn, campaign, step, NOW)
    assert _step(conn)["state"] == "sending" and _step(conn)["message_id"] is None
    worker.process(conn, _client(), _campaign(conn), NOW)
    send.assert_called_once()


@pytest.mark.parametrize(
    "instant,allowed",
    [
        ("2026-12-17T15:59:00+00:00", False),
        ("2026-12-17T16:00:00+00:00", True),
        ("2026-12-17T22:00:00+00:00", True),
        ("2026-12-18T00:59:59+00:00", True),
        ("2026-12-18T01:00:00+00:00", False),
        ("2026-12-19T17:00:00+00:00", False),
        ("2026-07-10T00:00:00+00:00", False),
    ],
)
def test_pacific_send_window(instant: str, allowed: bool) -> None:
    """Check Pacific weekdays and the afternoon cutoff in winter and summer."""
    assert worker.in_sending_window(datetime.fromisoformat(instant)) is allowed
