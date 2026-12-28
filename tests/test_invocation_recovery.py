"""Call-local correction must never re-run arbitrary task code or change its output shape."""
import io
import json
import time
from urllib.error import HTTPError, URLError

import pytest

from maze import inference
from maze.core.fault_tolerance import record_invocations, record_success
from maze.core.invocation import InvocationError, invocation_scope
from maze.core.path.path import MaPath
from maze.core.scheduler.runtime import TaskRuntime
from maze.core.scheduler.runtime_estimator import RuntimeEstimator
from maze.core.resource_policy import context_for_task
from maze.core.workflow.task import CodeTask


JSON_OBJECT = {"type": "json_object"}
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


def reply(content, reason="stop", **message):
    return {"choices": [{"finish_reason": reason, "message": {"content": content, **message}}],
            "usage": {"prompt_tokens": 100}}


class Endpoint:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def open(self, request, **kwargs):
        self.calls.append(json.loads(request.data))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return io.BytesIO(json.dumps(response).encode())

    def call(self, **options):
        return inference.chat([{"role": "user", "content": "private prompt"}],
                              base_url="http://local/v1", model="test", api_key="private key",
                              _open=self.open, **options)


def task_runtime(**options):
    task = TaskRuntime("run", "t", {}, {}, {}, **options)
    task.begin_attempt()
    return task


def test_cleaning_preserves_values_without_spending_a_retry():
    endpoint = Endpoint(reply('Answer: ```json\n{"n":1}\n```'))
    with invocation_scope({"remaining": 0}) as state:
        assert endpoint.call(response_format=JSON_OBJECT) == '{"n":1}'
        assert len(endpoint.calls) == 1 and state.events[0]["action"] == "clean_json"
        assert "retried" not in state.events[0]


def test_plain_text_may_end_at_token_limit_but_incomplete_json_is_repaired():
    endpoint = Endpoint(reply("unfinished", "length"), reply('{"n":', "length"), reply('{"n":1}'))
    with invocation_scope({}) as state:
        assert endpoint.call() == "unfinished"
        assert endpoint.call(response_format=JSON_OBJECT, max_tokens=512,
                             context_window=900, max_tokens_limit=2048) == '{"n":1}'
        assert [x["max_tokens"] for x in endpoint.calls] == [4096, 512, 800]
        assert state.events[0]["call"] == 2
        assert state.events[0]["reason"] == "max_tokens_insufficient"
        assert state.events[0]["status"] == "recovered"


@pytest.mark.parametrize("policy,reason", [
    ({"max_retries": 0}, "retry_budget_exhausted"),
    ({"retry_on": ["node_lost"]}, "retry_disabled"),
    ({"retry_on": []}, "retry_disabled"),
])
def test_task_policy_blocks_additional_requests(policy, reason):
    endpoint = Endpoint(reply('{"n":', "length"))
    with invocation_scope(task_runtime(**policy).invocation_policy()) as state:
        with pytest.raises(InvocationError):
            endpoint.call(response_format=JSON_OBJECT, max_tokens=32, max_tokens_limit=128)
        assert len(endpoint.calls) == 1 and state.events[0]["final_reason"] == reason


def test_explicit_completion_and_hard_limit():
    endpoint = Endpoint(reply("partial", "length"), reply("full"))
    assert endpoint.call(require_complete=True, max_tokens=10, max_tokens_limit=15) == "full"
    assert endpoint.calls[1]["max_tokens"] == 15
    endpoint = Endpoint(reply("partial", "length"))
    with pytest.raises(InvocationError):
        endpoint.call(require_complete=True, max_tokens=10)
    assert len(endpoint.calls) == 1


def test_schema_retry_is_private_and_shares_task_recovery_budget():
    task = task_runtime(max_retries=1)
    endpoint = Endpoint(reply('{"n":"private response"}'), reply('{"n":7}'), reply('invalid'))
    with invocation_scope(task.invocation_policy()) as state:
        assert endpoint.call(response_format={
            "type": "json_schema", "json_schema": {"name":"result", "schema":SCHEMA},
        }) == '{"n":7}'
        assert len(endpoint.calls[1]["messages"]) == 2
        assert "private response" not in str(endpoint.calls[1])
        with pytest.raises(InvocationError):
            endpoint.call(response_format=JSON_OBJECT)
        assert len(endpoint.calls) == 3
        record_invocations(task, state.events)
    assert not task.should_retry({"error_type":"resource_insufficient", "retryable":True})
    assert "private" not in str(task.fault_tolerance)
    assert task.invocation_policy()["remaining"] == 0


def test_task_retry_already_spent_and_elapsed_deadline():
    task = task_runtime(max_retries=1)
    task.begin_attempt()
    assert task.invocation_policy()["remaining"] == 0
    task = task_runtime(timeout_seconds=10, scheduling_context={"workflow_deadline":time.time()-1})
    endpoint = Endpoint()
    with invocation_scope(task.invocation_policy()):
        with pytest.raises(InvocationError, match="deadline_exceeded"):
            endpoint.call()
    assert not endpoint.calls


def test_tool_repair_only_returns_validated_data():
    def tool(args):
        return reply(None, "tool_calls", tool_calls=[
            {"type":"function", "function":{"name":"search", "arguments":args}}])
    endpoint = Endpoint(tool("{}"), tool('{"n":3}'))
    with invocation_scope({}) as state:
        result = endpoint.call(tools=[{"type":"function","function":{"name":"search","parameters":SCHEMA}}])
        assert json.loads(result) == {"name":"search", "arguments":{"n":3}}
        assert state.events[0]["reason"] == "tool_invocation_args_invalid"
        assert endpoint.calls[0]["parallel_tool_calls"] is False


@pytest.mark.parametrize("error", [
    HTTPError("local", 429, "limit", {"Retry-After":"2"}, io.BytesIO(b"rate limit")),
    HTTPError("local", 502, "gateway", {}, io.BytesIO(b"gateway")),
    HTTPError("local", 503, "busy", {}, io.BytesIO(b"busy")),
    HTTPError("local", 504, "timeout", {}, io.BytesIO(b"timeout")),
    URLError(ConnectionRefusedError()), TimeoutError(),
])
def test_transient_failures_retry_once(monkeypatch, error):
    delays = []
    monkeypatch.setattr(inference.time, "sleep", delays.append)
    endpoint = Endpoint(error, reply("ok"))
    with invocation_scope({}) as state:
        assert endpoint.call() == "ok"
        assert delays == ([2.] if getattr(error,"code",None)==429 else [1.])
        assert state.events[0]["action"] == "retry_http"
        assert endpoint.calls[0] == endpoint.calls[1]


def test_skip_an_impossible_backoff_and_never_retry_auth_error():
    endpoint = Endpoint(HTTPError("local", 429, "", {"Retry-After":"20"}, io.BytesIO()))
    with invocation_scope({}) as state:
        with pytest.raises(InvocationError):
            endpoint.call(timeout=1)
        assert state.events[0]["final_reason"] == "deadline_exceeded"
        assert state.remaining == 1 and len(endpoint.calls) == 1
    endpoint = Endpoint(HTTPError("local", 401, "", {}, io.BytesIO(b"private")))
    with pytest.raises(InvocationError, match="401") as exc:
        endpoint.call()
    assert len(endpoint.calls) == 1 and "private" not in str(exc.value)


def test_second_failure_is_terminal_and_preserves_original_diagnosis():
    endpoint = Endpoint(reply("wrong"), reply("wrong again", "length"))
    with invocation_scope({}) as state:
        with pytest.raises(InvocationError):
            endpoint.call(response_format=JSON_OBJECT)
        event, = state.events
        assert (event["reason"], event["status"], event["final_reason"]) == (
            "json_parse_failed", "failed", "max_tokens_insufficient")
        assert len(endpoint.calls) == 2


def test_retry_time_does_not_train_the_estimator_or_leak_between_tasks():
    task = task_runtime()
    endpoint = Endpoint(reply("invalid"), reply("{}"))
    with invocation_scope(task.invocation_policy()) as state:
        assert endpoint.call(response_format=JSON_OBJECT) == "{}"
        record_invocations(task, state.events)
    trace = record_success(task)
    assert trace["status"] == "recovered"
    core = MaPath.__new__(MaPath)
    core.runtime_estimator = RuntimeEstimator()
    code = CodeTask("run", "t", "op")
    code.save_task({"input_params":{}}, {}, "def f(): pass", None, {})
    core._observe_task_runtime(code, {"duration_ms":999,"fault_tolerance":trace}, success=True)
    restored = RuntimeEstimator()
    restored.restore([{"task_nodes":{"t":{
        "task_kind":"cpu", "task_name":"op", "duration_ms":999, "status":"succeeded",
        "schedule_decision":{"resource_context":context_for_task(code_str=code.code_str).to_dict()},
        "fault_tolerance":trace,
    }}}])
    for estimator in (core.runtime_estimator, restored):
        assert estimator.predict(code).prediction_source == "task_kind_default"
    with invocation_scope({}) as fresh:
        assert fresh.events == [] and fresh.remaining == 1
