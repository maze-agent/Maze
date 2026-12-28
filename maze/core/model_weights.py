"""Shared checkpoint metadata helpers for the model catalog and direct tasks."""

import json
import struct
from pathlib import Path
from typing import Any, Dict


DTYPE_BYTES = {
    "F64": 8,
    "FLOAT64": 8,
    "F32": 4,
    "FLOAT32": 4,
    "FP32": 4,
    "F16": 2,
    "FLOAT16": 2,
    "FP16": 2,
    "BF16": 2,
    "BFloat16": 2,
    "I64": 8,
    "U64": 8,
    "I32": 4,
    "U32": 4,
    "I16": 2,
    "U16": 2,
    "I8": 1,
    "U8": 1,
    "BOOL": 1,
}


def _dtype_nbytes(dtype: Any) -> float | None:
    raw = str(dtype or "").replace("torch.", "").replace("_", "").replace("-", "").upper()
    aliases = {
        "FLOAT64": 8,
        "DOUBLE": 8,
        "FLOAT32": 4,
        "FP32": 4,
        "FLOAT": 4,
        "FLOAT16": 2,
        "FP16": 2,
        "HALF": 2,
        "BFLOAT16": 2,
        "BF16": 2,
        "INT8": 1,
        "UINT8": 1,
        "FP8": 1,
        "INT4": 0.5,
        "UINT4": 0.5,
        "NF4": 0.5,
    }
    if raw in DTYPE_BYTES:
        return DTYPE_BYTES[raw]
    if raw in aliases:
        return aliases[raw]
    if "4BIT" in raw:
        return 0.55
    if "8BIT" in raw:
        return 1
    return None


def _config_weight_nbytes(config: Dict[str, Any]) -> float:
    quant = config.get("quantization_config") or {}
    if isinstance(quant, dict):
        bits = quant.get("bits") or quant.get("weight_bits")
        if quant.get("load_in_4bit") or bits == 4 or "4bit" in str(quant).lower():
            return 0.55
        if quant.get("load_in_8bit") or bits == 8 or "8bit" in str(quant).lower():
            return 1
    return _dtype_nbytes(config.get("torch_dtype") or config.get("dtype")) or 2


def _safetensors_header_stats(file_path: Path, *, max_header: int = 100 * 1024 * 1024) -> Dict[str, Any] | None:
    try:
        with file_path.open("rb") as handle:
            raw_len = handle.read(8)
            if len(raw_len) != 8:
                return None
            header_len = struct.unpack("<Q", raw_len)[0]
            if header_len <= 0 or header_len > max_header:
                return None
            header = json.loads(handle.read(header_len).decode("utf-8"))
    except Exception:
        return None

    if not isinstance(header, dict):
        return None
    params = 0
    weight_bytes = 0
    dtypes: Dict[str, int] = {}
    for name, info in header.items():
        if name == "__metadata__" or not isinstance(info, dict):
            continue
        shape = info.get("shape") or []
        dtype = str(info.get("dtype") or "")
        dtypes[dtype] = dtypes.get(dtype, 0) + 1
        tensor_params = 1
        for dim in shape:
            tensor_params *= int(dim)
        params += tensor_params

        offsets = info.get("data_offsets")
        if isinstance(offsets, list) and len(offsets) == 2:
            weight_bytes += max(0, int(offsets[1]) - int(offsets[0]))
        else:
            nbytes = _dtype_nbytes(dtype)
            if nbytes is not None:
                weight_bytes += int(tensor_params * nbytes)

    if not params and not weight_bytes:
        return None
    return {
        "params": params or None,
        "weight_bytes": weight_bytes or None,
        "dtypes": dtypes,
    }


def _config_llm_param_estimate(config: Dict[str, Any]) -> int | None:
    hidden = config.get("hidden_size") or config.get("n_embd") or config.get("d_model")
    layers = config.get("num_hidden_layers") or config.get("n_layer") or config.get("num_layers")
    vocab = config.get("vocab_size")
    if not hidden or not layers or not vocab:
        return None

    hidden = int(hidden)
    layers = int(layers)
    vocab = int(vocab)
    heads = int(config.get("num_attention_heads") or config.get("n_head") or 0)
    kv_heads = int(config.get("num_key_value_heads") or config.get("num_kv_heads") or heads or 0)
    head_dim = int(config.get("head_dim") or (hidden // heads if heads else hidden))
    intermediate = config.get("intermediate_size") or config.get("n_inner") or config.get("ffn_dim")

    kv_width = kv_heads * head_dim if kv_heads else hidden
    attention = hidden * hidden + (2 * hidden * kv_width) + hidden * hidden

    mlp = 0
    if intermediate:
        intermediate = int(intermediate)
        model_type = str(config.get("model_type") or "").lower()
        gated = model_type in {"llama", "mistral", "mixtral", "qwen2", "qwen3", "gemma", "deepseek_v2"}
        mlp = hidden * intermediate * (3 if gated else 2)

    layer_norms = layers * hidden * 2
    embeddings = vocab * hidden
    total = embeddings + layers * (attention + mlp + layer_norms)
    if config.get("tie_word_embeddings") is False:
        total += embeddings
    return int(total)
