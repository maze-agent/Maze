"""Validate structured model responses without executing tools or changing values."""

from __future__ import annotations

import json
import math
import re


class OutputError(ValueError):
    """A safe diagnostic that can also be sent to the model on a repair request."""

    def __init__(self, reason: str, hint: str):
        self.reason = reason
        self.hint = hint
        super().__init__(hint)


def _check_schema(schema):
    from jsonschema import Draft202012Validator, SchemaError

    if not isinstance(schema, dict):
        raise ValueError("A JSON schema object is required")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ValueError("Invalid JSON schema") from None
    stack = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            for key, value in node.items():
                if key in ("$ref", "$dynamicRef", "$recursiveRef") and isinstance(value, str):
                    if not value.startswith("#"):
                        raise ValueError("Only local schema references are supported")
                stack.append(value)


def _schema_matches(value, schema):
    from jsonschema import Draft202012Validator
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    try:
        # An empty registry prevents remote retrieval even with nested $id scopes.
        return Draft202012Validator(schema, registry=Registry()).is_valid(value)
    except (Unresolvable, RecursionError):
        raise ValueError("Unresolvable or recursive schema reference") from None


def validate_contract(response_format=None, tools=None) -> None:
    """Reject unsupported contracts before any model request."""
    if response_format is not None:
        if not isinstance(response_format, dict) or response_format.get("type") not in (
            "text", "json_object", "json_schema"
        ):
            raise ValueError("Invalid response_format")
        if response_format["type"] == "json_schema":
            spec = response_format.get("json_schema")
            _check_schema(spec.get("schema") if isinstance(spec, dict) else None)
    if tools is None:
        return
    if not isinstance(tools, list) or not tools:
        raise ValueError("tools must be a nonempty list of functions")
    if response_format and response_format["type"] != "text":
        raise ValueError("Choose either a structured response or a tool call")
    names = set()
    for tool in tools:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or tool.get("type") != "function":
            raise ValueError("Expected a function tool")
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("Tool names must be unique and nonempty")
        names.add(name)
        if "parameters" in fn:
            _check_schema(fn["parameters"])


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _finite_number(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    return value


_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_object, parse_constant=_finite_number, parse_float=_finite_number
)

_WRAPPER = re.compile(r'[\[\]{}"]|\b(?:true|false|null|-?\d+)\b')


def _parse(text, reason="json_parse_failed"):
    """Remove prose around a unique object/array, never select a nested fragment."""
    try:
        if not isinstance(text, str):
            raise ValueError
        try:
            return _DECODER.decode(text), text, False
        except json.JSONDecodeError:
            pass
        start = re.search(r"[\[{]", text)
        if not start:
            raise ValueError
        value, end = _DECODER.raw_decode(text, start.start())
        before, after = text[:start.start()], text[end:]
        if _WRAPPER.search(before) or _WRAPPER.search(after):
            raise ValueError
        if before.count("```") != after.count("```"):
            raise ValueError
        return value, text[start.start():end], True
    except (ValueError, RecursionError):
        raise OutputError(reason, "Return one complete JSON value, with unique keys and no prose.") from None


def _tool_call(message, tools):
    reason = "tool_invocation_args_invalid"
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        raise OutputError(reason, "Return exactly one function call.")
    call = calls[0]
    fn = call.get("function")
    if call.get("type") != "function" or not isinstance(fn, dict):
        raise OutputError(reason, "Use a declared function.")
    name = fn.get("name")
    spec = next((t["function"] for t in tools if t["function"]["name"] == name), None)
    if spec is None:
        raise OutputError(reason, "Use a declared function.")
    args, text, cleaned = _parse(fn.get("arguments"), reason)
    schema = spec.get("parameters", {"maxProperties": 0})
    if not isinstance(args, dict) or not _schema_matches(args, schema):
        raise OutputError(reason, "Supply only arguments matching the function parameters schema.")
    # Embed the validated JSON verbatim so decimal values retain their precision.
    return '{"name":' + json.dumps(name) + ',"arguments":' + text + '}', cleaned


def validate_choice(choice, response_format=None, tools=None) -> tuple[str, bool]:
    """Read a single non-streamed choice after validating its contract."""
    message = choice.get("message") if isinstance(choice, dict) else None
    if not isinstance(message, dict):
        raise OutputError("json_parse_failed", "The response is missing a message.")
    kind = response_format["type"] if response_format else "text"
    if (tools or kind != "text") and choice.get("finish_reason") == "length":
        raise OutputError("max_tokens_insufficient", "Return a complete output within the token budget.")
    if tools:
        return _tool_call(message, tools)
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise OutputError("json_parse_failed", "Return a nonempty response.")
    if kind == "text":
        return content, False
    value, text, cleaned = _parse(content)
    if kind == "json_object" and not isinstance(value, dict):
        raise OutputError("schema_validation_failed", "Return a single JSON object.")
    if kind == "json_schema" and not _schema_matches(value, response_format["json_schema"]["schema"]):
        raise OutputError("schema_validation_failed", "Follow the supplied JSON schema exactly.")
    return text, cleaned
