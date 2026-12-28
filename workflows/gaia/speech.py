"""GAIA speech workflow implemented with Maze's public API."""

from __future__ import annotations

from base64 import b64decode, b64encode

from maze import MaClient, task, workflow

from workflows.gaia._common import read_input_file
from workflows.gaia.file import (
    task2_llm_process_qwen,
    task3_llm_process_deepseek,
    task4_llm_fuse_answer,
)


AUDIO_EXTENSIONS = frozenset({".flac", ".m4a", ".mp3", ".ogg", ".wav", ".webm"})


@task(
    max_retries=1,
    retry_on=["node_lost", "resource_unavailable", "artifact_error"],
)
def task1_audio_process(
    dag_id: str,
    question: str,
    supplementary_path: str,
) -> dict[str, object]:
    if not question:
        raise ValueError(f"task {dag_id} missing Question")
    file_info = read_input_file(
        supplementary_path,
        allowed_extensions=AUDIO_EXTENSIONS,
        kind="audio",
    )
    return {
        "audio_base64": b64encode(bytes(file_info["content"])).decode("ascii"),
        "file_name": file_info["file_name"],
    }


@task(max_retries=0)
def task2_transcribe_audio(
    audio_base64: str,
    file_name: str,
    base_url: str,
    model: str,
    api_key: str,
) -> dict[str, object]:
    from workflows._inference import transcribe

    transcript = transcribe(
        b64decode(audio_base64, validate=True),
        file_name=file_name,
        base_url=base_url,
        model=model,
        api_key=api_key,
    )
    return {"processed_content": transcript}


@workflow
def gaia_speech(
    dag_id: str,
    question: str,
    supplementary_path: str,
    transcription_base_url: str,
    transcription_model: str,
    transcription_api_key: str,
    qwen_base_url: str,
    qwen_model: str,
    qwen_api_key: str,
    deepseek_base_url: str,
    deepseek_model: str,
    deepseek_api_key: str,
    temperature: float = 0.0,
    max_tokens: int = 4096,
):
    prepared = task1_audio_process(
        dag_id=dag_id,
        question=question,
        supplementary_path=supplementary_path,
    )
    transcribed = task2_transcribe_audio(
        audio_base64=prepared.audio_base64,
        file_name=prepared.file_name,
        base_url=transcription_base_url,
        model=transcription_model,
        api_key=transcription_api_key,
    )
    qwen = task2_llm_process_qwen(
        processed_content=transcribed.processed_content,
        question=question,
        base_url=qwen_base_url,
        model=qwen_model,
        api_key=qwen_api_key,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    deepseek = task3_llm_process_deepseek(
        processed_content=transcribed.processed_content,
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
    transcription_base_url: str,
    transcription_model: str,
    transcription_api_key: str,
    qwen_base_url: str,
    qwen_model: str,
    qwen_api_key: str,
    deepseek_base_url: str,
    deepseek_model: str,
    deepseek_api_key: str,
):
    client = MaClient(server_url)
    return client.create_workflow_from(
        gaia_speech,
        inputs={
            "transcription_base_url": transcription_base_url,
            "transcription_model": transcription_model,
            "transcription_api_key": transcription_api_key,
            "qwen_base_url": qwen_base_url,
            "qwen_model": qwen_model,
            "qwen_api_key": qwen_api_key,
            "deepseek_base_url": deepseek_base_url,
            "deepseek_model": deepseek_model,
            "deepseek_api_key": deepseek_api_key,
        },
    )


__all__ = [
    "create_template",
    "gaia_speech",
    "task1_audio_process",
    "task2_transcribe_audio",
]
