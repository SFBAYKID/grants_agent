"""Shared bounded client policy for every Anthropic request.

Slack handlers, cron jobs, and enrichers must not inherit the SDK's potentially long
default wait/retry behavior.  Keeping these options in one tiny module makes a new
model call bounded by construction and gives tests one policy to pin.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections import OrderedDict
from threading import Lock
from time import monotonic

# SDK content blocks and request variants differ by operation.
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from anthropic import Anthropic
    from anthropic.types import Message

ANTHROPIC_TIMEOUT_SECONDS = 60.0
ANTHROPIC_MAX_RETRIES = 2


def anthropic_client_options() -> dict[str, float | int]:
    """Return a fresh options mapping for one bounded Anthropic client."""
    return {
        "timeout": ANTHROPIC_TIMEOUT_SECONDS,
        "max_retries": ANTHROPIC_MAX_RETRIES,
    }


def stable_cache() -> dict[str, str]:
    """Reserve premium writes for deployments with measured reuse across long gaps."""
    if os.getenv("GRANT_PREFIX_TTL", "").strip() == "1h":
        return {"type": "ephemeral", "ttl": "1h"}
    return {"type": "ephemeral"}


def rolling_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mark only the latest tool result, without changing saved history or earlier calls."""
    latest = messages[-1]
    blocks = latest["content"]
    if (
        latest["role"] != "user"
        or not isinstance(blocks, list)
        or not blocks
        or blocks[-1].get("type") != "tool_result"
    ):
        return messages.copy()
    marked = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
    return [*messages[:-1], {**latest, "content": [*blocks[:-1], marked]}]


def request(client: Anthropic, operation: str, **params: Any) -> Message:
    """Record provider counters only. Missing usage must never cause a billable retry."""
    response = client.messages.create(**params)
    usage = getattr(response, "usage", None)
    if usage is not None:
        creation = getattr(usage, "cache_creation", None)
        metrics = {
            "operation": operation,
            "model": params["model"],
            "input": getattr(usage, "input_tokens", None),
            "output": getattr(usage, "output_tokens", None),
            "read": getattr(usage, "cache_read_input_tokens", None),
            "write": getattr(usage, "cache_creation_input_tokens", None),
            "write_5m": getattr(creation, "ephemeral_5m_input_tokens", None),
            "write_1h": getattr(creation, "ephemeral_1h_input_tokens", None),
        }
        try:
            print("[grant-usage]", json.dumps(metrics, default=str), file=sys.stderr)
        except (OSError, ValueError):
            # A closed log stream must not lose a paid response.
            pass
    return response


# One process, public-page extractions only. Retain digests and small answers,
# never full pages, personal Slack messages, CRM decisions or tool actions.
_EXTRACTIONS: OrderedDict[bytes, tuple[float, str]] = OrderedDict()
_LOCK = Lock()
_STRIPES = tuple(Lock() for _ in range(32))
_MAX_ENTRIES = 128
_TTL_SECONDS = 300


def extract_text(
    client: Anthropic, operation: str, model: str, limit: int, prompt: str
) -> str:
    """Coalesce identical concurrent extractions and reuse complete JSON for five minutes."""
    key = hashlib.sha256(
        json.dumps([operation, model, limit, prompt]).encode()
    ).digest()
    with _STRIPES[key[0] % len(_STRIPES)]:
        with _LOCK:
            cached = _EXTRACTIONS.get(key)
            if cached and cached[0] > monotonic():
                _EXTRACTIONS.move_to_end(key)
                try:
                    print("[grant-reuse]", operation, file=sys.stderr)
                except (OSError, ValueError):
                    pass
                return cached[1]
        reply = request(
            client,
            operation,
            model=model,
            max_tokens=limit,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = "".join(b.text for b in reply.content if b.type == "text").strip()
        if getattr(reply, "stop_reason", None) != "end_turn":
            return raw
        try:
            parsed = json.loads(raw)
        except (ValueError, RecursionError):
            return raw
        if parsed is None or isinstance(parsed, dict):
            with _LOCK:
                _EXTRACTIONS[key] = (monotonic() + _TTL_SECONDS, raw)
                _EXTRACTIONS.move_to_end(key)
                if len(_EXTRACTIONS) > _MAX_ENTRIES:
                    _EXTRACTIONS.popitem(last=False)
        return raw
