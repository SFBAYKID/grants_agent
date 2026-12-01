"""Private local HTTP award, contact, verification, inbox and mail APIs backed by fictional data."""

from __future__ import annotations

import json
import sqlite3
from socket import AF_UNIX, SOCK_STREAM, socket
from socketserver import UnixStreamServer
from tempfile import TemporaryDirectory
from contextlib import closing, contextmanager
from datetime import date
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import Thread
from typing import Iterator
from urllib.parse import parse_qs, urlsplit

from .rehearsal_data import PROVIDER_ID, SENDERS, after, connect, init_provider


class FixtureConflict(ValueError):
    """A repeated request changed immutable envelope data."""


def mail_receipt(conn: sqlite3.Connection, body: dict) -> dict:
    """Accept only a researched fixture envelope and replay the same durable receipt."""
    key = body["id"]
    payload = json.dumps(body, sort_keys=True)
    previous = conn.execute("SELECT payload FROM mail WHERE id=?", (key,)).fetchone()
    if previous:
        if previous[0] != payload:
            raise FixtureConflict("Receipt key already belongs to another envelope.")
        return {"id": key, "simulated": True}
    org, wave = body["org"], body["wave"]
    valid = {
        p[0]
        for p in conn.execute(
            "SELECT email FROM people WHERE org=? AND verdict='valid'", (org,)
        )
    }
    recipients = [body["to"], *body["cc"]]
    if (
        body["sender"] not in SENDERS
        or wave not in (1, 2, 3)
        or len(set(recipients)) != wave
        or not all(
            address in valid and address.endswith(".example") for address in recipients
        )
    ):
        raise ValueError(
            "The synthetic mail sink only accepts verified fixture recipients."
        )
    day = date.fromisoformat(body["day"])
    with conn:
        conn.execute(
            "INSERT INTO mail VALUES(?,?,?,?,?,?)",
            (key, payload, org, wave, day.isoformat(), body["sender"]),
        )
        # The mailbox service produces an inbound event only after a simulated outbound receipt.
        if wave == 1:
            kind = (
                "human"
                if org % 97 == 1
                else "opt-out"
                if org % 61 == 2
                else "bounce"
                if org % 71 == 3
                else "automatic"
                if org % 83 == 4
                else ""
            )
            if kind:
                content = {
                    "human": "Yes, we are planning this work. Could we discuss timing next week?",
                    "opt-out": "Please remove me from future emails.",
                    "automatic": "I am out of the office.",
                    "bounce": "Permanent delivery failure.",
                }[kind]
                conn.execute(
                    "INSERT INTO inbox VALUES(?,?,?,?,?,?)",
                    (
                        "in-" + key,
                        org,
                        after(day, 1).isoformat(),
                        kind,
                        body["to"],
                        content,
                    ),
                )
    return {"id": key, "simulated": True}


def dispatch(conn: sqlite3.Connection, method: str, target: str, body: dict) -> dict:
    """Serve paginated award search, indexed organization research and a verifiable mail sink."""
    route = urlsplit(target)
    query = parse_qs(route.query)
    if method == "GET" and route.path == "/awards":
        page = int(query.get("offset", ["0"])[0])
        rows = conn.execute(
            "SELECT * FROM awards WHERE published=? ORDER BY org LIMIT 41 OFFSET ?",
            (query["day"][0], page),
        ).fetchall()
        return {
            "data": [dict(r) for r in rows[:40]],
            "next": page + 40 if len(rows) > 40 else None,
        }
    if method == "GET" and route.path.startswith("/records/"):
        record = conn.execute(
            "SELECT * FROM awards WHERE id=?", (route.path.removeprefix("/records/"),)
        ).fetchone()
        if not record:
            return {"data": None}
        exhibit = conn.execute(
            "SELECT site,work,context,milestone,comparison_site FROM project_exhibits WHERE org=?",
            (record["org"],),
        ).fetchone()
        return {"data": {**dict(record), "project": dict(exhibit) if exhibit else None}}
    if method == "POST" and route.path == "/gtm/data/v1/contacts/search":
        rows = conn.execute(
            """SELECT p.id,p.name,p.role,p.rank FROM people p JOIN awards a ON a.org=p.org
                            WHERE a.entity=? AND a.domain=? ORDER BY p.rank""",
            (body["entity"], body["domain"]),
        )
        return {"data": [dict(r) for r in rows]}
    if method == "POST" and route.path == "/gtm/data/v1/contacts/enrich":
        return {
            "data": [
                dict(r)
                for pid in body["ids"]
                for r in conn.execute("SELECT id,email FROM people WHERE id=?", (pid,))
            ]
        }
    if method == "POST" and route.path == "/v4/single/check":
        row = conn.execute(
            "SELECT verdict FROM people WHERE email=?", (body["email"],)
        ).fetchone()
        return {"result": row[0] if row else "unknown"}
    if method == "GET" and route.path == "/mailbox/replies":
        return {
            "data": [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM inbox WHERE day<=? ORDER BY day,id",
                    (query["day"][0],),
                )
            ]
        }
    if method == "POST" and route.path == "/mailbox/send":
        return mail_receipt(conn, body)
    raise KeyError("Unknown fixture route.")


class LocalHTTP(HTTPConnection):
    """Carry HTTP through a user-private Unix socket without opening a TCP port."""

    def __init__(self, path: Path) -> None:
        """Retain the endpoint created for this invocation only."""
        super().__init__("localhost", timeout=10)
        self.path = path

    def connect(self) -> None:
        """Open the filesystem-protected local socket."""
        self.sock = socket(AF_UNIX, SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect(str(self.path))


class Provider:
    """A client pinned to the in-process fixture server; no live transport or credentials."""

    def __init__(self, path: Path) -> None:
        """Connect exclusively to the private local socket."""
        self.path = path

    def request(self, target: str, body: dict | None = None) -> dict:
        """Exchange JSON over HTTP and fail closed on any non-success response."""
        with closing(LocalHTTP(self.path)) as http:
            http.request(
                "GET" if body is None else "POST",
                target,
                None if body is None else json.dumps(body).encode(),
                {"Content-Type": "application/json"},
            )
            response = http.getresponse()
            if response.status != 200:
                raise ValueError(
                    f"Fixture endpoint {target.split('?')[0]} returned {response.status}"
                )
            return json.loads(response.read())


@contextmanager
def serve(path: Path) -> Iterator[Provider]:
    """Start only for the current tick; stop and close the server when its worker exits."""
    with closing(connect(path, PROVIDER_ID, create=True)) as conn:
        init_provider(conn)

    class Handler(BaseHTTPRequestHandler):
        """Expose only the synthetic API; SQL and exception details stay off the wire."""

        timeout = 10

        def log_message(self, format: str, *args: object) -> None:
            """Suppress default per-call stderr output for the local fixture server."""

        def respond(self) -> None:
            """Validate and dispatch one bounded JSON request."""
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= 64000:
                    raise ValueError("Oversized request")
                body = json.loads(self.rfile.read(length)) if length else {}
                with closing(connect(path, PROVIDER_ID)) as database:
                    result = dispatch(database, self.command, self.path, body)
                status = 200
            except (KeyError, ValueError, TypeError, sqlite3.Error):
                status, result = 400, {"error": "Fixture request rejected"}
            data = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = respond
        do_POST = respond

    # mkdtemp provides mode 0700. Other users on the multi-tenant host cannot
    # connect to the Unix socket, even if they can see its parent directory name.
    with TemporaryDirectory(prefix="grant-fixtures-", dir="/tmp") as directory:
        endpoint = Path(directory) / "http.sock"
        with UnixStreamServer(str(endpoint), Handler) as server:
            thread = Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True
            )
            thread.start()
            try:
                yield Provider(endpoint)
            finally:
                server.shutdown()
                thread.join()
