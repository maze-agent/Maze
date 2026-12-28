"""Non-streaming OpenAI-compatible chat with bounded, call-local recovery."""
from __future__ import annotations

import json
import math
import os
import socket
import time
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from maze.core.invocation import InvocationError, invocation_state, next_token_budget
from maze.core.scheduler.error import ModelInferenceError, memory_failure_from_message
from maze.core.structured_output import OutputError, validate_choice, validate_contract


def _retry_after(value: str | None) -> float:
    if value:
        try:
            return float(value) if value.isdecimal() else max(
                0.0, parsedate_to_datetime(value).timestamp() - time.time()
            )
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return 1.0


class _Transient(InvocationError):
    def __init__(self, reason, delay):
        super().__init__(reason)
        self.delay = delay


def _request(opener, url, headers, body, timeout):
    request = Request(url + "/chat/completions", data=json.dumps(body).encode(),
                      headers=headers, method="POST")
    try:
        with opener(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        with exc:
            detail = exc.read(65536).decode("utf-8", errors="replace")
        _raise_model_error(detail, url)
        if exc.code in (429, 502, 503, 504):
            delay = _retry_after((exc.headers or {}).get("Retry-After"))
            reason = "rate_limited" if exc.code == 429 else "service_unavailable"
            raise _Transient(reason, delay) from None
        raise InvocationError("http_error", f"Model service returned HTTP {exc.code}") from None
    except (TimeoutError, ConnectionError, URLError) as exc:
        cause = getattr(exc, "reason", exc)
        if isinstance(cause, TimeoutError):
            raise _Transient("timeout", 1.0) from None
        if isinstance(cause, ConnectionError) or (
            isinstance(cause, socket.gaierror) and cause.errno == socket.EAI_AGAIN
        ):
            raise _Transient("connection_error", 1.0) from None
        raise InvocationError("connection_error") from None
    except ValueError:
        raise InvocationError("invalid_response") from None
    if isinstance(payload, dict) and ("error" in payload or "detail" in payload):
        _raise_model_error(json.dumps(payload, ensure_ascii=False), url)
        raise InvocationError("model_error")
    try:
        choice = payload["choices"][0]
        message = choice["message"]
    except (KeyError, IndexError, TypeError):
        raise InvocationError("invalid_response") from None
    if not isinstance(message, dict) or choice.get("finish_reason") == "content_filter" or message.get("refusal"):
        raise InvocationError("invalid_response")
    return payload, choice


def chat(
    messages: list[dict[str, object]],
    *,
    base_url: str,
    model: str,
    api_key: str = "",
    temperature: float = 0.0,
    max_tokens: int = 4096,
    timeout: float = 120.0,
    chat_template_kwargs: dict[str, object] | None = None,
    response_format: dict | None = None,
    tools: list[dict] | None = None,
    require_complete: bool = False,
    max_tokens_limit: int | None = None,
    context_window: int | None = None,
    _open=None,
) -> str:
    """Return text or validated JSON. A tool call is returned as data and never executed.

    max_tokens is the initial request. Supply max_tokens_limit to permit expansion
    up to that hard limit. timeout includes backoff and the extra model request.
    """
    if not base_url.strip() or not model.strip():
        raise ValueError("base_url and model are required")
    for name, value in (("max_tokens", max_tokens), ("max_tokens_limit", max_tokens_limit),
                        ("context_window", context_window)):
        if value is not None and (type(value) is not int or value <= 0):
            raise ValueError(f"{name} must be a positive integer")
    if max_tokens is None or (max_tokens_limit is not None and max_tokens_limit < max_tokens):
        raise ValueError("max_tokens must be positive and within max_tokens_limit")
    if timeout <= 0 or not math.isfinite(timeout):
        raise ValueError("timeout must be finite and positive")
    validate_contract(response_format, tools)
    state = invocation_state()
    state.calls += 1
    end = time.monotonic() + timeout
    if state.deadline is not None:
        end = min(end, time.monotonic() + state.deadline - time.time())
    body = dict(model=model, messages=messages, temperature=temperature, max_tokens=max_tokens)
    if chat_template_kwargs is not None:
        body["chat_template_kwargs"] = chat_template_kwargs
    if response_format:
        body["response_format"] = response_format
    if tools:
        body.update(tools=tools, tool_choice="required", parallel_tool_calls=False)
    headers = {"Content-Type": "application/json"}
    key = _resolve_api_key(api_key)
    if key:
        headers["Authorization"] = f"Bearer {key}"

    def generate():
        left = end - time.monotonic()
        if left <= 0:
            raise InvocationError("deadline_exceeded")
        payload, choice = _request(_open or urlopen, base_url.rstrip("/"), headers, body, left)
        if time.monotonic() >= end:
            raise InvocationError("deadline_exceeded")
        structured = bool(tools) or (response_format or {}).get("type") in ("json_object", "json_schema")
        if choice.get("finish_reason") == "length" and (require_complete or structured):
            usage = payload.get("usage") or {}
            prompt = usage.get("prompt_tokens") if isinstance(usage, dict) else None
            available = None
            if context_window is not None:
                available = context_window - prompt if type(prompt) is int and prompt >= 0 else 0
            body["max_tokens"] = next_token_budget(
                max_tokens, max_tokens_limit or max_tokens, available
            )
            raise InvocationError("max_tokens_insufficient")
        if structured:
            return validate_choice(choice, response_format, tools)
        content = choice["message"].get("content")
        if not isinstance(content, str) or not content.strip():
            raise InvocationError("invalid_response", "chat response content is empty or missing")
        return content, False

    event = {"attempt": state.attempt, "call": state.calls}
    delay = 0.0
    try:
        text, cleaned = generate()
    except _Transient as exc:
        delay = max(exc.delay, state.backoff)
        event.update(reason=exc.reason, action="retry_http")
    except OutputError as exc:
        event.update(reason=exc.reason, action="regenerate")
        body["messages"] = [*messages, {"role": "user", "content": exc.hint}]
    except InvocationError as exc:
        if exc.reason != "max_tokens_insufficient":
            state.events.append(dict(event, reason=exc.reason, action="none", status="failed"))
            raise
        event.update(reason=exc.reason, action="increase_tokens",
                     old_max_tokens=max_tokens, new_max_tokens=body["max_tokens"])
    else:
        if cleaned:
            state.events.append(dict(event, reason="json_wrapped", action="clean_json",
                                     status="recovered", elapsed_ms=0))
        return text

    state.events.append(event)
    event["status"] = "skipped"
    delay = max(delay, state.backoff)
    if math.isfinite(delay):
        event["backoff_seconds"] = delay
    if not state.enabled:
        event["final_reason"] = "retry_disabled"
    elif state.remaining <= 0:
        event["final_reason"] = "retry_budget_exhausted"
    elif event["action"] == "increase_tokens" and body["max_tokens"] <= max_tokens:
        event["final_reason"] = "token_limit"
    elif not math.isfinite(delay) or delay >= end - time.monotonic():
        event["final_reason"] = "deadline_exceeded"
    if "final_reason" in event:
        raise InvocationError(event["reason"])
    start = time.monotonic()
    state.remaining -= 1
    event.update(status="failed", retried=True)
    try:
        if delay:
            time.sleep(delay)
        text, _ = generate()
        event["status"] = "recovered"
        return text
    except (InvocationError, OutputError) as exc:
        event["final_reason"] = exc.reason
        raise InvocationError(exc.reason) from None
    except ModelInferenceError:
        event["final_reason"] = "model_error"
        raise
    finally:
        event["elapsed_ms"] = round((time.monotonic() - start) * 1000, 3)


def _raise_model_error(message: str, base_url: str) -> None:
    failure = memory_failure_from_message(message, scope="external_service")
    if not failure:
        return
    failure["phase"] = "inference"
    route = json.loads(os.environ.get("MAZE_MODEL_ROUTE") or "{}")
    if route and route.get("endpoint", "").rstrip("/") == base_url.rstrip("/"):
        failure.update(scope="model_instance", instance_id=route["instance_id"])
    raise ModelInferenceError("Model service reported CUDA out of memory", failure) from None


def _resolve_api_key(api_key: str) -> str:
    if not api_key.startswith("env:"):
        return api_key
    variable = api_key.removeprefix("env:")
    if not variable:
        raise ValueError("api_key env reference must name an environment variable")
    try:
        return os.environ[variable]
    except KeyError as exc:
        raise ValueError(
            f"api_key environment variable is not set: {variable}"
        ) from exc
