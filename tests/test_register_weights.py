import json
import math
import os
import struct
from pathlib import Path

from maze.core import local_models

MIB = 1024 * 1024


def _checkpoint(tmp_path, monkeypatch):
    root = tmp_path / "models"
    model = root / "checkpoint"
    model.mkdir(parents=True)
    monkeypatch.setattr(local_models, "model_dir", lambda: root)
    return model


def _header(path: Path, count: int):
    data = json.dumps({"w": {"shape": [count], "dtype": "F16", "data_offsets": [0, 2 * count]}}).encode()
    with path.open("wb") as stream:
        stream.write(struct.pack("<Q", len(data)) + data)
        stream.truncate(8 + len(data) + 2 * count)


def test_weights_by_precision_and_version(tmp_path, monkeypatch):
    model = _checkpoint(tmp_path, monkeypatch)
    path = model / "model.safetensors"
    (model / "config.json").write_text("{")  # A complete tensor header is still usable.
    _header(path, 10 * MIB)
    estimate = local_models.direct_model_estimate
    fp16 = estimate(model.name)
    assert (fp16["gpu_mem"], fp16["dtype"], fp16["source"]) == (22, "float16", "safetensors")
    before = local_models._checkpoint_info.cache_info().hits
    fp32 = estimate(str(model), "torch.float32")
    assert fp32["gpu_mem"] == 44
    assert local_models._checkpoint_info.cache_info().hits > before
    assert fp32["checkpoint_fingerprint"] == fp16["checkpoint_fingerprint"]
    assert estimate(model.name, "int4")["gpu_mem"] == 6
    _header(path, 20 * MIB)
    updated = estimate(model.name)
    assert updated["gpu_mem"] == 44
    assert updated["checkpoint_fingerprint"] != fp16["checkpoint_fingerprint"]


def test_sharded_and_index_only_checkpoints(tmp_path, monkeypatch):
    model = _checkpoint(tmp_path, monkeypatch)
    (model / "config.json").write_text('{"torch_dtype": "bfloat16"}')
    (model / "model.safetensors.index.json").write_text(json.dumps({"metadata": {"total_size": 20 * MIB}}))
    estimate = local_models.direct_model_estimate
    assert estimate(model.name, "float32")["gpu_mem"] == 44
    _header(model / "model-00001-of-00002.safetensors", 4 * MIB)
    assert estimate(model.name)["source"] == "index"
    _header(model / "model-00002-of-00002.safetensors", 6 * MIB)
    assert estimate(model.name)["source"] == "safetensors"
    assert estimate(model.name)["gpu_mem"] == 22


def test_config_and_packed_weights(tmp_path, monkeypatch):
    model = _checkpoint(tmp_path, monkeypatch)
    cfg = {"hidden_size": 128, "num_hidden_layers": 8, "vocab_size": 32000, "torch_dtype": "float32"}
    (model / "config.json").write_text(json.dumps(cfg))
    estimate = local_models.direct_model_estimate
    assert estimate(model.name)["source"] == "config"
    assert estimate(model.name)["gpu_mem"] > estimate(model.name, "float16")["gpu_mem"]
    cfg["quantization_config"] = {"bits": 4}
    (model / "config.json").write_text(json.dumps(cfg))
    (model / "model.safetensors.index.json").write_text(json.dumps({"metadata": {"total_size": 2 * MIB}}))
    packed = estimate(model.name, "float16")
    assert packed["dtype"] == "int4"
    assert packed["gpu_mem"] == math.ceil(2 * 1.1)


def test_model_dir_boundary_and_input_limits(tmp_path, monkeypatch):
    model = _checkpoint(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    _header(outside / "model.safetensors", MIB)
    (model.parent / "link").symlink_to(outside, target_is_directory=True)
    estimate = local_models.direct_model_estimate
    for name in ("", "missing", str(outside), "link", "../outside"):
        assert estimate(name) == {}
    (model / "model.safetensors").symlink_to(outside / "model.safetensors")
    assert estimate(model.name) == {}
    (model / "model.safetensors").unlink()
    os.mkfifo(model / "config.json")
    assert estimate(model.name) == {}
    (model / "config.json").unlink()
    (model / "model.safetensors").write_bytes(struct.pack("<Q", 2**60))
    assert estimate(model.name) == {}
