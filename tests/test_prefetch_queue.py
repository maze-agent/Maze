"""Queue-order, opt-in and non-blocking semantics for model file prefetch."""
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock
import time

from maze.core.scheduler.model_prefetch import ReadyPrefetch
from maze.core.scheduler.queues import HeterogeneousTaskQueues
from maze.core.scheduler.standby_worker import StandbyWorkerPoolManager
from maze.core.scheduler.strategy import FcfsSchedulingStrategy


def _ref(value):
    ref = Mock()
    ref.future.return_value = Future()
    ref.future.return_value.set_result(value)
    return ref


def _setup():
    actor = Mock()
    actor.prefetch_weights.remote.return_value = _ref(None)
    actor.prefetch_status.remote.return_value = _ref({"status":"warmed", "bytes_read":100})
    pool = StandbyWorkerPoolManager({"gpu":1}, actor_factory=lambda n,k:actor)
    node = SimpleNamespace(node_id="n",capabilities={},total_resources={
        "gpu_resource":{0:{"gpu_capacity":24000}}})
    resources = SimpleNamespace(nodes={"n":node},disabled_node_ids=set(),
                                dag_context_manager=Mock())
    pool.ensure_for_nodes(resources.nodes)
    queues = HeterogeneousTaskQueues(FcfsSchedulingStrategy(),clock=lambda:time.time()-1)
    task = SimpleNamespace(task_kind="gpu", workflow_id="w", next_eligible_time=0,
                           prefetch_hint={"key":"v1","model":"test"},direct_inference=True,
                           model_anchor=None,resources={"gpu_mem":7000})
    queues.put(task,"gpu")
    pf = ReadyPrefetch(1024)
    def step(stopped=None):
        pf.next_check=0
        pf.tick(pool,queues,resources,stopped or set())
    return actor, pool, queues, task, pf, step


def test_feature_opt_in_and_no_standby(monkeypatch):
    monkeypatch.delenv("MAZE_MODEL_PREFETCH",raising=False)
    assert StandbyWorkerPoolManager.from_env().prefetch is None
    monkeypatch.setenv("MAZE_MODEL_PREFETCH","1")
    monkeypatch.setenv("MAZE_STANDBY_WORKERS_ENABLED","0")
    assert StandbyWorkerPoolManager.from_env().prefetch is None


def test_demand_per_checkpoint_never_claims_task_or_worker():
    actor,pool,queues,task,pf,step = _setup()
    step()
    assert not pool.busy_worker_ids
    assert queues.peek("gpu") is task
    assert pf.dispatch("n",task)["status"]=="in_progress"
    step()
    step()
    step()
    actor.prefetch_weights.remote.assert_called_once_with("test",1024)
    assert pf.dispatch("n",task)["status"]=="warmed"
    assert pf.dispatch("elsewhere",task)["status"]=="no_hint"
    assert queues.pop_head("gpu") is task
    assert pf.snapshot()["recent"][0]["uses"]==1


def test_ignore_incompatible_and_inactive_tasks():
    actor,pool,queues,task,pf,step = _setup()
    for req in ({"avoid_node_ids":["n"]}, {"target_node_id":"other"},
                {"required_capability":"not_supported"}, {"gpu_mem":99000}):
        task.resources={"gpu_mem":1000,**req}
        step()
    task.resources={"gpu_mem":1000}
    step({"w"})
    task.model_anchor={"local_model":"service"}
    step()
    task.model_anchor=None
    task.next_eligible_time=time.time()+60
    step()
    task.next_eligible_time=0
    task.direct_inference=False
    step()
    actor.prefetch_weights.remote.assert_not_called()


def test_cancel_when_demand_disappears():
    actor,pool,queues,task,pf,step = _setup()
    step()
    queues.pop_head("gpu")
    step()
    actor.prefetch_status.remote.assert_called_once_with(True)


def test_worker_failure_cannot_consume_task():
    actor,pool,queues,task,pf,step = _setup()
    actor.prefetch_weights.remote.side_effect=RuntimeError("lost")
    step()
    assert pf.snapshot()["counts"]["error"]==1
    assert queues.peek("gpu") is task and not pool.busy_worker_ids


def test_never_wait_for_an_inflight_hint():
    actor,pool,queues,task,pf,step = _setup()
    actor.prefetch_weights.remote.return_value.future.return_value = Future()
    step()
    step()
    assert queues.pop_head("gpu") is task
    assert pool.acquire("n","gpu").actor is actor
    actor.prefetch_status.remote.assert_not_called()



def test_hot_node_does_not_suppress_a_targeted_request_elsewhere():
    actor,pool,queues,task,pf,step = _setup()
    pf.recent["other","v1"] = {"status":"cached","uses":0,"observed":time.time()}
    task.resources['target_node_id'] = 'n'
    step()
    actor.prefetch_weights.remote.assert_called_once_with("test",1024)


def test_disabled_on_bad_budget(monkeypatch):
    monkeypatch.setenv("MAZE_MODEL_PREFETCH","1")
    monkeypatch.setenv("MAZE_PREFETCH_MAX_MIB","bad")
    assert StandbyWorkerPoolManager.from_env().prefetch is None
