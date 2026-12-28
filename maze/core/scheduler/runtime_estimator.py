from __future__ import annotations

import hashlib
import json
import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, Tuple

from maze.core.invocation import retried_invocation
from maze.core.resource_policy import ResourceContext, context_for_task
from maze.core.scheduler.strategy import DEFAULT_PREDICTED_DURATION_SECONDS


PREDICTION_SOURCE_DEFAULT = "task_kind_default"
PREDICTION_SOURCE_TASK_KIND_EMA = "task_kind_ema"
PREDICTION_SOURCE_EMA = "task_ema"
MAX_GROUPS = 1024


def _normalize_task_kind(task_kind: Any) -> str:
    value = str(task_kind or "cpu").strip().lower()
    return value if value in DEFAULT_PREDICTED_DURATION_SECONDS else "cpu"


def _history_key(context: ResourceContext, name: str, inputs) -> str:
    # The resource identity is a code digest for tasks and a checkpoint digest
    # for managed models. Separate model endpoints and operations in both cases.
    service = {}
    for param in inputs:
        key = param.get("key") or param.get("name")
        if key in ("model", "base_url") and param.get("input_schema") == "from_user":
            value = param.get("value")
            if isinstance(value, str):
                service[key] = value.rstrip("/")
    identity = (context.scope, context.identity, context.backend, context.dtype, name,
                service.get("model"), service.get("base_url"))
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _context(raw: dict) -> ResourceContext:
    return ResourceContext(
        str(raw["scope"]), str(raw["identity"]),
        str(raw.get("backend") or ""), str(raw.get("dtype") or ""),
    )


def _task_history_key(task: Any) -> str | None:
    inputs = getattr(task, "task_input", None) or {}
    raw = getattr(task, "resource_context", None)
    if raw:
        context = _context(raw)
    else:
        code_str = getattr(task, "code_str", None)
        code_ser = getattr(task, "code_ser", None)
        anchor = getattr(task, "model_anchor", None)
        if not (code_str or code_ser or anchor):
            return None
        context = context_for_task(code_str=code_str, code_ser=code_ser, model_anchor=anchor)
    return _history_key(context, getattr(task, "task_name", ""), inputs.get("input_params", {}).values())


@dataclass
class EMAProfile:
    ema_duration: float = 0.0
    sample_count: int = 0
    last_observed_at: float = 0.0

    def update(self, duration_seconds: float, alpha: float, now: float | None = None) -> None:
        if self.sample_count == 0:
            self.ema_duration = duration_seconds
        else:
            self.ema_duration = alpha * duration_seconds + (1.0 - alpha) * self.ema_duration
        self.sample_count += 1
        self.last_observed_at = now or time.time()

    @property
    def confidence(self) -> float:
        return min(1.0, self.sample_count / 10.0)


@dataclass(frozen=True)
class RuntimePrediction:
    predicted_duration: float
    prediction_source: str
    confidence: float
    sample_count: int
    task_kind: str
    code_hash: str | None = None


@dataclass(frozen=True)
class RuntimeObservation:
    task_kind: str
    code_hash: str | None
    duration_seconds: float
    success: bool


class RuntimeEstimator:
    def __init__(
        self,
        *,
        defaults: Dict[str, float] | None = None,
        alpha: float = 0.2,
    ):
        if not 0 < alpha <= 1:
            raise ValueError("alpha must be in (0, 1]")
        self.defaults = dict(defaults or DEFAULT_PREDICTED_DURATION_SECONDS)
        self.alpha = float(alpha)
        self.kind_profiles: Dict[str, EMAProfile] = {}
        self.task_profiles: OrderedDict[Tuple[str, str], EMAProfile] = OrderedDict()

    def predict(self, task: Any) -> RuntimePrediction:
        return self.estimate(getattr(task, "task_kind", None), _task_history_key(task))

    def estimate(self, task_kind: str | None, code_hash: str | None) -> RuntimePrediction:
        kind = _normalize_task_kind(task_kind)
        key = (kind, code_hash)
        profile = self.task_profiles.get(key)
        if profile is not None:
            return RuntimePrediction(
                profile.ema_duration, PREDICTION_SOURCE_EMA, profile.confidence,
                profile.sample_count, kind, code_hash,
            )
        profile = self.kind_profiles.get(kind)
        if profile is not None:
            return RuntimePrediction(
                profile.ema_duration, PREDICTION_SOURCE_TASK_KIND_EMA, profile.confidence,
                profile.sample_count, kind, code_hash,
            )
        return RuntimePrediction(
            float(self.defaults.get(kind, self.defaults["cpu"])),
            PREDICTION_SOURCE_DEFAULT, 0.0, 0, kind, code_hash,
        )

    def observe(self, observation: RuntimeObservation) -> None:
        if not observation.success:
            return
        duration = float(observation.duration_seconds)
        if not math.isfinite(duration) or duration <= 0:
            return
        kind = _normalize_task_kind(observation.task_kind)
        self.kind_profiles.setdefault(kind, EMAProfile()).update(duration, self.alpha)
        if not observation.code_hash:
            return
        key = (kind, observation.code_hash)
        self.task_profiles.setdefault(key, EMAProfile()).update(duration, self.alpha)
        self.task_profiles.move_to_end(key)
        if len(self.task_profiles) > MAX_GROUPS:
            self.task_profiles.popitem(last=False)

    def observe_task(self, task: Any, duration_seconds: float, *, success: bool = True) -> None:
        if not success or not math.isfinite(duration_seconds) or duration_seconds <= 0:
            return
        self.observe(RuntimeObservation(
            _normalize_task_kind(getattr(task, "task_kind", None)),
            _task_history_key(task), duration_seconds, True,
        ))

    def restore(self, snapshots) -> None:
        """Rebuild EMAs from successful static tasks in completion order."""
        records = []
        for run in reversed(snapshots[:MAX_GROUPS]):
            tasks = run.get("task_nodes") if isinstance(run, dict) else None
            if not isinstance(tasks, dict):
                continue
            for task in tasks.values():
                if not isinstance(task, dict) or task.get("status") != "succeeded":
                    continue
                if retried_invocation(task.get("fault_tolerance")):
                    continue
                try:
                    raw = task["schedule_decision"]["resource_context"]
                    context = _context(raw)
                    key = _history_key(context, task.get("task_name", ""), task.get("inputs") or ())
                    ms = task.get("duration_ms")
                    duration = float(ms) / 1000 if ms is not None else float(task["duration_seconds"])
                    if ms is not None and duration == 0:
                        seconds = float(task.get("duration_seconds") or 0)
                        if 0 < seconds <= 0.001:
                            duration = seconds
                    if not math.isfinite(duration) or duration <= 0:
                        continue
                    observation = RuntimeObservation(
                        _normalize_task_kind(task.get("task_kind")), key, duration, True
                    )
                except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                    continue  # Incomplete or older snapshots must not prevent startup.
                finished = task.get("finished_time")
                if not isinstance(finished, (int, float)) or not math.isfinite(finished):
                    finished = 0.0
                records.append((finished, observation))
        records.sort(key=lambda item: item[0])
        for _, observation in records:
            self.observe(observation)
