"""Describing key frames with a vision model (docs/plans/2026-12-14-video-recording.md 7.3, 7.4).

The model is `vision_model` ("<provider>/<model>", a paired computer's as
"peer:<id>/<provider>/<model>") or else the first vision model of the summary's provider
(`default_provider`, its `default_model` when that one takes images). Never the built-in model
(it has no vision yet), never a cloud provider for a local-only meeting; for a cloud provider
the text read off the frame is redacted first (identifiers and contacts, one way; names too
when `cloud_redaction` wraps the provider in privacy.RedactingProvider).
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from .privacy import is_cloud, redact_contacts, redact_identifiers
from .provider import VisionProvider, vision_of

if TYPE_CHECKING:
    from ..api.context import AppContext

logger = logging.getLogger(__name__)

MAX_WORDS = 120
OCR_IN_PROMPT = 3000  # characters of the read text the model gets

DESCRIBE_PROMPT = (
    "You describe what was shown on screen during a meeting, from one screenshot. Say what "
    "kind of thing it is (slide, document, code, spreadsheet, dashboard, web page, chat, other), "
    "its title, and the key figures and statements on it. Do not invent anything that is not "
    "visible; when something is unreadable, leave it out. Use the recognized text below to get "
    f"names and numbers right. Answer in plain prose, at most {MAX_WORDS} words, no preamble."
)


def split_model(value: str) -> tuple[str, str]:
    """("ollama", "qwen2.5vl:7b") from "ollama/qwen2.5vl:7b"; a paired computer's provider
    keeps the rest ("peer:ab12", "vllm/Qwen/Qwen2.5-VL-7B")."""
    provider, _, model = value.strip().partition("/")
    return provider, model


async def pick_model(
    app: AppContext, local_only: bool = False
) -> tuple[str, VisionProvider, str] | None:
    """(provider name, provider, model) to describe frames with, None when there is none."""
    st = app.settings
    providers = app.summarizer.providers
    wanted: list[tuple[str, str]] = []
    if st.vision_model.strip():
        wanted.append(split_model(st.vision_model))
    if st.default_provider and all(p != st.default_provider for p, _ in wanted):
        wanted.append((st.default_provider, ""))
    for name, model in wanted:
        if name == "local" or (local_only and is_cloud(name)):
            continue
        seer = vision_of(providers.get(name))
        if seer is None:
            continue
        try:
            models = await seer.vision_models()
        except Exception as e:  # noqa: BLE001 - the provider is down: try the next
            logger.info("Vision models of %s not listed: %s", name, e)
            continue
        if model:
            if model in models:
                return name, seer, model
            logger.info("Vision model %s/%s is not available", name, model)
            continue
        if not models:
            continue
        if name == st.default_provider and st.default_model in models:
            return name, seer, st.default_model
        return name, seer, models[0]
    return None


def _redact(text: str) -> str:
    return redact_contacts(redact_identifiers(text))


def describe_prompt(ocr_text: str = "", note: str = "") -> str:
    user = "Describe this screenshot from the meeting."
    if note.strip():
        user += f"\nThe person who took it noted: {' '.join(note.split())}"
    text = (ocr_text or "").strip()[:OCR_IN_PROMPT]
    user += f"\nRecognized text on it:\n{text}" if text else "\nNo text was recognized on it."
    return user


def _clean(reply: str) -> str:
    """The reply as one paragraph of at most MAX_WORDS (+ a few) words."""
    text = re.sub(r"<think>.*?</think>", "", reply or "", flags=re.S).strip()
    words = text.split()
    if len(words) > MAX_WORDS + 20:
        text = " ".join(words[:MAX_WORDS]) + "…"
    return text.strip()


async def describe(
    app: AppContext,
    data: bytes,
    ext: str,
    *,
    ocr_text: str = "",
    note: str = "",
    local_only: bool = False,
) -> tuple[str, str] | None:
    """(description, "<provider>/<model>") of a screen picture, None without a vision model
    (or with `keyframe_describe` off)."""
    from .. import demo

    if demo.enabled():
        return demo.DEMO_DESCRIPTION, "demo/vision"
    if app.settings.keyframe_describe == "off":
        return None
    picked = await pick_model(app, local_only)
    if picked is None:
        return None
    name, seer, model = picked
    if is_cloud(name):
        ocr_text, note = _redact(ocr_text or ""), _redact(note or "")
    reply = await seer.complete_vision(
        DESCRIBE_PROMPT, describe_prompt(ocr_text, note), [data], model, think=False
    )
    text = _clean(reply)
    if not text:
        return None
    return text, f"{name}/{model}"
