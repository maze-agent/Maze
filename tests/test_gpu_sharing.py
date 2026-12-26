import copy
from unittest.mock import Mock

import pytest

from maze.core.scheduler.resource import Node, ResourceManager
from maze.core.scheduler.runtime import TaskRuntime, WorkflowRuntimeManager


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setenv("MAZE_GPU_MAX_CONCURRENCY", "3")
    rm = ResourceManager()
    node = {"cpu": 12, "cpu_mem": 10000, "gpu_resource": {
        0: {"gpu_num": 1, "gpu_mem": 24000, "gpu_capacity": 24000},
    }}
    rm.nodes["n"] = Node("n", "127.0.0.1", node, node)
    rm._ray_node_index = lambda: {"n": {"Alive": True}}
    return rm


def place(manager, memory=7000, **kwargs):
    return manager.select_node(
        {"cpu": 1, "cpu_mem": 0, "gpu": 1, "gpu_mem": memory},
        share_gpu=True, **kwargs,
    )


def test_shared_gpu_slot_limit_heartbeat_and_release(manager):
    leases = [place(manager) for _ in range(3)]
    assert all(leases) and not place(manager, 100)
    assert leases[0].selected_node.gpu_fraction == pytest.approx(1 / 3)
    node = manager.nodes["n"]
    heartbeat = copy.deepcopy(node.total_resources)
    heartbeat["gpu_resource"][0]["gpu_mem"] = 3000
    manager.start_worker("n", "127.0.0.1", heartbeat)
    assert node.available_resources["gpu_resource"][0]["gpu_mem"] == 3000
    assert manager.release_lease(leases[0].lease_id)
    assert not manager.release_lease(leases[0].lease_id)
    assert node.available_resources["gpu_resource"][0]["gpu_num"] == 0
    assert not place(manager, 100, reservation_kind="llm_instance")
    assert place(manager, 7601).decision["reason"] == "insufficient_gpu_mem"
    assert place(manager, 7600)
    for key in list(manager.active_leases):
        manager.release_lease(key)
    assert node.available_resources == node.total_resources


def test_exclusive_model_cannot_mix_with_shared_tasks(manager):
    model = place(manager, 1000, reservation_kind="llm_instance")
    assert model and not place(manager)
    manager.release_lease(model.lease_id)
    first = place(manager, 22000)
    assert first and first.selected_node.gpu_fraction == 1
    assert not place(manager, 100)


def test_fallback_worker_requests_fractional_gpu(manager, monkeypatch):
    remote = Mock()
    monkeypatch.setattr("maze.core.scheduler.runtime.remote_gpu_task_runner", remote)
    task = TaskRuntime("w", "t", {"input_params": {}}, {}, {"gpu_mem": 7000},
                       task_kind="gpu", code_str="m = AutoModelForCausalLM.from_pretrained(path)\nm.generate(x)")
    assert task.direct_inference
    workflow = WorkflowRuntimeManager()
    workflow.add_task(task)
    selection = place(manager)
    selection.selected_node.node_id = "ab" * 28
    workflow.run_task(task, selection.selected_node, lease_id=selection.lease_id)
    assert remote.options.call_args.kwargs["num_gpus"] == pytest.approx(1 / 3)


def test_unrecognized_gpu_code_and_cpu_are_not_inference():
    task = TaskRuntime("w", "t", {}, {}, {"gpu_mem": 100}, task_kind="gpu", code_str="a @ b")
    assert not task.direct_inference
    assert not TaskRuntime("w", "c", {}, {}, {}).direct_inference
