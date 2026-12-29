"""Resource history retains its atomic JSON contract across cache hits and restarts."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from maze.core.resource_history import ResourceHistoryStore
from maze.core.resource_policy import ResourceContext


CTX = ResourceContext("task", "op", features=(("max_tokens", 16),))


def record(store, key, *, oom=0):
    return store.record(
        run_id="run", task_id="task", task_name="op", context=CTX,
        status="failed" if oom else "succeeded", requested_resources={"gpu_mem": 16},
        observation_id=key, required_gpu_mem_mib=oom,
        metrics={"gpu_memory_peak_allocated_bytes": 128, "nested": {"count": 1}},
    )


def test_cache_is_private_and_unchanged_reads_do_not_reparse(tmp_path):
    path = tmp_path / "history.json"
    store = ResourceHistoryStore(path)
    result = record(store, "a")
    result["metrics"]["nested"]["count"] = 9
    store.lookup(CTX)["context"]["features"].clear()
    store.load()["profiles"].clear()
    store.lookup(CTX)  # Some filesystems finalize timestamps after close.
    with patch("maze.core.resource_history.json.load", side_effect=AssertionError("reparse")):
        assert store.lookup(CTX)["success_samples"] == 1
        record(store, "a")
        record(store, "b")
    snapshot = store.load()
    assert snapshot["recent_observations"][0]["metrics"]["nested"]["count"] == 1
    assert snapshot == json.loads(path.read_text())
    assert snapshot["observation_ids"] == ["a", "b"]


def test_external_replacement_deletion_and_corruption(tmp_path):
    path = tmp_path / "history.json"
    store = ResourceHistoryStore(path)
    record(store, "a")
    record(ResourceHistoryStore(path), "b", oom=5000)
    assert store.lookup(CTX)["oom_lower_bound_mib"] == 5000
    path.write_text("{broken")
    with pytest.raises(ValueError):
        record(store, "c")
    assert path.read_text() == "{broken"
    path.unlink()
    assert store.lookup(CTX) == {}
    path.write_text('{"schema_version":1,"tasks":{"old":{"runs":2}}}')
    record(store, "c")
    assert store.load()["tasks"]["old"]["runs"] == 2


def test_failed_replace_does_not_publish_or_deduplicate_unsaved_oom(tmp_path):
    path = tmp_path / "history.json"
    store = ResourceHistoryStore(path)
    record(store, "a")
    snapshot = store.load()
    with patch.object(os, "replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            record(store, "oom", oom=8192)
    assert not list(tmp_path.glob("*.tmp"))
    assert store.load() == ResourceHistoryStore(path).load() == snapshot
    record(store, "oom", oom=8192)
    reopened = ResourceHistoryStore(path)
    record(reopened, "oom", oom=9999)
    assert reopened.lookup(CTX)["oom_lower_bound_mib"] == 8192
    assert reopened.load()["observation_ids"] == ["a", "oom"]


def test_multiple_handles_preserve_concurrent_updates(tmp_path):
    path = tmp_path / "history.json"
    handles = [ResourceHistoryStore(path), ResourceHistoryStore(path)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: record(handles[i % 2], str(i)), range(20)))
    assert handles[0].load() == handles[1].load() == ResourceHistoryStore(path).load()
    assert handles[0].lookup(CTX)["success_samples"] == 20
