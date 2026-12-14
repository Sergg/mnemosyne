"""Reading key frames: the text on them (OCR) and a description by a vision model
(docs/plans/2026-12-14-video-recording.md 7.3). The `keyframes` job; a summary waits for it
(at most `keyframes_timeout`) so it can say what was shown.

OCR: RapidOCR (ONNX, no torch) when it is installed, else the system's `tesseract`, else none.
Description: `vision.describe` (summarization/vision.py), the vision model of the summary's
provider or `vision_model`; none when there is no such model or `keyframe_describe` is off.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from ..models.session import Keyframe, keyframe_sha

if TYPE_CHECKING:
    from ..api.context import AppContext

logger = logging.getLogger(__name__)

OCR_MAX_CHARS = 4000  # kept per frame


def counted(kf: Keyframe) -> bool:
    """Does this frame go into the summary? Suggestions only once accepted."""
    return kf.origin != "suggested"


# ---- OCR -----------------------------------------------------------------------------------


@functools.cache
def _tesseract() -> tuple[str, str] | None:
    """(path, "tesseract <version>") when installed."""
    path = shutil.which("tesseract")
    if not path:
        return None
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10)
        first = (out.stdout or out.stderr).splitlines()[0].strip()
    except Exception:
        first = "tesseract"
    return path, first


@functools.cache
def _tesseract_langs() -> str:
    found = _tesseract()
    if found is None:
        return "eng"
    try:
        out = subprocess.run(
            [found[0], "--list-langs"], capture_output=True, text=True, timeout=10
        ).stdout
    except Exception:
        return "eng"
    have = {line.strip() for line in out.splitlines()[1:]}
    langs = [lang for lang in ("eng", "rus", "deu", "fra", "spa") if lang in have]
    return "+".join(langs or ["eng"])


def _rapidocr():
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
    except Exception:
        return None
    return RapidOCR


def ocr_engine() -> str | None:
    """What reads the text: "rapidocr", "tesseract <version>" or None."""
    if _rapidocr() is not None:
        return "rapidocr"
    found = _tesseract()
    return found[1] if found else None


def _clean(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.splitlines()]
    out, blank = [], False
    for line in lines:
        if not line:
            if not blank and out:
                out.append("")
            blank = True
            continue
        out.append(line)
        blank = False
    return "\n".join(out).strip()[:OCR_MAX_CHARS]


def ocr(data: bytes, ext: str = "webp") -> tuple[str, str] | None:
    """(text, engine) read from an image, None without an OCR engine. Blocking."""
    from .. import demo

    if demo.enabled():
        return demo.DEMO_OCR, "demo"
    engine = _rapidocr()
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / f"frame.{ext}"
        src.write_bytes(data)
        if engine is not None:
            try:
                result, _ = engine()(str(src))
                text = "\n".join(r[1] for r in result or [])
                return _clean(text), "rapidocr"
            except Exception:
                logger.warning("RapidOCR failed; trying tesseract", exc_info=True)
        found = _tesseract()
        if found is None:
            return None
        # tesseract reads PNG everywhere (WebP only when its leptonica has it).
        png = Path(tmp) / "frame.png"
        conv = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), str(png)],
            capture_output=True,
            timeout=60,
        )
        image = png if conv.returncode == 0 and png.exists() else src
        out = subprocess.run(
            [found[0], str(image), "-", "-l", _tesseract_langs(), "--psm", "3"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if out.returncode != 0:
            raise RuntimeError(out.stderr[-200:])
        return _clean(out.stdout), found[1]


# ---- the job -------------------------------------------------------------------------------


async def recognize_one(app: AppContext, session_id: str, kf: Keyframe, local_only: bool) -> dict:
    """OCR and description of one frame: the fields to store (only those that changed)."""
    from ..summarization import vision
    from . import keyframes as kf_service

    data, ext = await asyncio.to_thread(kf_service.read_image, app, session_id, keyframe_sha(kf))
    fields: dict = {}
    used: list[str] = []
    text = kf.ocr_text
    if app.settings.keyframe_ocr:
        try:
            got = await asyncio.to_thread(ocr, data, ext)
        except Exception:
            logger.warning("OCR of a key frame of %s failed", session_id, exc_info=True)
            got = None
        if got is not None:
            text, engine = got
            fields["ocr_text"] = text
            used.append(engine)
    if app.settings.keyframe_describe != "off":
        try:
            described = await vision.describe(
                app, data, ext, ocr_text=text or "", note=kf.note, local_only=local_only
            )
        except Exception:
            logger.warning("Describing a key frame of %s failed", session_id, exc_info=True)
            described = None
        if described is not None:
            fields["description"], model = described
            used.append(model)
    if used:
        fields["recognized_with"] = ", ".join(used)
    return fields


def keyframes_runner(app: AppContext, session_id: str, ids: list[str] | None, force: bool):
    async def run(job) -> dict:
        from . import keyframes as kf_service

        session = app.sessions.get_session(session_id)
        if session is None:
            return {"recognized": 0}
        todo = [
            k
            for k in session.keyframes
            if (ids is None or k.id in ids)
            and counted(k)
            and (force or ids is not None or not k.recognized_with)
        ]
        done = 0
        for i, kf in enumerate(todo):
            job.update(f"Reading key frame {i + 1} of {len(todo)}", progress=i / max(len(todo), 1))
            try:
                fields = await recognize_one(app, session_id, kf, session.local_only)
            except FileNotFoundError:
                continue
            except PermissionError:
                break  # locked
            if fields:
                # The frame may have changed meanwhile (moved, deleted): only if it is the same.
                now = next((k for k in app.repo.keyframes(session_id) if k.id == kf.id), None)
                if now is not None and now.image == kf.image:
                    app.repo.update_keyframe(session_id, kf.id, **fields)
                    done += 1
                    kf_service.publish(app, session_id)
                    _tell_copilot(app, session_id, now.model_copy(update=fields))
        return {"recognized": done}

    return run


def _tell_copilot(app: AppContext, session_id: str, kf: Keyframe) -> None:
    """A frame read while recording goes to the live copilot's next update."""
    recording = app.active_recordings.get(session_id)
    if recording is None or not getattr(recording, "is_recording", False):
        return
    if not (app.settings.copilot and app.settings.live_transcription):
        return  # no copilot runs: nothing would ever take them
    app.copilot_frames.setdefault(session_id, []).append(kf)


def submit(
    app: AppContext, session_id: str, ids: list[str] | None = None, force: bool = False
) -> str | None:
    """Queue the `keyframes` job for a meeting (one at a time: a second asks the first to cover
    its frames too by running after it). Returns the job id, None when there is nothing to do."""
    if not app.settings.keyframe_ocr and app.settings.keyframe_describe == "off":
        return None
    session = app.sessions.get_session(session_id)
    if session is None or session.shared_from or not session.keyframes:
        return None
    job = app.jobs.submit("keyframes", keyframes_runner(app, session_id, ids, force), session_id)
    app.keyframe_jobs[session_id] = job.id
    return job.id


async def wait_for(app: AppContext, session_id: str) -> None:
    """Before a summary: let a running `keyframes` job finish, at most `keyframes_timeout`."""
    timeout = max(0, app.settings.keyframes_timeout)
    jobs = [
        j for j in app.jobs.list(session_id=session_id, active_only=True) if j.kind == "keyframes"
    ]
    if not jobs or timeout == 0:
        return
    try:
        await asyncio.wait_for(
            asyncio.gather(*(app.jobs.wait(j.id) for j in jobs)), timeout=timeout
        )
    except TimeoutError:
        logger.info("Summary of %s goes on without all key frames read", session_id)
