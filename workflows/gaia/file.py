"""GAIA document workflow implemented with Maze's public API."""

from __future__ import annotations

from io import BytesIO

from maze import MaClient, task, workflow

from workflows.gaia._common import (
    gaia_deepseek_prompt,
    gaia_fusion_prompt,
    gaia_question_prompt,
    read_input_file,
)


def _decode_text(content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("latin-1")


def _process_document_file(supplementary_path: str) -> dict[str, object]:
    file_info = read_input_file(
        supplementary_path,
        allowed_extensions=frozenset({".txt", ".md", ".pdf"}),
        kind="supplementary",
    )
    content = bytes(file_info["content"])
    extension = str(file_info["file_extension"])

    if extension in {".txt", ".md"}:
        processed_content = _decode_text(content)
    elif extension == ".pdf":
        from PyPDF2 import PdfReader

        pages = []
        for index, page in enumerate(PdfReader(BytesIO(content)).pages, start=1):
            page_text = page.extract_text() or ""
            if page_text.strip():
                pages.append(f"--- Page {index} ---\n{page_text}")
        processed_content = "\n\n".join(pages)
        if not processed_content:
            raise ValueError(
                f"PDF contains no extractable text: {file_info['file_name']}"
            )

    return {"processed_content": processed_content}


@task(
    max_retries=1,
    retry_on=["node_lost", "resource_unavailable", "artifact_error"],
)
def task1_file_process(
    dag_id: str,
    question: str,
    supplementary_path: str,
) -> dict[str, object]:
    if not question:
        raise ValueError(f"task {dag_id} missing Question")
    file_info = _process_document_file(supplementary_path)
    return {"processed_content": file_info["processed_content"]}


@task(max_retries=0)
def task2_llm_process_qwen(
    processed_content: str,
    question: str,
    base_url: str,
    model: str,
    api_key: str,
    temperature: float,
    max_tokens: int,
) -> dict[str, object]:
    from workflows._inference import chat

    prompt = gaia_question_prompt(
        question,
        "Extracted text from file",
        processed_content,
    )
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
    processed_content: str,
    question: str,
    base_url: str,
    model: str,
    api_key: str,
    temperature: float,
    max_tokens: int,
) -> dict[str, object]:
    from workflows._inference import chat

    prompt = gaia_deepseek_prompt(
        question,
        "Extracted text from file",
        processed_content,
    )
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
def gaia_file(
    dag_id: str,
    question: str,
    supplementary_path: str,
    qwen_base_url: str,
    qwen_model: str,
    qwen_api_key: str,
    deepseek_base_url: str,
    deepseek_model: str,
    deepseek_api_key: str,
    temperature: float = 0.0,
    max_tokens: int = 4096,
):
    prepared = task1_file_process(
        dag_id=dag_id,
        question=question,
        supplementary_path=supplementary_path,
    )
    qwen = task2_llm_process_qwen(
        processed_content=prepared.processed_content,
        question=question,
        base_url=qwen_base_url,
        model=qwen_model,
        api_key=qwen_api_key,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    deepseek = task3_llm_process_deepseek(
        processed_content=prepared.processed_content,
        question=question,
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


def create_template(
    *,
    server_url: str,
    qwen_base_url: str,
    qwen_model: str,
    qwen_api_key: str,
    deepseek_base_url: str,
    deepseek_model: str,
    deepseek_api_key: str,
):
    client = MaClient(server_url)
    return client.create_workflow_from(
        gaia_file,
        inputs={
            "qwen_base_url": qwen_base_url,
            "qwen_model": qwen_model,
            "qwen_api_key": qwen_api_key,
            "deepseek_base_url": deepseek_base_url,
            "deepseek_model": deepseek_model,
            "deepseek_api_key": deepseek_api_key,
        },
    )


def submit(
    *,
    server_url: str,
    workspace_dir: str,
    dag_id: str,
    question: str,
    supplementary_path: str,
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
    """Submit one artifact-backed GAIA file Run to a Maze server."""

    maze_workflow = create_template(
        server_url=server_url,
        qwen_base_url=qwen_base_url,
        qwen_model=qwen_model,
        qwen_api_key=qwen_api_key,
        deepseek_base_url=deepseek_base_url,
        deepseek_model=deepseek_model,
        deepseek_api_key=deepseek_api_key,
    )
    run_id = maze_workflow.run(
        workspace_dir=workspace_dir,
        artifact_mode=True,
        timeout_seconds=timeout_seconds,
        inputs={
            "dag_id": dag_id,
            "question": question,
            "supplementary_path": supplementary_path,
            "temperature": temperature,
            "max_tokens": max_tokens,
        },
    )
    return maze_workflow, run_id


__all__ = [
    "create_template",
    "gaia_file",
    "submit",
    "task1_file_process",
    "task2_llm_process_qwen",
    "task3_llm_process_deepseek",
    "task4_llm_fuse_answer",
]
