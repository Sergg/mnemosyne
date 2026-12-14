"""OpenAI summarization provider."""

import logging
import os
import re

import httpx

from .provider import data_uri, summarize_user_prompt

logger = logging.getLogger(__name__)

# Chat models that take images (GPT-4o, 4.1, 5, the o-series but o1-mini); not the audio,
# realtime, search or transcription variants.
_VISION = re.compile(r"^(gpt-4o|gpt-4\.1|gpt-4-turbo|gpt-5|o1(?!-mini)|o3|o4)")
_NOT_VISION = re.compile(r"audio|realtime|search|transcribe|tts|mini-tts")


class OpenAIProvider:
    """Summarization via the OpenAI API."""

    name = "openai"

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY", "")
        self.base_url = "https://api.openai.com/v1"

    async def list_models(self) -> list[str]:
        """Return a curated list of chat-capable models."""
        if not self.api_key:
            return []
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    f"{self.base_url}/models",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
                resp.raise_for_status()
                data = resp.json()
                # Filter to chat models
                chat_prefixes = ("gpt-4", "gpt-3.5", "o1", "o3")
                return sorted(
                    m["id"]
                    for m in data.get("data", [])
                    if any(m["id"].startswith(p) for p in chat_prefixes)
                )
        except Exception as e:
            logger.warning("Failed to list OpenAI models: %s", e)
            return []

    async def summarize(self, transcript: str, model: str, system_prompt: str) -> str:
        return await self.complete(system_prompt, summarize_user_prompt(transcript), model)

    async def complete(
        self, system_prompt: str, user_prompt: str, model: str, think: bool = True
    ) -> str:
        """One chat turn: system + user message, returns the assistant text."""
        return await self._chat(model, system_prompt, user_prompt)

    async def vision_models(self) -> list[str]:
        return [
            m for m in await self.list_models() if _VISION.match(m) and not _NOT_VISION.search(m)
        ]

    async def complete_vision(
        self,
        system_prompt: str,
        user_prompt: str,
        images: list[bytes],
        model: str,
        think: bool = False,
    ) -> str:
        """One chat turn with the images as `image_url` data URIs."""
        content = [{"type": "text", "text": user_prompt}] + [
            {"type": "image_url", "image_url": {"url": data_uri(i)}} for i in images
        ]
        return await self._chat(model, system_prompt, content)

    async def _chat(self, model: str, system_prompt: str, content) -> str:
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": content},
                    ],
                },
            )
            resp.raise_for_status()
            data = resp.json()
            choices = data.get("choices", [])
            if choices:
                return choices[0].get("message", {}).get("content", "")
            return ""
