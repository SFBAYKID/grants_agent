"""Free research cannot infer identity or expand the send queue."""

from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock
import pytest
from grant_watch import free_sites as sites


def test_counts() -> None:
    """Count only unique, same-site mailboxes and retain no contact details."""
    body = b"""<div>IT Manager <a href="mailto:it@school.org?subject=test">Pat</a></div>
    <a href="mailto:it@school.org">Pat</a><a href="mailto:other@external.org">Alex</a>"""
    result = sites.inspect_page("https://school.org/", body)
    assert "1 published" in result and "1 possible" in result and "@" not in result


def test_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject private resolutions, credentials, non-HTTPS URLs and untrusted ports before HTTP."""
    monkeypatch.setattr(
        sites.socket,
        "getaddrinfo",
        Mock(return_value=[(0, 0, 0, 0, ("127.0.0.1", 443))]),
    )
    for url in (
        "https://host.org/",
        "http://example.org/",
        "https://me@host.org/",
        "https://host.org:444/",
    ):
        with pytest.raises(ValueError):
            sites.read_page(url)


def test_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject multiple same-state names and stop on service backoff."""
    monkeypatch.setattr(sites.time, "sleep", Mock())
    row = dict(id="Q4", label="Example School", description="school in Ohio")
    claim = {
        "rank": "normal",
        "mainsnak": {"snaktype": "value", "datavalue": {"value": "http://example.org"}},
    }
    get = Mock(
        side_effect=[
            Mock(status_code=200, json=lambda: {"search": [row]}),
            Mock(status_code=200, json=lambda: {"claims": {"P856": [claim]}}),
            Mock(status_code=200, json=lambda: {"search": [row, dict(row, id="Q5")]}),
            Mock(status_code=429),
        ]
    )
    monkeypatch.setattr(sites.requests, "get", get)
    assert sites.lookup("Example School", "OH") == "https://example.org/"
    assert not sites.lookup("Example School", "OH")
    with pytest.raises(sites.SearchPause):
        sites.lookup("Example School", "OH")


def test_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cache misses and matches, resuming after the seven-day cutoff."""
    monkeypatch.setenv("GRANT_SITE_CACHE", str(tmp_path / "sites.json"))
    monkeypatch.setattr(sites.db, "connect_readonly", Mock())
    monkeypatch.setattr(sites.review, "_customers", Mock(return_value=(set(), set())))
    monkeypatch.setattr(
        sites.review,
        "research",
        Mock(
            return_value=[
                dict(entity_name="Example School", state="TX", source="fixture")
            ]
        ),
    )
    monkeypatch.setattr(sites, "school_sites", Mock(return_value={}))
    lookup = Mock(return_value="")
    monkeypatch.setattr(sites, "lookup", lookup)
    today = date(2026, 12, 17)
    sites.run(today, 1)
    sites.run(today, 1)
    lookup.assert_called_once()
    assert not sites.saved(today + timedelta(days=7))


def test_school_websites_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """No contact fields, ambiguous domains, query paths or duplicate directory calls."""
    sites.school_sites.cache_clear()
    data = [
        dict(billed_entity_name=name, billed_entity_state="TX", website_url=url)
        for name, url in [
            ("School A", "www.A.edu"),
            ("School B", "other.org"),
            ("School B", "second.org"),
            ("School C", "https://blocked.org/?x=1"),
        ]
    ]
    get = Mock(return_value=Mock(json=lambda: data))
    monkeypatch.setattr(sites, "polite_get", get)
    try:
        for _ in range(2):
            assert sites.school_sites(date(2026, 12, 18)) == {
                ("TX", "schoola"): "https://www.a.edu/"
            }
        get.assert_called_once()
        assert (
            get.call_args.args[1]["$select"]
            == "billed_entity_name,billed_entity_state,website_url"
        )
    finally:
        sites.school_sites.cache_clear()
