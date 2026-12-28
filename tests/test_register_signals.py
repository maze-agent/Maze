"""MaRegister recognizes simple source patterns without running task code."""

from maze.utils.resource_infer import infer_gpu_resources_from_function, infer_task_signals


def test_same_source_binds_independent_model_and_precision_values():
    code = """
    def infer(question, path, precision="float16", *, device="cuda"):
        from transformers import AutoModelForCausalLM as LM
        location = path
        dtype = precision
        model = LM.from_pretrained(location, torch_dtype=dtype).to(device).eval()
        return {"answer": model.generate(question)}
    """
    pending = infer_task_signals(code)
    assert pending["kind"] == "gpu" and pending["generation"]
    assert pending["gpu_mem"] == 0 and pending["model"] is None
    assert set(pending["parameters"]) == {"path", "precision", "device"}
    options = {"path": "Qwen/Qwen2.5-3B-Instruct"}
    fp16 = infer_task_signals(code, options)
    fp32 = infer_task_signals(code, dict(options, precision="float32"))
    assert fp16["gpu_mem"] == 6295 and fp16["dtype"] == "float16"
    assert fp32["gpu_mem"] == 12589 and fp32["dtype"] == "float32"
    assert infer_task_signals(code, {"path": "Model-7B"})["gpu_mem"] > fp32["gpu_mem"]
    cpu = infer_task_signals(code, dict(options, device="cpu"))
    assert cpu["kind"] == "cpu" and cpu["generation"] and cpu["gpu_mem"] == 0
    assert infer_task_signals(code, options) == fp16


def test_nested_function_source_and_constant_dtype():
    def inner():
        model = AutoModel.from_pretrained("Qwen/Qwen2.5-3B-Instruct", dtype=torch.float32)
        return {"answer": model.cuda().generate("x")}
    assert infer_gpu_resources_from_function(inner) == {"gpu": 1, "gpu_mem": 12589}


def test_quantized_memory_and_device_assignment():
    code = """
    def run(path="repo/Model-3B", bits4=False, bits8=False):
        m = AutoModel.from_pretrained(path, load_in_4bit=bits4, load_in_8bit=bits8)
        m.to("cuda:1")
        return m.generate(x)
    """
    for args, dtype, memory in (({"bits4": True}, "int4", 1574), ({"bits8": True}, "int8", 3148)):
        result = infer_task_signals(code, args)
        assert result["kind"] == "gpu" and result["generation"]
        assert (result["dtype"], result["gpu_mem"]) == (dtype, memory)


def test_gpu_selection_requires_resource_evidence():
    for code in (
        'message = "try Qwen-32B"',
        'tokenizer = AutoTokenizer.from_pretrained("Qwen-32B")\ntokenizer.generate(x)',
        'requests.post(url, json={"model": "Qwen-32B"})',
        'def run():\n    def unused():\n        return AutoModel.from_pretrained("Qwen-32B").cuda()\n    return 1',
        'bad syntax: !!!',
    ):
        result = infer_task_signals(code)
        assert result["kind"] != "gpu" and result["gpu_mem"] == 0
        assert not result["generation"]
    unrelated = 'm = AutoModel.from_pretrained("Qwen-3B").cuda()\nother.generate(x)'
    assert not infer_task_signals(unrelated)["generation"]


def test_simple_io_and_mixed_computation():
    for code in (
        'text = open(path).read()',
        'with open(path) as stream:\n    data = stream.read()',
        'import requests as r\ndata = r.get(url).content',
        'df = pd.read_csv(path)',
    ):
        assert infer_task_signals(code)["kind"] == "io"
    assert infer_task_signals('data = open(path).read()\nresult = transform(data)')["kind"] != "io"
    gpu = infer_task_signals('data = open(path).read()\nx = torch.tensor(data, device="cuda")')
    assert gpu["kind"] == "gpu" and not gpu["generation"]


def test_analysis_does_not_execute_argument_expressions():
    result = infer_task_signals('m = AutoModel.from_pretrained(unknown_call()).to("cuda")\nm.generate(x)')
    assert result["kind"] == "gpu" and result["model"] is None and result["gpu_mem"] == 0


def test_tensor_cast_does_not_overwrite_model_placement():
    code = """
    def text(prompt, path):
        model = AutoModelForCausalLM.from_pretrained(path, device_map={"": 0}, dtype=torch.float32)
        tokens = tokenizer(prompt).to(model.device)
        return model.generate(**tokens).to("cpu")
    """
    signals = infer_task_signals(code, {"path": "Qwen-3B"})
    assert signals["kind"] == "gpu" and signals["gpu_mem"] == 12589
    assert signals["parameters"] == ("path",)
    assert infer_task_signals('from pathlib import Path\np = Path("file")')["kind"] is None
