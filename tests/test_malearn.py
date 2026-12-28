"""Task duration EMA, fallback and scheduling integration."""

import pytest

from maze.core.path.path import MaPath
from maze.core.resource_policy import context_for_task
from maze.core.scheduler import runtime_estimator as module
from maze.core.scheduler.runtime_estimator import RuntimeEstimator, RuntimeObservation
from maze.core.workflow.dynamic import DynamicRun
from maze.core.workflow.task import CodeTask
from maze.core.workflow.workflow import Workflow


def sample(identity, seconds, *, kind="cpu"):
    return RuntimeObservation(kind, identity, seconds, True)


def make_task(task_id, name="op", inputs=()):
    t = CodeTask("run", task_id, name)
    t.save_task({"input_params": dict(enumerate(inputs))}, {}, "def run(): pass", None, {})
    return t


@pytest.mark.parametrize("alpha", [0, -0.1, 1.1])
def test_invalid_ema_weight(alpha):
    with pytest.raises(ValueError, match="alpha"):
        RuntimeEstimator(alpha=alpha)


def test_cold_fallback_and_failure_filter():
    model = RuntimeEstimator()
    for d in [0., -1., float("inf"), float("nan")]:
        model.observe(sample("x", d))
    model.observe(RuntimeObservation("cpu", "x", 5., False))
    assert model.estimate("cpu", "x").prediction_source == "task_kind_default"
    model.observe(sample("other", 7.))
    assert model.estimate("cpu", "x").prediction_source == "task_kind_ema"
    assert model.estimate("cpu", "x").predicted_duration == 7.
    assert model.estimate("gpu", "other").prediction_source == "task_kind_default"


def test_ema_does_not_read_payloads_or_size_buckets():
    class Opaque(dict):
        def get(self, key, *args):
            if key == "value":
                raise AssertionError("estimator attempted to read a user argument")
            return super().get(key, *args)

    model = RuntimeEstimator()
    t = make_task("old", inputs=[Opaque(input_schema="from_user", key="question")])
    model.observe_task(t, 8.)
    new = make_task("new", inputs=[Opaque(input_schema="from_user", key="max_tokens")])
    new.resource_context = context_for_task(code_str=new.code_str).to_dict()
    new.resource_context["features"] = object()
    assert model.predict(new).predicted_duration == 8.
    assert model.predict(new).prediction_source == "task_ema"


def test_ema_is_per_fingerprint_and_kind():
    ema = RuntimeEstimator()
    for d in [10., 20., 20., 30.]:
        ema.observe(sample("x", d))
        ema.observe(sample("unrelated", 500.))
    ema.observe(sample("x", 300., kind="gpu"))
    assert ema.estimate("cpu", "x").predicted_duration == pytest.approx(16.88)
    assert ema.estimate("cpu", "x").sample_count == 4


def test_fingerprint_budget_is_bounded(monkeypatch):
    monkeypatch.setattr(module, "MAX_GROUPS", 2)
    estimator = RuntimeEstimator()
    for key in ["a", "b", "a", "c"]:
        estimator.observe(sample(key, 5.))
    assert estimator.estimate("cpu", "b").prediction_source == "task_kind_ema"
    assert estimator.estimate("cpu", "a").sample_count == 2


@pytest.mark.parametrize("dynamic", [False, True])
def test_scheduler_uses_fingerprint_ema(dynamic):
    core = MaPath.__new__(MaPath)
    core._observe_task_runtime(make_task("old"), {"duration_ms": 10000}, success=True)
    core._observe_task_runtime(make_task("recent"), {"duration_ms": 20000}, success=True)
    task = make_task("next")
    if dynamic:
        flow = DynamicRun("run")
        flow.tasks[task.task_id] = task
        prediction = core._dynamic_scheduling_context(flow, task)
    else:
        flow = Workflow("run")
        flow.add_task(task.task_id, task)
        flow.prepare_for_strategy("HACS")
        prediction = core._static_scheduling_context(flow, task.task_id, "run")
    assert prediction["prediction_source"] == "task_ema"
    assert prediction["predicted_duration"] == pytest.approx(12.)
    assert prediction["prediction_sample_count"] == 2


def test_zero_millisecond_success_keeps_precise_elapsed_time():
    core = MaPath.__new__(MaPath)
    t = make_task("t")
    core._observe_task_runtime(t, {"duration_ms": 0, "started_at": 10., "finished_at": 10.000708}, success=True)
    assert core.runtime_estimator.predict(t).predicted_duration == pytest.approx(.000708)
    context = context_for_task(code_str=t.code_str)
    record = {"task_name": "op", "task_kind": "cpu", "status": "succeeded",
              "duration_ms": 0, "duration_seconds": .000708,
              "schedule_decision": {"resource_context": context.to_dict()}}
    restored = RuntimeEstimator()
    restored.restore([{"task_nodes": {"t": record}}])
    assert restored.predict(t).predicted_duration == .000708
    for msg in [{}, {"started_at": 2}, {"started_at": 2, "finished_at": 1},
                {"started_at": 2, "finished_at": 3}]:
        assert core._duration_seconds_from_message(None, dict(msg, duration_ms=0)) == 0


def test_inference_identity_and_queue_are_separate():
    estimator = RuntimeEstimator()

    def make(name, route):
        return make_task("t", inputs=[
            {"key": "model", "input_schema": "from_user", "value": name},
            {"key": "base_url", "input_schema": "from_user", "value": route},
        ])

    estimator.observe_task(make("a", "https://node"), 2.)
    reference = estimator.predict(make("a", "https://node/"))
    assert reference.task_kind == "cpu"
    assert reference.prediction_source == "task_ema"
    assert estimator.predict(make("b", "https://node")).prediction_source == "task_kind_ema"
    assert estimator.predict(make("a", "https://other")).prediction_source == "task_kind_ema"
    assert "https://" not in repr(vars(estimator))


@pytest.mark.parametrize("seconds", [0, -1, 0.2, "bad", None, float("nan"), float("inf")])
def test_invalid_zero_ms_snapshot_does_not_pollute_history(seconds):
    task = make_task("t")
    ctx = context_for_task(code_str=task.code_str)
    saved = {"task_name": "op", "task_kind": "cpu", "duration_ms": 0,
             "duration_seconds": seconds, "status": "succeeded",
             "schedule_decision": {"resource_context": ctx.to_dict()}}
    model = RuntimeEstimator()
    model.restore([{"task_nodes": {"a": saved}}])
    assert model.predict(task).prediction_source == "task_kind_default"
