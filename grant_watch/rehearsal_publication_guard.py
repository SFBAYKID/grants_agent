"""Pin the single live rehearsal publisher and verify remote ownership before replacing reports."""

from __future__ import annotations

import csv
import hashlib
import json
import io
import os
import re
import socket
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from google.auth.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession
from httplib2 import Response

GRANT_USER = "U0BH0ESRJ4W"
GRANT_APP = "A0BH657R5M2"
PRESENTATION_VERSION = 2


class PublicationHold(RuntimeError):
    """An ownership, destination or indeterminate receipt needs reconciliation."""


def authority(conn: sqlite3.Connection, path: Path) -> str:
    """Read the immutable simulator identity and require explicit operator pins for UUID and location."""
    expected = os.environ.get("GRANT_REHEARSAL_PUBLICATION_ID", "")
    actual_host_path = f"{socket.gethostname()}:{path.resolve(strict=True)}"
    if os.environ.get("GRANT_REHEARSAL_PUBLISH_AUTHORITY") != actual_host_path:
        raise PublicationHold(
            "This host and database path are not the designated rehearsal publisher."
        )
    try:
        identifier = UUID(expected)
        row = conn.execute(
            "SELECT publication_id FROM rehearsal_identity WHERE singleton=1"
        ).fetchone()
    except (ValueError, sqlite3.OperationalError):
        raise PublicationHold(
            "The rehearsal publication UUID must be enrolled and pinned."
        ) from None
    if (
        identifier.version != 4
        or str(identifier) != expected
        or row is None
        or row[0] != expected
    ):
        raise PublicationHold(
            "The local rehearsal identity differs from the pinned publication UUID."
        )
    return expected


class OneAttemptUpload:
    """Google discovery transport for exactly one authenticated upload without redirects or retries."""

    def __init__(self, credentials: Credentials) -> None:
        """Reuse the project's service-account credentials, with 401 replay disabled."""
        self.session = AuthorizedSession(credentials, max_refresh_attempts=0)

    def request(
        self, uri: str, method: str, body: bytes, headers: dict[str, str], **_: object
    ) -> tuple[Response, bytes]:
        """Never give a multipart POST to httplib2's connection-level replay logic."""
        url = urlsplit(uri)
        if (
            url.scheme != "https"
            or url.netloc != "www.googleapis.com"
            or not re.fullmatch(r"/upload/drive/v3/files(?:/[A-Za-z0-9_-]+)?", url.path)
            or method not in {"POST", "PATCH", "PUT"}
        ):
            raise PublicationHold("Unexpected Google Drive upload destination.")
        # requests' default HTTPAdapter has zero transport retries. No redirect or
        # refresh retry may replay an accepted creation after its response was lost.
        result = self.session.request(
            method, uri, data=body, headers=headers, allow_redirects=False, timeout=75
        )
        response = Response(dict(result.headers))
        response.status = result.status_code
        if 300 <= response.status < 400:
            raise PublicationHold("Google returned an unexpected upload redirect.")
        return response, result.content


@dataclass(frozen=True)
class RemoteStamp:
    """Provider-reported ID, bound ledger identity, logical date and payload digest."""

    provider_id: str
    owner: str
    day: str
    digest: str
    version: int = 1
    receipt_digest: str = ""


def legacy_day(kind: str, exported: bytes) -> str:
    """Read the report date from the actual legacy native artifact before one-time enrollment."""
    text = exported.decode("utf-8-sig")
    if kind == "sheet":
        for row in csv.reader(io.StringIO(text)):
            if len(row) == 2 and row[0] == "Last simulated weekday":
                return row[1]
    else:
        match = re.search(r"(?m)^Playground simulation · (\d{4}-\d{2}-\d{2})\s*$", text)
        if match:
            return match[1]
    raise PublicationHold("Cannot verify the date on the existing rehearsal artifact.")


def verify_stamps(
    conn: sqlite3.Connection,
    stamps: Mapping[str, RemoteStamp | None],
    owner: str,
    as_of: str,
    digests: Mapping[str, str],
) -> None:
    """Fail before any write on foreign, unidentified, missing, divergent or newer remote state."""
    enrolled = conn.execute(
        "SELECT provider_id FROM rehearsal_publication WHERE key='bound-owner'"
    ).fetchone()
    if enrolled and enrolled[0] != owner:
        raise PublicationHold(
            "The confirmed publication receipts were enrolled to another rehearsal."
        )
    rows = {
        k: (rid, digest)
        for k, rid, digest in conn.execute(
            "SELECT key,provider_id,digest FROM rehearsal_publication WHERE key IN ('sheet','doc','root')"
        )
    }
    # Older published versions predate ownership markers. Only the original ledger
    # with all three exact positive receipts can enroll these existing resources.
    can_adopt = all(
        k in rows
        and rows[k][0]
        and rows[k][1]
        and stamps[k]
        and rows[k][0] == stamps[k].provider_id
        for k in ("sheet", "doc", "root")
    )
    upgrading = False
    for key, stamp in stamps.items():
        recorded = rows.get(key, ("", 0))[0]
        if recorded and (not stamp or stamp.provider_id != recorded):
            raise PublicationHold(
                f"The recorded {key} receipt differs from the remote resource."
            )
        if stamp is None:
            continue
        if stamp.owner and stamp.owner != owner:
            raise PublicationHold(
                f"The {key} belongs to another rehearsal publication."
            )
        if not stamp.owner and (enrolled or not can_adopt):
            raise PublicationHold(
                f"Unowned legacy {key} requires all original publication receipts."
            )
        try:
            remote_day = date.fromisoformat(stamp.day)
        except ValueError:
            raise PublicationHold(
                f"The {key} lacks a verifiable publication date."
            ) from None
        if remote_day > date.fromisoformat(as_of):
            raise PublicationHold(f"A newer {key} is already published.")
        if stamp.version not in {1, PRESENTATION_VERSION}:
            raise PublicationHold(f"Unsupported {key} presentation version.")
        if stamp.owner and stamp.version < PRESENTATION_VERSION:
            # The V1 Google receipt binds owner, date and remote content digest.
            # The V1 Slack receipt binds owner and the actual text read back.
            prior = (
                stamp.receipt_digest
                if key == "root"
                else hashlib.sha256(
                    json.dumps(
                        [owner, stamp.day, stamp.digest], ensure_ascii=False
                    ).encode()
                ).hexdigest()
            )
            if not can_adopt or not stamp.digest or rows[key][1] != prior:
                raise PublicationHold(
                    f"The {key} presentation upgrade lacks its exact prior receipt."
                )
            upgrading = True
            continue
        if stamp.owner and (
            not stamp.digest or (stamp.day == as_of and stamp.digest != digests[key])
        ):
            raise PublicationHold(
                f"The {key} publication digest is missing or differs on the same date."
            )
    if upgrading:
        # Pin the entire release target before any upload so a partial migration
        # cannot resume into a different same-day snapshot, even after a crash.
        target = hashlib.sha256(
            json.dumps(dict(digests), sort_keys=True).encode()
        ).hexdigest()
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS rehearsal_presentation_upgrade(day TEXT,version INTEGER,digest TEXT NOT NULL,PRIMARY KEY(day,version))"
            )
            conn.execute(
                "INSERT OR IGNORE INTO rehearsal_presentation_upgrade VALUES(?,?,?)",
                (as_of, PRESENTATION_VERSION, target),
            )
            saved = conn.execute(
                "SELECT digest FROM rehearsal_presentation_upgrade WHERE day=? AND version=?",
                (as_of, PRESENTATION_VERSION),
            ).fetchone()
            if saved[0] != target:
                raise PublicationHold(
                    "The pending same-day presentation upgrade differs from its original snapshot."
                )
