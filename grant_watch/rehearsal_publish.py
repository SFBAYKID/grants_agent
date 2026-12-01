"""Publish one synthetic campaign ledger, writing only to Grant Exports and the playground."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import sqlite3
import textwrap
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from dotenv import load_dotenv
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from .google_sheets import _key_path
from .rehearsal_data import CAMPAIGN_ID
from . import rehearsal_publication_guard as guard
from . import rehearsal_slack as weekly
from .rehearsal_publication_guard import PublicationHold

PLAYGROUND = "C0B02721MNK"
TEAM = "T01DFJLFKE3"
MARKER = "grant-playground-school-rehearsal-v1"
TABS = (
    "Overview",
    "Awards",
    "Research",
    "Wave 1",
    "Wave 2",
    "Wave 3",
    "Capacity",
    "Responses",
)
NATIVE = {
    "sheet": "application/vnd.google-apps.spreadsheet",
    "doc": "application/vnd.google-apps.document",
}
OFFICE = {
    "sheet": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "doc": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
Report = dict[str, Any]  # The local simulator's serialized report.
Remote = Any  # Discovery and Slack SDK resource methods are generated dynamically.


def _digest(value: object) -> str:
    """Hash logical content, independently of Office ZIP timestamps."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _sheet_bytes(tabs: Mapping[str, list[list[Any]]]) -> bytes:
    """Build a readable native-import workbook with literal strings and frozen headings."""
    book = Workbook()
    book.remove(book.active)
    for name in TABS:
        sheet = book.create_sheet(name)
        sheet.sheet_view.showGridLines = False
        sheet.freeze_panes = "A2"
        rows = tabs[name]
        widths: list[int] = []
        for column in zip(*rows, strict=False) if rows else ():
            widths.append(
                max(13, min(76, max(len(str(value or "")) for value in column) + 2))
            )
        for r, row in enumerate(rows, 1):
            height = 1
            for c, value in enumerate(row, 1):
                cell = sheet.cell(r, c, value)
                if isinstance(value, str):
                    cell.data_type = (
                        "s"  # Imported user-facing copy is never a formula.
                    )
                if c > len(widths):
                    widths.append(36)
                width = widths[c - 1]
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                if r == 1:
                    cell.font = Font(name="Calibri", bold=True, color="FFFFFF")
                    cell.fill = PatternFill("solid", fgColor="214B58")
                elif (
                    c <= len(rows[0])
                    and str(rows[0][c - 1]).startswith("Award amount")
                    and isinstance(value, (int, float))
                ):
                    cell.number_format = '"$"#,##0.##'
                elif r % 2:
                    cell.fill = PatternFill("solid", fgColor="F0F6F7")
                lines = str(value or "").splitlines() or [""]
                height = max(
                    height,
                    sum(
                        max(1, len(textwrap.wrap(line, max(8, width - 3))))
                        for line in lines
                    ),
                )
            sheet.row_dimensions[r].height = min(408, max(26, 15 * height + 6))
        for c, width in enumerate(widths, 1):
            sheet.column_dimensions[get_column_letter(c)].width = width
        if len(rows) > 1 and name != "Overview":
            sheet.auto_filter.ref = sheet.dimensions
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


def _doc_bytes(report: Report) -> bytes:
    """Build a WordprocessingML import with full example copy and accessible headings."""

    def tag(name: str) -> str:
        """Qualify a WordprocessingML element or attribute."""
        return f"{{{WORD}}}{name}"

    root = ET.Element(tag("document"))
    body = ET.SubElement(root, tag("body"))

    def paragraph(text: str, *, level: int = 0) -> None:
        """Append a paragraph, preserving blank lines and heading outlines."""
        para = ET.SubElement(body, tag("p"))
        props = ET.SubElement(para, tag("pPr"))
        ET.SubElement(props, tag("spacing"), {tag("after"): "120"})
        if level:
            ET.SubElement(props, tag("outlineLvl"), {tag("val"): str(level - 1)})
            ET.SubElement(props, tag("keepNext"))
        run = ET.SubElement(para, tag("r"))
        rp = ET.SubElement(run, tag("rPr"))
        ET.SubElement(rp, tag("sz"), {tag("val"): {0: "22", 1: "38", 2: "28"}[level]})
        if level:
            ET.SubElement(rp, tag("b"))
            ET.SubElement(rp, tag("color"), {tag("val"): "214B58"})
        for index, line in enumerate(text.splitlines() or [""]):
            if index:
                ET.SubElement(run, tag("br"))
            node = ET.SubElement(
                run,
                tag("t"),
                {"{http://www.w3.org/XML/1998/namespace}space": "preserve"},
            )
            node.text = line

    paragraph(report["title"], level=1)
    paragraph(f"Playground simulation · {report['as_of']}")
    paragraph(report["summary"])
    for example in report["examples"]:
        paragraph(f"Wave {example['wave']} · {example['entity']}", level=2)
        for label, field in (
            ("Date", "date"),
            ("Status", "status"),
            ("From", "sender"),
            ("To", "to"),
            ("Cc", "cc"),
            ("Subject", "subject"),
        ):
            value = example[field]
            if value:
                paragraph(f"{label}: {value}")
        paragraph(example["body"])
    if not report["examples"]:
        paragraph("No simulated drafts are available yet.")
    content_types = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
    )
    relations = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>'
    )
    stream = io.BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", content_types)
        package.writestr("_rels/.rels", relations)
        package.writestr(
            "word/document.xml",
            ET.tostring(root, encoding="utf-8", xml_declaration=True),
        )
    return stream.getvalue()


class Destinations:
    """Verified destinations and reconciliation lookups for one rehearsal."""

    def __init__(
        self,
        drive: Remote,
        drive_id: str,
        slack: Remote,
        upload_http: Remote,
        sheets: Remote = None,
    ) -> None:
        """Require the configured shared drive and Monarch bot workspace before writing."""
        self.drive = drive
        self.drive_id = drive_id
        self.slack = slack
        self.upload_http = upload_http
        self.sheets = sheets
        self._last_slack_write = 0.0
        self.owner: str = ""
        self.day: str = ""
        self.digests: dict[str, str] = {}
        info = drive.drives().get(driveId=drive_id, fields="id,name").execute()
        auth = slack.auth_test()
        if info.get("id") != drive_id or info.get("name") != "Grant Exports":
            raise PublicationHold(
                "The configured Google shared drive is not Grant Exports."
            )
        if (
            auth.get("team_id") != TEAM
            or auth.get("user_id") != guard.GRANT_USER
            or auth.get("app_id", guard.GRANT_APP) != guard.GRANT_APP
        ):
            raise PublicationHold(
                "The configured Slack identity is not Grant in the Monarch workspace."
            )
        self.user_id = str(auth["user_id"])

    def file_stamp(self, kind: str) -> guard.RemoteStamp | None:
        """Recover a file only by its private application marker in the verified drive."""
        listing = (
            self.drive.files()
            .list(
                q=f"trashed = false and '{self.drive_id}' in parents and appProperties has {{ key='grantRehearsal' and value='{MARKER}-{kind}' }}",
                driveId=self.drive_id,
                corpora="drive",
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
                fields="nextPageToken,incompleteSearch,files(id,mimeType,appProperties)",
                pageSize=10,
            )
            .execute()
        )
        files = listing.get("files", [])
        if (
            listing.get("incompleteSearch")
            or listing.get("nextPageToken")
            or len(files) > 1
        ):
            raise PublicationHold(
                "Grant found ambiguous rehearsal artifacts in Google Drive."
            )
        if files and files[0].get("mimeType") != NATIVE[kind]:
            raise PublicationHold("The rehearsal artifact has an unexpected file type.")
        if not files:
            return None
        file = files[0]
        properties = file.get("appProperties") or {}
        owner = properties.get("grantOwner", "")
        day = properties.get("grantDay", "")
        if not owner:
            mime = {"sheet": "text/csv", "doc": "text/plain"}[kind]
            content = (
                self.drive.files().export(fileId=file["id"], mimeType=mime).execute()
            )
            day = guard.legacy_day(kind, content)
        return guard.RemoteStamp(
            file["id"],
            owner,
            day,
            properties.get("grantDigest", ""),
            int(properties.get("grantViewVersion", "1")),
        )

    def root_stamp(self, known_ts: str) -> guard.RemoteStamp | None:
        """Read this exact bot's root, including the date on pre-enrollment cards."""
        key = f"{MARKER}:root"
        ts = known_ts or self.find_message(key, "")
        if not ts:
            return None
        messages = self.slack.conversations_history(
            channel=PLAYGROUND,
            latest=ts,
            inclusive=True,
            limit=1,
            include_all_metadata=True,
        )["messages"]
        if not messages or messages[0].get("ts") != ts:
            raise PublicationHold("The recorded Slack root is not visible.")
        msg = messages[0]
        payload = (msg.get("metadata") or {}).get("event_payload", {})
        if (
            msg.get("user") != self.user_id
            or msg.get("app_id", guard.GRANT_APP) != guard.GRANT_APP
            or (
                payload.get("key") != key
                and msg.get("client_msg_id") != str(uuid5(NAMESPACE_URL, key))
            )
            or msg.get("thread_ts", ts) != ts
        ):
            raise PublicationHold(
                "The recorded Slack message is not Grant’s rehearsal root."
            )
        day = payload.get("day", "")
        if not payload.get("owner"):
            match = re.match(
                r"^\*Grant outreach rehearsal · (\d{4}-\d{2}-\d{2})\*",
                msg.get("text", ""),
            )
            day = match[1] if match else ""
        return guard.RemoteStamp(
            ts,
            payload.get("owner", ""),
            day,
            payload.get("digest", ""),
            int(payload.get("version", "1")),
            _digest([payload.get("owner", ""), msg.get("text", "")]),
        )

    def write_file(self, kind: str, data: bytes, file_id: str) -> str:
        """Create or replace the imported contents of the same Grant-owned artifact."""
        properties = {
            "grantRehearsal": f"{MARKER}-{kind}",
            "grantOwner": self.owner,
            "grantDay": self.day,
            "grantViewVersion": str(guard.PRESENTATION_VERSION),
            "grantDigest": self.digests[kind],
        }
        body = {"mimeType": NATIVE[kind], "appProperties": properties}
        media = MediaIoBaseUpload(io.BytesIO(data), OFFICE[kind], resumable=False)
        args = dict(
            body=body,
            media_body=media,
            fields="id,mimeType,appProperties",
            supportsAllDrives=True,
        )
        if file_id:
            request = self.drive.files().update(fileId=file_id, **args)
        else:
            body.update(
                name="Grant outreach rehearsal · "
                + {"sheet": "Campaign ledger", "doc": "Email examples"}[kind],
                parents=[self.drive_id],
            )
            request = self.drive.files().create(**args)
        result = request.execute(http=self.upload_http, num_retries=0)
        if (
            not result.get("id")
            or result.get("mimeType") != NATIVE[kind]
            or (file_id and result["id"] != file_id)
            or any(
                (result.get("appProperties") or {}).get(k) != v
                for k, v in properties.items()
            )
        ):
            raise PublicationHold(
                "Google did not confirm the expected native artifact."
            )
        return str(result["id"])

    def find_message(self, key: str, thread: str) -> str:
        """Recover this bot's exact marker, paginating the requested thread or channel."""
        cursor = ""
        matches: list[str] = []
        while True:
            params = dict(
                channel=PLAYGROUND,
                limit=100,
                include_all_metadata=True,
                cursor=cursor or None,
            )
            if thread:
                response = self.slack.conversations_replies(ts=thread, **params)
            else:
                response = self.slack.conversations_history(**params)
            for message in response["messages"]:
                metadata = message.get("metadata", {})
                parent = message.get("thread_ts", "")
                if parent == message.get("ts"):
                    parent = ""
                tagged = (
                    metadata.get("event_type") == "grant_rehearsal"
                    and metadata.get("event_payload", {}).get("key") == key
                )
                unique_id = str(uuid5(NAMESPACE_URL, key))
                if (
                    message.get("user") == self.user_id
                    and parent == thread
                    and (tagged or message.get("client_msg_id") == unique_id)
                ):
                    if message.get("app_id", guard.GRANT_APP) != guard.GRANT_APP or (
                        self.owner
                        and metadata.get("event_payload", {}).get("owner")
                        not in (None, "", self.owner)
                    ):
                        raise PublicationHold(
                            "The message marker belongs to another app or ledger."
                        )
                    matches.append(str(message["ts"]))
            cursor = str(
                (response.get("response_metadata") or {}).get("next_cursor") or ""
            )
            if not cursor:
                if response.get("has_more") or len(matches) > 1:
                    raise PublicationHold(
                        "Slack message history could not establish a unique receipt."
                    )
                return matches[0] if matches else ""

    def awards_tab_id(self, file_id: str) -> int:
        """Resolve the actual converted Awards tab id rather than assuming its position."""
        tabs = (
            self.sheets.spreadsheets()
            .get(spreadsheetId=file_id, fields="sheets(properties(sheetId,title))")
            .execute()["sheets"]
        )
        ids = [
            tab["properties"]["sheetId"]
            for tab in tabs
            if tab["properties"]["title"] == "Awards"
        ]
        if len(ids) != 1:
            raise PublicationHold("Cannot identify the native Awards tab.")
        return int(ids[0])

    def verify_message(
        self, key: str, thread: str, ts: str, day: str, expected: str
    ) -> None:
        """Require Grant's exact owner, message key, campaign parent and nonregressing date before edit."""
        args = dict(
            channel=PLAYGROUND,
            latest=ts,
            oldest=ts,
            inclusive=True,
            limit=2,
            include_all_metadata=True,
        )
        resp = (
            self.slack.conversations_replies(ts=thread, **args)
            if thread
            else self.slack.conversations_history(**args)
        )
        messages = [m for m in resp["messages"] if m.get("ts") == ts]
        if len(messages) != 1:
            raise PublicationHold(
                "Cannot confirm the weekly campaign message before editing."
            )
        m = messages[0]
        metadata = m.get("metadata", {})
        payload = metadata.get("event_payload", {})
        prior_day = payload.get("day", "")
        if (
            m.get("user") != self.user_id
            or m.get("app_id", guard.GRANT_APP) != guard.GRANT_APP
            or (m.get("thread_ts") or ts) != (thread or ts)
            or metadata.get("event_type") != "grant_rehearsal"
            or payload.get("key") != key
            or payload.get("owner") != self.owner
            or int(payload.get("version", "0")) != guard.PRESENTATION_VERSION
            or not prior_day
            or date.fromisoformat(prior_day) > date.fromisoformat(day)
            or not payload.get("digest")
            or (prior_day == day and payload["digest"] != expected)
        ):
            raise PublicationHold(
                "Weekly campaign message ownership, date or digest differs."
            )

    def write_message(
        self,
        key: str,
        text: str,
        ts: str,
        thread: str,
        *,
        color: str = "",
        content_digest: str = "",
    ) -> str:
        """Update the stable root or post a uniquely marked threaded message."""
        args = dict(
            channel=PLAYGROUND,
            text=text,
            unfurl_links=False,
            unfurl_media=False,
            metadata={
                "event_type": "grant_rehearsal",
                "event_payload": {
                    "key": key,
                    "owner": self.owner,
                    "day": self.day,
                    "digest": content_digest or self.digests["root"],
                    "version": str(guard.PRESENTATION_VERSION),
                },
            },
        )
        if color:
            args.update(
                text="",
                blocks=[],
                attachments=[
                    {
                        "color": color,
                        "fallback": text,
                        "blocks": [
                            {
                                "type": "section",
                                "text": {"type": "mrkdwn", "text": text},
                            }
                        ],
                    }
                ],
            )
        # Slack allows one post per second in a channel. Keep the batch at that pace.
        time.sleep(max(0, self._last_slack_write + 1.05 - time.monotonic()))
        self._last_slack_write = time.monotonic()
        if ts:
            result = self.slack.chat_update(ts=ts, **args)
        else:
            result = self.slack.chat_postMessage(
                client_msg_id=str(uuid5(NAMESPACE_URL, key)),
                thread_ts=thread or None,
                **args,
            )
        if (
            result.get("channel") != PLAYGROUND
            or not result.get("ts")
            or (ts and result["ts"] != ts)
        ):
            raise PublicationHold(
                "Slack did not confirm the expected playground message."
            )
        return str(result["ts"])


def _destinations() -> Destinations:
    """Build real clients only on an explicitly requested publication."""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    path = _key_path()
    drive_id = os.environ.get("GRANT_EXPORTS_DRIVE_ID", "").strip()
    if not path or not re.fullmatch(r"[A-Za-z0-9_-]+", drive_id):
        raise PublicationHold(
            "Grant Exports needs its shared drive and service account configured."
        )
    credentials = service_account.Credentials.from_service_account_file(
        str(path), scopes=["https://www.googleapis.com/auth/drive"]
    )
    return Destinations(
        build("drive", "v3", credentials=credentials, cache_discovery=False),
        drive_id,
        WebClient(token=os.environ["SLACK_BOT_TOKEN"], retry_handlers=[]),
        guard.OneAttemptUpload(credentials),
        build("sheets", "v4", credentials=credentials, cache_discovery=False),
    )


@contextmanager
def _database(path: Path, live: bool) -> Iterator[sqlite3.Connection]:
    """Require an existing simulator database and serialize all cooperating publishers."""
    if path.name != "campaign.sqlite3" or path.is_symlink() or path.parent.is_symlink():
        raise PublicationHold("Use the dedicated rehearsal database.")
    absolute = path.resolve(strict=True)
    mode = "rw" if live else "ro"
    with closing(sqlite3.connect(f"{absolute.as_uri()}?mode={mode}", uri=True)) as conn:
        if conn.execute("PRAGMA application_id").fetchone()[0] != CAMPAIGN_ID:
            raise PublicationHold("Use the dedicated rehearsal database.")
        if not live:
            yield conn
            return
        guard.authority(conn, absolute)
        lock_path = absolute.with_suffix(absolute.suffix + ".publish.lock")
        fd = os.open(lock_path, os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            conn.execute("""CREATE TABLE IF NOT EXISTS rehearsal_publication (
                key TEXT PRIMARY KEY, provider_id TEXT NOT NULL DEFAULT '',
                digest TEXT NOT NULL DEFAULT '', pending INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS rehearsal_publication_day (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), first_day TEXT, latest_day TEXT)""")
            conn.commit()
            yield conn


def _rejection(exc: HttpError | SlackApiError) -> str:
    """Expose only explicit provider rejection codes, preserving unknown write outcomes."""
    if isinstance(exc, HttpError):
        code = int(exc.resp.status)
        return (
            f"Google HTTP {code}"
            if code in {400, 401, 403, 404, 413, 415, 422, 429}
            else ""
        )
    code = exc.response.get("error")
    if exc.response.status_code == 429:
        return "Slack rate limit"
    if code in {
        "channel_not_found",
        "not_in_channel",
        "invalid_auth",
        "token_revoked",
        "account_inactive",
        "invalid_arguments",
        "missing_scope",
        "invalid_metadata",
        "metadata_too_large",
        "no_permission",
        "is_archived",
        "msg_too_long",
        "invalid_blocks",
    }:
        return f"Slack {code}"
    return ""


def _sync(
    conn: sqlite3.Connection,
    key: str,
    digest: str,
    *,
    find: Callable[[], str],
    write: Callable[[str], str],
    discover: bool,
    immutable: bool = False,
) -> str:
    """Reserve before I/O. An unconfirmed creation can only be adopted by its exact marker."""
    row = conn.execute(
        "SELECT provider_id,digest,pending FROM rehearsal_publication WHERE key=?",
        (key,),
    ).fetchone()
    remote_id, previous, pending = row or ("", "", False)
    if remote_id and (immutable or previous == digest) and not pending:
        return remote_id
    if (pending and not remote_id) or (not row and discover):
        found = find()
        if pending and not found:
            raise PublicationHold(
                f"Unconfirmed {key} creation. Grant is holding to prevent a duplicate."
            )
        remote_id = found
    # A recovered immutable message is already complete. For changeable content,
    # an update by provider id is safe even if a previous response was lost.
    if not (remote_id and immutable):
        with conn:
            conn.execute(
                """INSERT INTO rehearsal_publication(key,provider_id,pending) VALUES(?,?,1)
                ON CONFLICT(key) DO UPDATE SET provider_id=excluded.provider_id,pending=1""",
                (key, remote_id),
            )
        try:
            remote_id = write(remote_id)
        except (HttpError, SlackApiError) as exc:
            rejection = _rejection(exc)
            if not rejection:
                raise
            if not remote_id:
                # The provider explicitly rejected creation. After correcting the
                # underlying failure, retry goes through discovery again.
                with conn:
                    conn.execute(
                        "DELETE FROM rehearsal_publication WHERE key=? AND provider_id=''",
                        (key,),
                    )
            raise PublicationHold(f"{key} was rejected ({rejection}).") from None
    with conn:
        conn.execute(
            """INSERT INTO rehearsal_publication(key,provider_id,digest,pending) VALUES(?,?,?,0)
            ON CONFLICT(key) DO UPDATE SET provider_id=excluded.provider_id,digest=excluded.digest,pending=0""",
            (key, remote_id, digest),
        )
    return remote_id


def _validate(report: Report) -> None:
    """Accept the simulator report only, with all expected tabs and human-reply fields."""
    if (
        report.get("simulation") is not True
        or report.get("title") != "Grant outreach rehearsal"
        or set(report.get("tabs", {})) != set(TABS)
    ):
        raise PublicationHold("The rehearsal report or its expected tabs are missing.")
    weekly.validate(report)
    today = date.fromisoformat(report["as_of"])
    seen: set[str] = set()
    for reply in report["replies"]:
        identity = str(reply["id"])
        if (
            not identity
            or identity in seen
            or date.fromisoformat(reply["date"]) > today
        ):
            raise PublicationHold("The simulated human reply ledger is inconsistent.")
        seen.add(identity)


def _deliver(
    conn: sqlite3.Connection, report: Report, remote: Destinations, owner: str
) -> dict[str, Any]:
    """Refresh both native artifacts, the single Slack card, and newly visible human replies."""
    as_of = report["as_of"]
    remote.owner, remote.day = owner, as_of
    remote.digests = {
        "sheet": _digest([guard.PRESENTATION_VERSION, report["tabs"]]),
        "doc": _digest(
            [
                guard.PRESENTATION_VERSION,
                as_of,
                report["title"],
                report["summary"],
                report["examples"],
            ]
        ),
        "root": _digest(
            [guard.PRESENTATION_VERSION, as_of, report["summary"], report["campaigns"]]
        ),
    }
    local_root = conn.execute(
        "SELECT provider_id FROM rehearsal_publication WHERE key='root'"
    ).fetchone()
    stamps = {k: remote.file_stamp(k) for k in ("sheet", "doc")}
    stamps["root"] = remote.root_stamp(local_root[0] if local_root else "")
    guard.verify_stamps(conn, stamps, owner, as_of, remote.digests)
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO rehearsal_publication_day VALUES(1,?,?)",
            (as_of, as_of),
        )
        first_day, latest = conn.execute(
            "SELECT first_day,latest_day FROM rehearsal_publication_day"
        ).fetchone()
        if latest > as_of:
            raise PublicationHold("A newer rehearsal date has already been published.")
        conn.execute(
            "UPDATE rehearsal_publication_day SET latest_day=? WHERE singleton=1",
            (as_of,),
        )
    file_ids: dict[str, str] = {}
    for kind in ("sheet", "doc"):

        def store(file_id: str, kind: str = kind) -> str:
            """Verify the marked file's current destination before replacing its contents."""
            if file_id and (not stamps[kind] or stamps[kind].provider_id != file_id):
                raise PublicationHold(
                    "The rehearsal file has moved or lost its marker."
                )
            data = (
                _sheet_bytes(report["tabs"]) if kind == "sheet" else _doc_bytes(report)
            )
            return remote.write_file(kind, data, file_id)

        file_ids[kind] = _sync(
            conn,
            kind,
            _digest([owner, as_of, remote.digests[kind]]),
            find=lambda k=kind: stamps[k].provider_id if stamps[k] else "",
            write=store,
            discover=True,
        )
    sheet = f"https://docs.google.com/spreadsheets/d/{file_ids['sheet']}/edit"
    doc = f"https://docs.google.com/document/d/{file_ids['doc']}/edit"
    ranges = weekly.links_for_weeks(
        sheet,
        remote.awards_tab_id(file_ids["sheet"]),
        report["tabs"]["Awards"],
        [c["week"] for c in report["campaigns"]],
    )
    channel = weekly.CampaignChannel(conn, remote, _sync, MARKER, as_of)
    parents = channel.cards(report, ranges)
    campaign_urls = {
        week: str(
            remote.slack.chat_getPermalink(channel=PLAYGROUND, message_ts=ts)[
                "permalink"
            ]
        )
        for week, ts in parents.items()
    }
    text = weekly.index_text(report, campaign_urls, sheet, doc)
    root_key = f"{MARKER}:root"

    def find_root() -> str:
        """An adopted root may have alert receipts from a previous local ledger."""
        found = stamps["root"].provider_id if stamps["root"] else ""
        if found:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO rehearsal_publication(key) VALUES('adopted-root')"
                )
        return found

    root = _sync(
        conn,
        "root",
        _digest([guard.PRESENTATION_VERSION, owner, text]),
        find=find_root,
        write=lambda ts: remote.write_message(root_key, text, ts, ""),
        discover=True,
    )

    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO rehearsal_publication(key,provider_id) VALUES('bound-owner',?)",
            (owner,),
        )
    adopted = bool(
        conn.execute(
            "SELECT 1 FROM rehearsal_publication WHERE key='adopted-root'"
        ).fetchone()
    )
    alert_count = channel.alerts(
        report, parents, campaign_urls, root, first_day, adopted
    )
    return {
        "as_of": as_of,
        "sheet_url": sheet,
        "doc_url": doc,
        "channel": PLAYGROUND,
        "root_ts": root,
        "slack_url": str(
            remote.slack.chat_getPermalink(channel=PLAYGROUND, message_ts=root)[
                "permalink"
            ]
        ),
        "thread_alerts": alert_count,
        "campaign_urls": campaign_urls,
    }


def publish_report(
    db: Path, report: Report | None = None, *, live: bool = False
) -> dict[str, Any]:
    """Publish only the verified current synthetic ledger. Default to a local preview."""
    from .rehearsal_report import build_report

    with _database(db, live) as conn:
        current = build_report(db)
        if report is not None and current != report:
            raise PublicationHold(
                "The report differs from the current local rehearsal."
            )
        _validate(current)
        if not live:
            return {
                "dry_run": True,
                "as_of": current["as_of"],
                "channel": PLAYGROUND,
                "tabs": list(TABS),
                "examples": len(current["examples"]),
                "human_replies": len(current["replies"]),
                "summary": current["summary"],
            }
        return _deliver(conn, current, _destinations(), guard.authority(conn, db))


def main(argv: list[str] | None = None) -> int:
    """Run the rehearsal publisher, requiring --publish for real Google and Slack writes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    load_dotenv()
    try:
        print(json.dumps(publish_report(args.db, live=args.publish), indent=2))
    except (PublicationHold, FileNotFoundError) as error:
        parser.exit(1, f"{error}\n")
    except Exception as error:
        # Provider exceptions can contain response headers, requests, or campaign copy.
        parser.exit(1, f"Rehearsal publication stopped ({type(error).__name__}).\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
