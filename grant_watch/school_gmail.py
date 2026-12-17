"""Grant-owned Gmail OAuth, inbox checks and single-attempt email delivery."""

from __future__ import annotations

import base64
import os
import sqlite3
from dataclasses import replace
from email.message import EmailMessage
from pathlib import Path

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from .school_fleet import MAILBOXES
from .school_inbox import Signal, classify
from .paid_provider_authority import _private_file
from .school_prospects import ResearchHold

SCOPES = tuple(
    "https://www.googleapis.com/auth/gmail." + scope for scope in ("readonly", "send")
)
BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


def token_path(address: str) -> Path:
    """Resolve credentials only for an explicit address in the dedicated token directory."""
    if address not in MAILBOXES:
        raise ResearchHold("This mailbox is outside Grant's assigned HQ fleet.")
    directory = Path(os.environ["GRANT_GMAIL_TOKEN_DIR"])
    if not directory.is_absolute():
        raise ResearchHold("Invalid Grant Gmail token directory.")
    return directory / f"{address}.json"


def headers_for(address: str) -> dict[str, str]:
    """Refresh the owner's OAuth grant and confirm its actual mailbox with Google."""
    path = token_path(address)
    _private_file(path)
    credentials = Credentials.from_authorized_user_file(str(path), scopes=SCOPES)
    credentials.refresh(Request())
    headers = {"Authorization": "Bearer " + str(credentials.token)}
    identity = get("profile", headers)
    if str(identity.get("emailAddress", "")).casefold() != address.casefold():
        raise ResearchHold("The Google authorization belongs to a different mailbox.")
    return headers


def get(path: str, headers: dict[str, str], **params: str) -> dict:
    """Perform a single read and refuse incomplete or unauthenticated responses."""
    response = requests.get(
        f"{BASE}/{path}",
        headers=headers,
        params=params,
        timeout=20,
        allow_redirects=False,
    )
    response.raise_for_status()
    value = response.json()
    if response.status_code != 200 or not isinstance(value, dict):
        raise ResearchHold("Gmail did not return a complete object.")
    return value


def inbound_signals(
    addresses: list[str],
    recipients: list[str],
    district_domain: str,
    previous_threads: set[str],
    since_epoch: int,
    thread_owner: str,
    *,
    active: bool = True,
) -> list[Signal]:
    """Detect replies across all sender inboxes, including new threads, spam and bounces."""
    signals: list[Signal] = []
    for mailbox in addresses:
        headers = headers_for(mailbox)
        linked = previous_threads if mailbox == thread_owner else set()
        observed: set[str] = set()

        def inspect_message(message_id: str) -> None:
            """Use raw evidence once per receiving mailbox across search and thread reads."""
            if message_id in observed:
                return
            observed.add(message_id)
            msg = get("messages/" + message_id, headers, format="raw")
            labels = set(msg.get("labelIds", []))
            if labels.intersection({"SENT", "DRAFT"}):
                return
            thread = str(msg["threadId"])
            signal = classify(
                base64.urlsafe_b64decode(msg["raw"] + "==="),
                district_domain,
                recipients,
                linked_thread=thread in linked,
            )
            if signal:
                signals.append(
                    replace(
                        signal,
                        mailbox=mailbox,
                        thread=thread,
                        message_id=message_id,
                        summary=""
                        if labels.intersection({"SPAM", "TRASH"})
                        else signal.summary,
                    )
                )

        query = f"in:anywhere -in:sent -in:drafts after:{since_epoch - 1} " + (
            "{from:"
            + district_domain
            + " from:mailer-daemon from:postmaster "
            + " ".join(f"from:{r}" for r in recipients)
            + "}"
        )
        page = ""
        seen: set[str] = set()
        for _ in range(20):
            params = {"q": query, "maxResults": "100", "includeSpamTrash": "true"}
            if page:
                params["pageToken"] = page
            data = get("messages", headers, **params)
            if "messages" not in data and data.get("resultSizeEstimate") != 0:
                raise ResearchHold("Gmail inbox scan is incomplete.")
            for item in data.get("messages", []):
                inspect_message(item["id"])
            page = str(data.get("nextPageToken") or "")
            if not page:
                break
            if page in seen:
                raise ResearchHold("Gmail repeated an inbox page.")
            seen.add(page)
        else:
            raise ResearchHold("Gmail inbox scan exceeded its page budget.")
        for thread_id in linked:
            thread = get("threads/" + thread_id, headers, format="metadata")
            if not thread.get("messages"):
                raise ResearchHold("The prior Gmail thread is unavailable.")
            for item in thread["messages"]:
                if "SENT" in item.get("labelIds", []) or "DRAFT" in item.get(
                    "labelIds", []
                ):
                    continue
                if active or int(item["internalDate"]) >= (since_epoch - 1) * 1000:
                    inspect_message(item["id"])
    return signals


def deliver(
    headers: dict[str, str],
    sender: str,
    step: sqlite3.Row,
    prior: sqlite3.Row | None = None,
    copies: tuple[str, ...] = (),
) -> tuple[str, str]:
    """Submit the immutable MIME content once; any missing receipt is indeterminate."""
    message = EmailMessage()
    message["From"] = sender
    message["To"] = step["recipient"]
    message["Subject"] = step["subject"]
    if copies:
        message["Cc"] = ", ".join(copies)
    message["Message-ID"] = f"<grant.{step['token']}@{sender.split('@')[1]}>"
    payload: dict[str, str] = {}
    if prior is not None:
        reference = f"<grant.{prior['token']}@{sender.split('@')[1]}>"
        message["In-Reply-To"] = reference
        message["References"] = reference
        payload["threadId"] = prior["thread_id"]
    message.set_content(step["body"])
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
    response = requests.post(
        f"{BASE}/messages/send",
        headers=headers,
        json={**payload, "raw": raw},
        timeout=30,
        allow_redirects=False,
    )
    response.raise_for_status()
    receipt = response.json()
    if (
        response.status_code != 200
        or not receipt.get("id")
        or not receipt.get("threadId")
    ):
        raise ResearchHold("Gmail send receipt is incomplete.")
    return str(receipt["id"]), str(receipt["threadId"])


def authorize(address: str) -> None:
    """Run one desktop OAuth consent locally and persist only a matching identity."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    target = token_path(address)
    client_path = Path(os.environ["GRANT_GMAIL_OAUTH_CLIENT_PATH"])
    _private_file(client_path)
    if target.exists():
        raise ResearchHold("A token already exists for this mailbox.")
    flow = InstalledAppFlow.from_client_secrets_file(str(client_path), scopes=SCOPES)
    credentials = flow.run_local_server(
        port=0, access_type="offline", prompt="consent", login_hint=address
    )
    profile = get("profile", {"Authorization": f"Bearer {credentials.token}"})
    if (
        profile.get("emailAddress", "").lower() != address
        or not credentials.refresh_token
    ):
        raise ResearchHold("Consent identity or refresh token was not verified.")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(
        os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
    ) as file:
        file.write(credentials.to_json())
