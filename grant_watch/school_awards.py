"""Separate directory outreach on older awards from proactive new-award alerts."""

from datetime import date

DISTRICT_DAYS = 3 * 365 + 1


def eligible(
    today: date,
    occurred: str,
    source: str,
    program: str,
    kind: str,
    amount: float | None,
    funds_end: str | None,
    backfill: int,
    suppressed: int,
) -> bool:
    """Allow older verified obligations only within the program's outreach window."""
    from .scoring import award_is_card_fresh

    try:
        age = (today - date.fromisoformat(occurred)).days
        end = date.fromisoformat(funds_end) if funds_end else None
    except (TypeError, ValueError):
        return False
    if age < 0 or (end and end < today):
        return False
    if not backfill and not suppressed and award_is_card_fresh(occurred, today):
        return True
    # USAspending marks old obligations as both backfill and suppressed on
    # import. No suppression-only record or undated observation is eligible.
    if (backfill, suppressed) not in {(0, 0), (1, 1)} or age <= 90:
        return False
    if (
        kind != "award_obligated"
        or not isinstance(amount, (int, float))
        or not amount > 0
    ):
        return False
    if program == "NSGP" and source == "usaspending-subaward:97.008":
        return age <= 365
    return (
        program == "SVPP"
        and source in {"usaspending:16.071", "usaspending:16.710"}
        and end is not None
        and age <= DISTRICT_DAYS
    )
