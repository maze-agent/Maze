"""GPU memory estimates use scoped measurements and never weaken hard limits."""

import json
from unittest.mock import patch

import pytest

from maze.core.resource_history import ResourceHistoryStore
from maze.core.resource_policy import (
    MIB,
    ResourceContext,
    ResourceLimitExceeded,
    recommend_resources,
)
from maze.core.scheduler.resource import Node, ResourceManager


CTX = ResourceContext("task", "compute", dtype="float16")


def observe(store, peak, *, context=CTX, scope="task", key=None, oom=None):
    return store.record(
        run_id="run", task_id="task", task_name="compute", context=context,
        status="succeeded" if oom is None else "failed",
        metrics={"memory_scope": scope, "gpu_memory_peak_reserved_bytes": peak * MIB},
        requested_resources={"gpu_mem": 512}, observation_id=key,
        error={"memory_failure": {"device_type": "cuda"}} if oom is not None else None,
        required_gpu_mem_mib=oom or 0,
    )


def decision(store, context=CTX, **declared):
    return recommend_resources(context, declared, store.lookup(context))


def test_evidence_accumulates_gradually_and_survives_restart(tmp_path):
    path = tmp_path / "history.json"
    store = ResourceHistoryStore(path)
    assert decision(store, gpu_mem=512).effective["gpu_mem"] == 512
    assert "peak_policy" not in decision(store).to_dict()
    for i, expected in enumerate([1150, 1150, 1150, 1140, 1130, 1120, 1110, 1100, 1100]):
        if i == 4:
            store = ResourceHistoryStore(path)
        observe(store, 1000, key=str(i))
        observe(store, 2000, key=str(i))  # Retransmission of the same attempt.
        current = decision(store)
        assert current.effective["gpu_mem"] == expected
        assert current.sample_count == i + 1
        assert current.to_dict()["peak_policy"]["window_samples"] == min(i + 1, 8)
    assert decision(store).peak_policy == {"window_samples": 8, "cv": 0, "margin_pct": 10}


def test_variation_increases_margin_and_a_new_high_is_immediate(tmp_path):
    store = ResourceHistoryStore(tmp_path / "history.json")
    for peak in [1020, 980] * 4:
        observe(store, peak)
    assert decision(store).peak_policy["cv"] == pytest.approx(0.02)
    assert decision(store).peak_policy["margin_pct"] == 12
    observe(store, 800)
    assert decision(store).peak_policy["margin_pct"] == 15
    for _ in range(8):
        observe(store, 800)
    # Aging the window does not discard the historical high-water mark.
    assert decision(store).effective["gpu_mem"] == 1122
    observe(store, 1200)
    assert decision(store).effective["gpu_mem"] == 1380
    assert decision(store).peak_policy["window_samples"] == 1


@pytest.mark.parametrize("required", [0, 1800])
def test_cuda_failure_invalidates_confidence_even_without_a_retry(tmp_path, required):
    store = ResourceHistoryStore(tmp_path / "history.json")
    for _ in range(8):
        observe(store, 1000)
    observe(store, 3000, oom=required, key="oom")
    x = decision(store)
    assert x.effective["gpu_mem"] == max(1150, required)
    assert x.peak_policy["window_samples"] == 0
    assert x.sample_count == 8
    for _ in range(8):
        observe(store, 1000)
    assert decision(store).effective["gpu_mem"] == max(1100, required)
    with pytest.raises(ResourceLimitExceeded):
        decision(store, gpu_mem_limit=1050)


def test_legacy_profiles_and_ownership_do_not_grant_confidence(tmp_path):
    path = tmp_path / "history.json"
    store = ResourceHistoryStore(path)
    for _ in range(8):
        observe(store, 1000)
    legacy = store.load()
    del legacy["profiles"][CTX.key]["recent_peak_bytes"]
    path.write_text(json.dumps(legacy))
    store = ResourceHistoryStore(path)
    for _ in range(8):
        observe(store, 0)
        observe(store, 2000, scope="model_instance")
    assert decision(store).effective["gpu_mem"] == 1150
    assert decision(store).peak_policy["window_samples"] == 0
    model = ResourceContext("model_instance", CTX.identity, dtype=CTX.dtype)
    for _ in range(8):
        observe(store, 1000, context=model, scope="model_instance")
    assert decision(store, model).effective["gpu_mem"] == 1150
    assert decision(store, model).peak_policy is None
    assert not store.lookup(ResourceContext("task", CTX.identity, dtype="float32"))


def test_stable_history_respects_explicit_static_and_recovery_floors(tmp_path):
    store = ResourceHistoryStore(tmp_path / "history.json")
    for _ in range(8):
        observe(store, 1000)
    history = store.lookup(CTX)
    assert decision(store, gpu_mem=1400).effective["gpu_mem"] == 1400
    model = {"gpu_mem": 1500, "source": "safetensors"}
    assert recommend_resources(CTX, {}, history, direct_model=model).effective["gpu_mem"] == 1500
    failure = {"allocated_bytes": 1000 * MIB, "attempted_allocation_bytes": 1000 * MIB}
    assert recommend_resources(CTX, {}, history, failure=failure).effective["gpu_mem"] == 2300


def test_failed_publication_does_not_grant_a_lower_reservation(tmp_path):
    store = ResourceHistoryStore(tmp_path / "history.json")
    for _ in range(3):
        observe(store, 1000)
    with patch("maze.core.resource_history.os.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            observe(store, 1000, key="unpublished")
    assert decision(store).effective["gpu_mem"] == 1150
    observe(store, 1000, key="unpublished")
    assert decision(store).effective["gpu_mem"] == 1140


def test_placement_keeps_the_device_reserve(monkeypatch, tmp_path):
    monkeypatch.setenv("MAZE_GPU_MAX_CONCURRENCY", "3")
    rm = ResourceManager()
    options = {"cpu": 8, "cpu_mem": 4096, "gpu_resource": {
        0: {"gpu_num": 1, "gpu_mem": 24081, "gpu_capacity": 24564},
    }}
    rm.nodes["n"] = Node("n", "127.0.0.1", options, options)
    rm._ray_node_index = lambda: {"n": {"Alive": True}}
    store = ResourceHistoryStore(tmp_path / "history.json")

    def place():
        request = {"cpu": 1, "cpu_mem": 0, "gpu": 1, "gpu_mem": decision(store).effective["gpu_mem"]}
        return rm.select_node(request, share_gpu=True)

    observe(store, 6374)
    assert place() and place()
    assert place().decision["reason"] == "insufficient_gpu_mem"
    leases = list(rm.active_leases)
    for _ in range(7):
        observe(store, 6374)
    # An estimate change must not shrink leases held by running tasks.
    assert not place()
    for lease in leases:
        rm.release_lease(lease)
    assert place() and place() and place()
    assert not place()
    assert rm.nodes["n"].available_resources["gpu_resource"][0]["gpu_mem"] >= 2457
