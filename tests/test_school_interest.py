"""Offline mailbox, suppression, ownership, receipt and Slack rendering checks."""

import base64
import json
import sqlite3
from dataclasses import replace
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock

import pytest

from grant_watch import (
    db,
    roster,
    school_fleet,
    school_gmail as gmail,
    school_notifications as alerts,
    school_worker as worker,
)
from grant_watch.school_inbox import classify, Signal
from tests.test_school_campaign import NOW, seq, _campaign, _client

PERSON = "principal@district.example"
BOXES = [
    {"email": mail, "owner_slack": roster.slack_for_email(owner)}
    for mail, (owner, _) in school_fleet.MAILBOXES.items()
]


def _mail(text: str, person: str = PERSON, html: bool = False) -> bytes:
    """Construct fictional replies with no provider connection."""
    msg = EmailMessage()
    msg["From"] = person
    msg.set_content(text, subtype="html" if html else "plain")
    return msg.as_bytes()


@pytest.mark.parametrize(
    "body,expected",
    [
        ("We’re interested in talking about cameras.", "Wants to talk about cameras."),
        (
            "Can you send a quote for access control?",
            "Asked about pricing for access control.",
        ),
        (
            "Please send more information.\nOn Monday Grant wrote:\n> unsubscribe",
            "Requested more information.",
        ),
        (
            "Yes, we are planning this work. Could we discuss timing next week?",
            "Wants to talk.",
        ),
        ("Thanks!", ""),
        ("Please remove me. I'm interested in cameras.", ""),
        ("Out of office. Please call me next week.", ""),
        ("Maybe later.", ""),
        ("I'm not interested in cameras.", ""),
        ("We have no budget. Can we talk?", ""),
        ("Thanks\n> Can we schedule a call?", ""),
        ("Thanks\n-- \nCall me today", ""),
    ],
)
def test_authored_interest_only(body: str, expected: str) -> None:
    """Negative and automated words outrank positive patterns."""
    signal = classify(_mail(body), "district.example", [PERSON], linked_thread=True)
    assert signal and signal.summary == expected


def test_html_and_unrelated() -> None:
    """Quoted evidence and unrelated domain traffic cannot create an alert."""
    text = "<div>Thanks</div><blockquote>Please send pricing.</blockquote>"
    sig = classify(
        _mail(text, html=True), "district.example", [PERSON], linked_thread=True
    )
    assert sig and not sig.summary
    sig = classify(
        _mail("Please send pricing.", "another@district.example"),
        "district.example",
        [PERSON],
        linked_thread=False,
    )
    assert sig and not sig.summary


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    """Use a temporary production-shaped sequence without enabling delivery."""
    conn = db.connect(tmp_path / "test.db")
    seq.enroll(conn, "playground", 0, NOW)
    with conn:
        conn.execute(
            "UPDATE school_sequences SET mode='production',entity='Test <@here>',sender=?,domain='district.example',contacts=?,state='active'",
            (BOXES[0]["email"], json.dumps([{"email": PERSON}])),
        )
        conn.execute(
            """INSERT INTO school_steps(token,sequence_id,wave,recipient,subject,body,channel,state,thread_id)
            SELECT 'a',id,1,?,'a','b','C','done','abc' FROM school_sequences""",
            (PERSON,),
        )
    monkeypatch.setattr(seq, "fleet", Mock(return_value=BOXES))
    return conn


@pytest.mark.parametrize(
    "reply",
    [
        "Please take me off your list.",
        "We're not interested.",
        "No thanks.",
        "Unsubscribe",
        "Stop emailing me.",
    ],
)
def test_quiet_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    """A decline suppresses the address durably and stops the campaign without Slack."""
    conn = _setup(tmp_path, monkeypatch)
    client = _client()
    signal = classify(_mail(reply), "district.example", [PERSON], linked_thread=True)
    monkeypatch.setattr(gmail, "inbound_signals", Mock(return_value=[signal]))
    worker.process(conn, client, _campaign(conn), NOW)
    assert _campaign(conn)["state"] == "stopped"
    assert (
        conn.execute("SELECT address FROM school_suppressions").fetchone()[0] == PERSON
    )
    client.chat_postMessage.assert_not_called()


def test_later_interest_once_in_actual_mailbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OOO first, then interest in a different inbox, then Gmail replays the message."""
    conn = _setup(tmp_path, monkeypatch)
    client = _client()
    signal = classify(
        _mail("Could we talk about cameras? <@evil>"),
        "district.example",
        [PERSON],
        linked_thread=False,
    )
    assert signal
    positive = replace(signal, mailbox=BOXES[1]["email"], message_id="m", thread="xyz")
    auto = Signal("OOO")
    monkeypatch.setattr(
        gmail,
        "inbound_signals",
        Mock(side_effect=[[auto], [auto, positive], [positive]]),
    )
    for _ in range(3):
        worker.process(conn, client, _campaign(conn), NOW)
        assert _campaign(conn)["state"] == "stopped"
    client.chat_postMessage.assert_called_once()
    kwargs = client.chat_postMessage.call_args.kwargs
    assert kwargs["channel"] == seq.channel("production")
    assert f"<@{BOXES[1]['owner_slack']}>" in kwargs["text"]
    assert f"authuser={BOXES[1]['email']}#all/xyz" in kwargs["text"]
    assert "Wants to talk about cameras." in kwargs["text"]
    assert "<@evil>" not in kwargs["text"] and "<@here>" not in kwargs["text"]
    assert not kwargs["unfurl_links"]


def test_private_intro_once(tmp_path: Path) -> None:
    """Private first-use links contain no passwords and are not resent on restart."""
    conn = db.connect(tmp_path / "test.db")
    client = _client()
    alerts.introduce(conn, client, BOXES)
    conn.close()
    alerts.introduce(db.connect(tmp_path / "test.db"), client, BOXES)
    assert client.chat_postMessage.call_count == 3
    for box, call in zip(BOXES, client.chat_postMessage.call_args_list):
        assert call.kwargs["channel"] == box["owner_slack"]
        assert f"authuser={box['email']}#inbox" in call.kwargs["text"]
        assert "password" not in call.kwargs["text"]


def test_unknown_slack_receipt(tmp_path: Path) -> None:
    """No blind retry after a Slack timeout."""
    conn = db.connect(tmp_path / "test.db")
    client = _client()
    client.chat_postMessage.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        alerts.introduce(conn, client, BOXES[:1])
    alerts.introduce(conn, client, BOXES[:1])
    client.chat_postMessage.assert_called_once()


def test_combined_gmail_search_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """A linked outside sender is checked once and spam is silent."""
    mailbox = BOXES[0]["email"]
    monkeypatch.setattr(gmail, "headers_for", Mock(return_value={}))
    raw = base64.urlsafe_b64encode(
        _mail("Please send pricing.", "another@outside.example")
    ).decode()
    get = Mock(
        side_effect=[
            {"messages": [{"id": "1"}]},
            {"raw": raw, "threadId": "abc", "labelIds": []},
            {
                "messages": [
                    {"id": "1", "internalDate": "10000"},
                    {"id": "2", "internalDate": "10000"},
                ]
            },
            {"raw": raw, "threadId": "abc", "labelIds": ["SPAM"]},
        ]
    )
    monkeypatch.setattr(gmail, "get", get)
    signals = gmail.inbound_signals(
        [mailbox], [PERSON], "district.example", {"abc"}, 10, mailbox
    )
    assert [s.summary for s in signals] == ["Asked about pricing.", ""]
    assert get.call_count == 4


def test_negative_overrides_pending_interest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A newer decline cancels even a positive queued immediately before a send."""
    conn = _setup(tmp_path, monkeypatch)
    client = _client()
    interest = Signal(
        "Interested",
        summary="Wants to talk.",
        mailbox=BOXES[0]["email"],
        thread="abc",
        message_id="1",
        author=PERSON,
    )
    monkeypatch.setattr(
        gmail,
        "inbound_signals",
        Mock(side_effect=[[interest], [Signal("Declined", PERSON)]]),
    )
    worker.check_inbox(conn, _campaign(conn), BOXES)
    assert (
        conn.execute("SELECT state FROM school_notifications").fetchone()[0]
        == "pending"
    )
    worker.process(conn, client, _campaign(conn), NOW)
    assert (
        conn.execute("SELECT state FROM school_notifications").fetchone()[0]
        == "cancelled"
    )
    client.chat_postMessage.assert_not_called()


def test_plain_bounce_and_automatic_header() -> None:
    """A human-looking vacation response and delivery status cannot signal interest."""
    for header in (b"Auto-Submitted: auto-replied", b"Subject: Out of Office"):
        signal = classify(
            header + b"\n" + _mail("Please send a quote."),
            "district.example",
            [PERSON],
            linked_thread=True,
        )
        assert signal and not signal.summary
    raw = (
        b"From: mailer-daemon@example.org\nContent-Type: multipart/report; boundary=x; report-type=delivery-status\n\n"
        b"--x\nContent-Type: message/delivery-status\n\nReporting-MTA: dns; example.org\n\n"
        b"Final-Recipient: rfc822; principal@district.example\nAction: failed\nStatus: 5.1.1\n\n--x--\n"
    )
    signal = classify(raw, "district.example", [PERSON], linked_thread=True)
    assert signal and signal.suppress == PERSON and not signal.summary
