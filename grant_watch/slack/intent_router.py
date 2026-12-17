"""Deterministic pre-model routing for common Grant questions.

Why: capability questions ("what can I ask you?") and simple source-inventory
listings deserve instant, dependable answers instead of a free-form model turn
that can drift. This module recognizes a few tolerant phrasings BEFORE any
Anthropic call and answers them from a fixed capabilities script or validated
local discovery evidence. Anything unrecognized returns None and falls through
unchanged to the conversational model in conversation.respond().

It runs AFTER source_status.slack_source_status_reply, which already handles
the richer inventory phrasings and the paid-discovery refusal — this router
only catches what that pre-pass misses.
"""

from __future__ import annotations

import re

from .source_status import (
    _namespace_from_text,
    _state_from_text,
    source_inventory_status,
)

# Grant's fixed capability answer. Facts only: every line maps to a shipped
# workflow (search_leads, lead_stats, find_contact, source_inventory_status,
# Salesforce previews, and the Persequor handoff). No backticks (Slack renders
# them red); bullets and plain quotes only.
CAPABILITIES_REPLY = """Happy to introduce myself! I'm Grant. Here's what I can do:
• Find schools and cities that recently won government security funding — the freshest awards rise to the top
• Search our grant leads by state, program, grade, amount, or date
• Pull a list of open RFPs for a state and hand you an Excel or Google Sheet
• Break down our leads by state, program, or grade
• Track down the best contact at an awardee and check Salesforce for them
• Show which funding sources we've reviewed and how far research coverage has gotten
• Post the best new opportunity here on my own — a district that just got funded outranks an open RFP
• Add qualified leads to Salesforce — you approve every change first
• Bring in Persequor to draft outreach email — a human always approves the send

Try one of these:
• "Find gold school leads in Michigan"
• "Give me the open RFPs in California as an Excel"
• "Who's the best contact at Mt. Morris Consolidated Schools?"

Just ask in plain English, right here in the thread."""

# Capability-help family: tolerant phrasings of "what can you do for me?".
_CAPABILITY_PATTERNS = (
    re.compile(r"\bwhat(?:\s+\w+){0,4}\s+can\s+i\s+ask\b"),
    re.compile(r"\bwhat\s+can\s+you\s+(?:do|help)\b"),
    re.compile(r"\bwhat\s+do\s+you\s+do\b"),
    re.compile(r"\bwhat\s+are\s+you\s+(?:capable\s+of|able\s+to\s+do|for)\b"),
    re.compile(r"\bwhat\s+are\s+your\s+capabilities\b"),
    re.compile(r"\bhow\s+(?:do|can|should)\s+i\s+use\s+(?:you|grant|this)\b"),
    re.compile(
        r"^\s*(?:@?grant[,:!]?\s*)?(?:hi|hey|hello)?[,!.\s]*"
        r"help(?:\s+me)?\s*[?!.]*\s*$"
    ),
)
# Reviewed-sources family: listing asks the source_status pre-pass doesn't
# recognize ("what sources…", "show me the sources you've reviewed"). The
# lookahead keeps figurative uses ("sources of funding") on the model path.
_REVIEWED_SOURCES_PATTERN = re.compile(
    r"\b(?:what|which|show|list|see)\b[^.?!]{0,40}\bsources\b(?!\s+of\b)"
    r"|\bsources\b[^.?!]{0,30}\breviewed\b"
)
# Discovery-status family: bare "coverage" or loose "…discovery…" wording.
_COVERAGE_PATTERN = re.compile(r"\bcoverage\b")
_DISCOVERY_PATTERN = re.compile(r"\bdiscovery\b")
_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
_LIMIT_PATTERN = re.compile(
    r"\b(?:top|last|latest|show|first)\s+(\d{1,2}|" + "|".join(_NUMBER_WORDS) + r")\b"
)


def _requested_limit(lowered_text: str, default: int = 10) -> int:
    """Read an explicit small count ("last 5", "top three") from the message."""
    match = _LIMIT_PATTERN.search(lowered_text)
    if match is None:
        return default
    raw = match.group(1)
    count = int(raw) if raw.isdigit() else _NUMBER_WORDS[raw]
    return min(25, max(1, count))


# A destructive request must be refused BEFORE the model can answer it. Grant's
# Salesforce client is create-only by construction — there is no delete or update
# primitive anywhere — so the dangerous failure is not a bad write, it is a soothing
# "done, I removed that" for something that never happened, followed by a rep who
# believes their CRM is clean. The verb and the object must BOTH appear.
_REMOVAL_VERB = re.compile(
    r"\b(?:delete|remove|erase|undo|revert|un-?add|take\s+(?:it|them|him|her|that)?\s*off|"
    r"get\s+rid\s+of|drop)\b"
)
_REMOVAL_OBJECT = re.compile(
    r"\b(?:campaign|member|members|lead|leads|contact|contacts|record|records|"
    r"opportunity|account|note|notes|list)\b"
)

REMOVAL_REFUSAL = (
    "I can't do that one — I can only CREATE records in Salesforce. There's no "
    "delete or edit path built into me at all, so I can't remove a campaign, take "
    "members off one, or undo a record I made.\n\n"
    "What I can do instead:\n\n"
    "• Cancel a preview I haven't written yet — just say cancel before you approve it.\n\n"
    "• Mark a lead not relevant, so I stop surfacing it to the team.\n\n"
    "• Give you the Salesforce link so you can remove it there in a couple of clicks.\n\n"
    "Want me to do any of those?"
)


# A request to ADD or CHANGE something is not a removal, even when it contains a
# word like "update" or "replace". Checked first so "remove the old number and put
# this one in" reads as the edit it is.
_ADDITIVE_RE = re.compile(
    # "record" is deliberately absent: it is a noun far more often than a verb here
    # ("undo that record"), and treating it as additive turned a removal into an edit.
    r"\b(?:add|store|save|set|update|change|replace|put|correct|fix)\b"
)


def removal_request(user_text: str) -> bool:
    """True when ANY clause of the message asks Grant to destroy or undo something.

    Checked clause by clause, not message-wide. An earlier version returned False the
    moment an additive verb appeared ANYWHERE, so "delete that campaign and add the
    new one" or "can you fix this — remove those members" sailed past the guard on
    the strength of one unrelated word. Splitting first means an additive verb only
    excuses the clause it is actually in, and a removal anywhere still refuses.
    """
    clauses = re.split(
        r"[,;.!?:]|\band\b|\bthen\b|\bbut\b|\balso\b|\n|—|--", user_text.lower()
    )
    for clause in clauses:
        if not clause.strip():
            continue
        if _ADDITIVE_RE.search(clause):
            continue
        if _REMOVAL_VERB.search(clause) and _REMOVAL_OBJECT.search(clause):
            return True
    return False


def deterministic_reply(
    user_text: str, thread_context: list[str] | None = None
) -> str | None:
    """Answer a recognized routine question without constructing a model client.

    Returns the finished Slack reply text, or None when the message belongs on
    the conversational model path. Routing keys on the current human message
    only; thread context is accepted for signature parity but unused.
    """
    del thread_context
    lowered = user_text.lower()
    if removal_request(user_text):
        return REMOVAL_REFUSAL
    if re.search(
        r"\b(?:google excel spreadsheet|(?:outreach|campaign|email|wave|grant)[- ](?:google |excel )?(?:tracker|spreadsheet|sheet|log|history)|(?:sheet|spreadsheet|tracker) (?:of |for |with )?(?:the |our )?(?:campaigns?|emails?|outreach|waves?)|(?:what|which) emails (?:have you sent|did you send|are you sending)|sent emails|proposed emails)\b",
        lowered,
    ) or re.fullmatch(
        r"(?:please )?(?:(?:give|send|show) me |where(?:'s| is) |open )?(?:the |our )?google sheets?[?.! ]*",
        lowered,
    ):
        from ..outreach_review import tracker_id

        key = tracker_id()
        if key:
            return f"<https://docs.google.com/spreadsheets/d/{key}/edit|Grant outreach tracker> · Wave 1–3 are drafts. Check Sent for receipts."
    if any(pattern.search(lowered) for pattern in _CAPABILITY_PATTERNS):
        return CAPABILITIES_REPLY
    if _REVIEWED_SOURCES_PATTERN.search(lowered):
        return source_inventory_status(
            view="reviewed_sources",
            state=_state_from_text(user_text),
            namespace=_namespace_from_text(user_text),
            limit=_requested_limit(lowered),
        )
    if _COVERAGE_PATTERN.search(lowered):
        return source_inventory_status(
            view="coverage",
            state=_state_from_text(user_text),
            namespace=_namespace_from_text(user_text),
        )
    if _DISCOVERY_PATTERN.search(lowered):
        return source_inventory_status(
            view="summary", state=_state_from_text(user_text)
        )
    return None
