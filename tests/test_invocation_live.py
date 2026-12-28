"""End-to-end exercise using a deterministic OpenAI-compatible server on the Head."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import json
import threading

import pytest
from maze import MaClient, task


@task(max_retries=1)
def ask(base_url, marker):
    from maze.inference import chat
    from pathlib import Path

    with Path(marker).open("a") as f:
        f.write("task\n")
    text = chat([{"role":"user", "content":"test"}], base_url=base_url, model="mock",
                max_tokens=32, max_tokens_limit=64, response_format={"type":"json_object"})
    return {"answer": text}


@task(max_retries=0)
def no_retry(base_url):
    from maze.inference import chat
    text = chat([], base_url=base_url, model="mock", max_tokens=32, max_tokens_limit=64,
                response_format={"type":"json_object"})
    return {"answer": text}


@pytest.mark.skipif(not os.getenv("MAZE_GPU_CORE_URL"), reason="requires a local Maze Head")
def test_call_correction_across_static_and_dynamic_runs(tmp_path):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(req["max_tokens"])
            short = calls[-1] == 32
            response = {"choices":[{"message":{"content":'{"n":' if short else '{"n":42}'},
                                    "finish_reason":"length" if short else "stop"}]}
            data = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1",0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/v1"
    marker = tmp_path / "attempts"
    inputs = {"base_url":url, "marker":str(marker)}
    client = MaClient(os.environ["MAZE_GPU_CORE_URL"])
    try:
        draft = client.create_workflow()
        out = draft.add_task(ask, inputs=inputs)
        draft.final_output_refs = {"answer":out.outputs["answer"]}
        result = client.wait_run(draft.run(timeout_seconds=60), timeout=75)
        assert result["status"] == "succeeded", result.get("error_summary")
        assert result["result_summary"] == {"answer":'{"n":42}'}
        static = result["task_nodes"][out.task_id]
        run = client.create_dynamic_run(timeout_seconds=60)
        a = run.append_task(ask, inputs=inputs)
        run.wait_for_task(a,timeout=55)
        dynamic = run.status()["task_nodes"][a.task_id]
        run.finalize({"ok":True})
        for node in (static,dynamic):
            assert node["attempt"] == 1
            trace = node["fault_tolerance"]
            assert trace["status"] == "recovered"
            repair, = trace["invocations"]
            assert repair["action"] == "increase_tokens" and repair["status"] == "recovered"
            assert (repair["old_max_tokens"],repair["new_max_tokens"]) == (32,64)
        assert marker.read_text().splitlines() == ["task","task"]
        draft = client.create_workflow()
        out = draft.add_task(no_retry,inputs={"base_url":url})
        result = client.wait_run(draft.run(timeout_seconds=60), timeout=75)
        assert result["status"] == "failed"
        node = result["task_nodes"][out.task_id]
        assert node["attempt"] == 1
        assert node["fault_tolerance"]["invocations"][0]["status"] == "skipped"
        assert calls == [32,64,32,64,32]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
