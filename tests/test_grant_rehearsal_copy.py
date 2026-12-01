"""Verify evidence-grounded rehearsal copy and weekly status across replay and publisher upgrades."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from grant_watch import rehearsal
from grant_watch.rehearsal_cohorts import cohort_cards
from grant_watch.rehearsal_data import CAMPAIGN_ID, PROVIDER_ID, connect
from grant_watch.rehearsal_projects import write_wave
from grant_watch.rehearsal_report import build_report


def test_copy_upgrade_is_atomic_and_preserves_envelopes(tmp_path: Path) -> None:
    """Upgrade a pre-edition campaign without changing any receipt or potentially accepted envelope."""
    db = tmp_path / "campaign.sqlite3"
    rehearsal.run(db, date(2026, 11, 24), start=date(2026, 11, 16))
    with closing(connect(db, CAMPAIGN_ID)) as c:
        with c:
            c.execute("DELETE FROM copy_upgrade")
            c.execute("DELETE FROM personalized_steps")
            c.execute("DROP TABLE project_evidence")
            c.execute("""UPDATE steps SET status='Reserved' WHERE (org,wave) IN
                       (SELECT org,wave FROM steps WHERE status='Queued' LIMIT 1)""")
            c.execute("UPDATE steps SET subject='Prior subject',body='Original copy'")
        historical = c.execute(
            "SELECT * FROM steps WHERE status IN ('Reserved','Stopped','Simulated sent') ORDER BY org,wave"
        ).fetchall()
        assert {r["status"] for r in historical} == {
            "Reserved",
            "Stopped",
            "Simulated sent",
        }
    with pytest.raises(ValueError, match="Finish the rehearsal copy upgrade"):
        build_report(db)
    with closing(connect(db.with_name("providers.sqlite3"), PROVIDER_ID)) as source:
        source.execute("DROP TABLE project_exhibits")
        source.commit()
    assert rehearsal.run(db, date(2026, 11, 24)) == 0
    with closing(connect(db, CAMPAIGN_ID)) as c:
        assert (
            historical
            == c.execute(
                "SELECT * FROM steps WHERE status IN ('Reserved','Stopped','Simulated sent') ORDER BY org,wave"
            ).fetchall()
        )
        assert not c.execute(
            "SELECT 1 FROM steps WHERE status IN ('Queued','Waiting for prior wave') AND body='Original copy'"
        ).fetchone()
        assert (
            c.execute("SELECT count(*) FROM project_evidence").fetchone()[0]
            == c.execute("SELECT count(*) FROM awards").fetchone()[0]
        )
    report = build_report(db)
    assert all(ex["body"] != "Original copy" for ex in report["examples"])
    assert report["tabs"]["Wave 1"][1][-1] == "Award-specific"
    assert rehearsal.run(db, date(2026, 11, 24)) == 0
    assert report == build_report(db)


def test_award_and_role_change_the_question(tmp_path: Path) -> None:
    """Two awards in one sector can have different buying decisions and every wave has a new question."""
    db = tmp_path / "campaign.sqlite3"
    rehearsal.run(db, date(2026, 11, 20), start=date(2026, 11, 16))
    report = build_report(db)
    award_rows = {
        a[0]: dict(zip(report["tabs"]["Awards"][0], a, strict=True))
        for a in report["tabs"]["Awards"][1:]
    }
    seen = set()
    for wave in range(1, 4):
        district_questions = set()
        openings = set()
        for r in report["tabs"][f"Wave {wave}"][1:]:
            a = award_rows[r[1]]
            assert a["Project site"] in r[-3] and a["Project site"] in r[-2]
            assert r[-2].count("?") == 1
            opening, question = r[-2].split("\n\n")[1:3]
            openings.add(" ".join(opening.split()[:2]))
            if a["Entity type"] == "School district":
                district_questions.add(question)
            fingerprint = (a["Award ID"], question)
            assert fingerprint not in seen
            seen.add(fingerprint)
        assert len(district_questions) >= 3 and len(openings) >= 4
    award = report["tabs"]["Awards"][1]
    with pytest.raises(ValueError, match="Incomplete project"):
        write_wave({"sector": award[2]}, {}, [], 0)


def test_campaign_waits_for_every_deliverable_and_late_reply_stays_complete() -> None:
    """Finish on the last settlement; waiting, holds and late human replies cannot invent sends."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        week = "2026-11-23"
        orgs = [
            db.execute("SELECT ? campaign, ? status", (week, s)).fetchone()
            for s in ("Queued", "Completed", "Research hold")
        ]
        sent = db.execute(
            "SELECT ? campaign, 3 wave, 'receipt' receipt, 'Simulated sent' status,1 edition",
            (week,),
        ).fetchone()
        due = db.execute(
            "SELECT ? campaign, 3 wave, NULL receipt, 'Queued' status,1 edition",
            (week,),
        ).fetchone()

        def state(rows: list[sqlite3.Row], on: str, replies: list[sqlite3.Row]) -> dict:
            """Render a cohort with the requested delivery and reply evidence."""
            return cohort_cards(orgs, rows, replies, on)[0]

        assert state([due, sent], "2026-11-20", [])["status"] == "Upcoming"
        assert state([due, sent], "2026-11-27", [])["status"] == "Active"
        orgs[0] = orgs[1]
        completed = state([sent, sent], "2026-11-30", [])
        assert completed["status"] == "Complete" and completed["held"] == 1
        reply = db.execute("SELECT ? campaign,'human' kind", (week,)).fetchone()
        assert state([sent, sent], "2026-12-01", [reply])["status"] == "Complete"
        assert cohort_cards([orgs[2]], [], [], week)[0]["status"] == "Held"


def test_late_reply_is_recorded_without_reopening_or_stopping_completed_work(
    tmp_path: Path,
) -> None:
    """A human response after the last receipt belongs in the thread but cancels no delivery."""
    db = tmp_path / "campaign.sqlite3"
    rehearsal.run(db, date(2026, 11, 30), start=date(2026, 11, 16))
    with closing(connect(db, CAMPAIGN_ID)) as conn:
        org = conn.execute(
            "SELECT org FROM awards WHERE status='Completed' ORDER BY org LIMIT 1"
        ).fetchone()[0]
    with closing(connect(db.with_name("providers.sqlite3"), PROVIDER_ID)) as fixture:
        with fixture:
            fixture.execute(
                "INSERT INTO inbox VALUES(?,?,?,?,?,?)",
                (
                    "late-human",
                    org,
                    "2026-12-01",
                    "human",
                    f"contact1@entity-{org}.example",
                    "Yes, please follow up.",
                ),
            )
    rehearsal.run(db, date(2026, 12, 1))
    report = build_report(db)
    assert any(r["id"] == "late-human" for r in report["replies"])
    assert any(
        r[-1] == "No waves to cancel" and r[-2] == "Yes, please follow up."
        for r in report["tabs"]["Responses"]
    )
    with closing(connect(db, CAMPAIGN_ID)) as conn:
        assert (
            conn.execute("SELECT status FROM awards WHERE org=?", (org,)).fetchone()[0]
            == "Completed"
        )
