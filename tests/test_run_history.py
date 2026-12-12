import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from maze.core.path.path import MaPath
from maze.core.workflow.dynamic_store import DynamicRunStore
from maze.core.workflow.static_run import StaticRunStore


def test_history_migrates_mixed_stores_and_pages_without_loading_details(tmp_path):
    static = StaticRunStore(tmp_path)
    dynamic = DynamicRunStore(tmp_path)
    core = MaPath.__new__(MaPath)
    core.static_run_store, core.dynamic_run_store = static, dynamic
    for seq in range(200):
        target = static.run_json_path(str(seq))
        target.parent.mkdir()
        target.write_text(json.dumps({
            "run_id": str(seq), "created_time": seq, "status": "succeeded",
            "metadata": {"workspace_id": "ours" if seq % 2 else "other"},
        }))
    legacy = tmp_path / "runs/legacy/dynamic_run.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({
        "run_id": "legacy", "status": "finalized", "created_time": 300,
        "metadata": {"workspace_id": "ours"},
    }))
    def page(**kwargs):
        return asyncio.run(core.list_runs(**kwargs))
    assert page(limit=1)[0]["run_id"] == "legacy"
    with patch.object(static, "load_run", wraps=static.load_run) as static_reads, \
         patch.object(dynamic, "load_run", wraps=dynamic.load_run) as dynamic_reads:
        rows = page(limit=10, offset=1, status="succeeded", workspace_id="ours", public_only=True)
        assert [r["run_id"] for r in rows] == [str(i) for i in range(199, 179, -2)]
        static_reads.assert_not_called()
        dynamic_reads.assert_not_called()
        page(limit=10, detail=True)
        assert static_reads.call_count + dynamic_reads.call_count == 10
    static.save_run({"run_id": "private", "created_time": 500, "status": "running",
                     "metadata": {"benchmark": "gaia", "retried_from_run_id": "199"}})
    assert page(limit=1)[0]["run_id"] == "private"
    assert page(limit=1, public_only=True)[0]["run_id"] == "legacy"
    assert static.index.children("199", public_only=True) == []
    assert static.index.children("199") == ["private"]
    dynamic.save_run({"run_id": "new", "created_time": 600, "status": "running"})
    assert page(limit=1)[0]["run_id"] == "new"
    dynamic.delete_run("new")
    assert page(limit=1)[0]["run_id"] == "private"


def test_dag_rerun_reconstructs_submission_and_links_new_id(tmp_path, monkeypatch):
    # Import Core against an isolated store and without registering process handlers.
    monkeypatch.setenv("MAZE_WORKSPACE_DIR", str(tmp_path))
    with patch("signal.signal"):
        from maze.core import server
    from fastapi.testclient import TestClient
    from maze.core.workflow.dag_spec import dag_spec_from_payload

    original_id = str(uuid4())
    workflow_id = str(uuid4())
    saved_spec = dag_spec_from_payload({
        "name": "hello",
        "nodes": [{"id": "a", "code": "def a(text): return {'out': text}",
                   "inputs": {"text": {"value": "hello"}}, "outputs": [{"name": "out"}]}],
        "run": {"run_id": original_id, "artifact_mode": False, "workspace_dir": str(tmp_path)},
        "final_output_refs": {"greeting": {"task_id": "a", "output_key": "out"}},
    })
    snapshot = {"kind": "static", "run_id": original_id, "workflow_id": workflow_id,
                "run_inputs": {}, "metadata": {"dag_spec": saved_spec, "run_kind": "dag"},
                "tags": ["user"], "status": "interrupted"}
    core = Mock()
    core.get_run_snapshot = AsyncMock(return_value=snapshot)
    core.create_dag_workflow.return_value = workflow_id
    core.get_workflow.return_value.tasks = {}
    new_id = str(uuid4())
    core.run_workflow.return_value = new_id
    monkeypatch.setattr(server, "mapath", core)
    with TestClient(server.app) as client:
        response = client.post(f"/runs/{original_id}/retry", json={"tags": None, "timeout_seconds": 42})
    assert response.status_code == 200, response.text
    assert response.json()["run_id"] == new_id
    submitted = core.run_workflow.call_args.kwargs
    assert "run_id" not in submitted
    assert submitted["metadata"]["retried_from_run_id"] == original_id
    assert submitted["metadata"]["dag_spec"]["nodes"] == saved_spec["nodes"]
    assert submitted["final_output_refs"] == saved_spec["final_output_refs"]
    assert submitted["file_context"] == {"enabled": True, "workspace_dir": str(tmp_path)}
    assert submitted["timeout_seconds"] == 42
    assert submitted["tags"] == ["user", "retry", "dag"]
    assert saved_spec["run"]["run_id"] == original_id

    # A caller-supplied context was outside the saved DAG in older releases.
    # Preserve it for new submissions but strip capabilities in HTTP responses.
    snapshot["submission_file_context"] = {
        "enabled": True, "workspace_dir": str(tmp_path),
        "artifact_store": {"type": "head_http", "base_url": "http://10.0.0.1:8000",
                           "capability": "private-test-value"},
    }
    with TestClient(server.app) as client:
        response = client.post(f"/runs/{original_id}/retry", json={})
    assert response.status_code == 200, response.text
    assert "private-test-value" not in response.text
    assert core.run_workflow.call_args.kwargs["file_context"]["workspace_dir"] == str(tmp_path)

    del snapshot["submission_file_context"]
    saved_spec["run"]["workspace_dir"] = None
    snapshot["dispatch"] = {"artifact_status": "ready"}
    with TestClient(server.app) as client:
        response = client.post(f"/runs/{original_id}/retry", json={})
    assert response.status_code == 409
    assert "workspace_dir" in response.json()["detail"]
