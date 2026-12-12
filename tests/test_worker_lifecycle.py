import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from maze.cli import cli
from maze.core.worker.worker import Worker


def test_worker_and_doctor_reach_private_head_with_unavailable_proxy(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"success"}')

        do_POST = do_GET

        def log_message(self, *args):
            pass

    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "localhost")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            assert Worker._send_get_request(url, retries=1) == {"status": "success"}
            assert Worker._send_post_request(url, retries=1) == {"status": "success"}
            assert cli._http_health(url)[0]
        finally:
            server.shutdown()
            thread.join()


def test_stop_waits_for_agent_cleanup(tmp_path, monkeypatch):
    state_file = tmp_path / "worker.json"
    monkeypatch.setattr(cli, "_legacy_worker_agents", lambda: [])
    monkeypatch.setattr(cli, "WORKER_STATE_PATH", state_file)
    # Isolate Ray while exercising real process identity, locking and signals.
    source = """
import signal
from pathlib import Path
from maze.cli import cli
def wait_for_stop(*args, **kwargs):
    print("ready", flush=True)
    signal.pause()
cli.Worker.start_worker = wait_for_stop
cli.Worker.stop_worker = lambda: Path(cli.WORKER_STATE_PATH.parent, 'cleaned').touch()
cli.start_worker('localhost:8000', agent=True)
"""
    with subprocess.Popen(
        [sys.executable, "-c", source, "start", "--worker", "--agent"],
        env={**os.environ, "MAZE_RUNTIME_DIR": str(tmp_path)},
        stdout=subprocess.PIPE,
        text=True,
    ) as agent:
        try:
            assert agent.stdout.readline().strip() == "ready"
            assert json.loads(state_file.read_text())["pid"] == agent.pid
            with pytest.raises(RuntimeError, match="already running"):
                cli.start_worker("localhost:8000", agent=True)
            monkeypatch.setattr(Worker, "stop_worker", lambda: pytest.fail("duplicate Ray shutdown"))
            cli.stop_worker()
            assert agent.wait(timeout=5) == 0
            assert (tmp_path / "cleaned").exists()
            assert not state_file.exists()
        finally:
            if agent.poll() is None:
                agent.kill()


def test_stale_worker_pid_is_not_signalled(tmp_path, monkeypatch):
    state_file = tmp_path / "worker.json"
    state_file.write_text(json.dumps({"pid": os.getpid(), "start_time": "wrong"}))
    monkeypatch.setattr(cli, "WORKER_STATE_PATH", state_file)
    monkeypatch.setattr(cli, "_pidfd_send_signal", lambda *_: pytest.fail("signalled stale PID"))
    monkeypatch.setattr(cli, "_legacy_worker_agents", lambda: [])
    calls = []
    monkeypatch.setattr(Worker, "stop_worker", lambda: calls.append("stopped"))
    cli.stop_worker()
    assert calls == ["stopped"]
    assert not state_file.exists()


def test_old_worker_agent_is_stopped_before_ray(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "WORKER_STATE_PATH", tmp_path / "worker.json")
    monkeypatch.setattr(cli, "_legacy_worker_agents", lambda: [{"pid": 555}])
    order = []
    monkeypatch.setattr(cli, "_stop_recorded_worker_agent", lambda state: order.append(state["pid"]))
    monkeypatch.setattr(Worker, "stop_worker", lambda: order.append("ray"))
    cli.stop_worker()
    assert order == [555, "ray"]
