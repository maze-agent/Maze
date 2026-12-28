import ray
import ast
import time
import base64
import cloudpickle
import json
import os
import sys
from maze.core.invocation import InvocationError, invocation_scope
from maze.core.files.lineage import ArtifactError, TASK_RESULT_ENVELOPE, run_task_with_file_context
from maze.core.scheduler.error import (
    exception_to_error_envelope,
    make_error_envelope,
    is_task_error_result,
    looks_like_oom,
    task_error_result,
)
from maze.metrics.collector import _drain, _metrics_scope
from maze.metrics.resources import ProcessResourceSampler
from maze.metrics.model_resources import RemoteModelObservation
from maze.metrics.usage import resource_usage

# Special key used by users in their `return {...}` to attach metrics
# without calling metrics.report(). The framework strips this key before
# the result reaches downstream tasks.
USER_METRICS_RETURN_KEY = "__maze_metrics__"
INVOCATION_ERROR_REASONS = {
    "json_parse_failed",
    "schema_mismatch",
    "max_tokens_insufficient",
    "tool_invocation_args_missing",
}


MODEL_ROUTE_ENV_KEYS = (
    "MAZE_MODEL_ROUTE",
    "MAZE_MODEL_ENDPOINT",
    "MAZE_MODEL_INSTANCE_ID",
    "MAZE_MODEL_NAME",
)


def _apply_model_route_env(model_route: dict | None):
    for key in MODEL_ROUTE_ENV_KEYS:
        os.environ.pop(key, None)
    if not model_route:
        return
    os.environ["MAZE_MODEL_ROUTE"] = json.dumps(model_route)
    os.environ["MAZE_MODEL_ENDPOINT"] = str(model_route.get("endpoint") or "")
    os.environ["MAZE_MODEL_INSTANCE_ID"] = str(model_route.get("instance_id") or "")
    os.environ["MAZE_MODEL_NAME"] = str(
        model_route.get("served_model") or model_route.get("model") or ""
    )


def _apply_cuda_visible_devices(cuda_visible_devices: str | None):
    if cuda_visible_devices:
        os.environ["CUDA_VISIBLE_DEVICES"] = str(cuda_visible_devices)
    else:
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)


def _invocation_error_result(reason: str, message: str, *, details: dict | None = None):
    return task_error_result(
        make_error_envelope(
            "invocation_error",
            message,
            retryable=True,
            origin="invocation",
        )
        | {
            "invocation_reason": reason,
            "details": details or {},
        }
    )


def _merge_metrics(*dicts):
    merged = {}
    for d in dicts:
        if not d:
            continue
        for key, value in d.items():
            if key == "by_model" and isinstance(value, dict):
                bucket = merged.setdefault("by_model", {})
                for model_name, model_metrics in value.items():
                    if not isinstance(model_metrics, dict):
                        continue
                    target = bucket.setdefault(model_name, {})
                    for sub_k, sub_v in model_metrics.items():
                        if isinstance(sub_v, (int, float)) and isinstance(target.get(sub_k), (int, float)):
                            target[sub_k] = target[sub_k] + sub_v
                        elif isinstance(sub_v, (int, float)) and sub_k not in target:
                            target[sub_k] = sub_v
                        else:
                            target[sub_k] = sub_v
                continue
            if isinstance(value, (int, float)) and isinstance(merged.get(key), (int, float)):
                merged[key] = merged[key] + value
            elif isinstance(value, (int, float)) and key not in merged:
                merged[key] = value
            else:
                merged[key] = value
    return merged


def _loaded_torch_cuda_metrics():
    torch = sys.modules.get("torch")
    if torch is None:
        return {}
    try:
        cuda = torch.cuda
        if not cuda.is_initialized():
            return {}
        return {
            "gpu_memory_peak_allocated_bytes": int(cuda.max_memory_allocated()),
            "gpu_memory_peak_reserved_bytes": int(cuda.max_memory_reserved()),
            "memory_scope": "task",
            "memory_source": "torch_allocator",
        }
    except Exception:
        return {}


def _wrap_with_envelope(raw_output, started_at, finished_at, reported_metrics):
    """Wrap the raw task output into a unified envelope.

    Compatible with the existing file lineage envelope: if ``raw_output``
    already carries ``TASK_RESULT_ENVELOPE``, we reuse it instead of
    nesting envelopes.
    """
    if is_task_error_result(raw_output):
        envelope = dict(raw_output)
        envelope.setdefault("started_at", started_at)
        envelope.setdefault("finished_at", finished_at)
        envelope.setdefault(
            "duration_ms",
            int((finished_at - started_at) * 1000),
        )
        merged_metrics = _merge_metrics(
            envelope.get("metrics"),
            reported_metrics,
        )
        if merged_metrics:
            envelope["metrics"] = merged_metrics
        return envelope

    user_metrics = {}
    file_manifest = None

    if isinstance(raw_output, dict) and raw_output.get(TASK_RESULT_ENVELOPE):
        result_inner = raw_output.get("result")
        file_manifest = raw_output.get("file_manifest")
    else:
        result_inner = raw_output

    if isinstance(result_inner, dict) and USER_METRICS_RETURN_KEY in result_inner:
        user_metrics = result_inner.pop(USER_METRICS_RETURN_KEY) or {}

    merged_metrics = _merge_metrics(reported_metrics, user_metrics)

    envelope = {
        TASK_RESULT_ENVELOPE: True,
        "result": result_inner,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": int((finished_at - started_at) * 1000),
    }
    if file_manifest is not None:
        envelope["file_manifest"] = file_manifest
    if merged_metrics:
        envelope["metrics"] = merged_metrics
    return envelope


def _ensure_result_can_cross_worker_boundary(result):
    try:
        cloudpickle.dumps(result)
    except Exception as exc:
        raise TypeError(
            "Task result cannot be serialized for transport from worker to scheduler. "
            "Return JSON-safe values, numpy arrays, bytes, pathlib paths, or objects "
            "that cloudpickle can serialize; write large model/binary outputs to files "
            "so Maze can return artifact references."
        ) from exc
    return result


def _maybe_invocation_error_output(output):
    if not isinstance(output, dict):
        return output
    if not output.get("__maze_invocation_task__"):
        return output
    cleaned_output = dict(output)
    cleaned_output.pop("__maze_invocation_task__", None)

    action = cleaned_output.get("action")
    parse_error = cleaned_output.get("parse_error")
    finish_reason = cleaned_output.get("finish_reason") or cleaned_output.get("stop_reason")

    if str(finish_reason or "").lower() == "length":
        return _invocation_error_result(
            "max_tokens_insufficient",
            "LLM response stopped because max_tokens was insufficient.",
            details={key: cleaned_output.get(key) for key in (
                "max_tokens", "max_tokens_limit", "available_tokens",
            )},
        )

    if parse_error and isinstance(action, dict) and "error" in action:
        return _invocation_error_result(
            "json_parse_failed", "Model output did not contain valid JSON."
        )

    if isinstance(action, dict) and "error" in action:
        message = str(action.get("error") or "")
        reason = _invocation_reason(message)
        if reason in INVOCATION_ERROR_REASONS:
            return _invocation_error_result(
                reason,
                "Model output did not satisfy the invocation contract.",
            )

    return cleaned_output


def _invocation_reason(message: str) -> str:
    text = str(message or "").lower()
    if "max_tokens" in text or "finish_reason" in text or ("maximum" in text and "token" in text):
        return "max_tokens_insufficient"
    if "json" in text or "expecting value" in text or "malformed" in text:
        return "json_parse_failed"
    if "schema" in text or "validation" in text or "required field" in text:
        return "schema_mismatch"
    if "missing" in text and ("arg" in text or "tool" in text):
        return "tool_invocation_args_missing"
    return "invocation_error"


def run_code_task(
    code_str: str = None,
    code_ser: str = None,
    task_input_data: dict = None,
    file_context: dict | None = None,
):
    try:
        if code_ser is not None:
            func = cloudpickle.loads(base64.b64decode(code_ser))
            return _ensure_result_can_cross_worker_boundary(
                _maybe_invocation_error_output(run_task_with_file_context(func, task_input_data, file_context))
            )
        if code_str is not None:
            runner = Runner(code_str, task_input_data)
            return _ensure_result_can_cross_worker_boundary(
                _maybe_invocation_error_output(run_task_with_file_context(lambda data: runner.run(data), task_input_data, file_context))
            )
        raise ValueError("Missing code_str or code_ser")
    except InvocationError as exc:
        # The call boundary has already decided whether another request was safe.
        return task_error_result(
            make_error_envelope("invocation_error", str(exc), retryable=False, origin="invocation")
            | {"invocation_reason": exc.reason}
        )
    except ArtifactError as exc:
        return task_error_result(
            exception_to_error_envelope(
                "artifact_error",
                exc,
                origin="artifact",
            )
        )
    except TypeError as exc:
        if "Task result cannot be serialized" not in str(exc):
            return task_error_result(
                exception_to_error_envelope(
                    "user_code",
                    exc,
                    origin="runner",
                )
            )
        return task_error_result(
            exception_to_error_envelope(
                "serialization_error",
                exc,
                origin="runner",
            )
        )
    except Exception as exc:
        return task_error_result(
            exception_to_error_envelope(
                "resource_insufficient" if looks_like_oom(exc) else "user_code",
                exc,
                origin="runner",
            )
        )


def execute_code_task_in_worker(
    code_str: str = None,
    code_ser: str = None,
    task_input_data: dict = None,
    cuda_visible_devices: str | None = None,
    file_context: dict | None = None,
    model_route: dict | None = None,
    model_resource_observer: dict | None = None,
    invocation_policy: dict | None = None,
):
    _apply_model_route_env(model_route)
    _apply_cuda_visible_devices(cuda_visible_devices)

    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_initialized():
        torch.cuda.reset_peak_memory_stats()

    started_at = time.time()
    with (
        ProcessResourceSampler() as resource_sampler,
        RemoteModelObservation(model_resource_observer) as model_observation,
        _metrics_scope() as collector,
        invocation_scope(invocation_policy) as invocations,
    ):
        output = run_code_task(
            code_str=code_str,
            code_ser=code_ser,
            task_input_data=task_input_data,
            file_context=file_context,
        )
        reported = _drain(collector)
    observed_gpu_metrics = _loaded_torch_cuda_metrics()
    finished_at = time.time()
    envelope = _wrap_with_envelope(output, started_at, finished_at, reported)
    if invocations.events:
        envelope["invocations"] = invocations.events
    envelope.setdefault("metrics", {}).update(resource_sampler.metrics)
    if model_observation.metrics:
        envelope["metrics"]["model_instance"] = model_observation.metrics
    if observed_gpu_metrics:
        metrics = envelope.setdefault("metrics", {})
        for key, value in observed_gpu_metrics.items():
            metrics.setdefault(key, value)
        if is_task_error_result(envelope):
            failure = envelope["error"].get("memory_failure")
            if failure and failure.get("scope") == "task":
                failure["peak_bytes"] = max(
                    observed_gpu_metrics["gpu_memory_peak_allocated_bytes"],
                    observed_gpu_metrics["gpu_memory_peak_reserved_bytes"],
                )
    from maze.core.scheduler.recovery import process_start_ticks

    envelope["metrics"].pop("resource_usage", None)
    envelope["metrics"]["resource_usage"] = resource_usage(
        envelope["metrics"], finished_at - started_at
    )
    envelope["worker_identity"] = {
        "pid": os.getpid(),
        "start_ticks": process_start_ticks(os.getpid()),
        "node_id": (
            ray.get_runtime_context().get_node_id() if ray.is_initialized() else None
        ),
    }
    return envelope


@ray.remote(max_retries=0)
def remote_task_runner(
    code_str: str = None,
    code_ser: str = None,
    task_input_data: dict = None,
    cuda_visible_devices: str | None = None,
    file_context: dict | None = None,
    model_route: dict | None = None,
    model_resource_observer: dict | None = None,
    invocation_policy: dict | None = None,
):
    return execute_code_task_in_worker(
        code_str=code_str,
        code_ser=code_ser,
        task_input_data=task_input_data,
        cuda_visible_devices=cuda_visible_devices,
        file_context=file_context,
        model_route=model_route,
        model_resource_observer=model_resource_observer,
        invocation_policy=invocation_policy,
    )


@ray.remote(max_retries=0, max_calls=1)
def remote_gpu_task_runner(
    code_str: str = None,
    code_ser: str = None,
    task_input_data: dict = None,
    cuda_visible_devices: str | None = None,
    file_context: dict | None = None,
    model_route: dict | None = None,
    model_resource_observer: dict | None = None,
    invocation_policy: dict | None = None,
):
    return execute_code_task_in_worker(
        code_str=code_str,
        code_ser=code_ser,
        task_input_data=task_input_data,
        cuda_visible_devices=cuda_visible_devices,
        file_context=file_context,
        model_route=model_route,
        model_resource_observer=model_resource_observer,
        invocation_policy=invocation_policy,
    )


class Runner():
    def __init__(self, code_str, task_input_data):
        self.code_str = code_str
        self.task_input_data = task_input_data

    def _extract_imports(self):
        tree = ast.parse(self.code_str)
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imports.append(node)
        return imports

    def _extract_function(self):
        func = None
        tree = ast.parse(self.code_str)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                func = node
                break
        return func

    def run(self, task_input_data=None):
        func_node = self._extract_function()
        import_nodes = self._extract_imports()
        namespace = {}

        for imp in import_nodes:
            module = ast.Module(body=[imp], type_ignores=[])
            code = compile(module, '<string>', 'exec')
            exec(code, namespace)

        module = ast.Module(body=[func_node], type_ignores=[])
        code = compile(module, '<string>', 'exec')
        exec(code, namespace)

        func_name = func_node.name
        if func_name in namespace:
            result = namespace[func_name](**(task_input_data if task_input_data is not None else (self.task_input_data or {})))
            if not isinstance(result, dict):
                raise TypeError(
                    f"Task {func_name} must return a dict. "
                    f"Got {type(result).__name__} instead."
                )
            return result
        else:
            raise NameError(f"Function {func_name} not found in namespace")
