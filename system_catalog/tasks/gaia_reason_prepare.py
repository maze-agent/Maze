"""Prepare one public question for the GAIA reasoning demo."""

from __future__ import annotations

from maze import task


@task(task_kind="cpu", resources={"cpu_num": 1, "gpu_mem": 0, "io_num": 0})
def gaia_prepare_question(dag_id: str, question: str) -> dict[str, object]:
    normalized_question = str(question).strip()
    if not normalized_question:
        raise ValueError(f"task {dag_id} missing Question")
    return {
        "dag_id": str(dag_id).strip() or "gaia-ui-demo",
        "question": normalized_question,
    }
