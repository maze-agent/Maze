"""Registration and dispatch agree without evaluating any model code."""
import pytest

from maze import MaClient, task
from maze.client.maze.decorator import get_task_metadata
from maze.client.maze.dynamic import task_spec_payload_from_func
from maze.core.path.path import MaPath
from maze.core.resource_history import ResourceHistoryStore
from maze.core.resource_policy import MIB, ResourceContext
from maze.core.workflow.dag_spec import build_dag_workflow
from maze.core.workflow.dynamic import DynamicRun, dynamic_task_spec_from_payload


@task
def generate(location, precision="float16"):
    m = AutoModelForCausalLM.from_pretrained(location, torch_dtype=precision).to("cuda")
    return {"answer": m.generate("test")}


@task
def choose():
    return {"path": "example-7B"}


@task
def read_text(path):
    return {"content": open(path).read()}


def build(draft):
    workflow = build_dag_workflow(draft.workflow_id, {
        "nodes": list(draft._nodes.values()), "edges": draft._edges,
    })
    workflow.prepare_for_strategy("HACS")
    return workflow


@pytest.fixture
def core(tmp_path):
    head = MaPath.__new__(MaPath)
    head.resource_history = ResourceHistoryStore(tmp_path / "history.json")
    return head


def test_each_invocation_binds_its_own_model_and_precision():
    draft = MaClient().create_workflow()
    for size, precision in [(3, "float16"), (7, "bfloat16"), (3, "float32")]:
        draft.add_task(generate, inputs={"location": f"example-{size}B", "precision": precision})
    workflow = build(draft)
    assert workflow.graph.graph["total_value_tasks"] == 3
    assert workflow.graph.graph["total_gpu_tasks"] == 3
    assert [t.resources["gpu_mem"] for t in workflow.tasks.values()] == [6295, 14687, 12589]
    assert get_task_metadata(generate).resources["gpu_mem"] == 0


def test_predecessor_supplies_checkpoint_without_changing_user_inputs(core):
    draft = MaClient().create_workflow()
    p = draft.add_task(choose)
    draft.add_task(generate, inputs={"location": p.outputs["path"]})
    workflow = build(draft)
    parent, child = workflow.tasks.values()
    assert workflow.graph.graph["total_value_tasks"] == 1
    assert child.task_kind == "gpu"
    parent.result_summary = {"path": "example-7B"}
    payload = core._task_run_payload(workflow, child, "run")
    assert payload["resources"]["gpu_mem"] == 14687
    assert payload["model_anchor"] is None
    assert payload["scheduling_context"]["task_kind"] == "gpu"
    assert any(p["input_schema"] == "from_task" for p in payload["task_input"]["input_params"].values())


def test_dynamic_predecessor_and_explicit_override(core):
    run = DynamicRun("test")
    parent, _ = run.append_task(dynamic_task_spec_from_payload(task_spec_payload_from_func(choose)))
    spec = dynamic_task_spec_from_payload(task_spec_payload_from_func(generate))
    task, _ = run.append_task(spec, {"location": {"task_id": parent.task_id, "output_key": "path"}})
    assert run.mark_finished(parent.task_id) == [task]
    parent.result_summary = {"path": "example-3B"}
    payload = core._dynamic_task_run_payload(run, task)
    assert payload["resources"]["gpu_mem"] == 6295
    assert payload["task_kind"] == payload["scheduling_context"]["task_kind"] == "gpu"
    other, _ = run.append_task(spec, {"location": "example-7B"}, resources={"gpu_mem": 16000})
    assert core._dynamic_task_run_payload(run, other)["resources"]["gpu_mem"] == 16000


def test_separate_resource_history_per_direct_model_and_dtype(core):
    def submit(model, precision="float16"):
        draft = MaClient().create_workflow()
        draft.add_task(generate, inputs={"location": model, "precision": precision})
        flow = build(draft)
        return core._task_run_payload(flow, next(iter(flow.tasks.values())), "run")

    a = submit("example-3B")
    ctx = ResourceContext.from_dict(a["resource_context"])
    core.resource_history.record(run_id="old", task_id="t", task_name="generate",
                                 status="succeeded", requested_resources=a["resources"], context=ctx,
                                 metrics={"gpu_memory_peak_reserved_bytes": 18000 * MIB})
    assert submit("example-3B")["resources"]["gpu_mem"] > 18000
    assert submit("example-7B")["resources"]["gpu_mem"] == 14687
    assert submit("example-3B", "float32")["resources"]["gpu_mem"] == 12589


def test_io_and_explicit_cpu_survive_both_paths():
    @task(task_kind="cpu")
    def forced(path):
        return {"content": open(path).read()}

    for func, expected in [(read_text, "io"), (forced, "cpu")]:
        draft = MaClient().create_workflow()
        draft.add_task(func, inputs={"path": "test"})
        assert next(iter(build(draft).tasks.values())).task_kind == expected
        spec = dynamic_task_spec_from_payload(task_spec_payload_from_func(func))
        t, _ = DynamicRun("run").append_task(spec, {"path": "test"})
        assert t.task_kind == expected


def test_unknown_gpu_memory_is_not_silently_dispatched_to_cpu(core):
    draft = MaClient().create_workflow()
    draft.add_task(generate, inputs={"location": "unknown-checkpoint"})
    flow = build(draft)
    t = next(iter(flow.tasks.values()))
    assert t.task_kind == "gpu"
    with pytest.raises(ValueError, match="gpu_mem"):
        core._task_run_payload(flow, t, "run")




def test_direct_decision_reports_metadata_and_peak_without_paths(core, tmp_path, monkeypatch):
    from maze.core import local_models

    root = tmp_path / "models"
    checkpoint = root / "example-3B"
    checkpoint.mkdir(parents=True)
    monkeypatch.setattr(local_models, "model_dir", lambda: root)
    (checkpoint / "model.safetensors.index.json").write_text('{"metadata":{"total_size":20971520}}')

    def predict():
        draft = MaClient().create_workflow()
        draft.add_task(generate, inputs={"location": str(checkpoint)})
        flow = build(draft)
        return core._task_run_payload(flow, next(iter(flow.tasks.values())), "run")

    first = predict()
    report = first["resource_decision"]
    assert first["declared_resources"]["gpu_mem"] == 0
    assert report["model"] == checkpoint.name and report["is_inference"]
    assert report["estimated_gpu_mem_mib"] == first["resources"]["gpu_mem"] == 22
    assert "index" in report["sources"]
    core.resource_history.record(run_id="old", task_id="t", task_name="generate",
                                 status="succeeded", requested_resources=first["resources"],
                                 context=ResourceContext.from_dict(first["resource_context"]),
                                 metrics={"gpu_memory_peak_reserved_bytes": 40 * MIB})
    second = predict()
    assert second["resource_decision"]["observed_peak_mib"] == 40
    assert second["resources"]["gpu_mem"] == 46


def test_explicit_cpu_and_http_routes_count_toward_hacs():
    @task(task_kind="cpu")
    def cpu_inference(location):
        model = AutoModelForCausalLM.from_pretrained(location).to("cpu")
        return {"answer": model.generate("question")}

    @task
    def call(model, base_url):
        return {"answer": requests.post(base_url, json={"model": model}).json()}

    draft = MaClient().create_workflow()
    draft.add_task(cpu_inference, inputs={"location": "example-3B"})
    draft.add_task(call, inputs={"model": "example-3B", "base_url": "https://example.test"})
    flow = build(draft)
    assert flow.graph.graph["total_value_tasks"] == 2
    assert all(t.task_kind == "cpu" and t.resources["gpu_mem"] == 0 for t in flow.tasks.values())


def test_dynamic_automatic_kind_never_overrides_user_memory(core):
    spec = dynamic_task_spec_from_payload(task_spec_payload_from_func(generate))
    dynamic = DynamicRun("run")
    zero, _ = dynamic.append_task(spec, {"location": "model-3B"}, resources={"gpu_mem": 0})
    assert zero.task_kind == "cpu" and zero.resources["gpu_mem"] == 0
    full, _ = dynamic.append_task(spec, {"location": "model-3B"}, resources={"gpu_mem": 9999})
    assert full.task_kind == "gpu"
    assert core._dynamic_task_run_payload(dynamic, full)["resources"]["gpu_mem"] == 9999
