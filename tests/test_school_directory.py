"""Public research receipts must not impersonate approvals or survive identity changes."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
import pytest
from grant_watch import (
    school_directory as directory,
    school_worker as worker,
    school_sequence as seq,
)
from tests.test_rich_preparation import _eligible_conn
from tests.test_school_campaign import _campaign, _step

NOW = datetime(2026, 7, 22, 18, tzinfo=timezone.utc)
ITEM, SITE = next(iter(directory.SITES.items()))
HTML = """<title>Loretto Academy</title><div>El Paso, TX 79903</div>
<table><tr><td>Example, Alex</td><td><script>mail%74o%3Aexample%40loretto.org'</script></td>
<td>IT Manager</td><td>All Academy</td></tr></table>"""


@pytest.mark.parametrize(
    "html",
    [
        "",
        HTML + HTML,
        HTML.replace("TX", "IL"),
        HTML.replace("loretto.org", "alternate.org"),
        HTML.replace("IT Manager", "Teacher"),
    ],
)
def test_hold(html: str) -> None:
    """Only a unique same-campus role and address qualify."""
    with pytest.raises(directory.prospects.ResearchHold):
        directory.parse(SITE, html)


def test_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate end-to-end public verification and prevent fallback or replay."""
    conn = _eligible_conn(tmp_path / "dir.db")
    source = "usaspending-subaward:97.008"
    parent, locator = ITEM.split(":")
    url = "https://www.usaspending.gov/award/" + parent
    with conn:
        conn.execute(
            "UPDATE leads SET source=?,source_item_id=?,state=?,entity_name=?,program='NSGP',nces_id=NULL",
            (source, ITEM, SITE.state, SITE.name),
        )
        conn.execute(
            "UPDATE funding_events SET source_locator=?,source_url=?", (locator, url)
        )
        conn.execute(
            "UPDATE source_observations SET source=?,source_item_id=?,source_locator=?,source_url=?",
            (source, ITEM, locator, url),
        )
    monkeypatch.setenv("GRANT_SCHOOL_AUTOMATIC", "1")
    monkeypatch.setenv("GRANT_SCHOOL_POSTAL_ADDRESS", "Example")
    monkeypatch.setattr(
        seq,
        "fleet",
        Mock(return_value=[dict(email="x@example.org", owner_slack="U01DPJVURHU")]),
    )
    monkeypatch.setattr(directory.prospects, "clear_customer_check", Mock())
    customers = Mock(return_value=(set(), {"lorettoacademy"}))
    monkeypatch.setattr(directory.outreach_review, "_customers", customers)
    result = Mock(status_code=200, url=SITE.url, text=HTML)
    monkeypatch.setattr(directory.requests, "get", Mock(return_value=result))
    monkeypatch.setattr(directory.grant_feed, "load", Mock())
    blocked = Mock(return_value=True)
    monkeypatch.setattr(directory.grant_feed, "blocked", blocked)
    verify = Mock(return_value="valid")
    monkeypatch.setattr(directory.neverbounce, "verify", verify)
    with pytest.raises(directory.prospects.ResearchHold, match="Customer"):
        directory.prepare(conn, 1, NOW)
    customers.return_value = (set(), set())
    with pytest.raises(directory.prospects.ResearchHold, match="Suppressed"):
        directory.prepare(conn, 1, NOW)
    verify.assert_not_called()
    blocked.return_value = False
    monkeypatch.setattr(directory.school_gmail, "headers_for", Mock())
    inbox = Mock(return_value={"messages": [{"id": "previous"}]})
    monkeypatch.setattr(directory.school_gmail, "get", inbox)
    with pytest.raises(directory.prospects.ResearchHold, match="Prior mail"):
        directory.prepare(conn, 1, NOW)
    verify.assert_not_called()
    inbox.return_value = {"resultSizeEstimate": 0}
    assert directory.prepare(conn, 1, NOW)
    campaign = _campaign(conn)
    assert not _step(conn)["approved_by"]
    seq.stage(conn, campaign, NOW)
    assert worker.autonomous(conn, campaign, _step(conn))
    report = directory.outreach_review.report(conn, [], NOW.date(), {}, 1)
    assert report[1][2][4] == _step(conn)["body"]
    assert directory.recheck(conn, campaign, NOW).domain == SITE.domain
    result.text = HTML.replace("example%40", "different%40")
    with pytest.raises(directory.prospects.ResearchHold, match="changed"):
        directory.recheck(conn, campaign, NOW)
    with conn:
        conn.execute("UPDATE school_sequences SET owner='someone else'")
    assert not worker.autonomous(conn, _campaign(conn), _step(conn))
    verify.assert_called_once()
    conn.close()


def test_monitor_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reply-only passes never stage, research or send even with the delivery switch on."""
    conn = _eligible_conn(tmp_path / "monitor.db")
    seq.enroll(conn, "playground", 0, NOW)
    with conn:
        conn.execute(
            "UPDATE school_sequences SET mode='production',district='directory:example.org',contacts='[]'"
        )
    monkeypatch.setenv("GRANT_SCHOOL_SEND_ENABLED", "1")
    monkeypatch.setenv("GRANT_SCHOOL_AUTOMATIC", "1")
    monkeypatch.setenv("GRANT_SCHOOL_EMAIL_MODE", "production")
    monkeypatch.setattr(
        worker, "WebClient", Mock(side_effect=AssertionError("No prior sends"))
    )
    assert (
        worker.main(
            ["--monitor-only", "--execute", "--db", str(tmp_path / "monitor.db")]
        )
        == 0
    )
    monkeypatch.setattr(seq, "fleet", Mock(return_value=[]))
    check = Mock()
    notify = Mock()
    monkeypatch.setattr(worker, "check_inbox", check)
    monkeypatch.setattr(worker.notices, "notify", notify)
    monkeypatch.setattr(seq, "stage", Mock(side_effect=AssertionError("Cannot stage")))
    worker.process(conn, Mock(), _campaign(conn), NOW, monitor_only=True)
    check.assert_called_once()
    notify.assert_called_once()
    conn.close()
