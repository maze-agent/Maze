from __future__ import annotations

import contextlib
import importlib.util
import json
import hashlib
import math
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List

from maze.core.model_weights import _config_llm_param_estimate, _dtype_nbytes, _safetensors_header_stats


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_CONFIG_PATH = PROJECT_ROOT / ".maze_runtime.json"
DEFAULT_MODEL_DIR = PROJECT_ROOT / "model_cache"
MODEL_BACKEND_MODULES = {
    "transformers": "transformers",
    "vllm": "vllm",
}


def enrich_model_anchor(anchor: Dict[str, Any] | None) -> Dict[str, Any] | None:
    """Attach checkpoint identity and precision before crossing the process boundary."""
    if not anchor:
        return None
    result = dict(anchor)
    name = str(result.get("local_model") or result.get("model") or "")
    path = Path(name).expanduser()
    if not path.is_dir():
        path = model_dir() / name
    config_path = path / "config.json"
    if config_path.is_file():
        raw = config_path.read_bytes()
        config = json.loads(raw)
        result.setdefault(
            "dtype", config.get("dtype") or config.get("torch_dtype") or ""
        )
        index = path / "model.safetensors.index.json"
        if index.is_file():
            result.setdefault(
                "estimated_weight_memory_bytes",
                json.loads(index.read_text()).get("metadata", {}).get("total_size", 0),
            )
        digest = hashlib.sha256(raw + (index.read_bytes() if index.is_file() else b""))
        metadata = path / ".cache/huggingface/download/config.json.metadata"
        if metadata.is_file():
            result.setdefault("revision", metadata.read_text().splitlines()[0])
        else:
            # Custom checkpoints with identical architecture can still contain different weights.
            for weight in sorted(path.glob("*.safetensors")):
                stat = weight.stat()
                digest.update(
                    f"{weight.name}:{stat.st_size}:{stat.st_mtime_ns}".encode()
                )
        result.setdefault("checkpoint_fingerprint", digest.hexdigest())
    return result


def model_dir() -> Path:
    config: Dict[str, Any] = {}
    with contextlib.suppress(Exception):
        config = json.loads(RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
    return Path(config.get("model_dir") or os.environ.get("MAZE_MODEL_DIR") or DEFAULT_MODEL_DIR).expanduser().resolve()


def direct_model_estimate(model: str, dtype: str | None = None) -> dict:
    """Estimate direct GPU weights using metadata under the configured model root."""
    if not isinstance(model, str) or not model:
        return {}
    try:
        root = model_dir()
        directory = (root / model).resolve(strict=True)
        if directory == root or not directory.is_relative_to(root) or not directory.is_dir():
            return {}
        paths = [directory / "config.json", directory / "model.safetensors.index.json"]
        single = directory / "model.safetensors"
        paths.extend([single] if single.exists() else sorted(directory.glob("model-*-of-*.safetensors")))
        version = []
        for path in paths:
            if path.is_symlink() or path.exists():
                resolved = path.resolve(strict=True)
                if not resolved.is_relative_to(root) or not resolved.is_file():
                    return {}
                st = resolved.stat()
                version.append((path.name, st.st_size, st.st_mtime_ns, st.st_ino))
        if not version:
            return {}
        info = _checkpoint_info(directory, tuple(version))
        if not info:
            return {}
        params, stored, storage_dtype, quantized, source = info
        # Packed checkpoints also contain scales, zero points and unquantized layers.
        # Their storage size already accounts for the packing.
        effective = storage_dtype
        size = stored
        override = _dtype_nbytes(dtype)
        if not quantized and override:
            effective = str(dtype).removeprefix("torch.").lower()
            size = params * override
        if size <= 0:
            return {}
        return {
            "gpu_mem": math.ceil(size * 1.1 / (1024 * 1024)),
            "dtype": effective,
            "checkpoint_fingerprint": hashlib.sha256(
                json.dumps([str(directory), version]).encode()
            ).hexdigest(),
            "source": source,
            "relative_model": str(directory.relative_to(root)),
        }
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, OverflowError):
        return {}


@lru_cache(maxsize=128)
def _checkpoint_info(directory: Path, version: tuple):
    """Cache metadata only. A replaced config, index or shard invalidates this key."""
    files = {name: size for name, size, *_ in version}

    def read_json(name: str) -> dict:
        if not 0 < files.get(name, 0) <= 8 * 1024 * 1024:
            return {}
        try:
            with (directory / name).open("rb") as handle:
                data = json.loads(handle.read(files[name]))
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    config = read_json("config.json")
    storage_dtype = str(config.get("dtype") or config.get("torch_dtype") or "").removeprefix("torch.")
    quant = config.get("quantization_config") or {}
    if not isinstance(quant, dict):
        quant = {}
    bits = quant.get("bits") or quant.get("weight_bits")
    if quant.get("load_in_4bit") or bits == 4:
        storage_dtype = "int4"
    elif quant.get("load_in_8bit") or bits == 8:
        storage_dtype = "int8"
    bytes_per_param = _dtype_nbytes(storage_dtype) or 2
    index = read_json("model.safetensors.index.json")
    metadata = index.get("metadata") or {}
    total = metadata.get("total_size", 0) if isinstance(metadata, dict) else 0
    if not isinstance(total, int):
        total = 0
    shards = [_safetensors_header_stats(directory / name, max_header=8 * 1024 * 1024)
              for name in files if name.endswith(".safetensors")]
    if shards and all(shards):
        stored = sum(s["weight_bytes"] or 0 for s in shards)
        params = sum(s["params"] or 0 for s in shards)
        if stored >= total and params > 0:
            if not storage_dtype:
                kind = next(iter(shards[0]["dtypes"]), "")
                storage_dtype = {"BF16": "bfloat16", "F16": "float16", "F32": "float32"}.get(kind, kind.lower())
            return params, stored, storage_dtype, bool(quant), "safetensors"
    if total > 0:
        return total / bytes_per_param, total, storage_dtype or "float16", bool(quant), "index"
    params = _config_llm_param_estimate(config)
    if params and params > 0:
        return params, params * bytes_per_param, storage_dtype or "float16", bool(quant), "config"


def available_model_backends() -> List[str]:
    return [
        backend
        for backend, module in MODEL_BACKEND_MODULES.items()
        if importlib.util.find_spec(module) is not None
    ]


def local_model_supports_backend(model: Dict[str, Any], backend: str) -> bool:
    backends = model.get("backends")
    if isinstance(backends, list):
        return backend in backends
    return (model.get("backend") or "transformers") == backend


def scan_local_model_refs(base_dir: str | os.PathLike[str] | None = None) -> List[Dict[str, Any]]:
    root = Path(base_dir).expanduser().resolve() if base_dir else model_dir()
    if not root.exists():
        return []

    models = []
    backends = available_model_backends()
    for path in sorted(item for item in root.iterdir() if item.is_dir()):
        config_path = path / "config.json"
        if not config_path.is_file():
            continue
        model_type = ""
        with contextlib.suppress(Exception):
            model_type = str(json.loads(config_path.read_text(encoding="utf-8")).get("model_type") or "")
        models.append({
            "id": path.name,
            "name": path.name,
            "path": str(path),
            "backend": backends[0] if backends else None,
            "backends": backends,
            "model_type": model_type,
        })
    return models
