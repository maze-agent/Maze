"""GAIA image workflow implemented with Maze's public API."""

from __future__ import annotations

from base64 import b64encode

from maze import MaClient, task, workflow

from workflows.gaia._common import read_input_file


IMAGE_EXTENSIONS = frozenset({".bmp", ".gif", ".jpeg", ".jpg", ".png", ".webp"})


@task(
    max_retries=1,
    retry_on=["node_lost", "resource_unavailable", "artifact_error"],
)
def task1_image_process(
    dag_id: str,
    question: str,
    supplementary_path: str,
) -> dict[str, object]:
    if not question:
        raise ValueError(f"task {dag_id} missing Question")
    file_info = read_input_file(
        supplementary_path,
        allowed_extensions=IMAGE_EXTENSIONS,
        kind="image",
    )
    return {
        "image_base64": b64encode(bytes(file_info["content"])).decode("ascii"),
        "mime_type": file_info["mime_type"],
    }


@task(max_retries=0)
def task2_vlm_process(
    question: str,
    image_base64: str,
    mime_type: str,
    base_url: str,
    model: str,
    api_key: str,
    temperature: float,
    max_tokens: int,
) -> dict[str, object]:
    from workflows._inference import chat
    from workflows.gaia._common import gaia_question_prompt

    prompt = gaia_question_prompt(question, "", "")
    answer = chat(
        [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime_type};base64,{image_base64}",
                    },
                },
            ],
        }],
        base_url=base_url,
        model=model,
        api_key=api_key,
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return {"vlm_answer": answer}


@task
def task3_output_final_answer(vlm_answer: str) -> dict[str, object]:
    return {"final_answer": vlm_answer}


@workflow
def gaia_vision(
    dag_id: str,
    question: str,
    supplementary_path: str,
    vision_base_url: str,
    vision_model: str,
    vision_api_key: str,
    temperature: float = 0.0,
    max_tokens: int = 4096,
):
    prepared = task1_image_process(
        dag_id=dag_id,
        question=question,
        supplementary_path=supplementary_path,
    )
    answered = task2_vlm_process(
        question=question,
        image_base64=prepared.image_base64,
        mime_type=prepared.mime_type,
        base_url=vision_base_url,
        model=vision_model,
        api_key=vision_api_key,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    output = task3_output_final_answer(vlm_answer=answered.vlm_answer)
    return {"final_answer": output.final_answer}


def create_template(
    *,
    server_url: str,
    vision_base_url: str,
    vision_model: str,
    vision_api_key: str,
):
    client = MaClient(server_url)
    return client.create_workflow_from(
        gaia_vision,
        inputs={
            "vision_base_url": vision_base_url,
            "vision_model": vision_model,
            "vision_api_key": vision_api_key,
        },
    )


__all__ = [
    "create_template",
    "gaia_vision",
    "task1_image_process",
    "task2_vlm_process",
    "task3_output_final_answer",
]
