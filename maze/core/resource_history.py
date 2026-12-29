from __future__ import annotations

import copy
import json
import os
import threading
import time
import weakref
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict

from maze.core.scheduler.result_summary import to_json_safe
from maze.core.workflow.dynamic_store import default_workspace_dir
from maze.core.workflow.resources import normalize_resources
from maze.core.resource_policy import (
    GPU_PEAK_KEYS,
    MIN_TASK_MARGIN_PCT,
    PEAK_WINDOW,
    ResourceContext,
    observed_peak_bytes,
    recommend_resources,
)


SCHEMA_VERSION = 3
MAX_PROFILES = 1024
MAX_OBSERVATION_IDS = 8192
MAX_RECENT = 100

# A workspace has one writing Core. Coordinate separate handles within that process.
_LOCKS = weakref.WeakValueDictionary()
_LOCKS_GUARD = threading.Lock()


def _version(stat: os.stat_result) -> tuple[int, int, int, int]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _int_value(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _peak_gpu_bytes(metrics: Dict[str, Any] | None) -> int:
    metrics = metrics or {}
    return max((_int_value(metrics.get(key)) for key in GPU_PEAK_KEYS), default=0)


def model_anchor_key(model_anchor: Dict[str, Any] | None) -> str | None:
    if not isinstance(model_anchor, dict):
        return None
    local_model = model_anchor.get("local_model") or model_anchor.get("model")
    if not local_model:
        return None
    backend = model_anchor.get("backend") or "transformers"
    scope = model_anchor.get("model_scope") or "local"
    return f"{backend}:{scope}:{local_model}"


class ResourceHistoryStore:
    def __init__(self, path: str | os.PathLike[str] | None = None):
        root = default_workspace_dir()
        self.path = Path(path).expanduser().resolve() if path else root / "resource_history.json"
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(self.path, threading.RLock())
        self._cache = None
        self._recent_json = []

    def _empty(self) -> Dict[str, Any]:
        return {
            "schema": "maze_resource_history",
            "schema_version": SCHEMA_VERSION,
            "updated_time": time.time(),
            "models": {},
            "tasks": {},
            "recent_observations": [],
            "profiles": {},
            "observation_ids": [],
        }

    def load(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._current())

    def _current(self) -> Dict[str, Any]:
        """Return the private snapshot under the path lock, invalidating external changes."""
        try:
            if self._cache is not None and self._cache[0] == _version(self.path.stat()):
                return self._cache[1]
            with self.path.open("r", encoding="utf-8") as handle:
                version = _version(os.fstat(handle.fileno()))
                data = json.load(handle)
        except FileNotFoundError:
            self._cache = None
            self._recent_json = []
            return self._empty()

        if not isinstance(data, dict):
            raise ValueError("Resource history must contain an object")
        if int(data.get("schema_version", 1)) > SCHEMA_VERSION:
            raise ValueError("Resource history was written by a newer Maze version")
        data["schema_version"] = SCHEMA_VERSION
        data.setdefault("models", {})
        data.setdefault("tasks", {})
        data.setdefault("recent_observations", [])
        # Old aggregates remain diagnostic; only scoped profiles feed decisions.
        data.setdefault("profiles", {})
        data.setdefault("observation_ids", [])
        self._recent_json = [
            json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            for item in data["recent_observations"][-MAX_RECENT:]
        ]
        self._cache = (version, data)
        return data

    def _save(self, data: Dict[str, Any]) -> None:
        if not self.path.parent.is_dir():
            self.path.parent.mkdir(parents=True, exist_ok=True)
        data["updated_time"] = time.time()
        tmp_path = self.path.with_suffix(f".{os.getpid()}.{time.time_ns()}.tmp")
        try:
            with tmp_path.open("w", encoding="utf-8") as handle:
                # Every fragment comes from json.dumps. Only the list of immutable
                # observations can be reused. Keep the on-disk document standalone.
                fields = {k: v for k, v in data.items() if k != "recent_observations"}
                body = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
                handle.write(body[:-1])
                handle.write(',"recent_observations":[')
                handle.write(",".join(self._recent_json))
                handle.write("]}\n")
            # Network mounts may finalize mtime at close. Capture the version
            # of our own closed inode, before publishing it under the shared name.
            version = _version(tmp_path.stat())
            os.replace(tmp_path, self.path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        self._cache = (version, data)

    def apply(
        self,
        resources: Dict[str, Any] | None,
        model_anchor: Dict[str, Any] | None = None,
        task_name: str | None = None,
        context: ResourceContext | None = None,
    ) -> Dict[str, Any]:
        if context is None:
            return normalize_resources(resources)
        return recommend_resources(
            context, resources or {}, self.lookup(context), model_anchor=model_anchor
        ).effective

    def lookup(self, context: ResourceContext) -> Dict[str, Any]:
        with self._lock:
            profiles = self._current()["profiles"]
            result = copy.deepcopy(profiles.get(context.key, {}))
            if context.scope == "model_instance" and context.features:
                base = profiles.get(replace(context, features=()).key, {})
                for key in ("success_peak_bytes", "oom_lower_bound_mib"):
                    result[key] = max(int(result.get(key, 0)), int(base.get(key, 0)))
                result["success_samples"] = int(result.get("success_samples", 0)) + int(
                    base.get("success_samples", 0)
                )
            return result

    def record(
        self,
        *,
        run_id: str,
        task_id: str,
        task_name: str | None,
        status: str,
        requested_resources: Dict[str, Any] | None,
        model_anchor: Dict[str, Any] | None = None,
        metrics: Dict[str, Any] | None = None,
        error: Dict[str, Any] | None = None,
        selected_node: Dict[str, Any] | None = None,
        context: ResourceContext | None = None,
        observation_id: str | None = None,
        required_gpu_mem_mib: int = 0,
    ) -> Dict[str, Any]:
        requested_resources = normalize_resources(requested_resources)
        metrics = dict(metrics or {})
        error = error if isinstance(error, dict) else None
        peak_bytes = _peak_gpu_bytes(metrics)
        success = status == "succeeded"
        error_type = error.get("error_type") if error else None
        observation = {
            "run_id": run_id,
            "task_id": task_id,
            "task_name": task_name,
            "status": status,
            "success": success,
            "recorded_time": time.time(),
            "requested_resources": requested_resources,
            "model_anchor": model_anchor,
            "selected_node": selected_node,
            "metrics": metrics,
            "error": to_json_safe(error),
            "error_type": error_type,
            "peak_gpu_memory_bytes": peak_bytes,
            "observation_id": observation_id,
            "resource_context": context.to_dict() if context else None,
        }

        result = to_json_safe(observation)
        with self._lock:
            data = self._current()
            if observation_id and observation_id in data["observation_ids"]:
                return result
            # Until replace succeeds, any error must force the next lookup back to disk.
            self._cache = None
            # Only the new record needs conversion. Detach nested caller-owned objects
            # and normalize tuples exactly as a subsequent JSON reload would.
            encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            stored = json.loads(encoded)
            self._update_record(data.setdefault("tasks", {}), str(task_name or task_id), stored)
            model_key = model_anchor_key(model_anchor)
            if model_key:
                self._update_record(data.setdefault("models", {}), model_key, stored)
            if context:
                profile = data["profiles"].setdefault(
                    context.key,
                    {
                        "context": stored["resource_context"],
                        "success_samples": 0,
                        "success_peak_bytes": 0,
                        "oom_lower_bound_mib": 0,
                    },
                )
                peak = observed_peak_bytes(metrics)
                # A routed caller's allocator statistics belong to its worker, not the instance.
                measurement_scope = metrics.get("memory_scope", "task")
                if success and peak is not None and measurement_scope == context.scope:
                    profile["success_samples"] += 1
                    profile["success_peak_bytes"] = max(
                        profile["success_peak_bytes"], peak
                    )
                    if context.scope == "task" and peak > 0:
                        recent_peaks = profile.setdefault("recent_peak_bytes", [])
                        # A step up beyond the minimum safety margin needs new evidence.
                        if recent_peaks and (
                            peak * 100 > max(recent_peaks) * (100 + MIN_TASK_MARGIN_PCT)
                        ):
                            recent_peaks.clear()
                        recent_peaks.append(peak)
                        del recent_peaks[:-PEAK_WINDOW]
                if not success and context.scope == "task":
                    failure = (error or {}).get("memory_failure") or {}
                    if required_gpu_mem_mib or (
                        isinstance(failure, dict) and failure.get("device_type") == "cuda"
                    ):
                        profile.pop("recent_peak_bytes", None)
                if (
                    not success
                    and required_gpu_mem_mib
                    and (
                        context.scope == "task"
                        or context.features
                        or (error or {}).get("memory_failure", {}).get("phase")
                        == "load"
                    )
                ):
                    profile["oom_lower_bound_mib"] = max(
                        profile["oom_lower_bound_mib"], required_gpu_mem_mib
                    )
                profile["last_observed_time"] = observation["recorded_time"]
                if len(data["profiles"]) > MAX_PROFILES:
                    oldest = min(
                        data["profiles"],
                        key=lambda k: data["profiles"][k].get("last_observed_time", 0),
                    )
                    del data["profiles"][oldest]
            if observation_id:
                data["observation_ids"].append(observation_id)
                del data["observation_ids"][:-MAX_OBSERVATION_IDS]
            recent = data.setdefault("recent_observations", [])
            recent.append(stored)
            del recent[:-MAX_RECENT]
            self._recent_json.append(encoded)
            del self._recent_json[:-MAX_RECENT]
            for bucket_name in ("models", "tasks"):
                bucket = data[bucket_name]
                if len(bucket) > MAX_PROFILES:
                    del bucket[
                        min(
                            bucket,
                            key=lambda key: bucket[key].get("last_observed_time", 0),
                        )
                    ]
            self._save(data)
        return result

    def _update_record(self, bucket: Dict[str, Any], key: str, observation: Dict[str, Any]) -> None:
        record = bucket.setdefault(key, {
            "key": key,
            "runs": 0,
            "successes": 0,
            "failures": 0,
            "peak_gpu_memory_bytes": 0,
        })
        record["runs"] = int(record.get("runs") or 0) + 1
        if observation["success"]:
            record["successes"] = int(record.get("successes") or 0) + 1
        else:
            record["failures"] = int(record.get("failures") or 0) + 1

        peak_bytes = int(observation.get("peak_gpu_memory_bytes") or 0)
        if peak_bytes:
            record["peak_gpu_memory_bytes"] = max(int(record.get("peak_gpu_memory_bytes") or 0), peak_bytes)

        record["last_status"] = observation.get("status")
        record["last_error_type"] = observation.get("error_type")
        record["last_observed_time"] = observation.get("recorded_time")
