"""Claude, through Anthropic's Messages API."""

import json
import logging
import time
from collections.abc import Sequence
from typing import Any, TypeVar

import httpx2
from anthropic import (
    Anthropic,
    AnthropicError,
    APIConnectionError,
    APIStatusError,
    AuthenticationError,
    RateLimitError,
    transform_schema,
)
from pydantic import BaseModel, ValidationError

from acme_invoices.config import PRICES
from acme_invoices.domain.errors import ModelError, SetupError
from acme_invoices.observability import log_event
from acme_invoices.ports import Tool
from acme_invoices.spending import Spending

logger = logging.getLogger(__name__)
Reply = TypeVar("Reply", bound=BaseModel)

BASE_URL = "https://api.anthropic.com"  # fixed, so that no setting can send the key elsewhere
MAX_REQUESTS = 8  # per question, including tool rounds
MAX_OUTPUT_TOKENS = 8_000  # per request, including the model's thinking
TIMEOUT_SECONDS = 120


class ClaudeModel:
    def __init__(
        self,
        api_key: str | None,
        model: str,
        spending: Spending,
        http_client: httpx2.Client | None = None,
    ) -> None:
        """Without a key, the library uses the sign-in made by `ant auth login`."""
        self._model = model
        self._price = PRICES[model]
        self._spending = spending
        self._client = Anthropic(
            api_key=api_key,
            base_url=BASE_URL,
            timeout=TIMEOUT_SECONDS,
            max_retries=2,
            http_client=http_client,
        )
        if not (self._client.api_key or self._client.auth_token or self._client.credentials):
            raise SetupError(
                "Claude needs a sign-in or a key. Run `ant auth login`, set ANTHROPIC_API_KEY in "
                ".env, or use LLM_PROVIDER=offline."
            )

    def ask(
        self,
        role: str,
        instructions: str,
        data: dict[str, object],
        reply_type: type[Reply],
        tools: Sequence[Tool] = (),
    ) -> Reply:
        # JSON keeps untrusted text inside a quoted string, apart from the instructions.
        # The conversation only ever grows: Claude rejects a history that was edited.
        messages: list[Any] = [{"role": "user", "content": json.dumps(data, ensure_ascii=False)}]
        request: dict[str, Any] = {
            "system": instructions,
            "messages": messages,
            "tools": [_describe(tool) for tool in tools],
            "output_config": {
                "effort": "medium",
                "format": {"type": "json_schema", "schema": strict_schema(reply_type)},
            },
        }
        may_correct = True
        for _ in range(MAX_REQUESTS):
            response = self._request(role, request)
            if response.stop_reason == "tool_use":
                results = [
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": _run_tool(tools, block.name, block.input),
                    }
                    for block in response.content
                    if block.type == "tool_use"
                ]
                messages.append({"role": "assistant", "content": response.content})
                messages.append({"role": "user", "content": results})
                continue
            if response.stop_reason == "schema_enforcement_failed" and may_correct:
                may_correct = False  # discard this reply and ask again
                continue
            if response.stop_reason != "end_turn":
                raise ModelError("The language model stopped before finishing.")
            texts = [block.text for block in response.content if block.type == "text"]
            try:
                return reply_type.model_validate_json(texts[-1] if texts else "")
            except ValidationError as error:
                if not may_correct:
                    break
                may_correct = False
                problems = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()]
                if response.content:
                    messages.append({"role": "assistant", "content": response.content})
                messages.append(
                    {"role": "user", "content": f"Invalid reply. Correct it: {problems[:10]}"}
                )
        raise ModelError("The language model did not give a usable answer.")

    def _request(self, role: str, request: dict[str, Any]) -> Any:
        # Text has several bytes per token, so counting bytes safely overestimates the cost.
        size = len(json.dumps(request, default=_as_json).encode())
        self._spending.check(self._price.cost(size, MAX_OUTPUT_TOKENS))
        started = time.monotonic()
        try:
            response: Any = self._client.messages.create(
                model=self._model, max_tokens=MAX_OUTPUT_TOKENS, **request
            )
        except AnthropicError as error:
            log_event(
                logger,
                "model_error",
                level=logging.WARNING,
                role=role,
                error=type(error).__name__,
                request_id=getattr(error, "request_id", None),
            )
            raise ModelError(_explain(error)) from error
        cost = self._price.cost(response.usage.input_tokens, response.usage.output_tokens)
        self._spending.add(cost)
        log_event(
            logger,
            "model_call",
            role=role,
            stop_reason=response.stop_reason,
            seconds=round(time.monotonic() - started, 2),
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            cost_usd=str(cost),
        )
        return response


def _explain(error: AnthropicError) -> str:
    if isinstance(error, AuthenticationError):
        return "Claude rejected the API key or sign-in."
    if isinstance(error, RateLimitError):
        return "Claude is limiting requests from this account. Try again later."
    if isinstance(error, APIStatusError):
        if "credit balance" in str(error):
            return "The Claude account has no API credits left."
        return f"Claude refused the request (error {error.status_code})."
    if isinstance(error, APIConnectionError):
        return "Claude could not be reached."
    return "Claude could not be used. Check the API key or sign-in."


def _as_json(value: Any) -> Any:
    return value.model_dump(mode="json")


def strict_schema(reply_type: type[BaseModel]) -> dict[str, Any]:
    """Require every field, so that the model says null instead of leaving one out."""

    def tighten(node: Any) -> Any:
        if isinstance(node, list):
            return [tighten(child) for child in node]
        if not isinstance(node, dict):
            return node
        result = {key: tighten(child) for key, child in node.items() if key != "default"}
        if isinstance(node.get("properties"), dict):
            result["required"] = list(node["properties"])
        return result

    return transform_schema(tighten(reply_type.model_json_schema()))


def _describe(tool: Tool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {tool.argument: {"type": "string"}},
            "required": [tool.argument],
            "additionalProperties": False,
        },
    }


def _run_tool(tools: Sequence[Tool], name: str, arguments: object) -> str:
    """Run a tool the model asked for. Tell the model about bad requests instead of failing."""
    tool = next((tool for tool in tools if tool.name == name), None)
    if tool is None:
        return json.dumps({"error": "unknown tool"})
    value = arguments.get(tool.argument) if isinstance(arguments, dict) else None
    if not isinstance(value, str) or len(value) > 200:
        return json.dumps({"error": f"{tool.argument} must be a short text"})
    log_event(logger, "tool_call", tool=name)
    return json.dumps(tool.run(value), default=str)
