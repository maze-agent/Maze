import pytest

from maze import MaClient
from maze.core.workflow.dag_spec import build_dag_workflow
from workflows.gaia import gaia_file, gaia_reason, gaia_speech, gaia_vision


@pytest.mark.parametrize(
    ("definition", "expected"),
    [(gaia_reason, 3), (gaia_file, 3), (gaia_speech, 4), (gaia_vision, 1)],
)
def test_gaia_http_inference_counts_without_claiming_gpus(definition, expected):
    draft = MaClient().create_workflow_from(definition)
    workflow = build_dag_workflow(
        draft.workflow_id, {"nodes": list(draft._nodes.values()), "edges": draft._edges}
    )
    workflow.prepare_for_strategy("HACS")

    assert workflow.graph.graph["total_value_tasks"] == expected
    assert workflow.graph.graph["total_gpu_tasks"] == 0
    assert all(task.resources["gpu_mem"] == 0 for task in workflow.tasks.values())
    ready = workflow.get_start_task()
    while ready:
        task = ready.pop()
        ready.extend(workflow.finish_task(task.task_id, "HACS"))
    assert workflow.graph.graph["remaining_value_tasks"] == 0


@pytest.mark.parametrize("anchor_key", ["local_model", "model"])
def test_hacs_counts_model_calls_independently_of_gpu_work(anchor_key):
    nodes = [
        {"id": "compute", "task_kind": "gpu", "resources": {"gpu_mem": 128}},
        {"id": "model_only", "inputs": {"model": "example"}},
        {"id": "url_only", "inputs": {"base_url": "https://example.org"}},
        {
            "id": "managed",
            "task_kind": "gpu",
            "model_anchor": {anchor_key: "example", "gpu_mem": 1024},
        },
        {"id": "http", "inputs": {"model": "example", "base_url": "https://example.org"}},
    ]
    workflow = build_dag_workflow("mixed", {
        "nodes": [dict(node, code_str="pass", outputs=["result"]) for node in nodes]
    })
    workflow.add_edge("managed", "http")
    workflow.prepare_for_strategy("HACS")
    counters = workflow.graph.graph
    assert counters["total_gpu_tasks"] == counters["total_value_tasks"] == 2
    assert workflow.graph.nodes["compute"]["is_value_task"] is False
    assert workflow.graph.nodes["http"]["is_value_task"] is True
    workflow.finish_task("compute", "HACS")
    assert counters["remaining_gpu_tasks"] == 1
    assert counters["remaining_value_tasks"] == 2
    assert workflow.finish_task("managed", "HACS") == [workflow.tasks["http"]]
    assert workflow.finish_task("managed", "HACS") == []
    assert workflow.remaining_task_num == 3
    assert counters["remaining_gpu_tasks"] == 0
    assert counters["remaining_value_tasks"] == 1
    workflow.finish_task("http", "HACS")
    assert counters["remaining_value_tasks"] == 0


@pytest.mark.parametrize("code,expected", [
    ("m = AutoModelForCausalLM.from_pretrained(path).to(device)\ny = m.generate(x)", True),
    ("m = AutoModelForCausalLM.from_pretrained(path)\nother.generate(x)", False),
    ("t = AutoTokenizer.from_pretrained(path)\nt.generate(x)", False),
    ("# m = AutoModelForCausalLM.from_pretrained(path)\n# m.generate(x)", False),
    ("x = a @ b", False),
])
def test_hacs_direct_generation(code, expected):
    flow = build_dag_workflow("direct", {"nodes": [{
        "id": "gpu", "code_str": code, "outputs": ["result"],
        "task_kind": "gpu", "resources": {"gpu_mem": 128},
    }]})
    flow.prepare_for_strategy("HACS")
    assert flow.graph.graph["total_gpu_tasks"] == 1
    assert flow.graph.graph["total_value_tasks"] == int(expected)
