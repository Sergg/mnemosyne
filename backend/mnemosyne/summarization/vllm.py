"""vLLM summarization provider (OpenAI-compatible API on LAN)."""

import logging

import httpx

from .provider import data_uri, looks_vision, summarize_user_prompt

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://localhost:8000"


class VLLMProvider:
    """Summarization via vLLM's OpenAI-compatible API."""

    name = "vllm"

    def __init__(self, base_url: str = DEFAULT_URL):
        self.base_url = base_url.rstrip("/")

    async def list_models(self) -> list[str]:
        """Fetch available models from vLLM."""
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{self.base_url}/v1/models")
                resp.raise_for_status()
                data = resp.json()
                return [m["id"] for m in data.get("data", [])]
        except Exception as e:
            logger.warning("Failed to list vLLM models: %s", e)
            return []

    async def summarize(self, transcript: str, model: str, system_prompt: str) -> str:
        return await self.complete(system_prompt, summarize_user_prompt(transcript), model)

    async def complete(
        self, system_prompt: str, user_prompt: str, model: str, think: bool = True
    ) -> str:
        """One chat turn: system + user message, returns the assistant text."""
        return await self._chat(model, system_prompt, user_prompt, think)

    async def vision_models(self) -> list[str]:
        """vLLM does not say which models take images: the ones whose name says so."""
        return [m for m in await self.list_models() if looks_vision(m)]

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
        return await self._chat(model, system_prompt, content, think)

    async def _chat(self, model: str, system_prompt: str, content, think: bool) -> str:
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(
                f"{self.base_url}/v1/chat/completions",
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": content},
                    ],
                    # Qwen3-style templates; ignored by templates without the switch.
                    **({} if think else {"chat_template_kwargs": {"enable_thinking": False}}),
                },
            )
            resp.raise_for_status()
            data = resp.json()
            choices = data.get("choices", [])
            if choices:
                return choices[0].get("message", {}).get("content", "")
            return ""
