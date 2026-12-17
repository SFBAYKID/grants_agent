"""Human-shaped Slack event-envelope tests through Grant's registered Bolt handlers."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from grant_watch import db
from grant_watch.slack import grant


class FakeSlackClient:
    """In-memory Slack surface that preserves thread messages and edits."""

    def __init__(self) -> None:
        """Initialize the bot identity, message store, and deterministic timestamps."""
        self.messages: list[dict[str, Any]] = []
        self.next_ts = 100

    def auth_test(self) -> dict[str, str]:
        """Return the Grant bot identity expected during handler registration."""
        return {"user_id": "UGRANT"}

    def chat_postMessage(self, **kwargs: object) -> dict[str, str]:
        """Store one bot message in the requested channel/thread."""
        self.next_ts += 1
        ts = str(self.next_ts)
        self.messages.append(
            {
                "ts": ts,
                "thread_ts": str(kwargs.get("thread_ts") or ""),
                "channel": str(kwargs.get("channel") or ""),
                "text": str(kwargs.get("text") or ""),
                "bot_id": "BGRANT",
            }
        )
        return {"ts": ts}

    def chat_update(self, **kwargs: object) -> dict[str, bool]:
        """Replace the matching spinner with its final Grant response."""
        ts = str(kwargs.get("ts") or "")
        for message in self.messages:
            if message["ts"] == ts:
                message["text"] = str(kwargs.get("text") or "")
                return {"ok": True}
        raise AssertionError(f"unknown Slack timestamp {ts}")

    def conversations_replies(self, **kwargs: object) -> dict[str, object]:
        """Return the root plus all stored messages under one thread."""
        root = str(kwargs.get("ts") or "")
        return {
            "messages": [
                message
                for message in self.messages
                if message["ts"] == root or message.get("thread_ts") == root
            ]
        }

    def files_upload_v2(self, **_kwargs: object) -> dict[str, bool]:
        """Accept an upload; these source-status scenarios create no files."""
        return {"ok": True}


class FakeBoltApp:
    """Capture Bolt decorators so tests can invoke the actual registered handlers."""

    latest: "FakeBoltApp | None" = None

    def __init__(self, token: str) -> None:
        """Create one app with a fake Slack client and handler registries."""
        assert token == "xoxb-test"
        self.client = FakeSlackClient()
        self.events: dict[str, Callable[..., None]] = {}
        self.actions: dict[str, Callable[..., None]] = {}
        self.views: dict[str, Callable[..., None]] = {}
        FakeBoltApp.latest = self

    def event(self, name: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
        """Register one event callback exactly as Slack Bolt's decorator does."""

        def register(handler: Callable[..., None]) -> Callable[..., None]:
            """Store and return the decorated callback."""
            self.events[name] = handler
            return handler

        return register

    def view(self, name: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
        """Capture a modal submission under its own callback ID."""

        def register(handler: Callable[..., None]) -> Callable[..., None]:
            """Return the registered handler as Bolt does."""
            self.views[name] = handler
            return handler

        return register

    def action(self, name: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
        """Register one interactive-action callback."""

        def register(handler: Callable[..., None]) -> Callable[..., None]:
            """Store and return the decorated callback."""
            self.actions[name] = handler
            return handler

        return register


def _register_human_message(
    client: FakeSlackClient,
    text: str,
    ts: str,
    thread_ts: str = "",
) -> None:
    """Place a human-authored message into fake Slack history before delivery."""
    client.messages.append(
        {
            "ts": ts,
            "thread_ts": thread_ts,
            "channel": "CGRANT",
            "text": text,
            "user": "UCHASE",
        }
    )


def test_human_mention_and_plain_followup_traverse_registered_handlers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A human mention creates a thread whose plain follow-up reaches Grant once."""
    connection = db.connect(tmp_path / "human-events.db")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL_ID", "CGRANT")
    monkeypatch.setattr(grant, "App", FakeBoltApp)
    monkeypatch.setattr(grant.db, "connect", lambda *_args, **_kwargs: connection)
    grant.create_app()
    app = FakeBoltApp.latest
    assert app is not None

    root_ts = "10.001"
    first_text = "<@UGRANT> show school district research coverage in California"
    _register_human_message(app.client, first_text, root_ts)
    mention_event = {
        "team": "TWORK",
        "channel": "CGRANT",
        "user": "UCHASE",
        "text": first_text,
        "ts": root_ts,
        "channel_type": "channel",
    }
    app.events["app_mention"](
        event=mention_event,
        body={"event_id": "Ev-human-1", "team_id": "TWORK"},
        say=lambda **_kwargs: None,
        client=app.client,
    )
    first_reply = app.client.messages[-1]
    assert first_reply["thread_ts"] == root_ts
    assert "School districts: 975 in total" in first_reply["text"]
    assert db.is_conversation_thread(connection, "TWORK", "CGRANT", root_ts)

    followup_ts = "10.002"
    followup_text = "What has Grant actually reviewed in New Hampshire?"
    _register_human_message(app.client, followup_text, followup_ts, root_ts)
    message_event = {
        "team": "TWORK",
        "channel": "CGRANT",
        "user": "UCHASE",
        "text": followup_text,
        "ts": followup_ts,
        "thread_ts": root_ts,
        "channel_type": "channel",
    }
    app.events["message"](
        event=message_event,
        body={"event_id": "Ev-human-2", "team_id": "TWORK"},
        say=lambda **_kwargs: None,
        client=app.client,
    )
    second_reply = app.client.messages[-1]
    assert second_reply["thread_ts"] == root_ts
    assert "Strafford County current bids" in second_reply["text"]
    assert "nh.strafford_county.bids" not in second_reply["text"]

    before_redelivery = len(app.client.messages)
    app.events["message"](
        event=message_event,
        body={"event_id": "Ev-human-2", "team_id": "TWORK"},
        say=lambda **_kwargs: None,
        client=app.client,
    )
    assert len(app.client.messages) == before_redelivery

    receipts = connection.execute(
        "SELECT event_id, state, delivery_state FROM slack_event_receipts ORDER BY event_id"
    ).fetchall()
    assert [tuple(row) for row in receipts] == [
        ("Ev-human-1", "complete", "delivered"),
        ("Ev-human-2", "complete", "delivered"),
    ]


def test_thread_broadcast_reply_still_reaches_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply sent with "also send to channel" ticked is a person talking.

    Slack stamps that reply `subtype='thread_broadcast'`, and the listener used to
    reject ANY message carrying a subtype — so the rep got silence, with no error and
    no receipt row to explain it. Cost a real reply on 2026-08-12: a rep answered
    "Yes get me a lead plz" to Grant's own follow-up and was never answered.
    `file_share` and `me_message` are dropped by the identical bug.
    """
    connection = db.connect(tmp_path / "broadcast-events.db")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL_ID", "CGRANT")
    monkeypatch.setattr(grant, "App", FakeBoltApp)
    monkeypatch.setattr(grant.db, "connect", lambda *_args, **_kwargs: connection)
    grant.create_app()
    app = FakeBoltApp.latest
    assert app is not None

    root_ts = "40.001"
    opener = "<@UGRANT> show school district research coverage in California"
    _register_human_message(app.client, opener, root_ts)
    app.events["app_mention"](
        event={
            "team": "TWORK",
            "channel": "CGRANT",
            "user": "UCHASE",
            "text": opener,
            "ts": root_ts,
            "channel_type": "channel",
        },
        body={"event_id": "Ev-bcast-1", "team_id": "TWORK"},
        say=lambda **_kwargs: None,
        client=app.client,
    )
    answered = sum(1 for message in app.client.messages if message.get("bot_id"))

    followup = "What has Grant actually reviewed in New Hampshire?"
    _register_human_message(app.client, followup, "40.002", root_ts)
    app.events["message"](
        event={
            "team": "TWORK",
            "channel": "CGRANT",
            "user": "UCHASE",
            "text": followup,
            "ts": "40.002",
            "thread_ts": root_ts,
            "channel_type": "channel",
            "subtype": "thread_broadcast",
        },
        body={"event_id": "Ev-bcast-2", "team_id": "TWORK"},
        say=lambda **_kwargs: None,
        client=app.client,
    )
    assert sum(1 for m in app.client.messages if m.get("bot_id")) > answered
    assert "Strafford County current bids" in app.client.messages[-1]["text"]

    # CONTROL: a genuine non-human subtype is still ignored, so the deny list did not
    # simply open the gate to everything.
    quiet = len(app.client.messages)
    app.events["message"](
        event={
            "team": "TWORK",
            "channel": "CGRANT",
            "user": "UCHASE",
            "text": "has joined the channel",
            "ts": "40.003",
            "thread_ts": root_ts,
            "channel_type": "channel",
            "subtype": "channel_join",
        },
        body={"event_id": "Ev-bcast-3", "team_id": "TWORK"},
        say=lambda **_kwargs: None,
        client=app.client,
    )
    assert len(app.client.messages) == quiet
    claimed = {
        row[0]
        for row in connection.execute("SELECT event_id FROM slack_event_receipts")
    }
    assert "Ev-bcast-2" in claimed and "Ev-bcast-3" not in claimed


def test_a_reply_to_grants_own_escalation_reaches_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain reply under a TOP-LEVEL follow-up must not be discarded.

    `card_escalated` and `offer_unanswered` post at top level, creating a thread root
    with no `posts` row and no conversation row — so `on_message` dropped the reply
    above `claim_slack_event`, leaving no receipt and no error. Measured live on
    2026-08-12: a rep asked "Want me to find a contact?" about a $500,000 award
    answered "Yes get me a lead plz I'll call tomorrow" and nothing happened.
    """
    connection = db.connect(tmp_path / "nudge-thread.db")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL_ID", "CGRANT")
    monkeypatch.setattr(grant, "App", FakeBoltApp)
    monkeypatch.setattr(grant.db, "connect", lambda *_args, **_kwargs: connection)
    grant.create_app()
    app = FakeBoltApp.latest
    assert app is not None

    nudge_ts = "1786560303.015219"  # the escalation Grant posted at top level
    connection.execute(
        """INSERT INTO followup_nudges
             (id,subject_kind,subject_id,audience,target_slack,anchor_ts,
              policy_version,due_at,drop_after,state,observed_json,delivery_key,
              slack_ts,reserved_at,delivered_at)
           VALUES ('n1','card_escalated','34','CGRANT','UANTHONY','1786383004.382099',
                   '1','2026-08-12T18:30:00+00:00','2026-08-24T00:00:00+00:00',
                   'delivered','{}','k1',?, '2026-08-12T18:45:00+00:00',
                   '2026-08-12T18:45:03+00:00')""",
        (nudge_ts,),
    )
    connection.commit()
    # PRECONDITION: neither existing gate can see this thread — otherwise the test
    # would pass without the fix doing anything.
    assert db.find_post_by_ts(connection, "CGRANT", nudge_ts) is None
    assert not db.is_conversation_thread(connection, "TWORK", "CGRANT", nudge_ts)

    reply = "What has Grant actually reviewed in New Hampshire?"
    _register_human_message(app.client, reply, "1786575047.320819", nudge_ts)
    app.events["message"](
        event={
            "team": "TWORK",
            "channel": "CGRANT",
            "user": "UANTHONY",
            "text": reply,
            "ts": "1786575047.320819",
            "thread_ts": nudge_ts,
            "channel_type": "channel",
        },
        body={"event_id": "Ev-nudge-reply", "team_id": "TWORK"},
        say=lambda **_kwargs: None,
        client=app.client,
    )
    answered = [m for m in app.client.messages if m.get("bot_id")]
    assert answered, "the rep answered Grant's own question and Grant said nothing"
    assert answered[-1]["thread_ts"] == nudge_ts
    receipts = {
        row[0]
        for row in connection.execute("SELECT event_id FROM slack_event_receipts")
    }
    assert "Ev-nudge-reply" in receipts
    # CONTROL: an unrelated thread Grant never opened is still ignored, so the gate was
    # widened to Grant's own threads rather than removed.
    before = len(app.client.messages)
    app.events["message"](
        event={
            "team": "TWORK",
            "channel": "CGRANT",
            "user": "UANTHONY",
            "text": "unrelated chatter between two colleagues",
            "ts": "1786575900.111111",
            "thread_ts": "1700000000.000000",
            "channel_type": "channel",
        },
        body={"event_id": "Ev-stranger", "team_id": "TWORK"},
        say=lambda **_kwargs: None,
        client=app.client,
    )
    assert len(app.client.messages) == before
    connection.close()


def test_bot_authored_mention_is_ignored_before_any_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Grant cannot trigger its own mention path or create a misleading receipt."""
    connection = db.connect(tmp_path / "bot-events.db")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL_ID", "CGRANT")
    monkeypatch.setattr(grant, "App", FakeBoltApp)
    monkeypatch.setattr(grant.db, "connect", lambda *_args, **_kwargs: connection)
    grant.create_app()
    app = FakeBoltApp.latest
    assert app is not None
    app.events["app_mention"](
        event={
            "channel": "CGRANT",
            "user": "UGRANT",
            "bot_id": "BGRANT",
            "text": "<@UGRANT> show status",
            "ts": "20.001",
        },
        body={"event_id": "Ev-bot", "team_id": "TWORK"},
        say=lambda **_kwargs: None,
        client=app.client,
    )
    assert app.client.messages == []
    count = connection.execute("SELECT COUNT(*) FROM slack_event_receipts").fetchone()[
        0
    ]
    assert count == 0


def test_thread_followup_addressing_someone_else_keeps_grant_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In an active Grant thread, a follow-up that @mentions ANY other party — another
    agent like Persequor OR a teammate — is not Grant's turn. Grant stays silent and
    claims no receipt (Chase's rule, generalized beyond the old Persequor-only check)."""
    connection = db.connect(tmp_path / "silence-gate.db")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL_ID", "CGRANT")
    monkeypatch.setattr(grant, "App", FakeBoltApp)
    monkeypatch.setattr(grant.db, "connect", lambda *_args, **_kwargs: connection)
    grant.create_app()
    app = FakeBoltApp.latest
    assert app is not None

    # Establish a registered Grant conversation thread with an opening @Grant mention.
    root_ts = "30.001"
    first_text = "<@UGRANT> show school district research coverage in California"
    _register_human_message(app.client, first_text, root_ts)
    app.events["app_mention"](
        event={
            "team": "TWORK",
            "channel": "CGRANT",
            "user": "UCHASE",
            "text": first_text,
            "ts": root_ts,
            "channel_type": "channel",
        },
        body={"event_id": "Ev-gate-1", "team_id": "TWORK"},
        say=lambda **_kwargs: None,
        client=app.client,
    )
    assert db.is_conversation_thread(connection, "TWORK", "CGRANT", root_ts)

    def _grant_posts() -> int:
        """Count messages Grant actually posted (bot-authored)."""
        return sum(1 for m in app.client.messages if m.get("bot_id"))

    posts_before = _grant_posts()
    assert posts_before >= 1  # Grant answered the opening mention

    for index, followup in enumerate(
        (
            "<@UBRETT> can you take this lead from here?",
            "<@UPERSEQUOR> please draft the intro email",
        ),
        start=2,
    ):
        event_id = f"Ev-gate-{index}"
        ts = f"30.00{index}"
        _register_human_message(app.client, followup, ts, root_ts)
        app.events["message"](
            event={
                "team": "TWORK",
                "channel": "CGRANT",
                "user": "UCHASE",
                "text": followup,
                "ts": ts,
                "thread_ts": root_ts,
                "channel_type": "channel",
            },
            body={"event_id": event_id, "team_id": "TWORK"},
            say=lambda **_kwargs: None,
            client=app.client,
        )
        assert _grant_posts() == posts_before  # Grant added nothing — it stayed out

    claimed = {
        row[0]
        for row in connection.execute("SELECT event_id FROM slack_event_receipts")
    }
    assert "Ev-gate-2" not in claimed and "Ev-gate-3" not in claimed
