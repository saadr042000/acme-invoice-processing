"""The requests sent to Claude and the handling of its replies, over a simulated network."""

import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel, ConfigDict

from acme_invoices.adapters.claude import MAX_OUTPUT_TOKENS, ClaudeModel, strict_schema
from acme_invoices.agents.llm import Concerns, Critique
from acme_invoices.config import DEFAULT_MODEL
from acme_invoices.domain.errors import ModelError, SetupError
from acme_invoices.domain.extraction import RawInvoice
from acme_invoices.domain.models import ApprovalDraft
from acme_invoices.ports import Tool
from acme_invoices.spending import Spending

SECRET = "test-key"  # noqa: S105
THINKING = {"type": "thinking", "thinking": "", "signature": "signed"}


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int
    note: str | None = None


def _reply(*content: dict[str, Any], stop: str = "end_turn") -> httpx2.Response:
    body = {
        "id": "m1",
        "type": "message",
        "role": "assistant",
        "model": DEFAULT_MODEL,
        "content": list(content),
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100},
    }
    return httpx2.Response(200, json=body)


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _call(name: str, arguments: dict[str, Any]) -> httpx2.Response:
    block = {"type": "tool_use", "id": "t1", "name": name, "input": arguments}
    return _reply(THINKING, block, stop="tool_use")


def _error(status: int, message: str = "no") -> httpx2.Response:
    body = {"type": "error", "error": {"type": "some_error", "message": message}}
    return httpx2.Response(status, json=body, headers={"x-should-retry": "false"})


GOOD = _reply(_text('{"value": 1, "note": null}'))


class Server:
    def __init__(self, *replies: httpx2.Response) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.hosts: set[str] = set()

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        self.hosts.add(request.url.host)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return httpx2.Response(reply.status_code, content=reply.content, headers=reply.headers)


def _model(
    handler: Callable[[httpx2.Request], httpx2.Response], spending: Spending | None = None
) -> ClaudeModel:
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    return ClaudeModel(SECRET, DEFAULT_MODEL, spending or Spending(Decimal(5)), client)


def _ask(server: Server, *tools: Tool, spending: Spending | None = None) -> Answer:
    data: dict[str, object] = {"text": 'a "quoted" text'}
    return _model(server, spending).ask("tester", "Rules", data, Answer, tools)


DOUBLE = Tool("double", "Double it.", "word", lambda word: word * 2)


def test_sends_instructions_apart_from_untrusted_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.test")
    server = Server(GOOD)
    assert _ask(server).value == 1
    request = server.requests[0]
    assert server.hosts == {"api.anthropic.com"}
    assert request["model"] == DEFAULT_MODEL
    assert request["system"] == "Rules"
    assert json.loads(request["messages"][0]["content"]) == {"text": 'a "quoted" text'}
    assert request["output_config"]["format"]["schema"]["required"] == ["value", "note"]


def test_runs_tools_and_keeps_the_history_unchanged() -> None:
    server = Server(_call("double", {"word": "ab"}), GOOD)
    assert _ask(server, DOUBLE).value == 1
    first, second = (request["messages"] for request in server.requests)
    assert second[:1] == first
    assert second[1]["content"][0] == THINKING
    result = {"type": "tool_result", "tool_use_id": "t1", "content": '"abab"'}
    assert second[2] == {"role": "user", "content": [result]}


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("pay", {"word": "x"}),
        ("double", {}),
        ("double", {"word": 5}),
        ("double", {"word": "x" * 201}),
    ],
)
def test_reports_bad_tool_requests_to_the_model(name: str, arguments: dict[str, Any]) -> None:
    server = Server(_call(name, arguments), GOOD)
    _ask(server, DOUBLE)
    assert "error" in json.loads(server.requests[1]["messages"][-1]["content"][0]["content"])


def test_asks_once_for_a_corrected_reply() -> None:
    server = Server(_reply(_text('{"value": "x"}')), GOOD)
    assert _ask(server).value == 1
    assert "Invalid reply" in server.requests[1]["messages"][-1]["content"]


def test_asks_again_when_the_reply_never_matched_the_form() -> None:
    server = Server(_reply(_text('{"val'), stop="schema_enforcement_failed"), GOOD)
    assert _ask(server).value == 1
    assert server.requests[0] == server.requests[1]


@pytest.mark.parametrize(
    ("reply", "message", "requests"),
    [
        (_reply(_text("nonsense")), "usable answer", 2),
        (_reply(), "usable answer", 2),
        (_call("double", {"word": "x"}), "usable answer", 8),  # endless tool use
        (_reply(_text('{"value": 1, "note": null}'), stop="max_tokens"), "stopped", 1),
        (_reply(stop="refusal"), "stopped", 1),
        (_reply(stop="schema_enforcement_failed"), "stopped", 2),
        (_error(401), "API key", 1),
        (_error(429), "limiting", 1),
        (_error(400, "Your credit balance is too low"), "no API credits", 1),
        (_error(500), "error 500", 1),
    ],
)
def test_failures_become_model_errors(reply: httpx2.Response, message: str, requests: int) -> None:
    server = Server(reply)
    with pytest.raises(ModelError, match=message) as error:
        _ask(server, DOUBLE)
    assert len(server.requests) == requests
    assert SECRET not in str(error.value)


def test_counts_the_cost_of_every_reply_even_unusable_ones() -> None:
    spending = Spending(Decimal(5))
    with pytest.raises(ModelError):
        _ask(Server(_reply(_text("nonsense"))), spending=spending)
    assert spending.spent == 2 * (1000 * Decimal(2) + 100 * Decimal(10)) / 1_000_000


def test_stops_before_a_request_that_could_pass_the_limit() -> None:
    output = MAX_OUTPUT_TOKENS * Decimal(10) / 1_000_000
    server = Server(GOOD)
    with pytest.raises(ModelError, match="spending limit"):
        _ask(server, spending=Spending(output))
    assert not server.requests
    assert _ask(server, spending=Spending(output + Decimal("0.05"))).value == 1


def test_needs_a_key_or_a_sign_in(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    with pytest.raises(SetupError, match="ant auth login"):
        ClaudeModel(None, DEFAULT_MODEL, Spending(Decimal(5)))


@pytest.mark.parametrize("reply_type", [RawInvoice, Concerns, ApprovalDraft, Critique])
def test_every_reply_schema_is_strict(reply_type: type[BaseModel]) -> None:
    unsupported = {"default", "maxLength", "minLength", "maxItems", "maximum", "minimum", "pattern"}

    def check(node: Any) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("properties"), dict):
                assert node["additionalProperties"] is False
                assert node["required"] == list(node["properties"])
            assert not unsupported & set(node)
            for child in node.values():
                check(child)
        elif isinstance(node, list):
            for child in node:
                check(child)

    check(strict_schema(reply_type))
