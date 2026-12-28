import base64
import importlib
import json
from pathlib import Path

import cloudpickle
import pytest

from maze import MaClient
from workflows.gaia import gaia_file, gaia_reason, gaia_speech, gaia_vision


CATALOG = Path(__file__).resolve().parents[1] / "system_catalog"
WORKFLOWS = [gaia_reason, gaia_file, gaia_speech, gaia_vision]


@pytest.fixture
def gaia_inputs(monkeypatch, tmp_path):
    monkeypatch.setenv("MAZE_INPUT_DIR", str(tmp_path))
    monkeypatch.setenv("MAZE_MODEL_ENDPOINT", "http://model")
    monkeypatch.setenv("MAZE_MODEL_NAME", "test")
    for example in (CATALOG / "files/gaia").glob("*/example.*"):
        target = tmp_path / "samples" / example.relative_to(CATALOG / "files")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(example.read_bytes())

    prompts = []

    def chat(messages, **kwargs):
        prompts.append(messages[0]["content"])
        return f"answer {len(prompts)}"

    def transcribe(audio, *, file_name, **kwargs):
        assert audio and file_name == "example.wav"
        return "transcribed speech"

    monkeypatch.setattr("workflows._inference.chat", chat)
    monkeypatch.setattr("workflows._inference.transcribe", transcribe)
    return prompts


@pytest.mark.parametrize("definition", WORKFLOWS)
def test_gaia_tasks_pass_only_business_outputs(definition, gaia_inputs):
    draft = MaClient().create_workflow_from(definition)
    files = {gaia_file: "file/example.txt", gaia_speech: "speech/example.wav",
             gaia_vision: "vision/example.png"}
    inputs = {"dag_id": "demo", "question": "What happened?", "temperature": 0, "max_tokens": 64}
    if definition in files:
        inputs["supplementary_path"] = "samples/gaia/" + files[definition]
    expected = {
        gaia_reason: [{"question"}],
        gaia_file: [{"processed_content"}],
        gaia_speech: [{"audio_base64", "file_name"}, {"processed_content"}],
        gaia_vision: [{"image_base64", "mime_type"}, {"vlm_answer"}],
    }[definition]
    if definition != gaia_vision:
        expected.extend([{"qwen_answer"}, {"deepseek_answer"}])
    expected.append({"final_answer"})

    results = {}
    assert len(draft._nodes) == len(expected)
    for node, keys in zip(draft._nodes.values(), expected):
        args = {}
        for name, param in node["inputs"].items():
            value = param["value"]
            if param["input_schema"] == "from_task":
                task_id, key = value.split(".output.")
                args[name] = results[task_id][key]
            else:
                args[name] = inputs.get(value["key"], "test")
        run = cloudpickle.loads(base64.b64decode(node["code_ser"]))
        result = run(args)
        assert set(result) == keys == {output["name"] for output in node["outputs"]}
        results[node["id"]] = result

    final = draft.final_output_refs["final_answer"]
    assert results[final.task_id][final.output_key] == f"answer {len(gaia_inputs)}"
    if definition == gaia_vision:
        assert gaia_inputs[0][1]["image_url"]["url"].startswith("data:image/png;base64,")
    else:
        assert len(gaia_inputs) == 3
        assert all(answer in gaia_inputs[-1] for answer in ("answer 1", "answer 2"))
        if definition == gaia_speech:
            assert all("transcribed speech" in text for text in gaia_inputs[:2])


@pytest.mark.parametrize("definition", WORKFLOWS)
def test_gaia_catalog_matches_task_signatures(definition, gaia_inputs):
    path = CATALOG / "workflows" / f"{definition.name}.json"
    graph = json.loads(path.read_text(encoding="utf-8"))["workflow"]
    results = {}
    edges = set()
    for node in graph["nodes"]:
        data = node["data"]
        module = importlib.import_module("system_catalog." + data["taskPath"][:-3].replace("/", "."))
        task = getattr(module, data["functionName"])
        inputs = {}
        for item in data["inputs"]:
            if item["source"] == "task":
                ref = item["taskSource"]
                inputs[item["name"]] = results[ref["taskId"]][ref["outputKey"]]
                edges.add((ref["taskId"], node["id"]))
            else:
                inputs[item["name"]] = item["value"]
        result = task(**inputs)
        assert set(result) == {output["name"] for output in data["outputs"]}
        results[node["id"]] = result
    assert edges == {(e["source"], e["target"]) for e in graph["edges"]}
    assert set(result) == {"dag_id", "final_answer"}
    assert result["final_answer"] == f"answer {len(gaia_inputs)}"
