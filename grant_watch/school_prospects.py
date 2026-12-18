"""Grant-owned school award research, with Monarch's won-opportunity customer rule.

Research starts from the indexed award and NCES identity. A saved customer-domain list is checked
before any ZoomInfo lookup. Results are candidates for review, never send authority.
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import TYPE_CHECKING

from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

from . import db, school_customer_domains, scoring, school_awards
from .db_common import UNCLAIMED_LEAD_PREDICATE
from .campaign import card, policy
from .enrich import zoominfo
from .record_semantics import semantics_for
from .reviewed_awards import is_reviewed_award


if TYPE_CHECKING:
    from .school_directory import Directory


class ResearchHold(ValueError):
    """Explain why a school cannot advance without claiming it is a noncustomer."""


@dataclass(frozen=True)
class School:
    """One awardee bound to a corroborated domain and current award event."""

    name: str
    state: str
    domain: str
    event_id: int
    enrollment: int | None = None


def school_for(
    conn: sqlite3.Connection,
    lead_id: int,
    today: date,
    *,
    site: Directory | None = None,
) -> School:
    """Reject unverified, expired, search-only and unbound awards before research."""
    row = db.get_lead(conn, lead_id)
    if row is None or not (
        (
            site
            or (
                row["nces_id"]
                and row["nces_website_status"] == "verified"
                and row["source"] != "usaspending-subaward:97.008"
            )
        )
        and row["status"] in {"new", "surfaced"}
        and not is_reviewed_award(row["source"])
        and semantics_for(row).asserts_award
        and row["current_event_verification_status"] == "verified"
        and card.safe_url(row["current_event_source_url"])
        and (
            school_awards.eligible(
                today,
                row["current_event_occurred_on"],
                row["source"],
                row["program"],
                row["current_event_type"],
                row["amount"],
                row["funds_end"],
                row["current_event_backfill"],
                row["current_event_suppressed"],
            )
            if site and not site.titles
            else not row["current_event_suppressed"]
            and not row["current_event_backfill"]
            and scoring.award_is_card_fresh(row["current_event_occurred_on"], today)
        )
    ):
        raise ResearchHold(
            "This lead needs a current, verified school award and NCES website."
        )
    if row["funds_end"] and str(row["funds_end"])[:10] < today.isoformat():
        raise ResearchHold("The recorded spending window has closed.")
    if not conn.execute(
        f"SELECT 1 FROM leads l WHERE l.id=? AND {UNCLAIMED_LEAD_PREDICATE}", (lead_id,)
    ).fetchone():
        raise ResearchHold("A rep has already claimed this lead.")
    proof = conn.execute(
        """SELECT o.source_locator,o.payload_hash,r.state FROM funding_events e
        JOIN source_observations o ON o.id=e.observation_id AND o.lead_id=e.lead_id
        JOIN leads l ON l.id=e.lead_id JOIN runs r ON r.id=l.last_confirmed_run_id
        WHERE e.id=? AND e.lead_id=? AND o.verification_status='verified' AND (?=0 OR (o.source=l.source AND o.source_item_id=l.source_item_id AND o.source_locator=e.source_locator))""",
        (row["current_event_id"], lead_id, int(site is not None)),
    ).fetchone()
    try:
        age = (today - date.fromisoformat(str(row["last_confirmed_at"])[:10])).days
    except ValueError:
        age = -1
    if (
        not proof
        or not proof["source_locator"]
        or not proof["payload_hash"]
        or proof["state"] != "complete"
        or not 0 <= age <= policy.OBSERVATION_FRESH_DAYS
    ):
        raise ResearchHold(
            "The source needs a fresh, complete confirmation of this award."
        )
    domain = (
        site.domain
        if site
        else (urlsplit(str(row["nces_website"])).hostname or "").removeprefix("www.")
    )
    if not re.fullmatch(r"[a-z0-9.-]+", domain) or not policy._registrable(domain):
        raise ResearchHold("The school website has no usable official domain.")
    return School(
        str(row["entity_name"]),
        str(row["state"]),
        domain,
        int(row["current_event_id"]),
        row["enrollment"],
    )


def clear_customer_check(school: School, recipient: str = "") -> None:
    """Hold an existing customer without calling Salesforce during research or sending."""
    try:
        domains = school_customer_domains.load_domains()
        hosts = [school.domain]
        if recipient:
            hosts.append(recipient.rpartition("@")[2])
        if any(school_customer_domains.blocks(host, domains) for host in hosts):
            raise ResearchHold("This domain belongs to an existing Monarch customer.")
    except school_customer_domains.CustomerListHold as exc:
        raise ResearchHold(str(exc)) from exc


def candidates(school: School) -> list[zoominfo.ZoomInfoContactMatch]:
    """Search the exact awardee for technology leadership, then the superintendent."""
    clear_customer_check(school)
    people: dict[str, zoominfo.ZoomInfoContactMatch] = {}
    for title in ("technology", "information technology", "superintendent"):
        for person in zoominfo.search_contacts(
            school.name, state=school.state, job_title=title
        ):
            if (
                person.company_name.casefold().strip() == school.name.casefold().strip()
                and person.first_name
                and person.last_name
                and person.has_email
                and zoominfo.PERSON_ID_RE.fullmatch(person.person_id)
                and re.search(
                    r"\b(director|chief|head|superintendent|manager|coordinator)\b",
                    person.job_title,
                    re.I,
                )
                and re.search(
                    r"\b(technology|IT|CTO|CIO|superintendent)\b",
                    person.job_title,
                    re.I,
                )
            ):
                people.setdefault(person.person_id, person)
    small = bool(
        school.enrollment
        and 0
        < school.enrollment
        <= int(os.getenv("GRANT_SCHOOL_SMALL_ENROLLMENT", "1000"))
    )
    return sorted(
        people.values(),
        key=lambda p: (
            ("superintendent" in p.job_title.casefold()) != small,
            p.person_id,
        ),
    )
