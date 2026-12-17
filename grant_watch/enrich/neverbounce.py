"""Grant-only NeverBounce verification with a private, account-bound credit ledger."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from .. import paid_provider_authority as authority

KEY = "GRANT_NEVERBOUNCE_API_KEY"
RESULTS = frozenset({"valid", "catchall", "invalid", "disposable", "unknown"})


class VerificationHold(RuntimeError):
    """Verification evidence, account authority or credit capacity is unavailable."""


def _path() -> Path:
    """Require the explicit private ledger outside the project checkout."""
    path = Path(os.environ.get("GRANT_NEVERBOUNCE_LEDGER_PATH", "")).expanduser()
    if not path.is_absolute() or path.resolve().is_relative_to(
        Path(__file__).resolve().parents[2]
    ):
        raise VerificationHold(
            "Set an absolute grants-only NeverBounce ledger outside the checkout."
        )
    return path


def initialize() -> None:
    """Create a new private ledger exclusively during an operator-run bootstrap."""
    binding = authority.load_binding("neverbounce")
    path = _path()
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE account(authority_id TEXT NOT NULL, scope TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO account VALUES (?,?)",
            (binding.authority_id, binding.account_scope_id),
        )
        conn.execute("""CREATE TABLE checks (
            id INTEGER PRIMARY KEY, address_hash TEXT NOT NULL, started_at TEXT NOT NULL,
            result TEXT CHECK(result IN ('valid','catchall','invalid','disposable','unknown')))""")
        conn.execute("CREATE INDEX checks_address ON checks(address_hash,id)")


def cached(email: str) -> str:
    """Read an unexpired verdict from the bound ledger without spending on send."""
    binding = authority.load_binding("neverbounce")
    path = _path()
    authority._private_file(path)
    digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        if conn.execute("SELECT * FROM account").fetchall() != [
            (binding.authority_id, binding.account_scope_id)
        ]:
            raise VerificationHold("NeverBounce ledger belongs to another account.")
        row = conn.execute(
            "SELECT started_at,result FROM checks WHERE address_hash=? ORDER BY id DESC LIMIT 1",
            (digest,),
        ).fetchone()
    if row and timedelta(0) <= datetime.now(timezone.utc) - datetime.fromisoformat(
        row[0]
    ) < timedelta(days=30):
        return str(row[1] or "")
    return ""


def verify(email: str) -> str:
    """Return a fresh vendor verdict or reserve one credit before exactly one request."""
    email = email.strip().lower()
    if not re.fullmatch(r"[^\s<>@,;]+@(?:[a-z0-9-]+\.)+[a-z0-9-]+", email):
        raise VerificationHold("The stored vendor email is malformed.")
    binding = authority.require_call_authority("neverbounce", (KEY,))
    path = _path()
    authority._private_file(path)
    cap = int(os.getenv("GRANT_NEVERBOUNCE_MONTHLY_CREDITS") or 0)
    now = datetime.now(timezone.utc)
    digest = hashlib.sha256(email.encode()).hexdigest()
    with closing(
        sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=10)
    ) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT * FROM account").fetchall() != [
                (binding.authority_id, binding.account_scope_id)
            ]:
                raise VerificationHold("NeverBounce ledger belongs to another account.")
            last = conn.execute(
                "SELECT started_at,result FROM checks WHERE address_hash=? ORDER BY id DESC LIMIT 1",
                (digest,),
            ).fetchone()
            if last is not None:
                if last[1] is None:
                    raise VerificationHold(
                        "A prior NeverBounce check has no receipt. Reconcile it before retrying."
                    )
                age = now - datetime.fromisoformat(last[0])
                if age < timedelta(0):
                    raise VerificationHold(
                        "The verification ledger clock is in the future."
                    )
                if age < timedelta(days=30):
                    return str(last[1])
            used = conn.execute(
                "SELECT COUNT(*) FROM checks WHERE started_at >= ?",
                (now.strftime("%Y-%m-01"),),
            ).fetchone()[0]
            if used >= cap:
                raise VerificationHold(
                    "The Grant NeverBounce monthly credit ceiling has been reached."
                )
            attempt = conn.execute(
                "INSERT INTO checks(address_hash,started_at) VALUES (?,?)",
                (digest, now.isoformat()),
            ).lastrowid
        # NULL is a committed indeterminate reservation. A timeout or process crash
        # can consume a credit, so a second worker may never silently retry it.
        try:
            response = requests.get(
                "https://api.neverbounce.com/v4/single/check",
                params={"key": os.environ[KEY], "email": email},
                timeout=30,
                allow_redirects=False,
            )
            body = response.json()
        except (requests.RequestException, ValueError):
            raise VerificationHold("NeverBounce returned no usable receipt.") from None
        if (
            response.status_code != 200
            or not isinstance(body, dict)
            or body.get("status") != "success"
            or body.get("result") not in RESULTS
        ):
            raise VerificationHold(
                "NeverBounce returned no recognized verification result."
            )
        verdict = str(body["result"])
        with conn:
            conn.execute("UPDATE checks SET result=? WHERE id=?", (verdict, attempt))
        return verdict


def ready(required: int = 1) -> None:
    """Check authority, ledger and headroom before acquiring new prospect data."""
    binding = authority.require_call_authority("neverbounce", (KEY,))
    path = _path()
    authority._private_file(path)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        if conn.execute("SELECT * FROM account").fetchall() != [
            (binding.authority_id, binding.account_scope_id)
        ]:
            raise VerificationHold("NeverBounce ledger belongs to another account.")
        used = conn.execute(
            "SELECT COUNT(*) FROM checks WHERE started_at >= ?",
            (datetime.now(timezone.utc).strftime("%Y-%m-01"),),
        ).fetchone()[0]
    if required < 1 or used + required > int(
        os.getenv("GRANT_NEVERBOUNCE_MONTHLY_CREDITS") or 0
    ):
        raise VerificationHold("Insufficient NeverBounce verification capacity.")
