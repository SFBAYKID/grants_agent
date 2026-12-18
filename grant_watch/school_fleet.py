"""Evaluate the three Grant mailboxes against documented Smartlead warm-up evidence."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import roster


DOMAIN = "monarchconnectedhq.com"
# Bind warm-up evidence to the Smartlead account actually verified for each rep.
MAILBOXES = {
    "kerry@monarchconnectedhq.com": ("kerry@monarchconnected.com", "26890875"),
    "anthony@monarchconnectedhq.com": ("anthony@monarchconnected.com", "26890834"),
    "brett@monarchconnectedhq.com": ("brett@monarchconnected.com", "26890860"),
}


def _stamp(value: object) -> datetime:
    """Read an explicit timezone-aware instant so 30 full days are required."""
    stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("warm-up evidence must include timezone")
    return stamp.astimezone(timezone.utc)


def check(path: Path, now: datetime) -> list[str]:
    """List readiness holds from an operator's current, mailbox-specific evidence."""
    return evaluate(json.loads(path.read_text(encoding="utf-8")), now)


def evaluate(data: dict, now: datetime) -> list[str]:
    """Check a captured fleet configuration without reopening the file."""

    domain = str(data["domain"]).strip().lower()
    boxes = data["mailboxes"]
    if domain != DOMAIN:
        raise ValueError(f"Grant's sending domain must be {DOMAIN}")
    if not isinstance(boxes, list) or len(boxes) != len(MAILBOXES):
        raise ValueError("expected three Grant mailboxes")
    holds: list[str] = []
    seen_addresses: set[str] = set()
    for box in boxes:
        email = str(box["email"])
        identity = (
            roster.email_for_slack(box["owner_slack"]),
            str(box["smartlead_mailbox_id"]),
        )
        if email in seen_addresses or MAILBOXES.get(email) != identity:
            raise ValueError(
                "Grant mailbox, roster owner and Smartlead ID must match the assigned fleet"
            )
        seen_addresses.add(email)
        if "gmail_activity" in box:
            if (
                box.get("warmup_active") is not True
                or box.get("aligned_seed_passed") is not True
                or not paired(box["gmail_activity"], email, now)
            ):
                holds.append(
                    f"{email}: needs 30 days of paired Gmail activity and aligned seed."
                )
            continue
        if (
            box.get("continuous_warmup_started_at") is None
            or box.get("checked_at") is None
        ):
            holds.append(
                f"{email}: confirm the continuous warm-up start and last check."
            )
            continue
        start = _stamp(box["continuous_warmup_started_at"])
        checked = _stamp(box["checked_at"])
        if not (start <= checked <= now and now - checked <= timedelta(days=1)):
            holds.append(f"{email}: refresh the Smartlead evidence.")
        elif box["warmup_active"] is not True or checked - start < timedelta(days=30):
            holds.append(f"{email}: 30 full days of active warm-up are unconfirmed.")
        elif box["aligned_seed_passed"] is not True:
            holds.append(
                f"{email}: the internal seed needs aligned SPF, DKIM and DMARC evidence."
            )
    return holds


def paired(activity: object, email: str, now: datetime) -> bool:
    """Require two independent signals each Pacific day over at least 720 elapsed hours."""
    from .school_drip import PACIFIC

    if not isinstance(activity, dict) or activity.get("address") != email:
        return False
    observed = _stamp(activity["observed_at"])
    if not timedelta(0) <= now - observed <= timedelta(hours=24):
        return False
    days = activity["days"]
    latest = None
    for offset in range(32):
        day = now.astimezone(PACIFIC).date() - timedelta(days=offset)
        if day.isoformat() not in days:
            if not offset:
                continue
            return False
        incoming, outgoing = map(_stamp, days[day.isoformat()])
        if any(
            t > observed or t.astimezone(PACIFIC).date() != day
            for t in (incoming, outgoing)
        ):
            return False
        if latest is None:
            latest = min(incoming, outgoing)
            if now - latest > timedelta(hours=24):
                return False
        if latest - max(incoming, outgoing) >= timedelta(days=30):
            return True
    return False
