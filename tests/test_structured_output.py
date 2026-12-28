"""The validation boundary only accepts complete, unambiguous structured data."""
import json
import unittest

from maze.core.structured_output import OutputError, validate_choice, validate_contract


OBJECT = {"type": "json_object"}
SCHEMA = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
    "required": ["query"],
    "additionalProperties": False,
}
FORMAT = {"type": "json_schema", "json_schema": {"name": "search", "schema": SCHEMA}}
TOOLS = [{"type": "function", "function": {"name": "search", "parameters": SCHEMA}}]


def choice(text, finish="stop"):
    return {"finish_reason": finish, "message": {"content": text}}


def call(args, name="search"):
    return {"type": "function", "function": {"name": name, "arguments": args}}


class StructuredOutputTests(unittest.TestCase):
    def test_plain_text_and_valid_json_remain_verbatim(self):
        text = '  response {invalid: true}  '
        self.assertEqual(validate_choice(choice(text, "length")), (text, False))
        valid = ' { "query": "{}" } '
        self.assertEqual(validate_choice(choice(valid), FORMAT), (valid, False))

    def test_remove_markdown_or_prose_after_complete_parse(self):
        obj = '{"query":"line 1 { }"}'
        for text in ("Answer: " + obj + " Done.", "Here:\n```json\n" + obj + "\n```"):
            self.assertEqual(validate_choice(choice(text), FORMAT), (obj, True))

    def test_reject_multiple_partial_duplicate_or_nonfinite_json(self):
        for text in ('{} {}', '{} false', 'true {}', '{"bad":{}', '[{}', '{"x":1,"x":2}',
                     'before {"x":1,"x":2}', '{"x":NaN}', '{"x":1e999}', '```json\n{}'):
            with self.subTest(text=text), self.assertRaises(OutputError) as err:
                validate_choice(choice(text), OBJECT)
            self.assertEqual(err.exception.reason, "json_parse_failed")
        with self.assertRaises(OutputError):
            validate_choice(choice('{}', "length"), OBJECT)

    def test_schema_failure_does_not_echo_output(self):
        for text in ('{}', '{"query":7}', '["secret"]', '{"query":"secret","extra":1}'):
            with self.assertRaises(OutputError) as err:
                validate_choice(choice(text), FORMAT)
            self.assertEqual(err.exception.reason, "schema_validation_failed")
            self.assertNotIn("secret", err.exception.hint)

    def test_tools_must_match_one_declared_function(self):
        validate_contract(None, TOOLS)
        good = call('{"query":"search term"}')
        text, cleaned = validate_choice({"message": {"tool_calls": [good]}}, None, TOOLS)
        self.assertEqual(json.loads(text), {"name": "search", "arguments": {"query": "search term"}})
        self.assertFalse(cleaned)
        for calls in ([], [good, good], [call('{}')], [call('{"query":42}')],
                      [call('{"query":"foo"}', "undeclared")], [call('{"query":')]):
            with self.assertRaises(OutputError) as err:
                validate_choice({"message": {"tool_calls": calls}}, None, TOOLS)
            self.assertEqual(err.exception.reason, "tool_invocation_args_invalid")

    def test_bad_contracts_are_not_model_errors(self):
        for fmt, tools in (({"type": "other"}, None), ({"type": "json_schema"}, None),
                           (OBJECT, TOOLS), (None, TOOLS + TOOLS), (None, [])):
            with self.assertRaises(ValueError) as err:
                validate_contract(fmt, tools)
            self.assertNotIsInstance(err.exception, OutputError)
        for schema in ({"type": "bad"}, {"properties": {"x": {"$ref": "https://example.org/schema"}}},
                       {"$dynamicRef": "file:///schema"}):
            with self.assertRaises(ValueError):
                validate_contract({"type": "json_schema", "json_schema": {"schema": schema}})

    def test_local_refs(self):
        schema = {"$defs": {"search": SCHEMA}, "$ref": "#/$defs/search"}
        fmt = {"type": "json_schema", "json_schema": {"name": "test", "schema": schema}}
        validate_contract(fmt)
        self.assertEqual(validate_choice(choice('{"query":"foo"}'), fmt), ('{"query":"foo"}', False))
        with self.assertRaises(OutputError):
            validate_choice(choice('{}'), fmt)
