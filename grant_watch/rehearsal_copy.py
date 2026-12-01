"""Read fictional project exhibits through the provider and refresh only unsent campaign copy."""

from __future__ import annotations

import sqlite3
import json

from .rehearsal_api import Provider
from .rehearsal_projects import write_wave


def save_evidence(db: sqlite3.Connection, org: int, proof: dict) -> None:
    """Keep the award-specific project facts visible for review alongside the saved award."""
    db.execute(
        "INSERT OR IGNORE INTO project_evidence VALUES(?,?,?,?,?,?)",
        (
            org,
            proof["site"],
            proof["work"],
            proof["context"],
            proof["milestone"],
            proof["comparison_site"],
        ),
    )


def upgrade(db: sqlite3.Connection, api: Provider) -> None:
    """Apply the rehearsal copy edition atomically, retaining all historical or reserved envelopes."""
    if db.execute("SELECT 1 FROM copy_upgrade WHERE version=2").fetchone():
        return
    with db:
        for award in db.execute("SELECT * FROM awards ORDER BY org").fetchall():
            record = api.request(f"/records/{award['id']}")["data"]
            if not record or any(
                record[k] != award[k]
                for k in (
                    "id",
                    "org",
                    "entity",
                    "domain",
                    "amount",
                    "program",
                    "sector",
                    "topic",
                    "purpose",
                    "applicant",
                    "source",
                )
            ):
                raise ValueError("Award identity changed during the copy upgrade.")
            proof = record["project"]
            save_evidence(db, award["org"], proof)
            contacts = db.execute(
                "SELECT name,email FROM contacts WHERE org=? AND verdict='valid' ORDER BY rank",
                (award["org"],),
            ).fetchall()
            for step in db.execute(
                """SELECT * FROM steps WHERE org=? AND sent IS NULL AND receipt IS NULL
                                  AND status IN ('Queued','Waiting for prior wave')""",
                (award["org"],),
            ).fetchall():
                idx = step["wave"] - 1
                if (
                    len(contacts) != 3
                    or contacts[idx]["email"] != step["recipient"]
                    or json.loads(step["cc"]) != [c["email"] for c in contacts[:idx]]
                ):
                    raise ValueError("Draft routing changed during the copy upgrade.")
                subject, body = write_wave(award, proof, contacts, idx)
                db.execute(
                    "UPDATE steps SET subject=?,body=? WHERE org=? AND wave=?",
                    (subject, body, award["org"], idx + 1),
                )
                db.execute(
                    "INSERT OR IGNORE INTO personalized_steps VALUES(?,?)",
                    (award["org"], idx + 1),
                )
        db.execute("INSERT INTO copy_upgrade VALUES(2)")
