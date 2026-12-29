"""Safety properties of the static workflow hot path."""
import asyncio
import copy
import json
import os
from unittest.mock import AsyncMock, Mock, patch

import pytest

from maze.core.path.path import MaPath
from maze.core.runs.global_metrics import GlobalMetrics
from maze.core.scheduler.resource import ResourceManager, Node
from maze.core.workflow.static_journal import AppendFiles
from maze.core.workflow.static_run import StaticRun, StaticRunStore, static_run_summary
from maze.core.workflow.task import CodeTask
from maze.core.workflow.workflow import Workflow


def graph(tmp_path):
    wf = Workflow("wf")
    for name in ("a", "b", "c", "d"):
        node = CodeTask("wf", name, name)
        node.save_task({"input_params": {}}, {}, "def f(): pass", None, {})
        wf.add_task(name, node)
    for source, dest in (("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")):
        wf.add_edge(source, dest)
    wf.prepare_for_strategy("HACS")
    run = StaticRun("r", "wf", wf, metadata={"value": "preserve", "workspace_id": "abc"})
    run._dispatch = {"schema_version": 1, "status": "prepared"}
    core = MaPath.__new__(MaPath)
    core.global_metrics = GlobalMetrics()
    core.static_run_store = StaticRunStore(tmp_path)
    core.static_run_store.index.rebuild([])
    core.static_runs = {"r": run}
    core.submit_workflows = {"r": wf}
    core.async_que = {"r": asyncio.Queue()}
    core.strategy = "HACS"
    core._persist_static_run("r")
    return core, run


def check(core, run):
    store = core.static_run_store
    expected = json.loads(json.dumps(core._static_run_snapshot(run)))
    assert StaticRunStore(store.workspace_dir).load_run("r") == expected
    assert store.load_run("r") == expected
    assert store.index.summary("r") == static_run_summary(expected)
    assert store.load_events("r") == run.event_log


def event(core, name, task_id):
    return core._record_static_event(
        "r", {"type": name, "data": {"task_id": task_id, "workflow_id": "r"}}
    )


def test_task_events_recover_exact_snapshot_index_and_metrics(tmp_path):
    core, run = graph(tmp_path)
    run._dispatch["status"] = "active"
    core._persist_static_run("r")
    for tid in ("a", "c", "b", "d"):
        run.mark_task_started(tid, {"attempt": 1})
        event(core, "start_task", tid)
        check(core, run)
        if tid == "a":
            run.mark_task_retry(tid, {"message": "retry"}, attempt=1)
            event(core, "task_retry", tid)
            check(core, run)
            run.mark_task_started(tid, {"attempt": 2})
            event(core, "start_task", tid)
        run.mark_task_finished(tid, result={"result": tid}, metrics={"tokens_out": 1})
        event(core, "finish_task", tid)
        check(core, run)
    assert core.global_metrics.snapshot()["tasks"]["total_finished"] == 4
    assert core.static_run_store.index.newest(["succeeded"], "abc", True, 5)[0][1] == "r"
    assert not list(core.static_run_store.run_dir("r").glob(".state-*"))
    assert not core.static_run_store._writers._files


@pytest.mark.parametrize("status", ["prepared", "dispatching", "active"])
def test_recovery_knows_submission_phase(tmp_path, status):
    core, run = graph(tmp_path)
    run._dispatch["status"] = status
    core._persist_static_run("r")
    reopened = StaticRunStore(tmp_path)
    assert reopened.load_run("r")["dispatch"]["status"] == status
    recovered = reopened.recover_interrupted_runs()
    if status == "active":
        assert len(recovered) == 1 and recovered[0]["status"] == "interrupted"
    else:
        # Core owns cleanup at both boundaries. Neither may re-submit the roots.
        assert recovered == []
        assert reopened.load_run("r")["status"] == "created"
    core.static_run_store.close()


def test_rollback_restores_parent_children_attempt_and_log(tmp_path):
    core, run = graph(tmp_path)
    run.mark_task_started("a", {"attempt":1, "node_id":"old"})
    state = copy.deepcopy(vars(run))
    data = {"workflow_id":"r", "task_id":"a"}
    tx = core._begin_task_attempt_event_transaction("finish_task", data)
    run.mark_task_finished("a", result={"v": "ok"}, node_id="new")
    assert run.task_nodes["c"]["status"] == "queued"
    run.finish_continuations["a"] = {"status":"pending"}
    run.append_event({"type":"finish_task", "data":data})
    core._rollback_task_attempt_event_transaction(tx)
    assert vars(run) == state
    core.static_run_store.close()


def test_failed_successor_ack_does_not_dispatch_twice(tmp_path):
    core, run = graph(tmp_path)
    run._dispatch["status"] = "active"
    run.mark_task_started("a")
    run.mark_task_finished("a", result={"v": 1})
    continuation = run.finish_continuations["a"] = {
        "finish_event": {"type":"finish_task", "data":{"task_id":"a"}},
        "status":"pending", "task_notification":"pending", "workflow_advanced":False,
    }
    core._persist_static_run("r")
    sends = []
    core._task_run_payload = lambda wf, task, rid, ctx: {"task_id":task.task_id}
    core._get_task_priority = AsyncMock(return_value=0)
    core._send_scheduler_message = lambda msg: sends.append(msg["data"]["task_id"])
    store = core.static_run_store
    original = store._writers.append
    failed = False

    def flaky(*a, **kw):
        nonlocal failed
        if len(sends) == 1 and not failed:
            failed = True
            raise OSError("interrupted acknowledgement")
        return original(*a, **kw)

    with patch.object(store._writers, "append", side_effect=flaky):
        with pytest.raises(OSError, match="acknowledgement"):
            asyncio.run(core._continue_static_finish("r", "a"))
    assert len(sends) == 1
    asyncio.run(core._continue_static_finish("r", "a"))
    assert sorted(sends) == ["b", "c"]
    assert continuation["status"] == "completed"
    check(core, run)
    store.close()


def test_retry_after_rebinding_a_child_preserves_the_dispatched_kind(tmp_path):
    core, run = graph(tmp_path)
    run._dispatch["status"] = "active"
    run.mark_task_finished("a", result={"v": 1})
    run.finish_continuations["a"] = {
        "finish_event": {"type": "finish_task", "data": {"task_id": "a"}},
        "status": "pending", "task_notification": "pending", "workflow_advanced": False,
    }
    core._persist_static_run("r")
    sent = []

    def bind(wf, task, rid, ctx):
        if not sent:
            task.task_kind = "gpu"
            run.task_nodes[task.task_id]["task_kind"] = "gpu"
        return {"task_id": task.task_id}

    def send(message):
        if not sent:
            sent.append(None)
            raise OSError("scheduler offline")
        sent.append(message["data"]["task_id"])

    core._task_run_payload = bind
    core._get_task_priority = AsyncMock(return_value=0)
    core._send_scheduler_message = send
    with pytest.raises(OSError, match="scheduler offline"):
        asyncio.run(core._continue_static_finish("r", "a"))
    asyncio.run(core._continue_static_finish("r", "a"))
    assert sorted(sent[1:]) == ["b", "c"]
    check(core, run)
    core.static_run_store.close()


def test_log_handles_bounded_and_synced_before_eviction(tmp_path):
    writers = AppendFiles(limit=2)
    files = [tmp_path/str(i) for i in range(3)]
    with patch.object(os, "fsync", wraps=os.fsync) as sync:
        for path in files * 2:
            writers.append(path, b"one\n", create=True)
            assert len(writers._files) <= 2
        assert sync.call_count == 6
    writers.close()
    assert all(path.read_bytes() == b"one\none\n" for path in files)


@pytest.mark.skipif(not hasattr(os, "fchmod"), reason="requires POSIX file modes")
def test_active_and_final_run_files_stay_private(tmp_path):
    from stat import S_IMODE

    core, run = graph(tmp_path)
    folder = core.static_run_store.run_dir("r")
    run.mark_task_started("a")
    event(core, "start_task", "a")
    assert S_IMODE(folder.stat().st_mode) == 0o700
    assert len(list(folder.glob(".state-*"))) == 1
    assert all(S_IMODE(p.stat().st_mode) == 0o600 for p in folder.iterdir())
    run.mark_task_failed("a", {"message": "test"})
    event(core, "task_exception", "a")
    assert {p.name for p in folder.iterdir()} == {"events.jsonl", "run.json"}
    assert all(S_IMODE(p.stat().st_mode) == 0o600 for p in folder.iterdir())
    check(core, run)
    core.static_run_store.close()


def test_close_attempts_all_handles_after_a_filesystem_error(tmp_path):
    writers = AppendFiles()
    live = tmp_path / "active"
    writers.append(live, b"line\n", create=True)
    first = writers._files[live]
    broken = Mock()
    broken.close.side_effect = OSError("close failed")
    writers._files[tmp_path / "delayed"] = broken
    with pytest.raises(OSError, match="close failed"):
        writers.close()
    assert first.closed and not writers._files


def test_cpu_placement_does_not_rescan_model_directory():
    rm = ResourceManager()
    spec = {"cpu": 2, "cpu_mem": 1 << 30, "gpu_resource": {}}
    rm.nodes["n"] = Node("n", "127.0.0.1", spec, spec)
    rm.head_node_id = "n"
    rm._ray_node_index = lambda: {"n":{"Alive":True}}
    rm._refresh_head_local_models = Mock()
    request={"cpu":1, "cpu_mem":0,"gpu":0,"gpu_mem":0}
    rm.select_node(request)
    rm._refresh_head_local_models.assert_not_called()
    rm.select_node(request, model_anchor={"local_model":"m"})
    rm._refresh_head_local_models.assert_called_once()

def test_run_http_serialization_matches_public_response(monkeypatch, tmp_path):
    from fastapi.encoders import jsonable_encoder
    from fastapi.testclient import TestClient
    from unittest.mock import AsyncMock
    monkeypatch.setenv("MAZE_WORKSPACE_DIR", str(tmp_path))
    with patch("signal.signal"):
        from maze.core import server

    core, run = graph(tmp_path)
    core.dynamic_runs = {}
    run.metadata["private"] = {"authorization": "do not send", "capability": "secret"}
    run.metadata["normal"] = [True, 0, "你好", {"a": 1, "_sa_hidden": "secret"}, None]
    core.get_run_snapshot = AsyncMock(return_value=core._static_run_snapshot(run))
    monkeypatch.setattr(server, "mapath", core)
    with TestClient(server.app) as client:
        response = client.get("/runs/r")
        expected = asyncio.run(server.get_run("r"))
        assert response.json() == jsonable_encoder(expected)
        assert response.json()["run"]["metadata"]["private"] == {}
        assert "secret" not in response.text and "do not send" not in response.text
        assert client.get("/runs/r", params={"wait_seconds": .002}).status_code == 204
    core.static_run_store.close()


def test_recent_observation_encoding_survives_rollover_and_external_reload(tmp_path):
    from maze.core.resource_history import ResourceHistoryStore
    path = tmp_path / "resource_history.json"
    db = ResourceHistoryStore(path)
    for i in range(105):
        if i == 56:
            db = ResourceHistoryStore(path)
        obj = {"seq":i,"value":'a ] } "\n" 你好', "data": ["x", None, True, 0.016]}
        r = db.record(run_id="r", task_id=str(i), task_name="task", status="succeeded",
                      metrics=obj, requested_resources={}, observation_id=str(i))
        obj["seq"] = r["metrics"]["seq"] = -1
    saved = json.loads(path.read_text())
    assert [v["metrics"]["seq"] for v in saved["recent_observations"]] == list(range(5, 105))
    assert db.load() == saved == ResourceHistoryStore(path).load()


def test_capacity_notification_only_fires_for_a_live_reservation():
    import threading

    changed = threading.Event()
    resources = ResourceManager(on_release=changed.set)
    capacity = {"cpu":1, "cpu_mem":1 << 30, "gpu_resource":{}}
    resources.nodes["n"] = Node("n", "127.0.0.1", capacity, capacity)
    resources._ray_node_index = lambda: {"n":{"Alive":True}}
    request = {"cpu":1, "cpu_mem":0, "gpu":0, "gpu_mem":0}
    selection = resources.select_node(request)
    assert selection and not resources.select_node(request)
    assert not changed.is_set()
    assert resources.release_lease(selection.lease_id)
    assert changed.wait(0)
    changed.clear()
    assert not resources.release_lease(selection.lease_id)
    assert not changed.is_set()
    assert resources.select_node(request)


def test_new_and_restored_work_notify_blocked_submitter_without_reordering():
    import threading
    from types import SimpleNamespace
    from maze.core.scheduler.queues import HeterogeneousTaskQueues
    from maze.core.scheduler.strategy import FcfsSchedulingStrategy

    changed = threading.Event()
    queues = HeterogeneousTaskQueues(FcfsSchedulingStrategy(), on_put=changed.set)
    a, b = SimpleNamespace(task_kind="cpu"), SimpleNamespace(task_kind="cpu")
    queues.put(a)
    assert changed.wait(0)
    first = queues.take("cpu", a)
    queues.put(b)
    changed.clear()
    queues.restore(first)
    assert changed.wait(0)
    assert queues.peek("cpu") is a
    assert queues.pop_head("cpu") is a
    assert queues.pop_head("cpu") is b


def test_dispatch_and_success_while_notification_is_pending(tmp_path):
    core, run = graph(tmp_path)
    store = core.static_run_store
    core._notify_run_terminal = Mock()
    run._dispatch.update(root_task_ids=["a"], artifact_status="ready")
    run.task_nodes["a"]["task_kind"] = "gpu"
    for status in ("prepared", "dispatching", "active"):
        run._dispatch["status"] = status
        core._persist_static_progress(run)
        check(core, run)
    for tid in ("a", "b", "c", "d"):
        run.mark_task_started(tid)
        event(core, "start_task", tid)
        run.mark_task_finished(tid, result={"value": tid})
        run.finish_continuations[tid] = {"status": "pending" if tid == "d" else "completed"}
        event(core, "finish_task", tid)
        check(core, run)
    terminal = run.append_event({"type": "finish_workflow", "data": {"run_id": "r"}})
    run.finish_continuations["d"]["workflow_event"] = terminal
    store.append_event_once("r", terminal)
    core._persist_static_progress(run, "d")
    core._notify_run_terminal.assert_not_called()
    check(core, run)
    run.finish_continuations["d"]["status"] = "completed"
    core._persist_static_run("r")
    core._notify_run_terminal.assert_called_once_with("r")
    check(core, run)
    assert json.loads(store.run_json_path("r").read_text()) == store.load_run("r")
    assert not store._writers._files


def test_log_replacement_cannot_redirect_a_cached_write(tmp_path):
    from maze.core.workflow.static_journal import JournalError

    writers = AppendFiles()
    path = tmp_path / "events.jsonl"
    writers.append(path, b"one\n", create=True)
    path.rename(tmp_path / "old")
    path.write_bytes(b"other\n")
    with pytest.raises(JournalError):
        writers.append(path, b"two\n")
    assert (tmp_path / "old").read_bytes() == b"one\n"
    assert path.read_bytes() == b"other\n"
    assert not writers._files


@pytest.mark.parametrize("kind, status, mode, descendants, notify", [
    ("gpu", "finished", "static", 2, False),
    ("gpu", "finished", "static", 0, True),
    ("gpu", "failed", "static", 2, True),
    ("gpu", "finished", "dynamic", 2, True),
    ("cpu", "finished", "static", 2, True),
])
def test_released_capacity_is_immediately_reusable(kind, status, mode, descendants, notify):
    from types import SimpleNamespace

    wake = Mock()
    resources = ResourceManager(on_release=wake)
    capacity = {"cpu": 1, "cpu_mem": 1 << 30, "gpu_resource": {
        0: {"gpu_num": 1, "gpu_mem": 24576, "gpu_capacity": 24576},
    }}
    resources.nodes["n"] = Node("n", "127.0.0.1", capacity, capacity)
    resources._ray_node_index = lambda: {"n": {"Alive": True}}
    request = {"cpu": 1, "cpu_mem": 0, "gpu": int(kind == "gpu"), "gpu_mem": 0}
    lease = resources.select_node(request)
    assert lease and not resources.select_node(request)
    task = SimpleNamespace(
        lease_id=lease.lease_id, status=status, task_kind=kind,
        scheduling_context={"mode": mode, "n_desc": descendants},
    )
    resources.release_task_resource([task])
    assert wake.called == notify
    assert resources.select_node(request)
