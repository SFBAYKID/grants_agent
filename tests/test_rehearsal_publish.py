"""Offline checks for the synthetic campaign publisher, durable receipts, and native imports."""

from __future__ import annotations

import io
import sqlite3
import shutil
import socket
from dataclasses import replace
from uuid import uuid4
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook

from grant_watch import rehearsal_publish as pub
from grant_watch import rehearsal_publication_guard as guard
from grant_watch import rehearsal_report


def _report() -> dict:
    """Return day-one and historical simulated human replies plus a nonhuman ledger entry."""
    tabs = {name: [["Heading", "Details"], ["Fixture", "=1+1"]] for name in pub.TABS}
    tabs["Responses"] += [
        ["Automatic response", "Out of office"],
        ["Bounce", "Undeliverable"],
    ]
    example = dict(
        entity="Test School",
        wave=1,
        sender="kerry",
        to="test@example.invalid",
        cc="",
        subject="Campus doors",
        body="Hello Deb,\n\nHow are the doors?",
        status="Simulated",
        date="2026-11-30",
    )
    past = dict(
        id="old",
        entity="Test School",
        sender="kerry",
        contact="Deb",
        text="Thanks",
        date="2026-11-27",
    )
    today = dict(past, id="today", text="Yes <@TEST>!", date="2026-11-30")
    return dict(
        as_of="2026-11-30",
        simulation=True,
        title="Grant outreach rehearsal",
        summary="Three simulated emails.",
        tabs=tabs,
        examples=[example],
        replies=[past, today],
    )


class FakeRemote:
    """Persist accepted remote operations across retries, including simulated response loss."""

    def __init__(self) -> None:
        """Initialize the provider stores and outbound call histories."""
        self.files: dict[str, str] = {}
        self.messages: dict[str, str] = {}
        self.posts: list[tuple[str, str, str, str]] = []
        self.uploads: list[tuple[str, str]] = []
        self.stamps: dict[str, guard.RemoteStamp] = {}
        self.owner = ""
        self.day = ""
        self.digests: dict[str, str] = {}
        self.fail_after = ""
        self.slack = MagicMock()
        self.slack.chat_getPermalink.return_value = {
            "permalink": "https://monarch.slack.com/archives/playground/test"
        }

    def file_stamp(self, kind: str) -> guard.RemoteStamp | None:
        """Read the durable ownership and watermark on an accepted artifact."""
        return self.stamps.get(kind) if kind in self.files else None

    def root_stamp(self, known_ts: str) -> guard.RemoteStamp | None:
        """Read the remote root's stamp, independently of local receipts."""
        return self.stamps.get("root")

    def write_file(self, kind: str, data: bytes, file_id: str) -> str:
        """Permit only valid source Office bytes and record the resulting identity."""
        assert data[:2] == b"PK"
        self.uploads.append((kind, file_id))
        self.files[kind] = file_id or f"id-{kind}"
        self.stamps[kind] = guard.RemoteStamp(
            self.files[kind], self.owner, self.day, self.digests[kind]
        )
        if self.fail_after == kind:
            self.fail_after = ""
            raise TimeoutError(kind)
        return self.files[kind]

    def find_message(self, key: str, thread: str) -> str:
        """Return a previously accepted exact marker."""
        return self.messages.get(key, "")

    def write_message(self, key: str, text: str, ts: str, thread: str) -> str:
        """Record one post or targeted edit."""
        self.posts.append((key, text, ts, thread))
        self.messages[key] = ts or f"10.{len(self.posts)}"
        if not thread:
            self.stamps["root"] = guard.RemoteStamp(
                self.messages[key], self.owner, self.day, self.digests["root"]
            )
        if self.fail_after == key:
            self.fail_after = ""
            raise TimeoutError(key)
        return self.messages[key]


@pytest.fixture
def setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, dict, FakeRemote]:
    """Bind the simulator snapshot and outbound clients to isolated local fixtures."""
    path = tmp_path / "campaign.sqlite3"
    owner = str(uuid4())
    monkeypatch.setenv("GRANT_REHEARSAL_PUBLICATION_ID", owner)
    monkeypatch.setenv(
        "GRANT_REHEARSAL_PUBLISH_AUTHORITY", f"{socket.gethostname()}:{path.resolve()}"
    )
    with sqlite3.connect(path) as conn:
        conn.execute(f"PRAGMA application_id={pub.CAMPAIGN_ID}")
        conn.execute(
            "CREATE TABLE rehearsal_identity(singleton INTEGER PRIMARY KEY, publication_id TEXT)"
        )
        conn.execute("INSERT INTO rehearsal_identity VALUES(1,?)", (owner,))
    report = _report()
    remote = FakeRemote()
    monkeypatch.setattr(rehearsal_report, "build_report", lambda _: deepcopy(report))
    monkeypatch.setattr(pub, "_destinations", lambda: remote)
    return path, report, remote


def test_preview_is_offline_and_rejects_non_simulation(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default checks inputs without any receipt tables, lock file, or network clients."""
    path, report, _ = setup
    monkeypatch.setattr(
        pub, "_destinations", lambda: pytest.fail("external client on dry-run")
    )
    assert pub.publish_report(path)["dry_run"]
    assert pub.main(["--db", str(path), "--dry-run"]) == 0
    assert sorted(f.name for f in path.parent.iterdir()) == ["campaign.sqlite3"]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == [
            ("rehearsal_identity",)
        ]
    with pytest.raises(pub.PublicationHold, match="differs"):
        pub.publish_report(path, dict(report, title="Other"), live=True)
    report["simulation"] = False
    with pytest.raises(pub.PublicationHold, match="report"):
        pub.publish_report(path)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA application_id=0")
    with pytest.raises(pub.PublicationHold, match="dedicated"):
        pub.publish_report(path, live=True)


def test_updates_one_card_and_threads_only_human_responses(setup: tuple) -> None:
    """Same-day replays are silent. The next tick refreshes artifacts/card and posts one reply."""
    path, report, remote = setup
    first = pub.publish_report(path, live=True)
    assert first["channel"] == "C0B02721MNK"
    assert first["root_ts"] == "10.1" and first["thread_alerts"] == 2
    assert remote.uploads == [("sheet", ""), ("doc", "")]
    assert [row[-1] for row in remote.posts] == ["", "10.1", "10.1"]
    assert "earlier human reply" in remote.posts[1][1]
    assert "&lt;@TEST&gt;" in remote.posts[2][1]
    assert "Out of office" not in str(remote.posts)
    assert pub.publish_report(path, live=True) == first
    assert len(remote.posts) == 3 and len(remote.uploads) == 2
    report.update(as_of="2026-12-01", summary="Another simulated day.")
    report["tabs"]["Overview"].append(["New", "Row"])
    report["replies"].append(
        dict(report["replies"][-1], id="another", date="2026-12-01")
    )
    result = pub.publish_report(path, live=True)
    assert result["root_ts"] == first["root_ts"]
    assert (
        result["sheet_url"] == first["sheet_url"]
        and result["doc_url"] == first["doc_url"]
    )
    assert remote.posts[-2][2:] == ("10.1", "")
    assert remote.posts[-1][-1] == "10.1"
    assert remote.uploads[-2:] == [("sheet", "id-sheet"), ("doc", "id-doc")]
    report["as_of"] = "2026-11-30"
    report["replies"].pop()
    with pytest.raises(pub.PublicationHold, match="newer"):
        pub.publish_report(path, live=True)


@pytest.mark.parametrize(
    "key", ["sheet", "doc", f"{pub.MARKER}:root", f"{pub.MARKER}:history"]
)
def test_lost_receipt_recovers_without_duplicate(setup: tuple, key: str) -> None:
    """Recovery updates an existing mutable object and adopts an immutable alert without reposting."""
    path, _, remote = setup
    remote.fail_after = key
    with pytest.raises(TimeoutError):
        pub.publish_report(path, live=True)
    pub.publish_report(path, live=True)
    assert len([row for row in remote.uploads if not row[1]]) == 2
    assert len([row for row in remote.posts if not row[2]]) == 3


def test_unknown_creation_holds_if_remote_not_visible(setup: tuple) -> None:
    """Absence in an eventually consistent listing never releases an indeterminate creation."""
    path, _, remote = setup
    remote.fail_after = "sheet"
    with pytest.raises(TimeoutError):
        pub.publish_report(path, live=True)
    remote.files.clear()
    with pytest.raises(pub.PublicationHold, match="prevent a duplicate"):
        pub.publish_report(path, live=True)
    assert remote.uploads == [("sheet", "")] and not remote.posts


def test_sources_are_styled_literal_and_complete() -> None:
    """Office conversion sources include full body, readable headers, each wave and literal input."""
    report = _report()
    book = load_workbook(io.BytesIO(pub._sheet_bytes(report["tabs"])))
    assert book.sheetnames == list(pub.TABS)
    sheet = book["Wave 1"]
    assert sheet.freeze_panes == "A2" and sheet["A1"].font.bold
    assert sheet["B2"].value == "=1+1" and sheet["B2"].data_type == "s"
    with ZipFile(io.BytesIO(pub._doc_bytes(report))) as package:
        root = ET.fromstring(package.read("word/document.xml"))
    text = " ".join(root.itertext())
    assert all(
        s in text
        for s in ["Test School", "Campus doors", "Hello Deb,", "How are the doors?"]
    )


def test_verified_google_and_slack_destinations() -> None:
    """Both destinations must match, and transport calls use only a marked shared-drive file or playground."""
    drive, slack = MagicMock(), MagicMock()
    drive.drives.return_value.get.return_value.execute.return_value = {
        "id": "drive",
        "name": "Grant Exports",
    }
    slack.auth_test.return_value = {"user_id": guard.GRANT_USER, "team_id": pub.TEAM}
    remote = pub.Destinations(drive, "drive", slack, MagicMock())
    files = drive.files.return_value
    files.list.return_value.execute.return_value = {
        "files": [{"id": "id", "mimeType": pub.NATIVE["sheet"]}]
    }
    remote.owner, remote.day, remote.digests = (
        "owner",
        "2026-11-30",
        {"sheet": "digest", "root": "digest"},
    )
    files.export.return_value.execute.return_value = (
        b"Measure,Value\nLast simulated weekday,2026-11-30"
    )
    assert remote.file_stamp("sheet").provider_id == "id"
    assert files.list.call_args.kwargs["driveId"] == "drive"
    files.create.return_value.execute.return_value = {
        "id": "id",
        "mimeType": pub.NATIVE["sheet"],
    }
    files.create.return_value.execute.return_value["appProperties"] = {
        "grantRehearsal": f"{pub.MARKER}-sheet",
        "grantOwner": remote.owner,
        "grantDay": remote.day,
        "grantDigest": remote.digests["sheet"],
    }
    assert remote.write_file("sheet", b"source", "") == "id"
    assert (
        files.create.return_value.execute.call_args.kwargs["http"] is remote.upload_http
    )
    body = files.create.call_args.kwargs["body"]
    assert body["parents"] == ["drive"] and body["appProperties"][
        "grantRehearsal"
    ].startswith(pub.MARKER)
    slack.chat_postMessage.return_value = {"channel": pub.PLAYGROUND, "ts": "10.2"}
    assert remote.write_message("key", "test", "", "10.1") == "10.2"
    assert slack.chat_postMessage.call_args.kwargs["channel"] == pub.PLAYGROUND
    assert slack.chat_postMessage.call_args.kwargs["thread_ts"] == "10.1"
    files.list.return_value.execute.return_value = {
        "files": [],
        "incompleteSearch": True,
    }
    with pytest.raises(pub.PublicationHold, match="ambiguous"):
        remote.file_stamp("doc")
    slack.auth_test.return_value = {"team_id": "other", "user_id": guard.GRANT_USER}
    with pytest.raises(pub.PublicationHold, match="workspace"):
        pub.Destinations(drive, "drive", slack, MagicMock())
    drive.drives.return_value.get.return_value.execute.return_value = {
        "id": "drive",
        "name": "Other workspace",
    }
    with pytest.raises(pub.PublicationHold, match="shared drive"):
        pub.Destinations(drive, "drive", slack, MagicMock())


def test_history_recovery_checks_sender_thread_and_marker() -> None:
    """History may span pages and a root with replies can have its own timestamp as thread id."""
    drive, slack = MagicMock(), MagicMock()
    drive.drives.return_value.get.return_value.execute.return_value = {
        "id": "drive",
        "name": "Grant Exports",
    }
    slack.auth_test.return_value = {"team_id": pub.TEAM, "user_id": guard.GRANT_USER}
    remote = pub.Destinations(drive, "drive", slack, MagicMock())
    msg = dict(
        user=guard.GRANT_USER,
        ts="10.1",
        thread_ts="10.1",
        metadata={"event_type": "grant_rehearsal", "event_payload": {"key": "root"}},
    )
    slack.conversations_history.side_effect = [
        {
            "messages": [dict(msg, user="other")],
            "response_metadata": {"next_cursor": "more"},
        },
        {"messages": [msg]},
    ]
    assert remote.find_message("root", "") == "10.1"
    assert slack.conversations_history.call_args.kwargs["cursor"] == "more"
    child = dict(msg, ts="10.2", thread_ts="10.1")
    slack.conversations_replies.return_value = {"messages": [msg, child]}
    assert remote.find_message("root", "10.1") == "10.2"
    slack.conversations_replies.return_value = {"messages": [child, child]}
    with pytest.raises(pub.PublicationHold, match="unique receipt"):
        remote.find_message("root", "10.1")


def test_explicit_google_rejection_can_be_retried(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmed forbidden response can be corrected without abandoning the report or duplicating it."""
    from httplib2 import Response

    path, _, remote = setup
    initial = remote.write_file

    def reject(kind: str, data: bytes, file_id: str) -> str:
        """Simulate a Google permission rejection for an initial native file."""
        raise pub.HttpError(Response({"status": "403"}), b"forbidden")

    monkeypatch.setattr(remote, "write_file", reject)
    with pytest.raises(pub.PublicationHold, match="Google HTTP 403"):
        pub.publish_report(path, live=True)
    monkeypatch.setattr(remote, "write_file", initial)
    assert pub.publish_report(path, live=True)["root_ts"] == "10.1"


def test_recovered_root_does_not_repost_existing_alerts(setup: tuple) -> None:
    """A fresh local receipt table also reconciles threaded alerts if the remote root pre-existed."""
    path, _, remote = setup
    first = pub.publish_report(path, live=True)
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM rehearsal_publication")
    assert pub.publish_report(path, live=True) == first
    assert len([row for row in remote.posts if not row[2]]) == 3


def test_different_ledgers_and_locations_are_rejected_before_remote_access(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copied environment does not authorize another DB, and location alone cannot authorize a new UUID."""
    db, _, remote = setup
    other = db.parent / "elsewhere" / "campaign.sqlite3"
    other.parent.mkdir()
    shutil.copy(db, other)
    with pytest.raises(pub.PublicationHold, match="designated"):
        pub.publish_report(other, live=True)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE rehearsal_identity SET publication_id=?", (str(uuid4()),))
    monkeypatch.setattr(
        pub, "_destinations", lambda: pytest.fail("live client for foreign database")
    )
    with pytest.raises(pub.PublicationHold, match="identity"):
        pub.publish_report(db, live=True)
    assert not remote.files and not remote.posts


@pytest.mark.parametrize(
    ("key", "failure"), [("doc", "newer"), ("root", "foreign"), ("sheet", "divergent")]
)
def test_remote_state_rejected_before_any_update(
    setup: tuple, key: str, failure: str
) -> None:
    """A stale copy stops before touching either Google file or the Slack card."""
    db, _, remote = setup
    pub.publish_report(db, live=True)
    stamp = remote.stamps[key]
    change = {
        "newer": {"day": "2026-12-02"},
        "foreign": {"owner": str(uuid4())},
        "divergent": {"digest": "different"},
    }[failure]
    remote.stamps[key] = replace(stamp, **change)
    posts, uploads = len(remote.posts), len(remote.uploads)
    with pytest.raises(pub.PublicationHold):
        pub.publish_report(db, live=True)
    assert (posts, uploads) == (len(remote.posts), len(remote.uploads))


def test_legacy_enrollment_requires_matching_three_receipts(setup: tuple) -> None:
    """An orphaned legacy artifact must not be inherited by an otherwise valid enrolled ledger."""
    db, _, remote = setup
    first = pub.publish_report(db, live=True)
    remote.stamps = {
        k: replace(v, owner="", digest="") for k, v in remote.stamps.items()
    }
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM rehearsal_publication WHERE key='bound-owner'")
        conn.execute("UPDATE rehearsal_publication SET digest='legacy-renderer'")
        conn.execute(
            "UPDATE rehearsal_publication SET provider_id='different' WHERE key='root'"
        )
    with pytest.raises(pub.PublicationHold):
        pub.publish_report(db, live=True)
    assert len(remote.uploads) == 2 and len(remote.posts) == 3
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE rehearsal_publication SET provider_id=? WHERE key='root'",
            (first["root_ts"],),
        )
    assert pub.publish_report(db, live=True)["root_ts"] == first["root_ts"]
    assert all(s.owner == remote.owner for s in remote.stamps.values())
    assert len([p for p in remote.posts if not p[2]]) == 3


def test_google_create_transport_does_not_retry_lost_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP and credential replay are disabled at the transport that actually handles the multipart POST."""
    import requests

    credentials = MagicMock()
    session = MagicMock()
    factory = MagicMock(return_value=session)
    monkeypatch.setattr(guard, "AuthorizedSession", factory)
    transport = guard.OneAttemptUpload(credentials)
    factory.assert_called_once_with(credentials, max_refresh_attempts=0)
    session.request.side_effect = requests.ConnectionError("response lost")
    with pytest.raises(requests.ConnectionError):
        transport.request(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart",
            "POST",
            b"test",
            {},
        )
    assert session.request.call_count == 1
    assert session.request.call_args.kwargs["allow_redirects"] is False
