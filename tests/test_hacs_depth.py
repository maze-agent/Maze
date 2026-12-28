import json
from types import SimpleNamespace

import pytest

from maze.core.path.path import MaPath
from maze.core.scheduler.queues import HeterogeneousTaskQueues
from maze.core.scheduler.runtime import TaskRuntime, WorkflowRuntimeManager
from maze.core.scheduler.strategy import HacsSchedulingStrategy, create_scheduling_strategy
from maze.core.workflow.dag_spec import build_dag_workflow


def graph(names, inference, edges):
    nodes = [
        {"id": k, "code_str": "pass", "outputs": ["result"],
         "inputs": {"model": "m", "base_url": "http://example.org"} if k in inference else {}}
        for k in names
    ]
    flow = build_dag_workflow("graph", {"nodes": nodes})
    for a, b in edges:
        flow.add_edge(a, b)
    flow.prepare_for_strategy("HACS")
    flow.graph.graph["submission_time"] = 100
    return flow


def make_task(flow, run, key):
    ctx = MaPath.__new__(MaPath)._static_scheduling_context(flow, key, run)
    return TaskRuntime(run, key, {}, {}, {}, scheduling_context=json.loads(json.dumps(ctx)))


@pytest.mark.parametrize("names,inference,edges,order,expected", [
    ("abcd", "bcd", ["ab", "ac", "bd", "cd"], "abcd", [2, 2, 2, 1, 0]),
    ("abcd", "bcd", ["ab", "bc", "cd"], "abcd", [3, 3, 2, 1, 0]),
    ("abcd", "", ["ab", "ac", "bd", "cd"], "abcd", [0, 0, 0, 0, 0]),
    # The longer path by edge count has no inference calls.
    ("abcdef", "ef", ["ab", "bc", "cd", "ae", "ef"], "aefbcd", [2, 2, 1, 0, 0, 0, 0]),
    ("abcdef", "abdef", ["ab", "bc", "de", "ef"], "abcdef", [3, 3, 3, 3, 2, 1, 0]),
])
def test_depth_tracks_slowest_remaining_inference_chain(names, inference, edges, order, expected):
    flow = graph(names, inference, edges)
    manager = WorkflowRuntimeManager()
    assert flow.graph.graph["remaining_inference_depth"] == expected[0]
    for key, depth in zip(order, expected[1:]):
        task = make_task(flow, "run", key)
        manager.add_task(task)
        for _ in range(2):
            manager.set_task_result(task, {})
            flow.finish_task(key, "HACS")
        assert manager.remaining_inference_depth("run") == depth
        assert flow.graph.graph["remaining_inference_depth"] == depth
    manager.clear_workflow("run")
    assert manager.remaining_inference_depth("run") is None


def test_waiting_task_uses_live_depth_per_run(monkeypatch):
    flow = graph("abcd", "abc", ["ac", "bc"])
    manager = WorkflowRuntimeManager()
    monkeypatch.setenv("MAZE_HACS_VALUE_MODE", "depth")
    strategy = create_scheduling_strategy(
        "HACS", completed_value_tasks=manager.completed_value_tasks,
        remaining_inference_depth=manager.remaining_inference_depth,
    )
    q = HeterogeneousTaskQueues(strategy, clock=lambda: 100)
    one, two = (make_task(flow, run, "d") for run in ("one", "two"))
    q.put(two)
    q.put(one)
    assert q.peek("cpu") is two
    waiting = q.take("cpu", one)
    for key in "ab":
        task = make_task(flow, "one", key)
        manager.add_task(task)
        manager.set_task_result(task, {})
    q.restore(waiting)
    assert q.peek("cpu") is one
    assert one.scheduling_metadata["hacs_breakdown"]["n_val"] == 1
    assert two.scheduling_metadata["hacs_breakdown"]["n_val"] == 2
    last = make_task(flow, "one", "c")
    manager.add_task(last)
    manager.set_task_result(last, {})
    assert q.peek("cpu").scheduling_metadata["hacs_breakdown"]["n_val"] == 0


def test_only_static_value_term_changes():
    flow = graph("abc", "abc", ["ac", "bc"])
    task = make_task(flow, "run", "a")
    count, depth = [HacsSchedulingStrategy(value_mode=m) for m in ("count", "depth")]
    a = count.refresh_task_metadata(task, now=105)
    b = depth.refresh_task_metadata(task, now=105)
    assert a["hacs_breakdown"]["n_val"] == 3
    assert b["hacs_breakdown"]["n_val"] == 2
    assert b["hacs_score"] == pytest.approx(a["hacs_score"] * 5)
    dynamic = SimpleNamespace(scheduling_context={**task.scheduling_context, "mode": "dynamic"})
    assert count.priority_key(dynamic, 1, now=105) == depth.priority_key(dynamic, 1, now=105)
    with pytest.raises(ValueError, match="MAZE_HACS_VALUE_MODE"):
        HacsSchedulingStrategy(value_mode="invalid")
