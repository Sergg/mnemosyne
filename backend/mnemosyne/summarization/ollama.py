"""Ollama summarization provider (LAN-first)."""

import logging

import httpx

from .provider import b64, summarize_user_prompt

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://localhost:11434"


class OllamaProvider:
    """Summarization via Ollama API."""

    name = "ollama"

    def __init__(self, base_url: str = DEFAULT_URL):
        self.base_url = base_url.rstrip("/")
        self._capabilities: dict[str, list[str]] = {}  # model -> /api/show "capabilities"

    # Families that are embedding-only and can't do chat
    EMBEDDING_FAMILIES = {
        "bert",
        "nomic-bert",
        "nomic-bert-moe",
    }
    EMBEDDING_KEYWORDS = {"embed", "embedding"}

    async def list_models(self) -> list[str]:
        """Fetch available chat-capable models from Ollama."""
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{self.base_url}/api/tags")
                resp.raise_for_status()
                data = resp.json()
                models = []
                for m in data.get("models", []):
                    name = m["name"]
                    family = m.get("details", {}).get("family", "")
                    # Skip embedding models
                    if family in self.EMBEDDING_FAMILIES:
                        continue
                    if any(kw in name.lower() for kw in self.EMBEDDING_KEYWORDS):
                        continue
                    models.append(name)
                return models
        except Exception as e:
            logger.warning("Failed to list Ollama models: %s", e)
            return []

    async def summarize(self, transcript: str, model: str, system_prompt: str) -> str:
        return await self.complete(system_prompt, summarize_user_prompt(transcript), model)

    async def complete(
        self, system_prompt: str, user_prompt: str, model: str, think: bool = True
    ) -> str:
        """One chat turn: system + user message, returns the assistant text."""
        return await self._chat(
            model, [{"role": "user", "content": user_prompt}], system_prompt, think
        )

    async def vision_models(self) -> list[str]:
        """The chat models whose /api/show lists the "vision" capability (asked once each)."""
        models = await self.list_models()
        out = []
        async with httpx.AsyncClient(timeout=10) as client:
            for name in models:
                caps = self._capabilities.get(name)
                if caps is None:
                    try:
                        resp = await client.post(f"{self.base_url}/api/show", json={"model": name})
                        resp.raise_for_status()
                        caps = list(resp.json().get("capabilities") or [])
                    except Exception as e:  # noqa: BLE001 - asked again next time
                        logger.info("Ollama capabilities of %s not read: %s", name, e)
                        continue
                    self._capabilities[name] = caps
                if "vision" in caps:
                    out.append(name)
        return out

    async def complete_vision(
        self,
        system_prompt: str,
        user_prompt: str,
        images: list[bytes],
        model: str,
        think: bool = False,
    ) -> str:
        """One chat turn whose user message carries the images (base64 in `images`)."""
        message = {"role": "user", "content": user_prompt, "images": [b64(i) for i in images]}
        return await self._chat(model, [message], system_prompt, think)

    async def _chat(self, model: str, messages: list[dict], system_prompt: str, think: bool) -> str:
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system_prompt}, *messages],
            "stream": False,
        }
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(
                f"{self.base_url}/api/chat", json=body | ({} if think else {"think": False})
            )
            if resp.status_code == 400 and not think:  # an older Ollama, or a model without it
                resp = await client.post(f"{self.base_url}/api/chat", json=body)
            resp.raise_for_status()
            data = resp.json()
            return data.get("message", {}).get("content", "")
