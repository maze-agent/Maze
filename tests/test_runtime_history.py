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


def test_nearby_history_ignores_request_identity_and_uses_robust_runtime():
    estimator = RuntimeEstimator()
    assert estimator.predict(_call("new")).prediction_source == "task_kind_default"
    for duration in (2.0, 500.0, 3.0):
        estimator.observe_task(_call("private question" * 6), duration)
    estimator.observe_task(_call("x" * 4096), 40.0)
    estimator.observe_task(_call("y" * 90, tokens=2048), 50.0)
    estimator.observe_task(_call("z" * 190), 70.0, success=False)
    estimator.observe_task(_call("z" * 190), float("nan"))
    prediction = estimator.predict(_call("x" * 190, parent="new-id"))
    assert prediction.prediction_source == "task_history"
    assert prediction.sample_count == 3
    assert prediction.predicted_duration == 3.0
    assert estimator.predict(_call("x" * 4000)).predicted_duration == 40.0
    assert "private question" not in repr(vars(estimator))


def test_history_separates_models_backends_and_code():
    estimator = RuntimeEstimator()
    estimator.observe_task(_call("input"), 2)
    assert estimator.predict(_call("input", model="other")).prediction_source != "task_history"
    other = _call("input")
    other.code_str = "def other(): pass"
    assert estimator.predict(other).prediction_source != "task_history"
    estimator.observe_task(_call("input", anchor={"local_model": "m", "backend": "vllm"}), 3)
    other = _call("input", anchor={"local_model": "m", "backend": "transformers"})
    assert estimator.predict(other).prediction_source != "task_history"


def test_restore_successes_from_saved_static_dispatch():
    call = _call("old question")
    context = context_for_task(code_str=call.code_str, task_input=call.task_input)
    task = {
        "task_kind": "cpu", "task_name": call.task_name, "duration_seconds": 1.55, "duration_ms": 1500,
        "status": "succeeded", "inputs": [{"name": "model", "value": "m", "input_schema": "from_user"}],
        "schedule_decision": {"resource_context": context.to_dict()},
    }
    estimator = RuntimeEstimator()
    estimator.restore([{"task_nodes": {"first": task, "bad": dict(task, status="failed"),
                                      "old": {"status": "succeeded"}}}])
    prediction = estimator.predict(_call("new question"))
    assert prediction.prediction_source == "task_history"
    assert prediction.predicted_duration == 1.5
    assert prediction.sample_count == 1


def test_retrieval_does_not_mix_distinct_endpoints_or_store_credentials():
    call = _call("question")
    endpoint = {"key": "base_url", "input_schema": "from_user", "value": "http://example.test/v1/"}
    call.task_input["input_params"]["base_url"] = endpoint
    estimator = RuntimeEstimator()
    estimator.observe_task(call, 10.0)
    endpoint["value"] = "http://example.test/v1"
    assert estimator.predict(call).prediction_source == "task_history"
    endpoint["value"] = "http://other.test/v1"
    assert estimator.predict(call).prediction_source != "task_history"
    assert "example.test" not in repr(estimator.history)


def test_recent_neighbors_do_not_get_outvoted_by_old_samples():
    estimator = RuntimeEstimator()
    for duration in [90] * 80 + [2] * 5:
        estimator.observe_task(_call("query"), duration)
    prediction = estimator.predict(_call("hello"))
    assert prediction.sample_count == 5
    assert prediction.predicted_duration == 2
