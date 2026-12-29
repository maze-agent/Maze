"""Advisory file warming for ready direct-inference tasks. Never owns a lease."""
from __future__ import annotations

import threading
import time
from collections import Counter, deque
from dataclasses import dataclass

from maze.core.scheduler.prefetch_io import warm_files


class FileWarmup:
    """Run file I/O outside the standby actor's RPC thread."""

    def __init__(self):
        self.cancel = threading.Event()
        self.result = None

    def start(self, model, budget):
        def read():
            deadline = time.monotonic() + 60
            try:
                self.result = warm_files(
                    model, budget, lambda: self.cancel.is_set() or time.monotonic() >= deadline
                )
            except Exception:
                self.result = {"status": "error"}
        threading.Thread(target=read, name="maze-prefetch", daemon=True).start()


@dataclass
class _Pending:
    key: str
    actor: object
    future: object
    started: float
    cancelling: bool = False


class ReadyPrefetch:
    """One outstanding request per node. A completed hint is never a cache guarantee."""

    def __init__(self, budget_bytes):
        self.budget = budget_bytes
        self.pending = {}
        self.recent = {}
        self.stats = Counter()
        self.events = deque(maxlen=64)
        self.next_check = 0.

    def _record(self, node_id, request, report, now):
        self.pending.pop(node_id, None)
        status = report["status"]
        self.stats[status] += 1
        self.stats["bytes_read"] += report.get("bytes_read", 0)
        entry = dict(report, node_id=node_id, started=request.started, observed=now, uses=0)
        self.events.append(entry)
        self.recent[node_id, request.key] = entry

    def _poll(self, node_id, request, wanted, now):
        if not request.future.done():
            if now - request.started > 65:
                self._record(node_id, request, {"status": "timeout"}, now)
            return
        try:
            result = request.future.result()
            if result is None:
                if not wanted or now - request.started > 60:
                    request.cancelling = True
                request.future = request.actor.prefetch_status.remote(request.cancelling).future()
                return
        except Exception:
            result = {"status": "error"}
        self._record(node_id, request, result, now)

    def tick(self, pool, queues, resources, stopped):
        now = time.time()
        if now < self.next_check:
            return
        self.next_check = now + .25
        ready = [
            t for t in queues.gpu_candidates()
            if t.prefetch_hint and t.direct_inference and not t.model_anchor
            and t.workflow_id not in stopped and t.next_eligible_time <= now
            and now - t.queue_entered_time >= .2
        ]
        for node_id, request in list(self.pending.items()):
            node = resources.nodes.get(node_id)
            wanted = node and node_id not in resources.disabled_node_ids and any(
                t.prefetch_hint["key"] == request.key and _eligible(node, t.resources)
                for t in ready
            )
            self._poll(node_id, request, wanted and node_id in pool.node_workers, now)
        for (node_id, key), entry in list(self.recent.items()):
            if node_id not in pool.node_workers or now - entry["observed"] > 120:
                del self.recent[node_id, key]
        if not ready:
            return
        idle = {}
        for node_id, groups in pool.node_workers.items():
            if node_id in self.pending or node_id in resources.disabled_node_ids:
                continue
            for actor in reversed(groups.get("gpu", ())):
                if id(actor) in pool.busy_worker_ids:
                    continue
                warmup = pool._warmups.get(id(actor))
                if warmup is not None and (not warmup.done() or warmup.cancelled() or warmup.exception()):
                    continue
                idle[node_id] = actor
                break
        available = {(node, p.key) for node, p in self.pending.items() if not p.cancelling}
        available.update(id_key for id_key, event in self.recent.items()
                         if event["status"] in ("cached", "warmed"))
        used = Counter()
        for (node_id, _), event in self.recent.items():
            used[node_id] += event.get("bytes_read", 0)
        for task in ready:
            if not idle:
                break
            hint = task.prefetch_hint
            key = hint["key"]
            preferred = resources.dag_context_manager.preferred_node_id(task.workflow_id)
            matched = next((n for n, k in available if k == key and n in resources.nodes
                            and n not in resources.disabled_node_ids
                            and _eligible(resources.nodes[n], task.resources)), None)
            if matched is not None:
                available.remove((matched, key))
                continue
            for node_id in sorted(idle, key=lambda n: n != preferred):
                node = resources.nodes.get(node_id)
                if not node or not _eligible(node, task.resources):
                    continue
                budget = self.budget - used[node_id]
                if (node_id, key) in self.recent or budget <= 0:
                    continue
                actor = idle.pop(node_id)
                try:
                    ref = actor.prefetch_weights.remote(hint["model"], budget)
                    self.pending[node_id] = _Pending(key, actor, ref.future(), now)
                    self.stats["started"] += 1
                except Exception:
                    self._record(node_id, _Pending(key, actor, None, now), {"status": "error"}, now)
                break

    def dispatch(self, node_id, task):
        key = task.prefetch_hint.get("key")
        pending = self.pending.get(node_id)
        if pending and pending.key == key:
            return {"status": "in_progress"}
        event = self.recent.get((node_id, key))
        if not event:
            return {"status": "no_hint"}
        if event["status"] in ("cached", "warmed"):
            event["uses"] += 1
        return {"status": event["status"], "bytes_read": event.get("bytes_read", 0)}

    def snapshot(self):
        return dict(counts=dict(self.stats), active=len(self.pending),
                    budget_bytes=self.budget, recent=[dict(e) for e in self.events])


def _eligible(node, req):
    target = req.get("target_node_id") or req.get("node_id")
    if target and target != node.node_id:
        return False
    if node.node_id in (req.get("avoid_node_ids") or ()):
        return False
    if req.get("required_capability") and not node.capabilities.get(req["required_capability"]):
        return False
    return any(g.get("gpu_capacity", g.get("gpu_mem", 0)) >= req["gpu_mem"]
               for g in node.total_resources.get("gpu_resource", {}).values())
