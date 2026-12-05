"""Translate the optional Yandex profile to the existing OpenAI client settings."""

import os

YANDEX_URL = "https://llm.api.cloud.yandex.net/v1/chat/completions"


def configure(env=None):
    env = os.environ if env is None else env
    if env.get("LLM_URL"):
        return
    folder, key, model = (
        env.get("YANDEX_CLOUD_" + name, "").strip()
        for name in ("FOLDER", "API_KEY", "MODEL")
    )
    if not any((folder, key, model)):
        return
    if not all((folder, key, model)):
        raise ValueError("Incomplete Yandex profile: set FOLDER, API_KEY and MODEL")
    env.update(
        LLM_URL=YANDEX_URL,
        LLM_KEY=key,
        LLM_MODEL=model if model.startswith("gpt://") else f"gpt://{folder}/{model}",
    )
