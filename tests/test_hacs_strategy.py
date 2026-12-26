from types import SimpleNamespace

import pytest

from maze.core.scheduler.queues import HeterogeneousTaskQueues
from maze.core.scheduler.runtime import TaskRuntime, WorkflowRuntimeManager
from maze.core.scheduler.strategy import HacsSchedulingStrategy, create_scheduling_strategy


@pytest.mark.parametrize(("mode", "score"), [("static", 5.0), ("dynamic", 2.0)])
def test_hacs_prioritizes_an_older_workflow_even_if_its_task_just_became_ready(mode, score):
    now = 990.0
    queues = HeterogeneousTaskQueues(HacsSchedulingStrategy(), clock=lambda: now)

    def task(submitted):
        return SimpleNamespace(
            task_kind="cpu",
            scheduling_context={
                "mode": mode,
                "workflow_submitted_time": submitted,
                "predicted_duration": 1.0,
                "n_anc": 1,
            },
        )

    newer = task(990.0)
    older = task(880.0)
    queues.put(newer)
    now = 1000.0
    queues.put(older)

    assert queues.peek("cpu") is older
    breakdown = older.scheduling_metadata["hacs_breakdown"]
    assert breakdown["workflow_wait_time"] == 120.0
    assert breakdown["queue_wait_time"] == 0.0
    assert breakdown["score"] == pytest.approx(score)


def test_hacs_static_score_includes_topology_remaining_value_and_observed_dct():
    strategy = HacsSchedulingStrategy(alpha=3.0, beta=4.0)
    strategy.observe_workflow_completion(20.0)
    task = SimpleNamespace(
        queue_entered_time=117.0,
        scheduling_context={
            "mode": "static",
            "workflow_submitted_time": 0.0,
            "predicted_duration": 2.0,
            "n_desc": 3,
            "remaining_value_tasks": 1,
        },
    )
    metadata = strategy.refresh_task_metadata(task, now=120.0)
    assert metadata["hacs_breakdown"]["phi"] == 1.0
    assert metadata["hacs_score"] == pytest.approx(6.0)


def test_hacs_starvation_threshold_uses_only_time_in_queue():
    strategy = HacsSchedulingStrategy()
    task = SimpleNamespace(
        queue_entered_time=500.0,
        scheduling_context={"mode": "static", "workflow_submitted_time": 1.0},
    )
    assert not strategy.refresh_task_metadata(task, now=1099.0)["starved"]
    assert strategy.refresh_task_metadata(task, now=1100.0)["starved"]


def test_hacs_refreshes_parallel_branches_even_while_waiting_for_a_model():
    manager = WorkflowRuntimeManager()
    strategy = create_scheduling_strategy("HACS", completed_value_tasks=manager.completed_value_tasks)
    queues = HeterogeneousTaskQueues(strategy, clock=lambda: 10.0)

    def task(run, name):
        return TaskRuntime(
            workflow_id=run, task_id=name, task_input={}, task_output={}, resources={},
            scheduling_context={
                "mode": "static", "workflow_id": run, "workflow_submitted_time": 10.0,
                "total_value_tasks": 2, "remaining_value_tasks": 2, "is_value_task": True,
            },
        )

    sibling = task("one", "second")
    other = task("two", "second")
    queues.put(other)
    queues.put(sibling)
    assert queues.peek("cpu") is other
    waiting = queues.take("cpu", sibling)
    first = task("one", "first")
    manager.add_task(first)
    manager.set_task_result(first, {})
    manager.set_task_result(first, {})
    queues.restore(waiting)
    assert queues.peek("cpu") is sibling
    assert sibling.scheduling_metadata["remaining_value_tasks"] == 1
    assert other.scheduling_metadata["remaining_value_tasks"] == 2
    manager.clear_workflow("one")
    assert manager.completed_value_tasks("one") == 0
