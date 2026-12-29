"""Static run persistence at durable transitions, including abrupt Core loss."""
from copy import deepcopy
import json
import os
import subprocess
import sys
from unittest.mock import patch

import pytest

from maze.core.workflow import static_journal
from maze.core.workflow.static_run import StaticRunStore


def active():
    return {
        "run_id": "case", "workflow_id": "wf", "kind": "static",
        "schema": "static_run", "schema_version": 1,
        "dispatch": {"status": "active", "schema_version": 1},
        "status": "running", "created_time": 123, "event_count": 0,
        "task_nodes": {"a": {"status": "running"}, "b": {"status": "pending"}},
        "finish_continuations": {},
    }


def test_incremental_updates_preserve_dispatch_and_terminal_state(tmp_path):
    store = StaticRunStore(tmp_path)
    run = active()
    store.save_run(run)
    path = store.run_json_path("case")
    initial = path.read_bytes()
    run["task_nodes"]["a"].update(status="succeeded", result_summary={"answer": "你好"})
    cont = {"status": "pending", "dispatch": {"b": "pending"}}
    run["finish_continuations"]["a"] = cont
    store.save_run(run)
    first = deepcopy(run)
    cont["dispatch"]["b"] = "sent"
    assert store.load_run("case") == first
    store.save_run(run)
    assert path.read_bytes() == initial
    assert StaticRunStore(tmp_path).load_run("case") == run
    cont["status"] = "completed"
    run["task_nodes"]["b"]["status"] = "succeeded"
    run.update(status="succeeded", result_summary={"answer": 42})
    store.save_run(run)
    assert json.loads(path.read_bytes()) == run
    assert not list(path.parent.glob(".state-*"))


def test_crash_after_durable_dispatch_does_not_replay_successful_tasks(tmp_path):
    script = """import os, json, sys
from maze.core.workflow.static_run import StaticRunStore
store = StaticRunStore(sys.argv[1])
lease = store.acquire_core_process_lease()
run = json.loads(sys.argv[2])
store.save_run(run)
run['task_nodes']['a']['status'] = 'succeeded'
run['task_nodes']['b']['status'] = 'queued'
run['finish_continuations']['a'] = {'status': 'completed', 'dispatch': {'b': 'sent'}}
store.save_run(run)
os._exit(42)
"""
    proc = subprocess.run([sys.executable, "-c", script, str(tmp_path), json.dumps(active())])
    assert proc.returncode == 42
    store = StaticRunStore(tmp_path)
    with store.acquire_core_process_lease():
        saved, = store.recover_interrupted_runs()
        assert saved["status"] == "interrupted"
        assert saved["task_nodes"]["a"]["status"] == "succeeded"
        assert saved["task_nodes"]["b"]["status"] == "cancelled"
        assert saved["finish_continuations"]["a"]["dispatch"] == {"b": "sent"}
        assert not store.recover_interrupted_runs()
        assert [e["type"] for e in store.load_events("case")] == ["interrupt_workflow"]
        assert not list(store.run_dir("case").glob(".state-*"))


def test_torn_tail_ignores_only_incomplete_record(tmp_path):
    store = StaticRunStore(tmp_path)
    run = active()
    store.save_run(run)
    run["event_count"] = 2
    store.save_run(run)
    path = store._journals["case"].path
    with path.open("ab") as f:
        f.write(b'[2,["partial')
    assert StaticRunStore(tmp_path).load_run("case") == run
    with path.open("ab") as f:
        f.write(b"\n")
    with pytest.raises(static_journal.JournalError):
        StaticRunStore(tmp_path).recover_interrupted_runs()


def test_checkpoint_replace_failure_keeps_old_generation(tmp_path, monkeypatch):
    store = StaticRunStore(tmp_path)
    run = active()
    store.save_run(run)
    old = store._journals["case"].path
    monkeypatch.setattr(static_journal, "MAX_UPDATES", 0)
    with patch.object(os, "replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            store.save_run(dict(run, event_count=2))
    assert old.is_file()
    assert StaticRunStore(tmp_path).load_run("case") == run
    store.save_run(dict(run, event_count=2))
    assert not old.exists()
    assert StaticRunStore(tmp_path).load_run("case")["event_count"] == 2


def test_failed_sync_retries_with_new_checkpoint(tmp_path):
    store = StaticRunStore(tmp_path)
    run = active()
    store.save_run(run)
    old = store._journals["case"].path
    with patch.object(os, "fsync", side_effect=OSError("sync")):
        with pytest.raises(OSError, match="sync"):
            store.save_run(dict(run, event_count=1))
    store.save_run(dict(run, event_count=2))
    assert not old.exists()
    assert store.load_run("case") == dict(run, event_count=2)


def test_reopen_completed_run_before_final_compaction(tmp_path):
    store = StaticRunStore(tmp_path)
    run = active()
    store.save_run(run)
    run["status"] = "succeeded"
    run["finish_continuations"]["a"] = {"status": "pending"}
    store.save_run(run)
    reopened = StaticRunStore(tmp_path)
    assert reopened.recover_interrupted_runs() == []
    assert json.loads(reopened.run_json_path("case").read_bytes()) == dict(
        run, event_count=1, last_event_seq=1
    )
    assert [e["type"] for e in reopened.load_events("case")] == ["finish_workflow"]
    assert not StaticRunStore(tmp_path).recover_interrupted_runs()
    assert len(reopened.load_events("case")) == 1
    assert not list(reopened.run_dir("case").glob(".state-*"))


def test_compact_repeated_updates_and_reject_bad_pointer(tmp_path):
    store = StaticRunStore(tmp_path)
    run = active()
    for i in range(150):
        run["event_count"] = i
        store.save_run(run)
    assert store.load_run("case") == run
    assert len(list(store.run_dir("case").glob(".state-*"))) == 1
    path = store.run_json_path("case")
    path.write_text(json.dumps({**run, static_journal.POINTER: "../secret"}))
    with pytest.raises(static_journal.JournalError):
        store.load_run("case")


def test_rename_reported_error_after_replace_keeps_published_log(tmp_path, monkeypatch):
    store = StaticRunStore(tmp_path)
    run = active()
    store.save_run(run)
    monkeypatch.setattr(static_journal, "MAX_UPDATES", 0)
    replace = os.replace

    def ambiguous(src, dst):
        replace(src, dst)
        raise OSError("uncertain rename")

    with patch.object(os, "replace", side_effect=ambiguous):
        with pytest.raises(OSError, match="uncertain rename"):
            store.save_run(dict(run, event_count=1))
    assert StaticRunStore(tmp_path).load_run("case") == dict(run, event_count=1)
    store.save_run(dict(run, event_count=2))
    assert StaticRunStore(tmp_path).load_run("case") == dict(run, event_count=2)


def test_recovery_does_not_duplicate_persisted_finish_event(tmp_path):
    store = StaticRunStore(tmp_path)
    run = active()
    store.save_run(run)
    run["status"] = "succeeded"
    run["finish_continuations"]["a"] = {"status": "pending"}
    store.save_run(run)
    store.append_event_once("case", {"type": "finish_workflow", "seq": 1, "data": {"run_id":"case"}})
    reopened = StaticRunStore(tmp_path)
    reopened.recover_interrupted_runs()
    assert len(reopened.load_events("case")) == reopened.load_run("case")["event_count"] == 1
