"""Generate one routed-model answer for the GAIA reasoning demo."""

from __future__ import annotations

import os

from maze import task
from workflows.gaia._common import gaia_question_prompt


GPU_RESOURCES = {"cpu_num": 1, "gpu_mem": 8192, "io_num": 0}


def _model_route() -> tuple[str, str]:
    base_url = os.environ.get("MAZE_MODEL_ENDPOINT", "").strip()
    model = os.environ.get("MAZE_MODEL_NAME", "").strip()
    if not base_url or not model:
        raise RuntimeError("GAIA model task requires a Scheduler model route")
    return base_url, model


@task(task_kind="gpu", resources=GPU_RESOURCES, max_retries=0)
def gaia_model_answer(
    question: str,
    context_label: str,
    context: str,
    style: str,
    temperature: float,
    max_tokens: int,
) -> dict[str, object]:
    from workflows._inference import chat

    base_url, model = _model_route()
    normalized_style = str(style).strip().lower()
    if normalized_style == "reasoned":
        prompt = gaia_question_prompt(question, context_label, context)
    elif normalized_style == "concise":
        prompt = (
            f"{gaia_question_prompt(question, context_label, context)}\n"
            "Solve the question independently and keep the reasoning concise."
        )
    else:
        raise ValueError("style must be reasoned or concise")

    answer = chat(
        [{"role": "user", "content": prompt}],
        base_url=base_url,
        model=model,
        api_key="",
        temperature=float(temperature),
        max_tokens=int(max_tokens),
        chat_template_kwargs={"enable_thinking": False},
    )
    return {"answer": answer}
