import time
from typing import Any,Dict
from maze.utils.resource_infer import infer_task_signals
from maze.core.workflow.resources import (
    DEFAULT_TASK_KIND,
    automatic_fields,
    bind_task_resources,
    normalize_resources,
)

class CodeTask():
    def __init__(self,workflow_id:str,task_id:str,task_name:str):
        self.task_type = "code"
        self.workflow_id = workflow_id
        self.task_id = task_id
        self.task_name=task_name
        self.task_kind = DEFAULT_TASK_KIND

        self.resources = None
        self.declared_resources = None
        self.effective_resources = None
        self.resource_decision = None
        self.resource_context = None
        self.result_summary = None
        self.auto_resources = ()
        self.resource_signals = {}
        self.task_input = None
        self.task_output = None
        self.code_str = None
        self.code_ser = None
        self.file_context = None
        self.model_anchor = None
        self.max_retries = None
        self.retry_backoff_seconds = 0
        self.retry_on = None
        self.timeout_seconds = None

        self.completed = False

        self.created_time = time.time()
        self.start_time = None
        self.finish_time = None

    def mark_started(self):
        self.start_time = time.time()

    def save_task(
        self,
        task_input:Dict,
        task_output:Dict,
        code_str:str,
        code_ser:str,
        resources:Dict,
        task_kind:str|None=None,
        file_context:Dict|None=None,
        model_anchor:Dict|None=None,
        max_retries:int|None=None,
        retry_backoff_seconds:float=0,
        retry_on:list[str]|None=None,
        timeout_seconds:float|None=None,
        auto_resources=None,
    ):
        '''save task info'''

        self.task_input=task_input
        self.task_output=task_output
        self.code_str=code_str
        self.resource_signals = infer_task_signals(code_str or '')
        self.code_ser=code_ser
        self.declared_resources = normalize_resources(resources)
        self.auto_resources = automatic_fields(task_kind, resources, auto_resources)
        if "gpu_mem" in self.auto_resources and not model_anchor:
            # SDK estimates are provisional. Keep the user declaration distinct.
            self.declared_resources["gpu_mem"] = 0
        self.task_kind = task_kind
        self.model_anchor=model_anchor
        self.bind_resources()
        self.file_context=file_context
        self.max_retries=max_retries
        self.retry_backoff_seconds=retry_backoff_seconds or 0
        self.retry_on=retry_on
        self.timeout_seconds=timeout_seconds

    def is_inference(self) -> bool:
        anchor = self.model_anchor or {}
        if anchor.get("local_model") or anchor.get("model"):
            return True
        params = (self.task_input or {}).get("input_params") or {}
        # The caller of a remote model can retain a CPU lease.
        if {"model", "base_url"} <= {param.get("key") for param in params.values()}:
            return True
        return bool(self.resource_signals.get("generation"))

    def bind_resources(self, tasks=None):
        inputs = {}
        for param in (self.task_input or {}).get("input_params", {}).values():
            name = param.get("key")
            if name not in self.resource_signals["parameters"]:
                continue
            if param.get("input_schema") == "from_user" and param.get("has_value", True):
                inputs[name] = param.get("value")
            elif param.get("input_schema") in ("from_run", "from_task"):
                # An unresolved reference must not fall back to a function default.
                inputs[name] = None
                if tasks and param["input_schema"] == "from_task":
                    parent, _, port = str(param.get("value")).partition(".output.")
                    result = getattr(tasks.get(parent), "result_summary", None)
                    value = result.get(port) if isinstance(result, dict) else None
                    if isinstance(value, (str, int, float, bool)):
                        inputs[name] = value
        self.task_kind, self.resources, self.resource_signals = bind_task_resources(
            self.code_str, inputs, self.task_kind, self.declared_resources,
            self.auto_resources, self.model_anchor,
        )

    def to_json(self) -> Dict[str, Any]:
        return {
            "task_type": self.task_type,
            "workflow_id": self.workflow_id,
            "task_id": self.task_id,
            "task_name": self.task_name,
            "task_kind": self.task_kind,
            "task_input": self.task_input,
            "task_output": self.task_output,
            "resources": self.resources,
            "declared_resources": self.declared_resources,
            "code_str": self.code_str,
            "code_ser": self.code_ser,
            "file_context": self.file_context,
            "model_anchor": self.model_anchor,
            "max_retries": self.max_retries,
            "retry_backoff_seconds": self.retry_backoff_seconds,
            "retry_on": self.retry_on,
            "timeout_seconds": self.timeout_seconds,
        }
