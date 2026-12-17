"""Offline checks for pilot receipt verification, silence and uncertain Slack receipts."""

import base64
import sqlite3
from unittest.mock import Mock

import pytest

from grant_watch.pilot_monitor import BOX, ROOM, scan

THREAD = "a" * 16
ROW = {"thread": THREAD, "org": "Example", "to": "info@example.org"}


@pytest.mark.parametrize(
    "body,expected",
    [
        ("Can we discuss cameras?", 1),
        ("Please remove me", 0),
        ("Not interested", 0),
        ("Out of office", 0),
        ("Thanks", 0),
        ("Please send a quote", 1),
    ],
)
def test_alerts(body: str, expected: int) -> None:
    """Never repeat a successful alert or expose raw text in Slack."""
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE replies(message TEXT PRIMARY KEY,thread TEXT,reason TEXT,blocked TEXT,status TEXT)"
    )
    client = Mock()
    client.chat_postMessage.return_value = {"ts": "1.2"}
    first = {"threadId": THREAD, "id": THREAD, "labelIds": ["SENT"]}
    last = {"threadId": THREAD, "id": "b", "labelIds": ["INBOX"]}

    def read(path: str, format: str) -> dict:
        """Simulate the two distinct Google response formats."""
        if path.startswith("threads/"):
            assert format == "metadata"
            return {"messages": [first, last]}
        assert format == "raw"
        raw = (
            f"From: {BOX}\nTo: info@example.org\n\nHi"
            if path.endswith(THREAD)
            else "From: info@example.org\n\n" + body
        )
        return {"raw": base64.urlsafe_b64encode(raw.encode()).decode()}

    assert scan(read, ROW, db, None) == 1
    for _ in range(2):
        assert scan(read, ROW, db, client) == 1
    assert client.chat_postMessage.call_count == expected
    if expected:
        call = client.chat_postMessage.call_args.kwargs
        assert (
            call["channel"] == ROOM
            and THREAD in call["text"]
            and body not in call["text"]
        )
        db.execute("DELETE FROM replies")
        db.commit()
        client.chat_postMessage.side_effect = TimeoutError()
        with pytest.raises(TimeoutError):
            scan(read, ROW, db, client)
        scan(read, ROW, db, client)
        assert client.chat_postMessage.call_count == 2
    with pytest.raises(ValueError):
        scan(read, dict(ROW, to="wrong@example.org"), db, client)
    db.close()
