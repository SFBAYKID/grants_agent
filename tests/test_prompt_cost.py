"""Offline checks for Grant's cache lifetime, reuse boundaries and request counts."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from grant_watch import llm
from grant_watch.slack import conversation, venues


def test_repeated_tool_finishes_with_stable_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repeated tool costs one execution and exactly one summary, with no new actions."""
    monkeypatch.setenv("GRANT_PREFIX_TTL", "1h")
    client = Mock()
    monkeypatch.setattr(conversation, "Anthropic", lambda **kw: client)
    run = Mock(return_value=("large evidence " * 400, None))
    monkeypatch.setattr(conversation.tools, "run_tool", run)
    create = client.messages.create
    create.side_effect = [
        SimpleNamespace(
            stop_reason="tool_use",
            content=[
                SimpleNamespace(
                    type="tool_use", id=key, name="lead_stats", input={"state": "CA"}
                )
            ],
        )
        for key in ("first", "again")
    ] + [
        SimpleNamespace(
            stop_reason="end_turn",
            content=[
                SimpleNamespace(
                    type="text", text='{"intent":"question","reply":"Complete."}'
                )
            ],
        )
    ]
    assert conversation.respond("Compare every state.", None)["reply"] == "Complete."
    first, follow, last = [call.kwargs for call in create.call_args_list]
    run.assert_called_once()
    for part in ("tools", "system"):
        assert first[part] == follow[part] == last[part]
        assert first[part][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert len(first["messages"]) == 1
    assert "cache_control" not in str(first["messages"])
    assert follow["messages"][-1]["content"][-1]["cache_control"] == {
        "type": "ephemeral"
    }
    assert last["tool_choice"] == {"type": "none"}
    assert "cache_control" not in str(last["messages"])
    assert str(last["messages"]).count("large evidence") == 400
    assert "first" in last["messages"][-1]["content"][0]["content"]


def test_empty_replies_stop_after_one_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty response never consumes all six rounds."""
    client = Mock()
    monkeypatch.setattr(conversation, "Anthropic", lambda **kw: client)
    client.messages.create.return_value = SimpleNamespace(
        stop_reason="end_turn", content=[]
    )
    conversation.respond("Compare every state.", None)
    assert client.messages.create.call_count == 2
    assert all(
        m["content"] for m in client.messages.create.call_args.kwargs["messages"]
    )


def test_extract_reuse_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Concurrent identical pages share one call. Changed inputs and expired data miss."""
    clock = Mock(return_value=1)
    monkeypatch.setattr(llm, "monotonic", clock)
    monkeypatch.setattr(llm, "_EXTRACTIONS", llm.OrderedDict())
    client = Mock()
    create = client.messages.create
    create.return_value = SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text='{"name":"private-result"}')],
        usage=SimpleNamespace(
            input_tokens=25,
            output_tokens=4,
            cache_read_input_tokens=10,
            cache_creation_input_tokens=15,
            cache_creation=SimpleNamespace(
                ephemeral_5m_input_tokens=15, ephemeral_1h_input_tokens=0
            ),
        ),
    )
    with ThreadPoolExecutor(4) as pool:
        answers = list(
            pool.map(
                lambda x: llm.extract_text(client, "contact", "model", 300, x),
                ["private-page"] * 8,
            )
        )
    assert len(set(answers)) == 1
    create.assert_called_once()
    for args in [
        ("contact", "model", 300, "changed"),
        ("organization", "model", 300, "private-page"),
        ("contact", "new", 300, "private-page"),
        ("contact", "model", 400, "private-page"),
    ]:
        llm.extract_text(client, *args)
    clock.return_value = 301
    llm.extract_text(client, "contact", "model", 300, "private-page")
    assert create.call_count == 6
    logs = capsys.readouterr().err
    assert "private-" not in logs
    assert '"read": 10' in logs and '"write_5m": 15' in logs


def test_failed_extractions_are_retried() -> None:
    """Exceptions, truncation and invalid JSON never poison the local cache."""
    client = Mock()
    client.messages.create.side_effect = [RuntimeError("offline")] + [
        SimpleNamespace(
            stop_reason=reason, content=[SimpleNamespace(type="text", text=text)]
        )
        for reason, text in [
            ("max_tokens", "{}"),
            ("end_turn", "bad"),
            ("end_turn", "bad"),
        ]
    ]
    with pytest.raises(RuntimeError):
        llm.extract_text(client, "rfp", "model", 400, "broken")
    for _ in range(3):
        llm.extract_text(client, "rfp", "model", 400, "broken")
    assert client.messages.create.call_count == 4


def test_only_current_event_is_removed() -> None:
    """The same words at an earlier timestamp remain part of the evidence."""
    client = Mock()
    client.conversations_replies.return_value = {
        "messages": [{"ts": "1.0", "text": "yes"}, {"ts": "2.0", "text": "yes"}]
    }
    assert venues.thread_history(client, "C", "1.0", exclude_ts="2.0") == ["rep: yes"]


def test_sdk_wire_cache_and_privacy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check serialized requests with the real SDK and a local-only HTTP transport."""
    import json
    import anthropic
    import httpx

    sent: list[dict[str, object]] = []

    def receive(request: httpx.Request) -> httpx.Response:
        """Return synthetic Messages API responses without contacting the provider."""
        sent.append(json.loads(request.content))
        tool = len(sent) < 3
        block = (
            {
                "type": "tool_use",
                "name": "lead_stats",
                "input": {"state": "CA"},
                "id": f"tool{len(sent)}",
            }
            if tool
            else {"type": "text", "text": '{"intent":"question","reply":"Done."}'}
        )
        return httpx.Response(
            200,
            json={
                "type": "message",
                "role": "assistant",
                "id": "mock",
                "model": "claude-sonnet-5",
                "content": [block],
                "stop_reason": "tool_use" if tool else "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    monkeypatch.setenv("GRANT_PREFIX_TTL", "1h")
    with httpx.Client(transport=httpx.MockTransport(receive)) as transport:
        client = anthropic.Anthropic(api_key="offline", http_client=transport)
        monkeypatch.setattr(conversation, "Anthropic", lambda **kw: client)
        monkeypatch.setattr(
            conversation.tools, "run_tool", Mock(return_value=("test result", None))
        )
        monkeypatch.setattr(conversation, "_recall_for", lambda user: "per-user note")
        conversation.respond("Compare every state.", None)
    first, second, summary = sent
    assert first["tools"] == second["tools"] == summary["tools"]
    assert first["system"] == second["system"] == summary["system"]
    assert "per-user note" in str(first["system"])
    assert str(first["system"]).count("cache_control") == 1
    assert str(first).count("cache_control") == 2
    assert str(second).count("cache_control") == 3
    assert str(second).count("'ttl': '1h'") == 2
    assert summary["tool_choice"] == {"type": "none"}
    assert str(summary).count("cache_control") == 2
