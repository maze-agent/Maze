from __future__ import annotations

import ast
import inspect
import math
import re
import textwrap
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable

_PARAM_RE = re.compile(r"(?<![\d.])(\d{1,6}(?:\.\d+)?)\s*b(?=$|[-_.\s/])", re.I)
_VRAM_OVERHEAD = 1.1
_WIDTHS = {"float64": 8, "float32": 4, "float16": 2, "bfloat16": 2, "int8": 1, "int4": 0.5}
_ALIASES = {
    "fp64": "float64", "double": "float64", "fp32": "float32", "float": "float32",
    "fp16": "float16", "half": "float16", "bf16": "bfloat16",
}
_MODEL = object()


@dataclass(frozen=True)
class _Parameter:
    name: str
    default: Any = None


class _Scan(ast.NodeVisitor):
    """Track literals, parameter aliases and direct model calls without running task code."""

    def __init__(self):
        self.values = {}
        self.imports = {}
        self.model = self.device = self.dtype = None
        self.has_model = False
        self.int4 = self.int8 = None
        self.generation = self.io = self.compute = False

    def visit_Import(self, node):
        for alias in node.names:
            self.imports[alias.asname or alias.name] = alias.name

    def visit_ImportFrom(self, node):
        for alias in node.names:
            self.imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def _name(self, node):
        if isinstance(node, ast.Name):
            return self.imports.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return self._name(node.value) + "." + node.attr
        return ""

    def visit_Constant(self, node):
        return node.value

    def visit_Name(self, node):
        if node.id in self.values:
            return self.values[node.id]
        if node.id in self.imports:
            return self.imports[node.id]
        return _Parameter(node.id)

    def visit_Attribute(self, node):
        self.visit(node.value)
        return self._name(node) or None

    def visit_Assign(self, node):
        value = self.visit(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.values[target.id] = value

    def visit_AnnAssign(self, node):
        if node.value:
            value = self.visit(node.value)
            if isinstance(node.target, ast.Name):
                self.values[node.target.id] = value

    def visit_Dict(self, node):
        if len(node.keys) == 1 and isinstance(node.keys[0], ast.Constant) and node.keys[0].value == "":
            return self.visit(node.values[0])
        self.generic_visit(node)

    def visit_Call(self, node):
        name = self._name(node.func)
        method = getattr(node.func, "attr", "")
        receiver = self.visit(node.func.value) if method else None
        args = [self.visit(arg) for arg in node.args]
        first = args[0] if args else None
        kw = {arg.arg: self.visit(arg.value) for arg in node.keywords}
        owner = name.split(".")[-2] if "." in name else ""
        if method == "from_pretrained" and (
            owner.startswith("AutoModel") or owner.endswith(("Model", "ForCausalLM", "ForConditionalGeneration", "ForSeq2SeqLM"))
        ):
            self.has_model = True
            self.model = kw.get("pretrained_model_name_or_path", first)
            self.device = kw.get("device_map", kw.get("device"))
            self.dtype = kw.get("dtype", kw.get("torch_dtype"))
            self.int4 = kw.get("load_in_4bit")
            self.int8 = kw.get("load_in_8bit")
            self.compute = True
            return _MODEL
        if method == "generate" and receiver is _MODEL:
            self.generation = True
        # A later tensor cast must not replace a model's device or precision.
        if method == "to" and (receiver is _MODEL or not self.has_model):
            device = kw.get("device", first)
            if isinstance(device, str) and device.split(".")[-1] in _WIDTHS:
                self.dtype = device
            elif device is not None:
                self.device = device
            if "dtype" in kw:
                self.dtype = kw["dtype"]
        elif method == "cuda" and (receiver is _MODEL or not self.has_model):
            self.device = "cuda"
        elif receiver is _MODEL and method == "cpu":
            self.device = "cpu"
        elif receiver is _MODEL and method in ("half", "float", "bfloat16", "double"):
            self.dtype = method
        elif name == "torch.device":
            return first
        elif name.startswith("torch.") and "device" in kw and not self.has_model:
            self.device = kw["device"]
        if receiver is _MODEL and method in ("to", "cuda", "half", "float", "bfloat16", "double", "cpu", "eval"):
            return _MODEL

        if (name in ("open", "io.open", "pd.read_csv", "pandas.read_csv")
                or method in ("read_text", "read_bytes", "write_text", "write_bytes")
                or (owner in ("requests", "httpx") and name.split(".")[-1] in ("get", "post", "put", "request"))):
            self.io = True
        elif name not in ("Path", "pathlib.Path") and method not in ("read", "write", "readline", "readlines", "close", "json"):
            self.compute = True

    def visit_FunctionDef(self, node):
        pass  # Never inspect bodies of nested functions.

    visit_AsyncFunctionDef = visit_ClassDef = visit_Lambda = visit_FunctionDef

    def visit_BinOp(self, node):
        self.compute = True
        self.generic_visit(node)

    visit_For = visit_While = visit_comprehension = visit_BinOp


@lru_cache(maxsize=256)
def _scan(code: str) -> _Scan:
    scan = _Scan()
    try:
        body = ast.parse(textwrap.dedent(code)).body
        if len(body) == 1 and isinstance(body[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = body[0]
            args = fn.args
            positional = args.posonlyargs + args.args
            defaults = [None] * (len(positional) - len(args.defaults)) + args.defaults
            for arg, default in zip(positional + args.kwonlyargs, defaults + args.kw_defaults):
                default_value = scan.visit(default) if isinstance(default, (ast.Constant, ast.Attribute)) else None
                scan.values[arg.arg] = _Parameter(arg.arg, default_value)
            if {"model", "base_url"} <= scan.values.keys():
                scan.compute = True
            body = fn.body
        for node in body:
            scan.visit(node)
    except (SyntaxError, ValueError, RecursionError):
        return _Scan()
    return scan


def infer_task_signals(code: str, inputs: dict | None = None) -> dict:
    """Bind per-call resource arguments to cached source analysis. No input values are cached."""
    scan = _scan(code or "")
    parameters = {}

    def bind(value):
        if isinstance(value, _Parameter):
            parameters[value.name] = None
            return (inputs or {}).get(value.name, value.default)
        return value

    model = bind(scan.model)
    model = model if isinstance(model, str) else None
    dtype = bind(scan.dtype)
    dtype = dtype.lower().split(".")[-1] if isinstance(dtype, str) else None
    dtype = _ALIASES.get(dtype, dtype)
    int4, int8 = bind(scan.int4), bind(scan.int8)
    if int4 is True or int8 is True:
        dtype = "int4" if int4 is True else "int8"
    if dtype not in _WIDTHS:
        dtype = None

    device = bind(scan.device)
    if isinstance(device, dict):
        device = device.get("")
    if type(device) is int and device >= 0:
        device = "cuda"
    device = device.lower().split(":")[0] if isinstance(device, str) else None
    billions = max((float(m.group(1)) for m in _PARAM_RE.finditer(model or "")), default=0)
    gpu_mem = 0
    kind = None
    if device == "cpu":
        kind = "cpu"
    elif device in ("cuda", "gpu", "auto", "balanced", "balanced_low_0", "sequential") or billions:
        kind = "gpu"
        gpu_mem = math.ceil(billions * 1e9 * _WIDTHS.get(dtype, 2) * _VRAM_OVERHEAD / (1024 * 1024))
    elif scan.io and not scan.compute:
        kind = "io"
    return dict(kind=kind, generation=scan.generation, model=model, dtype=dtype,
                gpu_mem=gpu_mem, parameters=tuple(parameters))


def infer_gpu_resources_from_function(func: Callable[..., Any]) -> dict[str, int]:
    try:
        source = inspect.getsource(func)
    except (OSError, TypeError):
        return {"gpu": 0, "gpu_mem": 0}
    signals = infer_task_signals(source)
    return {"gpu": int(signals["kind"] == "gpu"), "gpu_mem": signals["gpu_mem"]}
