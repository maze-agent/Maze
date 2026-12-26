from __future__ import annotations

import hashlib
import json
import math
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from statistics import median
from typing import Any, Dict, Tuple

from maze.core.resource_policy import ResourceContext, context_for_task
from maze.core.scheduler.strategy import DEFAULT_PREDICTED_DURATION_SECONDS


PREDICTION_SOURCE_DEFAULT = "task_kind_default"
PREDICTION_SOURCE_TASK_KIND_EMA = "task_kind_ema"
PREDICTION_SOURCE_HISTORY = "task_history"
MAX_GROUPS = 1024
HISTORY_PER_GROUP = 64
NEIGHBORS = 5
MAX_BUCKET_DISTANCE = 2


def _normalize_task_kind(task_kind: Any) -> str:
    value = str(task_kind or "cpu").strip().lower()
    return value if value in DEFAULT_PREDICTED_DURATION_SECONDS else "cpu"


def _history_key(context: ResourceContext, name: str, inputs) -> str:
    # The resource identity is a code digest for tasks and a checkpoint digest
    # for managed models. Separate model endpoints and operations in both cases.
    service = {}
    for param in inputs:
        key = param.get("key") or param.get("name")
        value = param.get("value")
        if key in ("model", "base_url") and param.get("input_schema") == "from_user" and isinstance(value, str):
            service[key] = value.rstrip("/")
    identity = (context.scope, context.identity, context.backend, context.dtype, name,
                service.get("model"), service.get("base_url"))
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _task_history_key(task: Any):
    inputs = getattr(task, "task_input", None) or {}
    raw = getattr(task, "resource_context", None)
    if raw:
        context = ResourceContext.from_dict(raw)
    else:
        code_str = getattr(task, "code_str", None)
        code_ser = getattr(task, "code_ser", None)
        anchor = getattr(task, "model_anchor", None)
        if not (code_str or code_ser or anchor):
            return None, ()
        context = context_for_task(
            code_str=code_str, code_ser=code_ser, task_input=inputs, model_anchor=anchor
        )
    key = _history_key(context, getattr(task, "task_name", ""), inputs.get("input_params", {}).values())
    return key, context.features


def _nearest(history, features):
    # ResourceContext already groups sizes into powers of two. Match only
    # comparable dimensions, preferring the newest observations at equal distance.
    samples = []
    best = MAX_BUCKET_DISTANCE
    for previous, duration in reversed(history):
        if len(previous) != len(features):
            continue
        distance = 0
        for (key, value), (other_key, other) in zip(features, previous):
            if key != other_key:
                break
            distance += abs(value.bit_length() - other.bit_length())
        else:
            if distance < best:
                best = distance
                samples.clear()
            if distance == best and len(samples) < NEIGHBORS:
                samples.append(duration)
                if best == 0 and len(samples) == NEIGHBORS:
                    break
    return samples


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
    features: tuple[tuple[str, int], ...] = ()


class RuntimeEstimator:
    def __init__(
        self,
        *,
        defaults: Dict[str, float] | None = None,
        alpha: float = 0.2,
    ):
        self.defaults = dict(defaults or DEFAULT_PREDICTED_DURATION_SECONDS)
        self.alpha = float(alpha)
        self.kind_profiles: Dict[str, EMAProfile] = {}
        self.history: OrderedDict[Tuple[str, str], deque] = OrderedDict()

    def predict(self, task: Any) -> RuntimePrediction:
        task_kind = _normalize_task_kind(getattr(task, "task_kind", None))
        code_hash, features = _task_history_key(task)
        if code_hash is not None:
            samples = _nearest(self.history.get((task_kind, code_hash), ()), features)
            if samples:
                return RuntimePrediction(
                    predicted_duration=median(samples),
                    prediction_source=PREDICTION_SOURCE_HISTORY,
                    confidence=len(samples) / NEIGHBORS,
                    sample_count=len(samples),
                    task_kind=task_kind,
                    code_hash=code_hash,
                )

        kind_profile = self.kind_profiles.get(task_kind)
        if kind_profile is not None and kind_profile.sample_count > 0:
            return RuntimePrediction(
                predicted_duration=kind_profile.ema_duration,
                prediction_source=PREDICTION_SOURCE_TASK_KIND_EMA,
                confidence=kind_profile.confidence,
                sample_count=kind_profile.sample_count,
                task_kind=task_kind,
                code_hash=code_hash,
            )

        return RuntimePrediction(
            predicted_duration=float(self.defaults.get(task_kind, self.defaults["cpu"])),
            prediction_source=PREDICTION_SOURCE_DEFAULT,
            confidence=0.0,
            sample_count=0,
            task_kind=task_kind,
            code_hash=code_hash,
        )

    def observe(self, observation: RuntimeObservation) -> None:
        if not observation.success:
            return
        duration_seconds = float(observation.duration_seconds)
        if not math.isfinite(duration_seconds) or duration_seconds <= 0:
            return

        task_kind = _normalize_task_kind(observation.task_kind)
        kind_profile = self.kind_profiles.setdefault(task_kind, EMAProfile())
        kind_profile.update(duration_seconds, self.alpha)

        if observation.code_hash:
            key = (task_kind, observation.code_hash)
            if key not in self.history:
                if len(self.history) >= MAX_GROUPS:
                    self.history.popitem(last=False)
                self.history[key] = deque(maxlen=HISTORY_PER_GROUP)
            self.history.move_to_end(key)
            self.history[key].append((observation.features, duration_seconds))

    def observe_task(self, task: Any, duration_seconds: float, *, success: bool = True) -> None:
        if not success:
            return
        code_hash, features = _task_history_key(task)
        self.observe(RuntimeObservation(
            task_kind=_normalize_task_kind(getattr(task, "task_kind", None)),
            code_hash=code_hash,
            duration_seconds=duration_seconds,
            success=True,
            features=features,
        ))

    def restore(self, snapshots) -> None:
        """Reuse recent static run records already read at startup, oldest first."""
        for run in reversed(snapshots[:MAX_GROUPS]):
            for task in (run.get("task_nodes") or {}).values():
                if task.get("status") != "succeeded":
                    continue
                raw = (task.get("schedule_decision") or {}).get("resource_context")
                if not raw:
                    continue
                try:
                    context = ResourceContext.from_dict(raw)
                    key = _history_key(context, task.get("task_name", ""), task.get("inputs") or ())
                    ms = task.get("duration_ms")
                    duration = float(ms) / 1000 if ms is not None else float(task["duration_seconds"])
                except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                    continue  # Incomplete or older snapshots must not prevent startup.
                self.observe(RuntimeObservation(
                    task.get("task_kind"), key, duration, True, context.features
                ))
