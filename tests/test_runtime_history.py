from types import SimpleNamespace

from maze.core.resource_policy import context_for_task
from maze.core.scheduler.runtime_estimator import RuntimeEstimator


def _call(question, *, model="m", tokens=512, parent="upstream", anchor=None):
    params = {
        name: {"key": name, "value": value, "input_schema": "from_user"}
        for name, value in {"question": question, "model": model, "max_tokens": tokens}.items()
    }
    params["answer"] = {"key": "answer", "value": parent + ".output.answer", "input_schema": "from_task"}
    return SimpleNamespace(
        task_name="generate", task_kind="gpu" if anchor else "cpu", model_anchor=anchor,
        code_str="def generate(): pass", task_input={"input_params": params},
    )


def test_ema_ignores_input_sizes_and_failed_executions():
    estimator = RuntimeEstimator()
    assert estimator.predict(_call("new")).prediction_source == "task_kind_default"
    estimator.observe_task(_call("private question"), 10.0)
    estimator.observe_task(_call("x" * 4096, tokens=2048), 20.0)
    estimator.observe_task(_call("failed"), 70.0, success=False)
    estimator.observe_task(_call("invalid"), float("nan"))
    prediction = estimator.predict(_call("query", parent="new-id"))
    assert prediction.prediction_source == "task_ema"
    assert prediction.sample_count == 2
    assert prediction.predicted_duration == 12.0
    assert "private question" not in repr(vars(estimator))


def test_history_separates_models_backends_and_code():
    estimator = RuntimeEstimator()
    estimator.observe_task(_call("input"), 2)
    assert estimator.predict(_call("input", model="other")).prediction_source == "task_kind_ema"
    other = _call("input")
    other.code_str = "def other(): pass"
    assert estimator.predict(other).prediction_source == "task_kind_ema"
    estimator.observe_task(_call("input", anchor={"local_model": "m", "backend": "vllm"}), 3)
    other = _call("input", anchor={"local_model": "m", "backend": "transformers"})
    assert estimator.predict(other).prediction_source == "task_kind_ema"


def test_restore_successes_from_saved_static_dispatch():
    call = _call("old question")
    context = context_for_task(code_str=call.code_str, task_input=call.task_input)
    task = {
        "task_kind": "cpu", "task_name": call.task_name, "duration_seconds": 1.55, "duration_ms": 1500,
        "status": "succeeded", "inputs": [{"name": "model", "value": "m", "input_schema": "from_user"}],
        "schedule_decision": {"resource_context": context.to_dict()},
    }
    estimator = RuntimeEstimator()
    estimator.restore([{"task_nodes": {
        "later": dict(task, finished_time=2, duration_ms=4000),
        "earlier": dict(task, finished_time=1),
        "bad": dict(task, status="failed"),
        "old": {"status": "succeeded"},
    }}])
    prediction = estimator.predict(_call("new question"))
    assert prediction.prediction_source == "task_ema"
    assert prediction.predicted_duration == 2.0
    assert prediction.sample_count == 2


def test_ema_separates_endpoints_without_storing_credentials():
    call = _call("question")
    endpoint = {"key": "base_url", "input_schema": "from_user", "value": "http://example.test/v1/"}
    call.task_input["input_params"]["base_url"] = endpoint
    estimator = RuntimeEstimator()
    estimator.observe_task(call, 10.0)
    endpoint["value"] = "http://example.test/v1"
    assert estimator.predict(call).prediction_source == "task_ema"
    endpoint["value"] = "http://other.test/v1"
    assert estimator.predict(call).prediction_source == "task_kind_ema"
    assert "example.test" not in repr(vars(estimator))
