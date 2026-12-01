"""Exercise Grant's actual loopback rehearsal from source discovery to receipts and human replies."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from pathlib import Path
import sqlite3

import pytest

from grant_watch import rehearsal_campaign as campaign
from grant_watch import rehearsal
from grant_watch.rehearsal_api import Provider, serve
from grant_watch.rehearsal_data import CAMPAIGN_ID, PROVIDER_ID, SENDERS, connect, seed
from grant_watch.rehearsal_report import build_report

MON = date(2026, 11, 16)
FRI = date(2026, 11, 20)


def test_daily_autonomy_capacity_reply_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the API pipeline; a lost receipt, duplicate tick and capacity overflow preserve the plan."""
    path = tmp_path / "campaign.sqlite3"
    rehearsal.run(path, FRI, start=MON)
    with closing(connect(path, CAMPAIGN_ID)) as db:
        assert db.execute("SELECT count(*) FROM awards").fetchone()[0] > 200
        assert (
            db.execute(
                "SELECT count(*) FROM steps WHERE receipt IS NOT NULL"
            ).fetchone()[0]
            == 0
        )
        assert (
            db.execute(
                "SELECT count(*) FROM awards WHERE status='Research hold'"
            ).fetchone()[0]
            > 0
        )
    monday = date(2026, 11, 23)
    original = Provider.request
    lost = []

    def fail_after_receipt(
        self: Provider, target: str, body: dict | None = None
    ) -> dict:
        """Drop the first ACK after the simulated Gmail server durably accepts mail."""
        result = original(self, target, body)
        if target == "/mailbox/send" and not lost:
            lost.append(result["id"])
            raise ConnectionError("simulated lost acknowledgement")
        return result

    monkeypatch.setattr(Provider, "request", fail_after_receipt)
    with pytest.raises(ConnectionError):
        rehearsal.run(path, monday)
    with pytest.raises(ValueError, match="interrupted rehearsal day"):
        build_report(path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: rehearsal.run(path, monday), (0, 1))) == [0, 1]
    with closing(connect(path, CAMPAIGN_ID)) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM steps WHERE sent=?", (monday.isoformat(),)
            ).fetchone()[0]
            == 130
        )
        assert (
            db.execute(
                "SELECT count(*) FROM steps WHERE status='Queued' AND wave=1 AND due<=?",
                (monday.isoformat(),),
            ).fetchone()[0]
            > 0
        )
    rehearsal.run(path, date(2026, 11, 30))
    with (
        closing(connect(path, CAMPAIGN_ID)) as db,
        closing(connect(path.with_name("providers.sqlite3"), PROVIDER_ID)) as fixtures,
    ):
        steps = db.execute(
            "SELECT count(*) FROM steps WHERE receipt IS NOT NULL"
        ).fetchone()[0]
        assert fixtures.execute("SELECT count(*) FROM mail").fetchone()[0] == steps
        assert (
            db.execute(
                "SELECT count(*) FROM steps WHERE org=1 AND wave IN(2,3) AND status='Stopped'"
            ).fetchone()[0]
            == 2
        )
        assert (
            db.execute(
                "SELECT count(*) FROM steps WHERE org=2 AND sent IS NOT NULL AND wave>1"
            ).fetchone()[0]
            == 0
        )
        assert (
            db.execute(
                "SELECT max(n) FROM (SELECT count(*) n FROM steps JOIN awards USING(org) WHERE receipt IS NOT NULL GROUP BY sender,sent)"
            ).fetchone()[0]
            <= 50
        )
    report = build_report(path)
    assert {r["id"].split("-")[0] for r in report["replies"]} == {"in"}
    assert len(report["tabs"]["Responses"]) > len(report["replies"]) + 1
    assert report["examples"][2]["cc"].count("@") == 2
    assert report["examples"][1]["to"] != report["examples"][0]["to"]
    assert "SIM-" in report["examples"][0]["subject"]
    assert {r[2] for r in report["tabs"]["Awards"][1:]} >= {
        "City",
        "School district",
        "Faith community",
    }
    assert rehearsal.run(path, date(2026, 11, 30)) == 0
    assert build_report(path) == report


def test_sender_bottleneck_rolls_from_friday_to_monday(tmp_path: Path) -> None:
    """Many jobs for one sender cannot borrow another inbox's allowance."""
    path = tmp_path / "campaign.sqlite3"
    rehearsal.run(path, date(2026, 11, 18), start=MON)
    with closing(connect(path, CAMPAIGN_ID)) as db:
        db.execute("UPDATE awards SET sender=?", (SENDERS[0],))
        db.execute("UPDATE steps SET due=? WHERE wave=1", (FRI.isoformat(),))
        db.commit()
    rehearsal.run(path, FRI)
    with closing(connect(path, CAMPAIGN_ID)) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM steps WHERE sent=?", (FRI.isoformat(),)
            ).fetchone()[0]
            == 50
        )
    assert rehearsal.run(path, date(2026, 11, 22)) == 0
    rehearsal.run(path, date(2026, 11, 23))
    with closing(connect(path, CAMPAIGN_ID)) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM steps JOIN awards USING(org) WHERE sender=? AND sent='2026-11-23'",
                (SENDERS[0],),
            ).fetchone()[0]
            == 50
        )


def test_fixture_rejects_foreign_mail_and_wrong_databases(tmp_path: Path) -> None:
    """The rehearsal refuses foreign databases and the sink cannot deliver to a real recipient."""
    db = tmp_path / "campaign.sqlite3"
    with closing(sqlite3.connect(db)) as foreign:
        foreign.execute("CREATE TABLE private_data (id INTEGER)")
    with pytest.raises(ValueError, match="identity"):
        rehearsal.run(db, MON)
    f = tmp_path / "providers.sqlite3"
    with serve(f) as api, closing(connect(f, PROVIDER_ID)) as conn:
        assert api.path.is_socket() and api.path.parent.stat().st_mode & 0o777 == 0o700
        seed(conn, MON, True)
        assert (
            api.request(
                "/gtm/data/v1/contacts/search",
                {"entity": "unrelated", "domain": "unrelated.example"},
            )["data"]
            == []
        )
        assert (
            api.request("/v4/single/check", {"email": "nobody@missing.example"})[
                "result"
            ]
            == "unknown"
        )
        with pytest.raises(ValueError, match="400"):
            api.request(
                "/mailbox/send",
                {
                    "sender": SENDERS[0],
                    "org": 1,
                    "wave": 1,
                    "id": "bad",
                    "day": str(MON),
                    "to": "person@real.com",
                    "cc": [],
                },
            )
        assert not conn.execute("SELECT * FROM mail").fetchall()
    wrong = tmp_path / "other" / "campaign.sqlite3"
    wrong.parent.mkdir()
    wrong.symlink_to(db)
    with pytest.raises(ValueError):
        rehearsal.run(wrong, MON)


def test_endpoint_outage_rolls_back_incomplete_research(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verification outage leaves the affected organization researchable on restart."""
    path = tmp_path / "campaign.sqlite3"
    orig = Provider.request
    count = 0

    def unavailable(self: Provider, target: str, body: dict | None = None) -> dict:
        """Interrupt verification mid-organization."""
        nonlocal count
        if target == "/v4/single/check":
            count += 1
            if count == 2:
                raise TimeoutError()
        return orig(self, target, body)

    monkeypatch.setattr(Provider, "request", unavailable)
    with pytest.raises(TimeoutError):
        rehearsal.run(path, MON, start=MON)
    with closing(connect(path, CAMPAIGN_ID)) as db:
        assert db.execute("SELECT count(*) FROM contacts").fetchone()[0] == 0
    rehearsal.run(path, MON)
    with closing(connect(path, CAMPAIGN_ID)) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM awards WHERE researched=?", (MON.isoformat(),)
            ).fetchone()[0]
            == campaign.RESEARCH_LIMIT
        )


def test_changed_award_holds_before_contact_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mismatch between discovery and the individual award record cannot fund a campaign."""
    original = Provider.request

    def changed(self: Provider, target: str, body: dict | None = None) -> dict:
        """Change one award amount at its source while preserving other fixtures."""
        result = original(self, target, body)
        if target == "/records/SIM-2026-000001":
            result["data"]["amount"] += 1
        if (
            target.endswith("/contacts/search")
            and body
            and body["domain"] == "entity-1.example"
        ):
            raise AssertionError("Research charged after award evidence changed")
        return result

    monkeypatch.setattr(Provider, "request", changed)
    path = tmp_path / "campaign.sqlite3"
    rehearsal.run(path, MON)
    with closing(connect(path, CAMPAIGN_ID)) as db:
        assert (
            db.execute("SELECT reason FROM awards WHERE org=1").fetchone()[0]
            == "Award evidence changed after discovery"
        )
        assert db.execute("SELECT count(*) FROM steps WHERE org=1").fetchone()[0] == 0


def test_copied_recipient_optout_cancels_senior_wave(tmp_path: Path) -> None:
    """A reply from a prior To who is now on CC stops the organization without an interest alert."""
    path = tmp_path / "campaign.sqlite3"
    rehearsal.run(path, date(2026, 11, 24), start=MON)
    with closing(connect(path.with_name("providers.sqlite3"), PROVIDER_ID)) as provider:
        assert (
            provider.execute(
                "SELECT count(*) FROM mail WHERE org=5 AND wave=2"
            ).fetchone()[0]
            == 1
        )
        with provider:
            provider.execute(
                "INSERT INTO inbox VALUES(?,?,?,?,?,?)",
                (
                    "cc-opt-out",
                    5,
                    "2026-11-25",
                    "opt-out",
                    "contact1@entity-5.example",
                    "Please remove me.",
                ),
            )
    rehearsal.run(path, date(2026, 11, 26))
    with closing(connect(path, CAMPAIGN_ID)) as db:
        assert (
            db.execute("SELECT status FROM steps WHERE org=5 AND wave=3").fetchone()[0]
            == "Stopped"
        )
    assert "cc-opt-out" not in {r["id"] for r in build_report(path)["replies"]}
