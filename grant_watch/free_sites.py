"""Free nonprofit site discovery for the review tracker. Never grants delivery authority."""

from __future__ import annotations

import argparse
import ipaddress
from functools import lru_cache
import json
import os
import re
import socket
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests
import urllib3
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from . import db, outreach_review as review, school_drip
from .state_codes import US_STATE_NAMES
from .sources.base import polite_get

AGENT = "GrantResearch/1.0 (https://monarchconnected.com)"
# Public starting pages only. Matching a name here does not verify a campus or a person.
PAGES = {
    ("NH", "Tower Hill Church"): "th.church/our-staff/",
    ("WY", "Highland Park Community Church of God"): "hpcc.church/about",
    ("IA", "Valley Evangelical Free Church of West Des Moines"): "valley.church/",
    ("MS", "Hawkins United Methodist Church"): "www.hawkinsumc.org/",
    ("TX", "The Woodlands Methodist Church"): "people.twmc.org/staff",
    ("GA", "St Martin's Episcopal School"): "www.stmartinschool.org/",
    ("MI", "St Joan of Arc School"): "stjoan.net/teachers",
    ("MI", "Heritage Church of Macomb"): "heritagechurch.com/who-we-are",
    ("MS", "First Baptist Church of Clinton Mississippi"): "www.fbclinton.org/",
    ("UT", "Autism Solutions Academy"): "autismsolutionsacademy.org/staff/",
    ("ID", "Holy Family Catholic School"): "hfcs-cda.org/about-hfcs/meet-the-team/",
    ("MS", "Presbyterian Christian School"): "pcsk12.org/",
    ("MS", "Nativity BVM School"): "www.nativitybvm.org/staff",
    ("OH", "Cincinnati Hebrew Day School"): "chdsonline.org/",
    ("RI", "Providence Hebrew Day School"): "phdschool.org/contact/",
    ("MT", "Billings Christian Schools"): "billingschristian.org/faculty-staff/",
    ("KY", "Walden School"): "walden-school.org/faculty",
    ("UT", "Japanese Church of Christ"): "jccslc.org/about/",
    ("UT", "Masonic Temple Association"): "slcmasonictemple.com/contact-us/",
    ("TX", "St Luke Community United Methodist Church"): "slcumc.org/staff",
    ("ID", "Roman Catholic Diocese of Boise"): "www.dioceseofboise.org/chancery",
    ("NH", "Temple Beth Abraham"): "www.tbanashua.org/",
    ("TX", "Lakeridge Methodist Church of Lubbock Texas"): "lakeridgegmc.org/staff",
    ("DE", "Congregation Beth Sholom of Dover"): "www.cbsdover.net/",
    ("TX", "Congregation Beth Rambam"): "www.bethrambam.org/contact",
    ("MS", "Wells Memorial United Methodist Church"): "www.wellschurch.org/our-staff",
    (
        "AL",
        "Magic City Acceptance Academy Charter School",
    ): "www.magiccityacceptanceacademy.org/contact-us",
    ("ND", "Missouri Valley Montessori School"): "mvmpreschool.org/team/",
    ("MI", "Genesee Christian School"): "geneseechristianschool.com/staff/",
    (
        "SD",
        "Aberdeen Catholic School System",
    ): "www.aberdeenroncalli.org/about/staff-directory",
    ("SD", "Rapid City Catholic School System"): "www.rccss.org/apps/contact/",
    (
        "IL",
        "Bernard Zell Anshe Emet Day School",
    ): "www.bernardzell.org/about-us/contact-us",
    ("DE", "St Edmonds Academy"): "lancers.org/faculty-and-staff/",
    ("MT", "Saint Andrew School"): "standrewschool.org/contact/",
    ("NY", "Hebrew Academy of Long Beach"): "www.halb.org/",
}
SEEDS = {
    (state, review._key(name)): "https://" + path
    for (state, name), path in PAGES.items()
}


@lru_cache(maxsize=1)
def school_sites(today: date) -> dict[tuple[str, str], str]:
    """Get organization URLs only once per job. Never request contacts or infer an award."""
    try:
        rows = polite_get(
            "https://opendata.usac.org/resource/jp7a-89nd.json",
            {
                "$select": "billed_entity_name,billed_entity_state,website_url",
                "$where": f"funding_year >= '{today.year - 1}' AND website_url IS NOT NULL AND applicant_type='School'",
                "$limit": 20000,
            },
        ).json()
        if not isinstance(rows, list) or len(rows) >= 20000:
            raise ValueError("Incomplete website directory")
        options: dict[tuple[str, str], set[str]] = {}
        for row in rows:
            name = review._key(row.get("billed_entity_name") or "")
            state = row.get("billed_entity_state")
            url = (row.get("website_url") or "").lower().strip()
            if (
                name
                and state in US_STATE_NAMES
                and re.fullmatch(r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,63}/?", url)
            ):
                host = re.sub("^https?://", "", url).rstrip("/")
                options.setdefault((state, name), set()).add("https://" + host + "/")
        return {
            key: next(iter(urls)) for key, urls in options.items() if len(urls) == 1
        }
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        print("Public school website directory unavailable.")
        return {}


class SearchPause(RuntimeError):
    """Stop a batch if the public directory requests backoff."""


def lookup(name: str, state: str) -> str:
    """Accept one unambiguous state-matched Wikidata official website as a candidate only."""
    if state not in US_STATE_NAMES:
        return ""

    def api(**params: str) -> dict[str, object]:
        """Use only public awardee names, no customer data, terms, keys or model calls."""
        time.sleep(1)
        result = requests.get(
            "https://www.wikidata.org/w/api.php",
            params=dict(params, format="json", maxlag="5"),
            headers={"User-Agent": AGENT},
            timeout=12,
            allow_redirects=False,
        )
        if result.status_code != 200 or "error" in result.json():
            raise SearchPause("Wikidata unavailable")
        return result.json()

    query = re.sub(r"\b(?:INC|CORP|LLC)\b\.?", "", name, flags=re.I).strip(" ,.")
    if not query:
        return ""
    results = api(action="wbsearchentities", search=query, language="en", limit="10")
    ids = {
        item["id"]
        for item in results["search"]
        if review._key(item["label"]) == review._key(name)
        and re.search(
            r"\b" + US_STATE_NAMES[state] + r"\b", item.get("description", ""), re.I
        )
        and re.fullmatch("Q[0-9]+", item["id"])
    }
    if len(ids) != 1 or "search-continue" in results:
        return ""
    claims = api(action="wbgetclaims", entity=ids.pop(), property="P856")["claims"]
    urls = {
        c["mainsnak"]["datavalue"]["value"]
        for c in claims.get("P856", [])
        if c["rank"] != "deprecated"
        and "P582" not in c.get("qualifiers", {})
        and c["mainsnak"]["snaktype"] == "value"
    }
    if len(urls) != 1:
        return ""
    # Never follow paths, credentials, queries or ports obtained from search results.
    url = urls.pop()
    if not re.fullmatch(r"https?://[a-zA-Z0-9.-]+/?", url):
        return ""
    return "https://" + urlsplit(url).hostname + "/"


def read_page(url: str) -> bytes:
    """Use pinned public IPv4 with certificate validation and no redirects, cookies or proxy."""
    parts = urlsplit(url)
    if not parts.path:
        url += "/"
        parts = urlsplit(url)
    host = parts.hostname or ""
    if not re.fullmatch(
        r"https://(?:[a-z0-9-]+\.)+[a-z]{2,63}/[a-zA-Z0-9/_-]*", url
    ) or host.endswith((".local", ".internal", ".localhost", ".test", ".invalid")):
        raise ValueError("Invalid public site")
    addresses = {
        info[4][0]
        for info in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    }
    if not addresses or any(
        not ipaddress.ip_address(ip).is_global or ipaddress.ip_address(ip).is_multicast
        for ip in addresses
    ):
        raise ValueError("Non-public address")
    with urllib3.HTTPSConnectionPool(
        sorted(addresses)[0],
        port=443,
        server_hostname=host,
        assert_hostname=host,
        cert_reqs="CERT_REQUIRED",
        timeout=urllib3.Timeout(connect=4, read=7),
    ) as pool:

        def fetch(path: str, limit: int) -> bytes:
            """Reject redirects, oversized, compressed or non-page responses."""
            with pool.urlopen(
                "GET",
                path,
                headers={
                    "Host": host,
                    "User-Agent": AGENT,
                    "Accept-Encoding": "identity",
                },
                redirect=False,
                retries=False,
                preload_content=False,
            ) as res:
                if path == "/robots.txt" and res.status == 404:
                    return b""
                if (
                    res.status != 200
                    or res.headers.get("Content-Encoding", "identity") != "identity"
                    or not res.headers.get("Content-Type", "")
                    .lower()
                    .startswith(("text/html", "text/plain"))
                ):
                    raise ValueError("Page unavailable")
                data = res.read(limit + 1, decode_content=False)
                if len(data) > limit:
                    raise ValueError("Page too large")
                return data

        rules = RobotFileParser()
        rules.parse(fetch("/robots.txt", 256000).decode("utf8").splitlines())
        if (
            not rules.can_fetch(AGENT, url)
            or rules.request_rate(AGENT)
            or (rules.crawl_delay(AGENT) or 0) > 10
        ):
            raise ValueError("Site policy hold")
        time.sleep(max(1, rules.crawl_delay(AGENT) or 0))
        return fetch(parts.path, 2000000)


def inspect_page(url: str, page: bytes) -> str:
    """Count published same-domain staff leads without retaining or guessing personal addresses."""
    soup = BeautifulSoup(page, "html.parser")
    domain = urlsplit(url).hostname.removeprefix("www.")
    emails = set()
    roles = set()
    for link in soup.select('a[href^="mailto:"]'):
        email = link["href"][7:].partition("?")[0].strip().lower()
        if not re.fullmatch(r"[a-z0-9._+-]+@" + re.escape(domain), email):
            continue
        emails.add(email)
        block = link.find_parent(["tr", "li", "article", "div", "p"])
        if block:
            text = block.get_text(" ", strip=True)
            if (
                len(text) < 350
                and len(block.select('a[href^="mailto:"]')) == 1
                and re.search(
                    r"\b(?:operations|security|facilities|technology|IT) (?:manager|coordinator|director)\b|\bdirector of (?:operations|security|facilities|technology)\b",
                    text,
                    re.I,
                )
            ):
                roles.add(email)
    return f"Review only • {len(emails)} published addresses, {len(roles)} possible role matches"


def saved(today: date) -> dict[str, dict[str, str]]:
    """Expire old observations and keep research separate from all sending inputs."""
    if not os.getenv("GRANT_SITE_CACHE"):
        return {}
    path = Path(os.environ["GRANT_SITE_CACHE"])
    if not path.is_absolute() or not path.exists():
        return {}
    from .paid_provider_authority import _private_file

    _private_file(path)
    return {
        key: row
        for key, row in json.loads(path.read_text()).items()
        if timedelta(0) <= today - date.fromisoformat(row["date"]) < timedelta(days=7)
    }


def run(today: date, limit: int) -> None:
    """Prioritize direct sites, then newest uncached awards. Write after every lookup."""
    path = Path(os.environ["GRANT_SITE_CACHE"])
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("Private site cache required")
    cache = saved(today)
    with closing(db.connect_readonly()) as conn:
        rows = review.research(conn, today, *review._customers(), limit=None)
    starts = {**school_sites(today), **SEEDS}
    checked = 0
    seen_hosts: set[str] = set()
    for row in sorted(
        rows, key=lambda r: (r["state"], review._key(r["entity_name"])) not in starts
    ):
        if row["source"] in {"usaspending:16.071", "usaspending:16.710"}:
            continue
        if checked >= limit:
            break
        name, state = row["entity_name"], row["state"]
        key = row["source"] + "|" + state + "|" + review._key(name)
        url = starts.get((state, review._key(name)), "")
        if key in cache and (not url or cache[key]["url"] == url):
            continue
        status = "No unique site found"
        try:
            url = url or lookup(name, state)
            if url:
                host = urlsplit(url).hostname
                if not host or host in seen_hosts:
                    raise ValueError("Host budget reached")
                seen_hosts.add(host)
                status = inspect_page(url, read_page(url))
        except SearchPause:
            print("Public directory paused, keeping prior results.")
            break
        except Exception as exc:
            status = "Research hold • " + type(exc).__name__
        cache[key] = dict(date=today.isoformat(), status=status, url=url)
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
            json.dump(cache, tmp)
        os.replace(tmp.name, path)
        checked += 1
    print(
        "Reviewed",
        checked,
        "cached",
        len(cache),
        "candidate sites",
        sum(bool(c["url"]) for c in cache.values()),
    )


def main() -> None:
    """Run under flock. Default preview does not contact any site."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--limit", type=int, default=40, choices=range(1, 51))
    args = parser.parse_args()
    if args.execute:
        load_dotenv()
        run(datetime.now(school_drip.PACIFIC).date(), args.limit)
    else:
        print("Preview only. Free public directory review.")


if __name__ == "__main__":
    main()
