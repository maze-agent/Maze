from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict

import ray

from maze.core.scheduler.runner import execute_code_task_in_worker
from maze.core.scheduler.model_prefetch import FileWarmup, ReadyPrefetch


STANDBY_WORKER_RESOURCE_OPTIONS = {
    "num_cpus": 0.05,
    "num_gpus": 0,
}
DEFAULT_STANDBY_POOL_SIZES = {
    "gpu": 1,
    "cpu": 2,
    "io": 1,
}


def _env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


@dataclass(frozen=True)
class StandbyWorkerLease:
    node_id: str
    worker_type: str
    actor: Any
    ready_at_acquire: bool | None = None


@ray.remote(**STANDBY_WORKER_RESOURCE_OPTIONS)
class StandbyWorker:
    def __init__(self, node_id: str, worker_type: str):
        self.node_id = node_id
        self.worker_type = worker_type
        self.created_time = time.time()
        self._prefetch = None
        self.ready = False
        self.warmed_modules = []
        self.warmup_errors = []

        self._warm_common_modules()
        if worker_type == "gpu":
            self._warm_gpu_modules_without_vram()
        self.ready = True

    def _warm_common_modules(self):
        for module_name in ("json", "math"):
            try:
                __import__(module_name)
                self.warmed_modules.append(module_name)
            except Exception as exc:
                self.warmup_errors.append({"module": module_name, "error": str(exc)})

    def _warm_gpu_modules_without_vram(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
        for module_name in ("torch", "transformers"):
            try:
                __import__(module_name)
                self.warmed_modules.append(module_name)
            except Exception as exc:
                self.warmup_errors.append({"module": module_name, "error": str(exc)})

    def ping(self):
        return {
            "node_id": self.node_id,
            "worker_type": self.worker_type,
            "ready": self.ready,
            "created_time": self.created_time,
            "warmed_modules": list(self.warmed_modules),
            "warmup_errors": list(self.warmup_errors),
            "zero_vram": True,
        }

    def prefetch_weights(self, model, budget):
        if self.worker_type != "gpu" or (self._prefetch and self._prefetch.result is None):
            return {"status": "skipped"}
        self._prefetch = FileWarmup()
        self._prefetch.start(model, budget)

    def prefetch_status(self, cancel=False):
        if self._prefetch is None:
            return {"status": "skipped"}
        if cancel:
            self._prefetch.cancel.set()
        return self._prefetch.result

    def execute_code_task(
        self,
        code_str: str = None,
        code_ser: str = None,
        task_input_data: dict = None,
        cuda_visible_devices: str | None = None,
        file_context: dict | None = None,
        model_route: dict | None = None,
        model_resource_observer: dict | None = None,
        invocation_policy: dict | None = None,
    ):
        if self._prefetch:
            self._prefetch.cancel.set()
        return execute_code_task_in_worker(
            code_str=code_str,
            code_ser=code_ser,
            task_input_data=task_input_data,
            cuda_visible_devices=cuda_visible_devices,
            file_context=file_context,
            model_route=model_route,
            model_resource_observer=model_resource_observer,
            invocation_policy=invocation_policy,
        )

class StandbyWorkerPoolManager:
    def __init__(
        self,
        pool_sizes: Dict[str, int] | None = None,
        enabled: bool = True,
        actor_factory: Callable[[str, str], Any] | None = None,
        actor_killer: Callable[[Any], None] | None = None,
    ):
        self.pool_sizes = {
            worker_type: max(0, int(count))
            for worker_type, count in (pool_sizes or DEFAULT_STANDBY_POOL_SIZES).items()
        }
        self.enabled = enabled
        self.actor_factory = actor_factory or self._start_actor
        self.actor_killer = actor_killer or ray.kill
        self.prefetch = None
        self.node_workers: Dict[str, Dict[str, list[Any]]] = {}
        self.busy_worker_ids: set[int] = set()
        self._warmups = {}
        self._pending_cleanup: dict[int, StandbyWorkerLease] = {}

    @classmethod
    def from_env(cls):
        enabled = _env_flag("MAZE_STANDBY_WORKERS_ENABLED", True)
        sizes = dict(DEFAULT_STANDBY_POOL_SIZES)
        for worker_type in list(sizes):
            value = os.environ.get(f"MAZE_STANDBY_{worker_type.upper()}_WORKERS")
            if value is not None:
                sizes[worker_type] = max(0, int(value))
        pool = cls(pool_sizes=sizes, enabled=enabled)
        if enabled and sizes["gpu"] and _env_flag("MAZE_MODEL_PREFETCH", False):
            try:
                mib = int(os.environ.get("MAZE_PREFETCH_MAX_MIB", "8192"))
            except ValueError:
                mib = 0
            if mib > 0:
                pool.prefetch = ReadyPrefetch(mib * 1024**2)
        return pool

    def _start_actor(self, node_id: str, worker_type: str):
        actor = StandbyWorker.options(
            scheduling_strategy=ray.util.scheduling_strategies.NodeAffinitySchedulingStrategy(
                node_id=node_id,
                soft=worker_type != "gpu",
            ),
        ).remote(node_id=node_id, worker_type=worker_type)
        if worker_type == "gpu":
            try:
                self._warmups[id(actor)] = actor.ping.remote().future()
            except Exception:
                self._retire(StandbyWorkerLease(node_id, worker_type, actor))
                raise
        return actor

    def _retire(self, lease: StandbyWorkerLease):
        actor_id = id(lease.actor)
        self._warmups.pop(actor_id, None)
        self.busy_worker_ids.discard(actor_id)
        try:
            self.actor_killer(lease.actor)
        except Exception:
            # Keep the handle out of circulation until maintenance can retry.
            self._pending_cleanup[actor_id] = lease
        else:
            self._pending_cleanup.pop(actor_id, None)

    def _resize(self, node_id: str, worker_type: str, workers: list[Any]):
        target = self.pool_sizes.get(worker_type, 0) if self.enabled else 0
        idle = [actor for actor in workers if id(actor) not in self.busy_worker_ids]
        # A GPU worker is single-use. Keep its replacement warming during execution.
        if worker_type != "gpu":
            target = max(0, target - (len(workers) - len(idle)))
        for actor in reversed(idle[target:]):
            workers.remove(actor)
            self._retire(StandbyWorkerLease(node_id, worker_type, actor))
        if any(
            lease.node_id == node_id and lease.worker_type == worker_type
            for lease in self._pending_cleanup.values()
        ):
            return
        for _ in range(target - len(idle)):
            try:
                workers.append(self.actor_factory(node_id, worker_type))
            except Exception:
                # A failed refill must not invalidate the current lease.
                break

    def ensure_for_nodes(self, nodes: Dict[str, Any]):
        for lease in list(self._pending_cleanup.values()):
            self._retire(lease)
        live_node_ids = set(nodes)
        for stale_node_id in set(self.node_workers) - live_node_ids:
            self.remove_node(stale_node_id)

        for node_id in sorted(live_node_ids if self.enabled else self.node_workers):
            worker_groups = self.node_workers.setdefault(node_id, {})
            for worker_type in self.pool_sizes:
                workers = worker_groups.setdefault(worker_type, [])
                self._resize(node_id, worker_type, workers)

    def remove_node(self, node_id: str):
        worker_groups = self.node_workers.pop(node_id, {})
        for worker_type, workers in worker_groups.items():
            for actor in workers:
                self._retire(StandbyWorkerLease(node_id, worker_type, actor))

    def acquire(self, node_id: str, task_kind: str) -> StandbyWorkerLease | None:
        if not self.enabled:
            return None

        worker_type = (task_kind or "cpu").strip().lower()
        workers = self.node_workers.get(node_id, {}).get(worker_type, [])
        selected = None
        for actor in list(workers):
            if id(actor) in self.busy_worker_ids:
                continue
            warmup = self._warmups.get(id(actor))
            if warmup is not None and warmup.done() and (
                warmup.cancelled() or warmup.exception() is not None
            ):
                workers.remove(actor)
                self._retire(StandbyWorkerLease(node_id, worker_type, actor))
                continue
            if warmup is None or warmup.done():
                selected = actor
                break
            if selected is None:
                selected = actor
        if selected is None:
            return None
        self.busy_worker_ids.add(id(selected))
        future = self._warmups.pop(id(selected), None)
        ready = future.done() if future is not None else None
        if worker_type == "gpu":
            self._resize(node_id, worker_type, workers)
        return StandbyWorkerLease(node_id, worker_type, selected, ready)

    def release(self, lease: StandbyWorkerLease | None, *, discard: bool = False):
        if lease is None:
            return
        actor = lease.actor
        self.busy_worker_ids.discard(id(actor))

        if self.enabled and not discard and lease.worker_type != "gpu":
            return

        workers = self.node_workers.get(lease.node_id, {}).get(lease.worker_type)
        if workers is None:
            return
        try:
            workers.remove(actor)
        except ValueError:
            return

        self._retire(lease)
        self._resize(lease.node_id, lease.worker_type, workers)

    def _execution_snapshot(self):
        nodes = {}
        for node_id, worker_groups in self.node_workers.items():
            nodes[node_id] = {}
            for worker_type, workers in worker_groups.items():
                busy = len([actor for actor in workers if id(actor) in self.busy_worker_ids])
                total = len(workers)
                nodes[node_id][worker_type] = {
                    "total": total,
                    "busy": busy,
                    "idle": max(0, total - busy),
                }
        return {
            "enabled": self.enabled,
            "nodes": nodes,
        }

    def snapshot(self):
        nodes = {}
        for node_id, worker_groups in self.node_workers.items():
            nodes[node_id] = {
                worker_type: len(workers)
                for worker_type, workers in worker_groups.items()
            }
        return {
            "enabled": self.enabled,
            "resource_options": dict(STANDBY_WORKER_RESOURCE_OPTIONS),
            "target_pool_sizes": dict(self.pool_sizes),
            "nodes": nodes,
            "execution": self._execution_snapshot(),
            **({"prefetch": self.prefetch.snapshot()} if self.prefetch else {}),
        }
