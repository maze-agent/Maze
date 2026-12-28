"""Small OpenAI-compatible inference client used by example workflows."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.request import urlopen

import requests
from maze.inference import _raise_model_error, _resolve_api_key, chat as _chat


def chat(messages, **kwargs) -> str:
    """Use the same call recovery policy as the public Maze chat client."""
    return _chat(messages, _open=urlopen, **kwargs)


def transcribe(
    content: bytes,
    *,
    file_name: str,
    base_url: str,
    model: str,
    api_key: str,
    timeout: float = 120.0,
) -> str:
    """Call an OpenAI-compatible ``audio/transcriptions`` endpoint."""

    if not content:
        raise ValueError("audio file is empty")
    if not base_url.strip():
        raise ValueError("base_url is required")
    if not model.strip():
        raise ValueError("model is required")

    config_path = Path(model) / "config.json"
    if config_path.is_file():
        config = json.loads(config_path.read_text())
        if (
            any(
                name.endswith("ForCausalLM") for name in config.get("architectures", [])
            )
            and not (config_path.parent / "preprocessor_config.json").is_file()
        ):
            raise ValueError(
                f"Transcription requires an audio model, but {model!r} is a text model "
                f"({config.get('model_type', 'unknown')}). Bind the transcription node "
                "to an audio model such as Whisper-large-v3."
            )

    resolved_api_key = _resolve_api_key(api_key)
    headers = {}
    if resolved_api_key:
        headers["Authorization"] = f"Bearer {resolved_api_key}"
    response = requests.post(
        f"{base_url.rstrip('/')}/audio/transcriptions",
        headers=headers,
        data={"model": model},
        files={"file": (file_name, content)},
        timeout=timeout,
    )
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        detail = response.text[:65536]
        _raise_model_error(detail, base_url)
        raise requests.HTTPError(
            f"Audio transcription failed for model {model!r}: "
            f"HTTP {response.status_code}: {detail[:1024]}",
            response=response,
        ) from exc
    payload = response.json()
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError("transcription response is missing text")
    return text
