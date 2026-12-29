"""Waiting for terminal states must not consume the Run event stream."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import requests

from maze import MaClient
from maze.core.path.path import MaPath


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("MAZE_WORKSPACE_DIR", str(tmp_path))
    with patch("signal.signal"):
        from maze.core import server
    return server


def test_completion_broadcast_survives_cancel_and_timeout(server, monkeypatch):
    async def exercise():
        core = MaPath.__new__(MaPath)
        run = SimpleNamespace(status="running")
        run.is_terminal = lambda: run.status != "running"
        core.static_runs = {}
        core.dynamic_runs = {"r": run}
        core.async_que = {"r": asyncio.Queue()}
        core.async_que["r"].put_nowait("retained")
        core.get_run_snapshot = AsyncMock(return_value={"kind": "dynamic", "status": "cancelled"})
        monkeypatch.setattr(server, "mapath", core)
        requests = [
            asyncio.create_task(server.get_run("r", wait_seconds=2))
            for _ in range(3)
        ]
        await asyncio.sleep(0)
        requests[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await requests[0]
        expired = await server.get_run("r", wait_seconds=0.005)
        assert expired.status_code == 204
        core.get_run_snapshot.assert_not_called()
        run.status = "canceled"
        await asyncio.to_thread(core._notify_run_terminal, "r")
        for pending in requests[1:]:
            payload = await asyncio.wait_for(pending, timeout=1)
            assert payload["run"]["status"] == "cancelled"
        assert core.async_que["r"].get_nowait() == "retained"
        assert await server._wait_run_terminal(core, "r", 0)
        assert await server._wait_run_terminal(core, "archived", 0)

    asyncio.run(exercise())


def test_default_wait_renews_empty_response_and_respects_deadline():
    client = MaClient(request_timeout=2)
    run = {"status": "succeeded", "result_summary": {"value": 123}}
    response = Mock(status_code=200, json=lambda: {"status": "success", "run": run})
    with patch("requests.get", side_effect=[Mock(status_code=204), response]) as get, \
         patch("maze.client.maze.client.time.sleep") as sleep:
        assert client.wait_run("r", timeout=1) == run
        assert get.call_count == 2
        for call in get.call_args_list:
            assert 0 < call.kwargs["params"]["wait_seconds"] < call.kwargs["timeout"] <= 1
        sleep.assert_not_called()

    with patch("requests.get", side_effect=requests.exceptions.Timeout):
        with pytest.raises(TimeoutError, match="Timed out waiting"):
            client.wait_run("r", timeout=1)


@pytest.mark.parametrize("interval", [None, 0.05])
def test_older_head_and_explicit_poll_interval(interval):
    def snapshot(status):
        return Mock(status_code=200, json=lambda: {"status": "success", "run": {"status": status}})

    with patch("requests.get", side_effect=[snapshot("running"), snapshot("failed")]) as get, \
         patch("maze.client.maze.client.time.sleep") as sleep:
        assert MaClient().wait_run("r", poll_interval=interval)["status"] == "failed"
        first, second = get.call_args_list
        assert ("params" in first.kwargs) == (interval is None)
        assert "params" not in second.kwargs
        sleep.assert_called_once_with(0.5 if interval is None else interval)
