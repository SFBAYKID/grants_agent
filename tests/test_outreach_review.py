"""Read-only award selection, draft cadence, routing and publication safeguards."""

from datetime import date
from pathlib import Path
import pytest
from grant_watch import db, outreach_review as review
from grant_watch.slack.intent_router import deterministic_reply


def test_review(tmp_path: Path) -> None:
    """A duplicate award, a customer and prior outreach cannot consume a draft slot."""
    conn = db.connect(tmp_path / "test.db")
    today = date(2026, 12, 17)
    for i, name in enumerate(
        [
            "A School",
            "A School",
            "B Church",
            "C School",
            "D Academy",
            "E School",
            "F School",
            "G School",
            "Manual Pilot School",
        ],
        1,
    ):
        if name == "Manual Pilot School":
            i = 11683
        conn.execute(
            """INSERT INTO leads(id,source,source_item_id,entity_name,state,program,status,current_event_id)
            VALUES (?,'usaspending',?,?,'CA','NSGP','new',NULL)""",
            (i, str(i), name),
        )
        conn.execute(
            """INSERT INTO funding_events(id,lead_id,event_type,occurred_on,date_precision,verification_status,source_url,created_at)
            VALUES (?,?,'award_obligated','2026-12-12','day','verified','https://www.usaspending.gov/award/x','2026-12-17')""",
            (i, i),
        )
        conn.execute("UPDATE leads SET current_event_id=? WHERE id=?", (i, i))
    conn.execute("UPDATE funding_events SET suppressed=1 WHERE id=7")
    conn.execute("UPDATE funding_events SET occurred_on='2027-01-01' WHERE id=8")
    conn.execute("INSERT INTO outreach(lead_id) VALUES(4)")
    conn.commit()
    conn.execute("PRAGMA query_only=ON")
    rows = review.research(conn, today, set(), {"bchurch"})
    assert [r["id"] for r in rows] == [1, 5, 6]
    data = review.report(conn, rows, today, {}, 1)
    assert [len(x) for x in data] == [5, 4, 4, 4, 2, 2]
    assert data[3][2][2] == "Operations lead, Department head"
    # Only show the disconnected banner when the corresponding migration is missing.
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    for idx, table in ((4, "school_steps"), (5, "school_notifications")):
        assert ("Not connected" in data[idx][0][1]) == (table not in tables)
    prev = {r[6]: r[5] for r in data[1][2:]}
    assert review.report(conn, rows, today, prev, 1) == data
    assert len(review.report(conn, rows, date(2026, 12, 18), prev, 1)[1]) == 5
    assert len(review.updates(data)) == 6


def test_no_formula_or_overflow() -> None:
    """Atomic publication never writes formulas or silently drops history."""
    grid = [["=unsafe"], ["Name"]]
    assert review.updates([grid])[0]["updateCells"]["rows"][0]["values"][0][
        "userEnteredValue"
    ] == {"stringValue": "=unsafe"}
    with pytest.raises(ValueError):
        review.updates([grid * 501])


def test_slack(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pinned sheet returns without model calls, while ordinary exports pass through."""
    monkeypatch.setattr(review, "tracker_id", lambda: "x" * 30)
    for q in [
        "Give me the Google Excel spreadsheet",
        "Show me the outreach tracker",
        "What emails did you send?",
    ]:
        assert "docs.google.com" in str(deterministic_reply(q))
    assert deterministic_reply("Create a spreadsheet of CA grants") is None
    assert deterministic_reply("Send me a Google Sheet of school districts") is None


def test_account_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """An incomplete CRM query must never be represented as a clean customer screen."""
    monkeypatch.setattr(review.salesforce, "readonly_soql", lambda query: ([], ""))
    with pytest.raises(ValueError):
        review._customers()
