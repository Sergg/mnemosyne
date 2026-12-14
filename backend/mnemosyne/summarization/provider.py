"""LLM provider protocol."""

import base64
import re
from typing import Protocol, runtime_checkable


def think_kwargs(think: bool) -> dict:
    """complete()'s `think` for a wrapped provider: only when off, so a provider written
    before the switch still takes the call."""
    return {} if think else {"think": False}


def summarize_user_prompt(transcript: str) -> str:
    return f"Please summarize this transcript:\n\n{transcript}"


@runtime_checkable
class SummarizationProvider(Protocol):
    """Interface for LLM providers (Ollama, vLLM, OpenAI, Anthropic)."""

    name: str

    async def list_models(self) -> list[str]:
        """Return available model names from this provider."""
        ...

    async def complete(
        self, system_prompt: str, user_prompt: str, model: str, think: bool = True
    ) -> str:
        """One chat turn (system + user message); returns the assistant's text. think=False
        asks a reasoning model not to think first, for short mechanical answers (the glossary
        pass), where providers can switch it (vLLM, Ollama, the built-in model); others
        ignore it."""
        ...

    async def summarize(self, transcript: str, model: str, system_prompt: str) -> str:
        """complete() with the standard summarize user message."""
        ...


@runtime_checkable
class VisionProvider(Protocol):
    """A provider that can also look at pictures (key frames, docs/plans/2026-12-14-video-
    recording.md 7.4). Optional: providers without it (the built-in model) do not define these."""

    async def vision_models(self) -> list[str]:
        """The models of this provider that take images ([] when none or unreachable)."""
        ...

    async def complete_vision(
        self,
        system_prompt: str,
        user_prompt: str,
        images: list[bytes],
        model: str,
        think: bool = False,
    ) -> str:
        """One chat turn whose user message carries `images` (WebP, JPEG or PNG bytes)."""
        ...


def vision_of(provider) -> VisionProvider | None:
    """The provider itself when it can look at pictures, else None. Wrappers (retries,
    redaction) count only when what they wrap can too."""
    layer = provider
    while layer is not None:
        if not isinstance(layer, VisionProvider):
            return None
        layer = vars(layer).get("inner") if hasattr(layer, "__dict__") else None
    return provider


def image_mime(data: bytes) -> str:
    """The media type of an image, by its magic number (WebP when unknown: key frames are)."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/webp"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def data_uri(data: bytes) -> str:
    return f"data:{image_mime(data)};base64,{b64(data)}"


# Model names that usually take images, for servers that do not say (vLLM's /v1/models).
_VISION_NAME = re.compile(
    r"(?:^|[-_/.:])(?:vl|vlm|vision|llava|pixtral|gemma-?3|gemma-?4|internvl|minicpm-?v|"
    r"llama-?4|molmo|idefics|smolvlm|qwen\d(?:\.\d)?-?omni|kimi-vl|mistral-small-3)(?![a-z])",
    re.I,
)


def looks_vision(model: str) -> bool:
    """Does the name say the model takes images ("Qwen/Qwen2.5-VL-7B-Instruct", "llava")?"""
    return bool(_VISION_NAME.search(model) or re.search(r"\dvl(?![a-z])", model, re.I))
