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
    waves, replies = card.snapshot(conn, (4, 0))
    text = card.render(waves, replies, ["fleet"], NOW, "x" * 30)
    assert "4 sent  |  1 queued" in text and "paused" in text
    assert "Mon Dec 21, 8am" in text and text.count("Not scheduled") == 2
    assert "recipient" not in text and "None yet" in text
    conn.execute("UPDATE school_steps SET state='sending' WHERE token='0-1'")
    assert card.snapshot(conn, (4, 0))[0][0].uncertain == 1
    conn.execute(
        "UPDATE school_steps SET state='done',sent_at='2026-12-19T00:01:00+00:00',message_id='receipt' WHERE token='0-1'"
    )
    waves, replies = card.snapshot(conn, (4, 1))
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
