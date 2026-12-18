"""Corroborate awardees and public professional contacts without paid discovery or models."""

from __future__ import annotations

import re
import sqlite3
from datetime import date
from urllib.parse import urljoin, urlsplit

import urllib3
from bs4 import BeautifulSoup, Tag

from . import free_sites, outreach_review, school_customer_domains
from .campaign.policy import _registrable
from .enrich import nces
from .school_prospects import ResearchHold
from .sources import usaspending as usa
from .state_codes import US_STATE_NAMES

SUB = "usaspending-subaward:97.008"
PRIME = {"usaspending:16.071", "usaspending:16.710"}
BASE = "https://www.usaspending.gov/award/"
ABBREV = {
    "east": "e",
    "west": "w",
    "north": "n",
    "south": "s",
    "street": "st",
    "road": "rd",
    "freeway": "fwy",
    "avenue": "ave",
    "drive": "dr",
    "boulevard": "blvd",
    "lane": "ln",
    "parkway": "pkwy",
}
FUNCTIONS = (
    "facilities",
    "security",
    "operations",
    "technology",
    "information technology",
    "it",
)
# Starting paths never identify a person. Each site must first match live
# NCES evidence, then identify the awardee on the exact published host.
DEPARTMENTS = {
    "www.commerceisd.org": "/departments/technology",
    "www.livingstonisd.com": "/administration",
    "www.wwayne.k12.in.us": "/technology",
    "www.danville.k12.in.us": "/departments/technology/staff",
    "www.nettletonschools.net": "/supportservicesdirectory",
    "www.sisd.org": "/departments/technology/technology-director",
    "www.fremont.net": "/departments/operations/",
    "www.worthington.k12.oh.us": "/departments/facilities",
    "www.sabinalisd.net": "/staff-directory",
    "www.susd.k12.or.us": "/superintendent-office/",
    "www.lorainschools.org": "/departments/operations",
    "www.geneseocsd.org": "/technology-home",
    "www.greensburgsalem.org": "/about/administration",
    "www.whitnall.com": "/district-link/about/business-services/facilities",
    "www.sheridan.k12.or.us": "/our-district/contact-us/",
    "www.kentoncityschools.org": "/kcs_staff/brett-purcell/",
    "www.clintondaleschools.net": "/departments/technology",
    "www.mounthorebschools.org": "/district/departments/technology-services",
    "www.shontoprep.org": "/page/tech-department",
    "www.gobles.org": "/page/key-contacts/",
    "www.riddleschooldistrict.com": "/staff",
    "www.maschiefs.org": "/Staff",
    "www.greatriverschool.org": "/staff-faculty-directory-org-chart",
    "www.floyd.kyschools.us": "/technology-home",
    "www.northtippah.org": "/departments/technology-office",
}
EXECUTIVES = {
    "superintendent",
    "superintendent of schools",
    "head of school",
    "executive director",
    "senior pastor",
}


def words(value: str) -> str:
    """Compare full words and common street abbreviations without fuzzy matching."""
    return " ".join(ABBREV.get(w, w) for w in re.findall("[a-z0-9]+", value.lower()))


def validate_source(row: sqlite3.Row) -> None:
    """Reject ambiguous program, parent, end recipient or award date bindings."""
    item = row["source_item_id"]
    parent, _, locator = item.partition(":")
    if not (
        row["state"] in US_STATE_NAMES
        and row["current_event_type"] == "award_obligated"
        and row["current_event_date_precision"] == "day"
        and row["current_event_source_url"].startswith(BASE)
    ):
        raise ResearchHold("Missing dated award.")
    if row["source"] == SUB:
        if (
            row["program"] != "NSGP"
            or row["nces_id"]
            or not re.fullmatch(r"ASST_NON_[A-Za-z0-9-]+_[0-9]+", parent)
            or not locator
            or locator != row["current_event_source_locator"]
            or row["current_event_source_url"] != BASE + parent
        ):
            raise ResearchHold("Subaward identity mismatch.")
    elif not (
        row["source"] in PRIME
        and row["program"] == "SVPP"
        and item == row["current_event_source_locator"]
        and row["nces_id"]
        and row["nces_website_status"] == "verified"
        and nces._exact_detail_source(
            row["nces_website_source_url"] or "", row["nces_id"]
        )
    ):
        raise ResearchHold("Missing official district identity.")


def recipient_address(row: sqlite3.Row) -> str:
    """Re-read the exact subaward and recipient location. A state filter alone proves nothing."""
    parent, locator = row["source_item_id"].split(":", 1)
    filters = {
        "award_type_codes": ["02", "03", "04", "05"],
        "program_numbers": [usa.NSGP_CFDA],
        "recipient_locations": [{"country": "USA", "state": row["state"]}],
        "award_ids": [parent.split("_")[2]],
        "time_period": [
            {"start_date": usa.TIME_FLOOR, "end_date": date.today().isoformat()}
        ],
    }
    matches = []
    for page in range(1, usa.MAX_PAGES + 1):
        response = usa.polite_post(
            usa.API_URL,
            {
                "filters": filters,
                "fields": [
                    "Sub-Award ID",
                    "Sub-Awardee Name",
                    "Sub-Award Date",
                    "Sub-Award Amount",
                    "Sub-Recipient Location",
                    "prime_award_generated_internal_id",
                ],
                "limit": 100,
                "page": page,
                "subawards": True,
            },
        ).json()
        for award in response["results"]:
            if (
                award["prime_award_generated_internal_id"] == parent
                and str(award["Sub-Award ID"]) == locator
            ):
                matches.append(award)
        if response["page_metadata"]["hasNext"] is False:
            break
    else:
        raise ResearchHold("Subaward pagination incomplete.")
    if len(matches) != 1:
        raise ResearchHold("No unique subaward record.")
    award = matches[0]
    loc = award["Sub-Recipient Location"]
    if not (
        award["Sub-Awardee Name"].strip().casefold()
        == row["entity_name"].strip().casefold()
        and award["Sub-Award Date"] == row["current_event_occurred_on"]
        and float(award["Sub-Award Amount"]) > 0
        and loc["location_country_code"] == "USA"
        and loc["state_code"] == row["state"]
        and loc["city_name"]
        and re.fullmatch(r"\d{5}", loc["zip5"])
        and re.match(r"^\d+\s+\S+", loc["address_line1"])
    ):
        raise ResearchHold("Unconfirmed subrecipient location or date.")
    return words(
        " ".join(loc[k] for k in ("address_line1", "city_name", "state_code", "zip5"))
    )


def candidate_domain(row: sqlite3.Row, url: str) -> str:
    """Validate the search source again rather than authorizing a cached hostname."""
    validate_source(row)
    if row["source"] == SUB:
        state, name = row["state"], row["entity_name"]
        key = state, outreach_review._key(name)
        expected = (
            free_sites.SEEDS.get(key)
            or free_sites.school_sites(date.today()).get(key)
            or free_sites.lookup(name, state)
        )
    else:
        official = nces.fetch_official_website(row["nces_id"])
        expected = (
            official.website
            if official.status == "verified" and official.website == row["nces_website"]
            else ""
        )
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    if (
        not url
        or url != expected
        or not _registrable(host)
        or _registrable(host) in school_customer_domains.EXCLUDED
    ):
        raise ResearchHold("Missing corroborated website.")
    return host


def identity(row: sqlite3.Row, soup: BeautifulSoup) -> str:
    """Bind the site's own name and full address or the exact NCES district website."""
    text = " " + words(soup.get_text(" ", strip=True)) + " "
    name = words(
        re.sub(
            r"\b(?:incorporated|inc|llc|corp)\.?$", "", row["entity_name"], flags=re.I
        )
    )
    if len(name.split()) < 2:
        raise ResearchHold("Insufficient organization name.")
    expanded = text.replace(" umc ", " united methodist church ")
    if row["source"] in PRIME:
        name = (
            (" " + name + " ")
            .replace(" isd ", " independent school district ")
            .replace(" usd ", " unified school district ")
            .strip()
        )
        # NCES also confirms the exact district and host. Normalize common
        # district labels, but retain every unique name word and jurisdiction.
        if re.search(r" school district #[0-9]+$", row["entity_name"], re.I):
            name = re.sub(r" school district [0-9]+$", " school district", name)
        expanded = expanded.replace(" isd ", " independent school district ").replace(
            " usd ", " unified school district "
        )
    if f" {name} " not in expanded:
        raise ResearchHold("Organization name not confirmed.")
    if row["source"] == SUB:
        address = recipient_address(row)
        if f" {address} " not in text:
            raise ResearchHold("Subrecipient street, city, state and ZIP must match.")
        return address
    return "NCES " + row["nces_id"]


def level(title: str) -> tuple[str, int, int] | None:
    """Accept only exact operational job titles. Managers precede coordinators."""
    value = title.casefold().removeprefix("district ")
    if value in {
        "buildings & grounds manager",
        "buildings and grounds manager",
        "facilities & operations manager",
        "facilities and operations manager",
        "operations & facilities manager",
    }:
        return "facilities", 1, 0
    if value in {
        "school safety coordinator",
        "safety and security coordinator",
        "safety & security coordinator",
    }:
        return "security", 1, 1
    if value in {"facility and maintenance manager", "facilities operations manager"}:
        return "facilities", 1, 0
    if value in EXECUTIVES:
        return "executive", 3, 0
    for team in FUNCTIONS:
        if value in (team + " manager", team + " coordinator"):
            return team, 1, int(value.endswith("coordinator"))
        if value in (team + " director", "director of " + team):
            return team, 2, 0
    return None


def person(link: Tag, domain: str) -> dict[str, str] | None:
    """Require an unambiguous single visible role, full name and matching literal work mailto."""
    email = str(link.get("href", ""))[7:].lower()
    if not re.fullmatch(r"[a-z0-9._-]+@" + re.escape(domain), email):
        return None
    visible = link.get_text(" ", strip=True).lower()
    if "@" in visible and visible != email:
        return None
    for parent in list(link.parents)[:6]:
        if parent.name not in {"div", "li", "article", "tr", "section", "p"}:
            continue
        if (
            len(parent.select('a[href^="mailto:"]')) != 1
            or len(parent.get_text(" ", strip=True)) > 350
        ):
            break
        lines = [" ".join(t.split()) for t in parent.stripped_strings]
        lines = [
            re.sub(r" +\d{3}-\d{3}-\d{4}(?: (?:x|ext\.?) *\d+)?$", "", line)
            for line in lines
        ]
        # Some district contact cards use "First Last, Job Title" on one line.
        lines = [
            part
            for line in lines
            for part in (
                line.rsplit(", ", 1)
                if ", " in line and level(line.rsplit(", ", 1)[1])
                else [line]
            )
        ]
        roles = [t for t in lines if level(t)]
        if not roles:
            continue
        if len(roles) != 1 or lines.index(roles[0]) == 0:
            return None
        name = re.sub(
            r"^(?:(?:Dr|Rev|Mr|Mrs|Ms)\.\s+)+", "", lines[lines.index(roles[0]) - 1]
        )
        if not re.fullmatch(
            r"[A-Za-z][A-Za-z'-]{1,29}(?: [A-Za-z][A-Za-z'-]{1,29}){1,3}", name
        ):
            return None
        first, last = name.lower().split()[0], name.lower().split()[-1]
        local = re.sub("[^a-z]", "", email.split("@")[0])
        family = re.sub("[^a-z]", "", last)
        if not (
            visible == email and email.split("@")[0] == first[0] + last[0]
        ) and local not in {
            first + family,
            first[0] + family,
            family + first[0],
            family + first,
        }:
            return None
        return dict(name=name, first=name.split()[0], title=roles[0], email=email)
    return None


def select(contacts: list[dict[str, str]], church: bool) -> list[dict[str, str]]:
    """Prefer a manager, fall back to one director and skip absent roles."""
    candidates = {}
    for p in contacts:
        rank = level(p["title"])
        if rank:
            candidates.setdefault(rank, []).append(p)
    for team in FUNCTIONS:
        leads = candidates.get((team, 1, 0)) or candidates.get((team, 1, 1))
        if leads:
            break
    else:
        leads = [
            p for (_, rank, _), group in candidates.items() if rank == 2 for p in group
        ]
        if not leads:
            raise ResearchHold("No named operating lead.")
        team = ""
    if len(leads) != 1:
        raise ResearchHold("Ambiguous operational lead.")
    people = [leads[0]]
    heads = candidates.get((team, 2, 0), [])
    executives = [
        p
        for p in candidates.get(("executive", 3, 0), [])
        if (
            p["title"].lower() in {"senior pastor", "executive director"}
            if church
            else p["title"].lower() != "senior pastor"
        )
    ]
    for group in [heads, executives] if heads else [executives]:
        if len(group) != 1 or any(
            p["email"] == group[0]["email"]
            or p["name"].casefold() == group[0]["name"].casefold()
            for p in people
        ):
            break
        people.append(group[0])
    return people


def staff(row: sqlite3.Row, url: str, domain: str) -> list[dict[str, str]]:
    """Visit the corroborated campus and at most two same-host staff links. Never execute scripts."""
    host = urlsplit(url).hostname or ""
    pages = [
        urljoin(url, DEPARTMENTS[host])
        if row["source"] in PRIME and host in DEPARTMENTS
        else url
    ]
    found: dict[tuple[str, str, str], dict[str, str]] = {}
    listed_lead = False
    for index, page in enumerate(pages):
        try:
            raw = free_sites.read_page(page)
        except (OSError, urllib3.exceptions.HTTPError, ValueError) as exc:
            reason = (
                "Site policy hold."
                if str(exc) == "Site policy hold"
                else "Official website unavailable or unsupported."
            )
            raise ResearchHold(reason) from None
        soup = BeautifulSoup(raw, "html.parser")
        # React streams visible page sections in hidden containers until its
        # matching boundary is ready. Require the literal pair, never execute JS.
        for segment in soup.select("div[hidden][id]"):
            key = str(segment["id"])
            if (
                re.fullmatch(r"S:[a-f0-9]+", key)
                and f'$RC("B:{key[2:]}","{key}")'.encode() in raw
                and soup.find("template", id="B:" + key[2:])
            ):
                del segment["hidden"]
        for node in soup.select(
            'script,style,noscript,template,[hidden],[aria-hidden="true"]'
        ):
            node.decompose()
        if index == 0:
            proof = identity(row, soup)
            for link in soup.select("a[href]"):
                target = urljoin(page, link["href"]).split("#")[0]
                if (
                    len(pages) < 3
                    and target not in pages
                    and urlsplit(target).netloc == urlsplit(url).netloc
                    and re.fullmatch(r"https://[a-z0-9.-]+/[a-zA-Z0-9/_-]+", target)
                    and re.fullmatch(
                        r"(?:our |meet the |district |faculty (?:and|&) )?(?:staff|team|staff directory|directory|leadership|administration|technology|facilities|operations|safety (?:and|&) security)",
                        link.get_text(" ", strip=True),
                        re.I,
                    )
                ):
                    pages.append(target)
        listed_lead |= any(
            rank[1] == 1
            for line in soup.stripped_strings
            if (rank := level(" ".join(line.split()).rsplit(", ", 1)[-1]))
        )
        for anchor in soup.select('a[href^="mailto:"]'):
            p = person(anchor, domain)
            if p:
                key = (p["name"], p["title"], p["email"])
                found.setdefault(
                    key,
                    dict(
                        p,
                        evidence=page,
                        campus=proof,
                        award=row["source_item_id"],
                        origin=url,
                    ),
                )
        if any(level(p["title"])[1] == 1 for p in found.values()):
            break
    if listed_lead and not any(level(p["title"])[1] == 1 for p in found.values()):
        raise ResearchHold("Published operating lead needs verification.")
    return select(
        list(found.values()),
        bool(
            re.search(
                r"\b(?:church|parish|cathedral|diocese|synagogue|temple|mosque|congregation)\b",
                row["entity_name"],
                re.I,
            )
        ),
    )
