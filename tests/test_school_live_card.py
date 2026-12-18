"""Check Grant's live Slack card against offline production-shaped records."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
import pytest
from grant_watch import campaign_status as card, db

NOW = datetime(2026, 12, 18, 20, tzinfo=timezone.utc)


def test_waves(tmp_path: Path) -> None:
    """Exclude mock campaigns, research receipts and stopped drafts."""
    conn = db.connect(tmp_path / "campaign.db")
    with conn:
        for i, (mode, state) in enumerate(
            [
                ("production", "active"),
                ("playground", "active"),
                ("production", "stopped"),
            ]
        ):
            conn.execute(
                """INSERT INTO school_sequences(id,mode,district,owner,sender,domain,entity,program,source_url,picks,created_at,state)
            VALUES(?,?,?,'owner','sender','site','org','program','url','[]','now',?)""",
                (str(i), mode, f"directory:{i}", state),
            )
            for wave in (0, 1):
                conn.execute(
                    """INSERT INTO school_steps(token,sequence_id,wave,recipient,subject,body,channel,state)
                   VALUES(?,?,?,'recipient','subject','body','channel','draft')""",
                    (f"{i}-{wave}", str(i), wave),
                )
    waves, replies = card.snapshot(conn, (4, 0), ("0", "1", "2"))
    text = card.render(waves, replies, ["fleet"], NOW, "x" * 30)
    assert "4 sent  |  1 queued" in text and "paused" in text
    assert "Mon Dec 21, 8am" in text and text.count("Not scheduled") == 2
    assert "recipient" not in text and "None yet" in text
    conn.execute("UPDATE school_steps SET state='sending' WHERE token='0-1'")
    assert card.snapshot(conn, (4, 0), ("0", "1", "2"))[0][0].uncertain == 1
    conn.execute(
        "UPDATE school_steps SET state='done',sent_at='2026-12-19T00:01:00+00:00',message_id='receipt' WHERE token='0-1'"
    )
    waves, replies = card.snapshot(conn, (4, 1), ("0", "1", "2"))
    assert "Fri Dec 18 · 1 sent" in card.render(waves, replies, [], NOW, "x" * 30)
    assert replies == 1
    conn.close()


def test_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One parent, no refresh duplicates, no blind retry after a lost receipt."""
    monkeypatch.setenv("SLACK_CHANNEL_ID", card.PRODUCTION)
    client = Mock()
    client.auth_test.return_value = dict(user_id=card.BOT, team_id=card.WORKSPACE)
    result = dict(channel=card.PRODUCTION, ts="1797550460.123456")
    client.chat_postMessage.return_value = client.chat_update.return_value = result
    path = tmp_path / "live.json"
    with pytest.raises(RuntimeError):
        card.publish(client, path, "initial", False)
    for text in ("initial", "initial", "changed"):
        assert card.publish(client, path, text, text == "initial") == result["ts"]
    client.chat_postMessage.assert_called_once()
    client.chat_update.assert_called_once()
    assert client.chat_update.call_args.kwargs["ts"] == result["ts"]
    other = tmp_path / "lost.json"
    client.chat_postMessage.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        card.publish(client, other, "new", True)
    with pytest.raises(RuntimeError):
        card.publish(client, other, "new", True)
    assert client.chat_postMessage.call_count == 2
    client.auth_test.return_value["user_id"] = "other"
    with pytest.raises(ValueError):
        card.publish(client, path, "again", False)


def test_sync_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Launch separate batches, leave the pilot intact and update only the changing campaign."""
    path = tmp_path / "campaign.db"
    conn = db.connect(path)
    stamp = NOW.isoformat()
    for row_id, program, created in (
        (card.PILOT_SEQUENCE, "NSGP", stamp),
        ("one", "NSGP", stamp),
        ("two", "NSGP", stamp),
        ("three", "SVPP", stamp),
        ("four", "NSGP", "2026-12-18T21:00:00+00:00"),
        ("research", "Other", stamp),
        ("demo", "Demo", stamp),
    ):
        conn.execute(
            """INSERT INTO school_sequences(id,mode,district,owner,sender,domain,entity,program,source_url,picks,created_at,state)
        VALUES(?,?,?,'owner','sender','site','org',?,'url','[]',?,'active')""",
            (
                row_id,
                "playground" if row_id == "demo" else "production",
                row_id,
                program,
                created,
            ),
        )
        conn.execute(
            """INSERT INTO school_steps(token,sequence_id,wave,recipient,subject,body,channel,state)
        VALUES(?,?,?,'person','title','body','room','draft')""",
            (row_id, row_id, int(row_id != "research")),
        )
    conn.commit()
    assert len(card.batches(conn)) == 3
    client = Mock()
    client.auth_test.return_value = dict(team_id=card.WORKSPACE, user_id=card.BOT)
    client.chat_postMessage.side_effect = [
        dict(channel=card.PRODUCTION, ts=f"1797550460.00000{i}") for i in range(3)
    ]
    client.chat_update.return_value = dict(
        channel=card.PRODUCTION, ts="1797550460.000000"
    )
    monkeypatch.setattr(card, "WebClient", Mock(return_value=client))
    monkeypatch.setattr(card, "pilot", Mock(return_value=(4, 0)))
    monkeypatch.setattr(card.school_preflight, "holds", Mock(return_value=[]))
    monkeypatch.setattr(card.outreach_review, "tracker_id", Mock(return_value="x" * 30))
    monkeypatch.setenv("SLACK_CHANNEL_ID", card.PRODUCTION)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "fake")
    readonly = db.connect_readonly
    monkeypatch.setattr(db, "connect_readonly", lambda: readonly(path))
    receipt = tmp_path / "card.json"
    waves, count = card.snapshot(conn, (4, 0))
    pilot = card.render(waves, count, [], NOW, "x" * 30)
    assert "4 sent  |  1 queued" in pilot
    card.save(
        receipt, "1797550460.111111", card.hashlib.sha256(pilot.encode()).hexdigest()
    )
    monkeypatch.setattr(card, "window", Mock(return_value=card.window(NOW)))
    for _ in range(2):
        card.sync(path, path, receipt)
    assert client.chat_postMessage.call_count == 3
    client.chat_update.assert_not_called()
    first = str(client.chat_postMessage.call_args_list[0])
    assert "2 queued" in first and "4 sent" not in first and "|Pilot>" not in first
    with conn:
        conn.execute(
            "UPDATE school_steps SET state='done',sent_at=?,message_id='id' WHERE token='one'",
            (stamp,),
        )
        conn.execute("""INSERT INTO school_notifications(mailbox,message_id,sequence_id,thread_id,owner,state,posted_ts)
         VALUES ('box','id','one','thread','owner','posted','1797550460.123456')""")
    card.sync(path, path, receipt)
    client.chat_update.assert_called_once()
    assert client.chat_update.call_args.kwargs["ts"] == "1797550460.000000"
    assert "1 sent  |  1 queued" in str(client.chat_update.call_args)
    assert "*Interested replies* · 1" in str(client.chat_update.call_args)
    assert client.chat_postMessage.call_count == 3
    conn.close()
