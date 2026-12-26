from concurrent.futures import Future
from unittest.mock import Mock

import pytest

from maze.core.scheduler import standby_worker as standby


def make_pool(**sizes):
    killed = []
    pool = standby.StandbyWorkerPoolManager(
        sizes, actor_factory=lambda node, kind: object(), actor_killer=killed.append
    )
    pool.ensure_for_nodes({"node": {}})
    return pool, killed


@pytest.mark.parametrize("size", [1, 3])
def test_gpu_refill_overlaps_active_leases_and_preserves_oldest(size):
    pool, killed = make_pool(gpu=size)
    original = list(pool.node_workers["node"]["gpu"])
    leases = [pool.acquire("node", "gpu") for _ in range(size)]
    assert [lease.actor for lease in leases] == original
    assert len(pool.node_workers["node"]["gpu"]) == 2 * size
    replacements = pool.node_workers["node"]["gpu"][size:]
    pool.ensure_for_nodes({"node": {}})
    assert not killed
    for lease in leases:
        pool.release(lease)
        pool.release(lease)
    assert killed == original
    assert pool.node_workers["node"]["gpu"] == replacements
    assert pool.acquire("node", "gpu").actor is replacements[0]


def test_pool_shrink_does_not_evict_busy_workers_and_disabled_pool_drains():
    pool, killed = make_pool(gpu=3)
    lease = pool.acquire("node", "gpu")
    pool.pool_sizes["gpu"] = 1
    pool.ensure_for_nodes({"node": {}})
    assert len(pool.node_workers["node"]["gpu"]) == 2
    pool.enabled = False
    pool.ensure_for_nodes({"node": {}})
    assert pool.acquire("node", "gpu") is None
    assert lease.actor not in killed
    pool.release(lease)
    assert len(killed) == len(set(killed)) == 4
    assert not pool.node_workers["node"]["gpu"]


@pytest.mark.parametrize("kind", ["cpu", "io"])
def test_cpu_and_io_are_reused_without_extra_workers(kind):
    pool, killed = make_pool(**{kind: 1})
    lease = pool.acquire("node", kind)
    pool.ensure_for_nodes({"node": {}})
    assert pool.acquire("node", kind) is None
    pool.release(lease)
    assert pool.acquire("node", kind).actor is lease.actor
    assert not killed


def test_gpu_refill_failure_preserves_lease_and_cleanup_is_retried():
    pool, killed = make_pool(gpu=1)
    pool.actor_factory = Mock(side_effect=[RuntimeError("spawn"), object()])
    lease = pool.acquire("node", "gpu")
    assert lease is not None
    pool.actor_killer = Mock(side_effect=RuntimeError("kill"))
    pool.release(lease, discard=True)
    assert pool.acquire("node", "gpu") is None
    pool.actor_killer = killed.append
    pool.ensure_for_nodes({"node": {}})
    assert killed == [lease.actor]
    assert len(pool.node_workers["node"]["gpu"]) == 1


def test_gpu_prefers_ready_actor_and_removes_all_workers_on_node_loss(monkeypatch):
    actors = [Mock() for _ in range(4)]
    warmups = [Future() for _ in actors]
    for actor, future in zip(actors, warmups):
        actor.ping.remote.return_value.future.return_value = future
    options = Mock()
    options.return_value.remote.side_effect = actors
    monkeypatch.setattr(standby.StandbyWorker, "options", options)
    killed = []
    pool = standby.StandbyWorkerPoolManager({"gpu": 3}, actor_killer=killed.append)
    pool.ensure_for_nodes({"ab" * 28: {}})
    assert options.call_args.kwargs["scheduling_strategy"].soft is False
    warmups[1].set_result({"ready": True})
    warmups[2].set_result({"ready": True})
    lease = pool.acquire("ab" * 28, "gpu")
    assert lease.actor is actors[1]
    assert lease.ready_at_acquire is True
    pool.ensure_for_nodes({})
    pool.release(lease)
    assert set(killed) == set(actors)
    assert not pool.busy_worker_ids
    assert not pool.node_workers
