"""Seed a private fictional provider database for Grant's autonomous campaign rehearsal."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path

from .rehearsal_projects import fixture_brief

CAMPAIGN_ID = 1196577619
PROVIDER_ID = 1196577620
SENDERS = tuple(
    f"{name}@monarchconnectedhq.com" for name in ("kerry", "anthony", "brett")
)


# Even accidentally passing Grant's live database must never initialize or migrate it.
def connect(path: Path, marker: int, *, create: bool = False) -> sqlite3.Connection:
    """Open only dedicated rehearsal files, refusing foreign or symlinked databases."""
    name = {CAMPAIGN_ID: "campaign.sqlite3", PROVIDER_ID: "providers.sqlite3"}[marker]
    if path.name != name or path.is_symlink() or path.parent.is_symlink():
        raise ValueError(f"Use a private rehearsal directory and the filename {name}.")
    if not path.exists() and not create:
        raise FileNotFoundError(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = False
    if create:
        try:
            path.touch(mode=0o600, exist_ok=False)
            new = True
        except FileExistsError:
            pass
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=30)
    if new:
        conn.execute(f"PRAGMA application_id={marker}")
    if conn.execute("PRAGMA application_id").fetchone()[0] != marker:
        conn.close()
        raise ValueError("Refusing a database without the expected rehearsal identity.")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def after(day: date, weekdays: int) -> date:
    """Add sending weekdays to a receipt or discovery date."""
    while weekdays:
        day += timedelta(days=1)
        if day.weekday() < 5:
            weekdays -= 1
    return day


SECTORS = (
    (
        "School district",
        "Unified School District",
        "School Safety Improvements",
        "safer access at school entrances",
        "campus entrances",
        ("Technology Director", "Assistant Superintendent", "Superintendent"),
    ),
    (
        "City",
        "City",
        "Civic Facilities Grant",
        "visitor entry upgrades at public buildings",
        "public building entrances",
        ("Facilities Manager", "Public Works Director", "City Manager"),
    ),
    (
        "Faith community",
        "Cathedral",
        "Community Site Protection",
        "visitor management at community entrances",
        "visitor check-in",
        ("Operations Manager", "Director of Administration", "Executive Director"),
    ),
    (
        "Nonprofit",
        "Community Center",
        "Community Safety Award",
        "upgrades to the center’s visitor check-in system",
        "visitor check-in",
        ("Facilities Coordinator", "Operations Director", "Executive Director"),
    ),
    (
        "Library",
        "Library District",
        "Public Library Facilities",
        "staff access controls at library branches",
        "branch access controls",
        ("Facilities Manager", "Deputy Director", "Library Director"),
    ),
    (
        "County",
        "County",
        "County Facilities Award",
        "access improvements at county service buildings",
        "staff and visitor access",
        ("Facilities Manager", "Facilities Director", "County Administrator"),
    ),
)
PLACES = (
    "Alderfen",
    "Larkglass",
    "Cinderbay",
    "Opalwick",
    "Emberhaven",
    "Fernmere",
    "Wrenfield",
    "Birchwater",
    "Crestwillow",
    "Orchardfen",
    "Clovermere",
    "Willowstrand",
    "Maplecross",
    "Sagebrook",
    "Bronzewick",
    "Sparrowfen",
    "Asterfall",
    "Mossheath",
    "Bellwater",
    "Coralbrook",
    "Foxmarsh",
    "Irisgate",
    "Aspenmere",
    "Cedarhaven",
)
MODIFIERS = ("North", "South", "East", "West", "Upper", "Lower", "Central", "Greater")
NAMES = (
    "Debra",
    "Sam",
    "Alma",
    "Rowan",
    "Avery",
    "Micah",
    "Casey",
    "Morgan",
    "Quinn",
    "Elliot",
    "Jordan",
    "Taylor",
    "Nora",
    "Kai",
    "Elena",
    "Amir",
    "Jules",
    "Priya",
)
SURNAMES = (
    "Alder",
    "Finch",
    "Rowe",
    "Cruz",
    "Ellis",
    "Sato",
    "Brooks",
    "Lane",
    "Ng",
    "Vega",
    "Reed",
)


def init_provider(conn: sqlite3.Connection) -> None:
    """Create fixture tables, separate from the campaign planner's knowledge."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS awards (
      id TEXT PRIMARY KEY, org INTEGER UNIQUE, entity TEXT, sector TEXT, program TEXT, amount INTEGER,
      purpose TEXT, topic TEXT, domain TEXT, published TEXT, applicant TEXT, source TEXT);
    CREATE TABLE IF NOT EXISTS project_exhibits (org INTEGER PRIMARY KEY,site TEXT,work TEXT,context TEXT,milestone TEXT,comparison_site TEXT);
    CREATE TABLE IF NOT EXISTS people (
      id TEXT PRIMARY KEY, org INTEGER, name TEXT, role TEXT, email TEXT, verdict TEXT, rank INTEGER);
    CREATE INDEX IF NOT EXISTS people_org ON people(org);
    CREATE TABLE IF NOT EXISTS registry (day TEXT PRIMARY KEY, volume INTEGER);
    CREATE TABLE IF NOT EXISTS mail (
      id TEXT PRIMARY KEY, payload TEXT, org INTEGER, wave INTEGER, day TEXT, sender TEXT);
    CREATE TABLE IF NOT EXISTS inbox (
      id TEXT PRIMARY KEY, org INTEGER, day TEXT, kind TEXT, contact TEXT, text TEXT);
    """)

    with conn:
        add_exhibits(conn)


def add_exhibits(conn: sqlite3.Connection) -> None:
    """Persist project exhibits for previously seeded awards and each newly released batch."""
    for a in conn.execute(
        "SELECT a.* FROM awards a LEFT JOIN project_exhibits p USING(org) WHERE p.org IS NULL"
    ).fetchall():
        conn.execute(
            "INSERT INTO project_exhibits VALUES(:org,:site,:work,:context,:milestone,:comparison_site)",
            {"org": a["org"], **fixture_brief(a)},
        )


def seed(conn: sqlite3.Connection, day: date, initial: bool) -> None:
    """Publish a daily batch, with a burst at startup and deterministic verification misses."""
    if conn.execute(
        "SELECT 1 FROM registry WHERE day=?", (day.isoformat(),)
    ).fetchone():
        return
    volume = 174 if initial else 15 + day.weekday() * 2
    offset = conn.execute("SELECT coalesce(max(org),0) FROM awards").fetchone()[0]
    with conn:
        for number in range(offset + 1, offset + volume + 1):
            i = number - 1
            sector, suffix, program, purpose, topic, roles = SECTORS[i % len(SECTORS)]
            place = PLACES[i // len(SECTORS) % len(PLACES)]
            group = i // (len(SECTORS) * len(PLACES))
            prefix = "" if group == 0 else MODIFIERS[(group - 1) % len(MODIFIERS)] + " "
            extension = (
                "" if group <= len(MODIFIERS) else f" {1 + group // len(MODIFIERS)}"
            )
            entity = f"{prefix}{place}{extension} {suffix}"
            domain = f"entity-{number}.example"
            award_id = f"SIM-{day.year}-{number:06d}"
            applicant = ""
            # A documented applicant can be the first contact. Some sources name nobody.
            for rank, role in enumerate(roles):
                if number % 23 == 0 and rank == 2:
                    continue
                person = f"{NAMES[(i + 5 * rank) % len(NAMES)]} {SURNAMES[(i // 3 + rank) % len(SURNAMES)]}"
                pid = f"p{number}-{rank}"
                if rank == 0 and number % 3 == 1:
                    applicant = person
                verdict = "invalid" if number % 29 == 0 and rank == 1 else "valid"
                conn.execute(
                    "INSERT INTO people VALUES(?,?,?,?,?,?,?)",
                    (
                        pid,
                        number,
                        person,
                        role,
                        f"contact{rank + 1}@{domain}",
                        verdict,
                        rank,
                    ),
                )
            conn.execute(
                "INSERT INTO awards VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    award_id,
                    number,
                    entity,
                    sector,
                    program,
                    (45 + (number * 29) % 330) * 1000,
                    purpose,
                    topic,
                    domain,
                    day.isoformat(),
                    applicant,
                    f"https://awards.example/records/{award_id}",
                ),
            )
        add_exhibits(conn)
        conn.execute("INSERT INTO registry VALUES(?,?)", (day.isoformat(), volume))
