"""From a new, unlisted award to verified mail without writing to live providers."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
import sqlite3
import pytest

from grant_watch import (
    auto_qualify as auto,
    public_staff as staff,
    school_worker as worker,
    school_sequence as seq,
    campaign_status as cards,
)
from tests.test_rich_preparation import _eligible_conn
from tests.test_school_campaign import _campaign, _step

NOW = datetime(2026, 12, 21, 17, tzinfo=timezone.utc)
NAME = "TEST NORTH COMMUNITY CHURCH"
PARENT = "ASST_NON_EMW-2025-UA-12345_070"
URL = "https://school.org/"
HOME = b'<title>Test North Community Church</title><address>101 East Main Street Dallas, TX 75223</address><a href="/staff">Staff</a>'
TEAM = b"""
<div><h3>Jan Smith</h3><p>Facilities Manager</p><div><a href="mailto:jsmith@school.org">jsmith@school.org</a></div></div>
<div><h3>Mark Green</h3><p>Facilities Director</p><a href="mailto:mgreen@school.org">Email</a></div>
<div><h3>Rev. Eric Stone</h3><p>Senior Pastor</p><a href="mailto:estone@school.org">Email</a></div>
"""


def observation() -> dict[str, object]:
    """Emulate the public USASpending response for a matching subaward."""
    return {
        "results": [
            {
                "Sub-Award ID": "42",
                "Sub-Award Amount": 500000,
                "prime_award_generated_internal_id": PARENT,
                "Sub-Awardee Name": NAME,
                "Sub-Award Date": "2026-11-30",
                "Sub-Recipient Location": dict(
                    location_country_code="USA",
                    address_line1="101 E MAIN ST",
                    city_name="DALLAS",
                    state_code="TX",
                    zip5="75223",
                ),
            }
        ],
        "page_metadata": {"hasNext": False},
    }


def setup_award(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    """Configure an unlisted nonprofit without relying on any seed URL."""
    conn = _eligible_conn(tmp_path / "test.db")
    with conn:
        conn.execute(
            "UPDATE leads SET source=?,source_item_id=?,state='TX',entity_name=?,program='NSGP',nces_id=NULL,last_confirmed_at=?",
            (staff.SUB, PARENT + ":42", NAME, NOW.isoformat()),
        )
        conn.execute(
            "UPDATE source_observations SET source=?,source_item_id=?,source_locator='42',source_url=?",
            (staff.SUB, PARENT + ":42", staff.BASE + PARENT),
        )
        conn.execute(
            "UPDATE funding_events SET occurred_on='2026-11-30', source_locator='42',source_url=?",
            (staff.BASE + PARENT,),
        )
    monkeypatch.setenv("GRANT_SCHOOL_AUTOMATIC", "1")
    monkeypatch.setenv("GRANT_SCHOOL_SEND_ENABLED", "1")
    monkeypatch.setenv("GRANT_SCHOOL_POSTAL_ADDRESS", "Example")
    monkeypatch.delenv("OUTREACH_TEST_EMAIL", raising=False)
    monkeypatch.setattr(
        seq,
        "fleet",
        Mock(return_value=[dict(email="unit@example.org", owner_slack="U01DPJVURHU")]),
    )
    monkeypatch.setattr(auto.review, "_customers", Mock(return_value=(set(), set())))
    monkeypatch.setattr(
        staff.free_sites,
        "saved",
        Mock(return_value={staff.SUB + "|TX|testnorthcommunitychurch": {"url": URL}}),
    )
    monkeypatch.setattr(staff.free_sites, "school_sites", Mock(return_value={}))
    monkeypatch.setattr(staff.free_sites, "lookup", Mock(return_value=URL))
    monkeypatch.setattr(
        staff.free_sites,
        "read_page",
        Mock(side_effect=lambda url: HOME if url == URL else TEAM),
    )
    monkeypatch.setattr(
        staff.usa, "polite_post", Mock(return_value=Mock(json=observation))
    )
    monkeypatch.setattr(worker.prospects, "clear_customer_check", Mock())
    monkeypatch.setattr(auto.grant_feed, "load", Mock())
    monkeypatch.setattr(auto.grant_feed, "blocked", Mock(return_value=False))
    monkeypatch.setattr(auto.neverbounce, "ready", Mock())
    monkeypatch.setattr(auto.neverbounce, "verify", Mock(return_value="valid"))
    monkeypatch.setattr(auto.neverbounce, "cached", Mock(return_value="valid"))
    monkeypatch.setattr(worker.gmail, "headers_for", Mock())
    monkeypatch.setattr(
        worker.gmail, "get", Mock(return_value={"resultSizeEstimate": 0})
    )
    return conn


def test_new_award_to_three_waves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise public discovery through enrollment, card, frozen evidence and three receipts."""
    conn = setup_award(tmp_path, monkeypatch)
    assert auto.run(conn, NOW, 10, False) == 0
    assert not _campaign(conn)
    auto.neverbounce.verify.assert_not_called()
    assert auto.run(conn, NOW, 10, True) == 0
    assert auto.run(conn, NOW, 10, True) == 0
    assert auto.neverbounce.verify.call_count == 3
    assert len(cards.batches(conn)) == 1
    waves, _ = cards.snapshot(conn, (0, 0), cards.batches(conn)[0].members)
    assert [w.planned for w in waves] == [0, 1, 1]
    assert [w.drafts for w in waves] == [1, 0, 0]
    assert _step(conn)["wave"] == 1
    monkeypatch.setattr(worker, "check_inbox", Mock(return_value=""))
    monkeypatch.setattr(worker, "suppression", Mock())
    deliver = Mock(return_value=("receipt", "thread"))
    monkeypatch.setattr(worker.gmail, "deliver", deliver)
    for i, days in enumerate([0, 1, 3]):
        now = NOW + timedelta(days=days)
        monkeypatch.setattr(worker, "clock", lambda: now)
        campaign = _campaign(conn)
        seq.stage(conn, campaign, now)
        step = _step(conn)
        assert worker.autonomous(conn, campaign, step)
        assert step["wave"] == i + 1
        worker.execute_step(conn, campaign, step, now)
        assert deliver.call_count == i + 1
        assert deliver.call_args.args[-1] == ()
        with conn:
            conn.execute(
                "UPDATE school_steps SET sent_at=? WHERE wave=?",
                (now.isoformat(), i + 1),
            )
    assert _campaign(conn)["state"] == "monitoring"
    assert auto.neverbounce.verify.call_count == 3
    conn.close()


@pytest.mark.parametrize(
    "problem",
    [
        "site",
        "address",
        "duplicate",
        "role",
        "customer",
        "prior",
        "domain",
        "stale",
        "optout",
        "locator",
        "hidden",
    ],
)
def test_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    """Bad evidence and prior activity cannot spend verification credits or create mail."""
    conn = setup_award(tmp_path, monkeypatch)
    if problem == "site":
        staff.free_sites.lookup.return_value = "https://different.org/"
    if problem == "address":
        staff.free_sites.read_page.side_effect = lambda url: HOME.replace(
            b"101", b"201"
        )
    if problem == "duplicate":
        staff.usa.polite_post.return_value.json = lambda: dict(
            observation(), results=observation()["results"] * 2
        )
    if problem == "role":
        staff.free_sites.read_page.side_effect = lambda url: (
            HOME
            if url == URL
            else TEAM.replace(b"Facilities Manager", b"Teacher").replace(
                b"Facilities Director", b"Teacher"
            )
        )
    if problem == "customer":
        auto.review._customers.return_value = (set(), {"testnorthcommunitychurch"})
    if problem == "prior":
        worker.gmail.get.return_value = {"messages": [{"id": "prior"}]}
    if problem == "domain":
        staff.free_sites.read_page.side_effect = lambda url: (
            HOME if url == URL else TEAM.replace(b"@school.org", b"@elsewhere.org")
        )
    if problem == "stale":
        conn.execute("UPDATE leads SET last_confirmed_at='2025-01-01'")
    if problem == "optout":
        auto.grant_feed.blocked.return_value = True
    if problem == "locator":
        conn.execute("UPDATE funding_events SET source_locator='wrong'")
    if problem == "hidden":
        staff.free_sites.read_page.side_effect = lambda url: (
            HOME if url == URL else b"<div hidden>" + TEAM + b"</div>"
        )
    auto.run(conn, NOW, 10, True)
    auto.neverbounce.verify.assert_not_called()
    assert not _campaign(conn)
    conn.close()


def test_invalid_and_changed_contact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catch-all verification blocks enrollment and a later role change stops delivery."""
    conn = setup_award(tmp_path, monkeypatch)
    auto.neverbounce.verify.return_value = "catchall"
    auto.run(conn, NOW, 10, True)
    assert not _campaign(conn)
    auto.neverbounce.verify.return_value = "valid"
    auto.run(conn, NOW + timedelta(days=1), 10, True)
    assert _campaign(conn)
    staff.free_sites.read_page.side_effect = lambda url: (
        HOME if url == URL else TEAM.replace(b"Facilities Director", b"Teacher")
    )
    with pytest.raises(staff.ResearchHold, match="changed"):
        auto.directory.recheck(conn, _campaign(conn), NOW)
    conn.close()


@pytest.mark.parametrize("older", [False, True])
def test_public_district(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, older: bool
) -> None:
    """A public SVPP award requires its own NCES website, no nonprofit override."""
    conn = setup_award(tmp_path, monkeypatch)
    source = "usaspending:16.071"
    with conn:
        conn.execute(
            """UPDATE leads SET source=?,source_item_id='42',entity_name='Dallas Example School District',
          nces_id='0123456',nces_website=?,nces_website_status='verified',nces_website_source_url=?,program='SVPP'""",
            (source, URL, staff.nces.DISTRICT_DETAIL_URL + "?ID2=0123456"),
        )
        conn.execute(
            "UPDATE source_observations SET source=?,source_item_id='42'", (source,)
        )
        if older:
            conn.execute(
                "UPDATE funding_events SET occurred_on='2025-10-10',backfill=1,suppressed=1"
            )
            conn.execute("UPDATE leads SET funds_end=NULL")
            assert not auto.candidates(conn, NOW, (set(), set()))
            conn.execute("UPDATE leads SET funds_end='2028-09-30'")
    lookup = Mock(return_value=Mock(website=URL, status="verified"))
    monkeypatch.setattr(staff.nces, "fetch_official_website", lookup)
    staff.free_sites.read_page.side_effect = lambda url: (
        HOME.replace(b"Test North Community Church", b"Dallas Example School District")
        if url == URL
        else TEAM.replace(b"Senior Pastor", b"Superintendent")
    )
    assert auto.run(conn, NOW, 10, True) == 0
    assert _campaign(conn)["program"] == "SVPP"
    lookup.return_value.website = "https://different.org/"
    with pytest.raises(staff.ResearchHold):
        auto.directory.recheck(conn, _campaign(conn), NOW)
    conn.close()


def test_repeated_contact_and_role_ambiguity() -> None:
    """Only an unambiguous owner can start and missing rungs are skipped."""
    one = dict(email="one@example.org", title="Facilities Manager", name="One Person")
    two = dict(email="two@example.org", title="Facilities Manager", name="Two Person")
    with pytest.raises(staff.ResearchHold):
        staff.select([one, two], False)
    executive = dict(two, title="Superintendent")
    assert staff.select([one, executive], False) == [one, executive]
    director = dict(two, title="IT Director")
    assert staff.select([director], False) == [director]
    with pytest.raises(staff.ResearchHold):
        staff.select([director, dict(one, title="Security Director")], False)


@pytest.mark.parametrize(
    "error",
    [
        ValueError("Page unavailable"),
        OSError("private detail"),
        ValueError("Site policy hold"),
    ],
)
def test_site_hold_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A single unavailable site stays on hold until the next day without failing the job."""
    conn = setup_award(tmp_path, monkeypatch)
    reader = staff.free_sites.read_page
    original = reader.side_effect
    reader.side_effect = error
    assert auto.run(conn, NOW, 10, True) == 0
    reason = conn.execute("SELECT reason FROM school_research_holds").fetchone()[0]
    assert "private detail" not in reason
    assert ("Site policy" in reason) == (str(error) == "Site policy hold")
    reader.side_effect = original
    assert auto.run(conn, NOW + timedelta(hours=23), 10, True) == 0
    assert not _campaign(conn)
    auto.neverbounce.verify.assert_not_called()
    assert auto.run(conn, NOW + timedelta(days=1), 10, True) == 0
    assert _campaign(conn)
    conn.close()


def test_directory_pause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Respect backoff while continuing to process independent sources."""
    conn = setup_award(tmp_path, monkeypatch)
    queue = auto.candidates(conn, NOW, (set(), set()))
    assert queue[0][2] is True
    monkeypatch.setitem(staff.free_sites.SEEDS, ("TX", auto.review._key(NAME)), URL)
    direct = auto.candidates(conn, NOW, (set(), set()))
    assert direct[0][2] is False
    monkeypatch.setattr(
        auto, "candidates", Mock(return_value=queue + [(999, URL, True)] + direct)
    )
    prepare = Mock(side_effect=[staff.free_sites.SearchPause(), False])
    monkeypatch.setattr(auto.directory, "prepare", prepare)
    assert auto.run(conn, NOW, 2, True) == 0
    assert prepare.call_count == 2
    assert prepare.call_args.args[1] == direct[0][0]
    assert not conn.execute("SELECT * FROM school_research_holds").fetchall()
    conn.close()


@pytest.mark.parametrize(
    "age,backfill,suppressed,expected",
    [
        (115, 1, 1, True),
        (300, 0, 0, True),
        (366, 1, 1, False),
        (100, 0, 1, False),
        (45, 1, 1, False),
    ],
)
def test_confirmed_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    age: int,
    backfill: int,
    suppressed: int,
    expected: bool,
) -> None:
    """Historical research is limited to confirmed awards and cannot clear a suppression-only event."""
    conn = setup_award(tmp_path, monkeypatch)
    with conn:
        conn.execute(
            "UPDATE funding_events SET occurred_on=?,backfill=?,suppressed=?",
            ((NOW.date() - timedelta(days=age)).isoformat(), backfill, suppressed),
        )
    monkeypatch.setattr(
        staff, "recipient_address", Mock(return_value="101 e main st dallas tx 75223")
    )
    assert auto.run(conn, NOW, 10, True) == 0
    assert bool(_campaign(conn)) == expected
    if expected:
        assert "Congratulations" not in _step(conn)["body"]
        with conn:
            conn.execute("UPDATE funding_events SET backfill=0,suppressed=1")
        with pytest.raises(staff.ResearchHold):
            auto.directory.recheck(conn, _campaign(conn), NOW)
    else:
        auto.neverbounce.verify.assert_not_called()
    conn.close()


@pytest.mark.parametrize(
    "title",
    [
        "Buildings & Grounds Manager",
        "Facilities & Operations Manager",
        "District Technology Coordinator",
    ],
)
def test_department_owner(title: str) -> None:
    """Accept published facilities and technology roles with one exact matching mailbox."""
    tag = staff.BeautifulSoup(
        f'<div>Mary Smith, {title}<a href="mailto:msmith@school.org">msmith@school.org</a></div>',
        "html.parser",
    ).a
    assert staff.person(tag, "school.org")["title"] == title
    assert staff.person(tag, "other.org") is None
    assert seq.role(title) == 1
    assert staff.level(title)[1] == 1


def test_open_district_window() -> None:
    """Older district awards require documented open dates, positive amounts, and bounded history."""
    from grant_watch.school_awards import eligible

    def open_at(day: str, end: str | None, amount: float = 1000) -> bool:
        """Evaluate a historical 16.710 obligation."""
        return eligible(
            NOW.date(),
            day,
            "usaspending:16.710",
            "SVPP",
            "award_obligated",
            amount,
            end,
            1,
            1,
        )

    assert open_at("2024-09-30", "2027-09-30")
    assert not open_at("2024-09-30", "2026-09-30")
    assert not open_at("2024-09-30", None)
    assert not open_at("2024-09-30", "2027-09-30", 0)
    assert not open_at("2021-12-23", "2027-09-30")


def test_director_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A sole verified director may start. A listed manager with a mismatched address blocks fallback."""
    conn = setup_award(tmp_path, monkeypatch)
    staff.free_sites.read_page.side_effect = lambda url: (
        HOME if url == URL else TEAM.replace(b"jsmith@", b"unknown@")
    )
    assert auto.run(conn, NOW, 10, True) == 0
    assert not _campaign(conn)
    auto.neverbounce.verify.assert_not_called()
    staff.free_sites.read_page.side_effect = lambda url: (
        HOME if url == URL else TEAM.replace(b"Facilities Manager", b"Teacher")
    )
    tomorrow = NOW + timedelta(days=1)
    assert auto.run(conn, tomorrow, 10, True) == 0
    pending = _step(conn)
    assert pending["recipient"] == "mgreen@school.org"
    assert worker.autonomous(conn, _campaign(conn), pending)
    with conn:
        conn.execute(
            "UPDATE school_steps SET state='done',message_id='receipt',sent_at=? WHERE wave=1",
            (tomorrow.isoformat(),),
        )
    seq.stage(conn, _campaign(conn), tomorrow + timedelta(days=1))
    assert _step(conn)["recipient"] == "estone@school.org"
    assert worker.autonomous(conn, _campaign(conn), _step(conn))
    with conn:
        conn.execute(
            "UPDATE school_steps SET recipient='MGREEN@school.org' WHERE wave=2"
        )
    with pytest.raises(staff.ResearchHold, match="already contacted"):
        worker.claim_send(
            conn, _campaign(conn), _step(conn), tomorrow + timedelta(days=1), 20
        )
    conn.close()
