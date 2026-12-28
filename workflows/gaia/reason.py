"""GAIA reasoning workflow implemented with Maze's public API."""

from __future__ import annotations

from maze import MaClient, task, workflow

from workflows.gaia._common import gaia_deepseek_prompt, gaia_fusion_prompt, gaia_question_prompt


@task
def task1_obtain_content(dag_id: str, question: str) -> dict[str, object]:
    if not question:
        raise ValueError(f"task {dag_id} missing Question")
    return {"question": question}


@task(max_retries=0)
def task2_llm_process_qwen(
    question: str,
    base_url: str,
    model: str,
    api_key: str,
    temperature: float,
    max_tokens: int,
) -> dict[str, object]:
    from workflows._inference import chat

    prompt = gaia_question_prompt(question, "Extracted text from file", question)
    qwen_answer = chat(
        [{"role": "user", "content": prompt}],
        base_url=base_url,
        model=model,
        api_key=api_key,
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return {"qwen_answer": qwen_answer}


@task(max_retries=0)
def task3_llm_process_deepseek(
    question: str,
    base_url: str,
    model: str,
    api_key: str,
    temperature: float,
    max_tokens: int,
) -> dict[str, object]:
    from workflows._inference import chat

    prompt = gaia_deepseek_prompt(question, "Extracted text from file", question)
    deepseek_answer = chat(
        [{"role": "user", "content": prompt}],
        base_url=base_url,
        model=model,
        api_key=api_key,
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return {"deepseek_answer": deepseek_answer}


@task(max_retries=0)
def task4_llm_fuse_answer(
    qwen_answer: str,
    deepseek_answer: str,
    question: str,
    base_url: str,
    model: str,
    api_key: str,
    temperature: float,
    max_tokens: int,
) -> dict[str, object]:
    from workflows._inference import chat

    prompt = gaia_fusion_prompt(question, qwen_answer, deepseek_answer)
    final_answer = chat(
        [{"role": "user", "content": prompt}],
        base_url=base_url,
        model=model,
        api_key=api_key,
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return {"final_answer": final_answer}


@workflow
def gaia_reason(
    dag_id: str,
    question: str,
    qwen_base_url: str,
    qwen_model: str,
    qwen_api_key: str,
    deepseek_base_url: str,
    deepseek_model: str,
    deepseek_api_key: str,
    temperature: float = 0.0,
    max_tokens: int = 4096,
):
    prepared = task1_obtain_content(dag_id=dag_id, question=question)
    qwen = task2_llm_process_qwen(
        question=prepared.question,
        base_url=qwen_base_url,
        model=qwen_model,
        api_key=qwen_api_key,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    deepseek = task3_llm_process_deepseek(
        question=prepared.question,
        base_url=deepseek_base_url,
        model=deepseek_model,
        api_key=deepseek_api_key,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    fused = task4_llm_fuse_answer(
        qwen_answer=qwen.qwen_answer,
        deepseek_answer=deepseek.deepseek_answer,
        question=question,
        base_url=qwen_base_url,
        model=qwen_model,
        api_key=qwen_api_key,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    return {"final_answer": fused.final_answer}


def submit(
    *,
    server_url: str,
    dag_id: str,
    question: str,
    qwen_base_url: str,
    qwen_model: str,
    qwen_api_key: str,
    deepseek_base_url: str,
    deepseek_model: str,
    deepseek_api_key: str,
    temperature: float = 0.0,
    max_tokens: int = 4096,
    timeout_seconds: float | None = None,
) -> tuple[object, str]:
    """Submit this workflow to a running Maze server using real model endpoints.

    Pass API keys as ``env:VARIABLE_NAME`` to keep secrets out of run snapshots.
    """

    client = MaClient(server_url)
    maze_workflow = client.create_workflow_from(
        gaia_reason,
        inputs={
            "dag_id": dag_id,
            "question": question,
            "qwen_base_url": qwen_base_url,
            "qwen_model": qwen_model,
            "qwen_api_key": qwen_api_key,
            "deepseek_base_url": deepseek_base_url,
            "deepseek_model": deepseek_model,
            "deepseek_api_key": deepseek_api_key,
            "temperature": temperature,
            "max_tokens": max_tokens,
        },
    )
    return maze_workflow, maze_workflow.run(timeout_seconds=timeout_seconds)


__all__ = [
    "gaia_reason",
    "submit",
    "task1_obtain_content",
    "task2_llm_process_qwen",
    "task3_llm_process_deepseek",
    "task4_llm_fuse_answer",
]
