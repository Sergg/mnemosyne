"""Key frames in summaries and vision models (docs/plans/2026-12-14-video-recording.md 7.3-7.5):
providers that look at pictures, `vision.describe`, the "What was shown on screen" block,
`SummaryData.screens` (parsed, merged with hand edits), the copilot hearing of new frames, and a
paired computer lending its vision model."""

import asyncio
import base64
import json

import httpx
import pytest

from mnemosyne.models.session import Keyframe, ScreenItem, Session, SummaryData
from mnemosyne.models.transcript import TranscriptSegment
from mnemosyne.services import keyframe_recognition
from mnemosyne.services import keyframes as kf_service
from mnemosyne.services.copilot import frames_hint, keyframe_hint, keyframe_lines
from mnemosyne.services.summarization_service import SummarizationService
from mnemosyne.services.summary_doc import apply_human, apply_llm
from mnemosyne.summarization import vision
from mnemosyne.summarization.anthropic_provider import AnthropicProvider
from mnemosyne.summarization.ollama import OllamaProvider
from mnemosyne.summarization.openai_provider import OpenAIProvider
from mnemosyne.summarization.prompts import parse_summary_response
from mnemosyne.summarization.provider import vision_of
from mnemosyne.summarization.retry import RetryingProvider
from mnemosyne.summarization.vllm import VLLMProvider
from tests import fake_link
from tests.conftest import run_summarize
from tests.fakes import FakeProvider, FakeVisionProvider

# The smallest thing that sniffs as WebP (services/notes_media.py sniff).
WEBP = (
    b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0d\x00\x00\x00"
    b"\x2f\x00\x00\x00\x10\x07\x10\x11\x11\x88\x88\xfe\x07\x00"
)


def _frame(at, fid, note="", description=None, ocr=None, origin="manual") -> Keyframe:
    return Keyframe(id=fid, at=at, note=note, description=description, ocr_text=ocr, origin=origin)


def _segments(n=6, step=10.0):
    return [
        TranscriptSegment(
            text=f"Line {i} about the roadmap.",
            speaker="SPEAKER_00",
            start=i * step,
            end=i * step + 5,
        )
        for i in range(n)
    ]


# ---- the block ----------------------------------------------------------------------------


def test_keyframe_hint_lists_counted_frames_with_cut_text():
    frames = [
        _frame(75, "bbbbbbb2", note="the numbers", description="A chart.", ocr="x" * 900),
        _frame(5, "aaaaaaa1", description="A title slide.", ocr="Q4 roadmap"),
        _frame(30, "ccccccc3", description="Suggested.", origin="suggested"),
    ]
    hint = keyframe_hint(frames, 8000)
    assert "What was shown on screen" in hint and '"screens"' in hint
    lines = [ln for ln in hint.splitlines() if ln.startswith("[")]
    assert lines[0] == "[00:05] (frame aaaaaaa1) A title slide. — text: Q4 roadmap"
    assert lines[1].startswith("[01:15] (frame bbbbbbb2) the numbers — A chart. — text: x")
    assert lines[1].endswith("x" * 600 + "…")
    assert "ccccccc3" not in hint  # a suggestion stays out until accepted
    assert keyframe_hint([], 8000) == ""


def test_keyframe_hint_is_capped():
    frames = [_frame(i * 10, f"f{i:07x}", description="d" * 200) for i in range(50)]
    hint = keyframe_hint(frames, 1000)
    shown = [ln for ln in hint.splitlines() if ln.startswith("[")]
    assert 0 < len(shown) < 50
    assert sum(len(ln) + 1 for ln in shown) <= 1000
    assert f"({50 - len(shown)} more frames left out for length)" in hint


def _transcribed(ctx, frames) -> str:
    s = ctx.repo.save(Session(name="Roadmap review", transcript=_segments()))
    ctx.repo.set_keyframes(s.id, frames)
    return s.id


def test_summary_prompt_has_the_frames_and_keeps_known_screens(client, ctx, fake_provider):
    sid = _transcribed(
        ctx,
        [
            _frame(12, "aaaaaaa1", description="A slide titled Q4 roadmap.", ocr="Q4 roadmap"),
            _frame(40, "bbbbbbb2", origin="suggested"),
        ],
    )
    fake_provider.summary = json.dumps(
        {
            "summary": "Went through the roadmap.",
            "screens": [
                {"frame": "zzzzzzz9", "title": "Made up", "takeaway": "?"},
                {"frame": "aaaaaaa1", "title": "Q4 roadmap", "takeaway": "Ships in October."},
                {"frame": "bbbbbbb2", "title": "Not counted", "takeaway": "?"},
            ],
        }
    )
    job = run_summarize(client, sid, {"provider": "fake"})
    assert job["status"] == "completed", job
    prompt = fake_provider.calls[-1]["system_prompt"]
    assert "What was shown on screen" in prompt
    assert "[00:12] (frame aaaaaaa1) A slide titled Q4 roadmap. — text: Q4 roadmap" in prompt
    assert "bbbbbbb2" not in prompt
    screens = ctx.repo.get(sid).summary_data.screens
    assert [(s.keyframe_id, s.title) for s in screens] == [("aaaaaaa1", "Q4 roadmap")]
    assert screens[0].id  # a stable id (summary_ids)


def test_no_frames_no_block(client, ctx, fake_provider):
    sid = _transcribed(ctx, [])
    run_summarize(client, sid, {"provider": "fake"})
    assert "What was shown on screen" not in fake_provider.calls[-1]["system_prompt"]


def test_parse_screens_tolerates_shapes():
    raw = json.dumps(
        {
            "summary": "s",
            "screens": [
                {"frame": "(frame abc12345)", "title": " A  title ", "takeaway": "t"},
                {"frame": "abc12345", "title": "duplicate"},
                "not an object",
                {"title": "no frame"},
            ],
        }
    )
    _, data = parse_summary_response(raw)
    assert [(s.keyframe_id, s.title) for s in data.screens] == [("abc12345", "A title")]


@pytest.mark.anyio
async def test_map_reduce_puts_each_frame_in_its_part():
    provider = FakeProvider(models=["m"])
    provider.summary = json.dumps({"summary": "part"})
    provider.reply = json.dumps({"summary": "merged"})
    service = SummarizationService()
    service.providers = {"fake": provider}
    service.chunk_chars = 100  # about three lines a part
    segments = [s.model_dump() for s in _segments(9)]
    frames = [(5.0, "[00:05] (frame early001) first"), (85.0, "[01:25] (frame late0002) last")]
    await service.summarize(segments, "fake", "m", frames=frames, frames_chars=8000)
    parts = [
        c["system_prompt"]
        for c in provider.calls
        if "This transcript is part" in c["system_prompt"]
    ]
    assert len(parts) >= 2
    assert "early001" in parts[0] and "late0002" not in parts[0]
    assert "late0002" in parts[-1] and "early001" not in parts[-1]
    assert sum("early001" in p for p in parts) == 1 and sum("late0002" in p for p in parts) == 1
    assert '"screens"' in provider.calls[-1]["system_prompt"]  # the merge asks for them too


# ---- screens merged with hand edits ---------------------------------------------------------


@pytest.fixture
def sidecar(tmp_path, monkeypatch):
    return fake_link.install(tmp_path, monkeypatch)


def _data(screens) -> SummaryData:
    return SummaryData(
        title="Weekly",
        provider="fake",
        model="m",
        screens=[ScreenItem(keyframe_id=k, title=t, takeaway=w) for k, t, w in screens],
    )


def _llm(ctx, sid, data):
    out, body, _ = apply_llm(ctx, sid, data, "Body.\n")
    ctx.repo.update_fields(sid, summary=body, summary_data=out)
    return out


def test_a_hand_edited_screen_survives_a_new_summary(ctx, sidecar):
    sid = ctx.sessions.create_session("Weekly").id
    first = _llm(ctx, sid, _data([("k1", "Roadmap", "Ships in October"), ("k2", "Budget", "Over")]))
    roadmap_id = first.screens[0].id
    edited = first.model_copy(deep=True)
    edited.screens[0].title = "Q4 roadmap (final)"
    edited.screens = edited.screens[:1]  # the budget screen deleted by hand
    out, body, _ = apply_human(ctx, sid, edited, "Body.\n", "me")
    ctx.repo.update_fields(sid, summary=body, summary_data=out)

    again = _llm(
        ctx,
        sid,
        _data(
            [
                ("k1", "Roadmap slide", "Ships in November"),
                ("k2", "Budget", "Over"),
                ("k3", "Hiring", "Two roles"),
            ]
        ),
    )
    by_frame = {s.keyframe_id: s for s in again.screens}
    assert by_frame["k1"].title == "Q4 roadmap (final)"  # the human's
    assert by_frame["k1"].takeaway == "Ships in November"  # untouched: the new LLM's
    assert by_frame["k1"].id == roadmap_id
    assert "k2" not in by_frame  # deleted by hand stays deleted
    assert by_frame["k3"].title == "Hiring" and by_frame["k3"].id
    assert [s.keyframe_id for s in again.screens] == ["k1", "k3"]


def test_an_untouched_screen_the_llm_drops_goes(ctx, sidecar):
    sid = ctx.sessions.create_session("Weekly").id
    _llm(ctx, sid, _data([("k1", "Roadmap", "x"), ("k2", "Budget", "y")]))
    again = _llm(ctx, sid, _data([("k2", "Budget", "y")]))
    assert [s.keyframe_id for s in again.screens] == ["k2"]


# ---- describe -----------------------------------------------------------------------------


@pytest.mark.anyio
async def test_describe_with_the_summary_providers_vision_model(ctx):
    seer = FakeVisionProvider(models=["text-model", "vl-model"], vision=["vl-model"])
    ctx.summarizer.providers = {"ollama": seer}
    ctx.settings.default_provider = "ollama"
    ctx.settings.default_model = "text-model"
    out = await vision.describe(ctx, WEBP, "webp", ocr_text="Q4 roadmap", note="the plan")
    assert out == ("A slide.", "ollama/vl-model")
    call = seer.vision_calls[-1]
    assert call["images"] == [WEBP] and call["think"] is False
    assert "Q4 roadmap" in call["user"] and "the plan" in call["user"]
    assert "120 words" in call["system"] and "Do not invent" in call["system"]
    ctx.settings.keyframe_describe = "off"
    assert await vision.describe(ctx, WEBP, "webp") is None


@pytest.mark.anyio
async def test_describe_without_a_vision_model(ctx):
    ctx.summarizer.providers = {"ollama": FakeProvider(), "x": FakeVisionProvider(vision=[])}
    ctx.settings.default_provider = "ollama"
    assert await vision.describe(ctx, WEBP, "webp") is None
    ctx.settings.vision_model = "x/anything"
    assert await vision.describe(ctx, WEBP, "webp") is None


@pytest.mark.anyio
async def test_describe_never_sends_a_local_only_meeting_to_the_cloud(ctx):
    cloud = FakeVisionProvider(models=["claude-x"], vision=["claude-x"])
    local = FakeVisionProvider(models=["llava"], vision=["llava"], description="Local view.")
    ctx.summarizer.providers = {"anthropic": cloud, "ollama": local}
    ctx.settings.vision_model = "anthropic/claude-x"
    ctx.settings.default_provider = "ollama"
    assert await vision.describe(ctx, WEBP, "webp", local_only=True) == (
        "Local view.",
        "ollama/llava",
    )
    assert cloud.vision_calls == []
    ctx.settings.default_provider = "anthropic"
    assert await vision.describe(ctx, WEBP, "webp", local_only=True) is None
    assert cloud.vision_calls == []


@pytest.mark.anyio
async def test_describe_redacts_the_read_text_for_a_cloud_provider(ctx):
    cloud = FakeVisionProvider(models=["claude-x"], vision=["claude-x"])
    ctx.summarizer.providers = {"anthropic": cloud}
    ctx.settings.vision_model = "anthropic/claude-x"
    ocr = "Contact jane@example.com or +1 415 555 0134. SSN 123-45-6789"
    out = await vision.describe(ctx, WEBP, "webp", ocr_text=ocr)
    assert out == ("A slide.", "anthropic/claude-x")
    user = cloud.vision_calls[-1]["user"]
    assert "jane@example.com" not in user and "[EMAIL]" in user
    assert "555 0134" not in user and "123-45-6789" not in user
    # A local provider gets the text as it was read.
    local = FakeVisionProvider(models=["llava"], vision=["llava"])
    ctx.summarizer.providers = {"ollama": local}
    ctx.settings.vision_model = "ollama/llava"
    await vision.describe(ctx, WEBP, "webp", ocr_text=ocr)
    assert "jane@example.com" in local.vision_calls[-1]["user"]


def test_wrappers_count_only_when_the_inner_provider_sees():
    assert vision_of(RetryingProvider(FakeProvider())) is None
    assert vision_of(RetryingProvider(FakeVisionProvider())) is not None
    assert vision_of(FakeProvider()) is None


# ---- request shapes -----------------------------------------------------------------------


def _patch(monkeypatch, reply, by_path=None):
    seen: list[tuple[str, dict]] = []

    def handler(request):
        body = json.loads(request.content) if request.content else {}
        seen.append((request.url.path, body))
        if by_path and request.url.path in by_path:
            return httpx.Response(200, json=by_path[request.url.path](body))
        return httpx.Response(200, json=reply)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    return seen


B64 = base64.b64encode(WEBP).decode()


@pytest.mark.anyio
async def test_ollama_sends_images_in_the_user_message(monkeypatch):
    seen = _patch(monkeypatch, {"message": {"content": "seen"}})
    out = await OllamaProvider().complete_vision("sys", "look", [WEBP], "llava", think=False)
    assert out == "seen"
    path, body = seen[-1]
    assert path == "/api/chat" and body["think"] is False
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert body["messages"][1] == {"role": "user", "content": "look", "images": [B64]}


@pytest.mark.anyio
async def test_ollama_lists_models_with_the_vision_capability(monkeypatch):
    tags = {"models": [{"name": "llava:7b"}, {"name": "qwen3:8b"}, {"name": "nomic-embed"}]}
    caps = {"llava:7b": ["completion", "vision"], "qwen3:8b": ["completion"]}
    seen = _patch(
        monkeypatch,
        {},
        {
            "/api/tags": lambda _: tags,
            "/api/show": lambda body: {"capabilities": caps[body["model"]]},
        },
    )
    provider = OllamaProvider()
    assert await provider.vision_models() == ["llava:7b"]
    shows = sum(1 for p, _ in seen if p == "/api/show")
    assert await provider.vision_models() == ["llava:7b"]
    assert sum(1 for p, _ in seen if p == "/api/show") == shows  # asked once per model


@pytest.mark.anyio
@pytest.mark.parametrize("make", [lambda: VLLMProvider(), lambda: OpenAIProvider("k")])
async def test_openai_style_sends_a_data_uri(monkeypatch, make):
    seen = _patch(monkeypatch, {"choices": [{"message": {"content": "seen"}}]})
    assert await make().complete_vision("sys", "look", [WEBP], "m") == "seen"
    path, body = seen[-1]
    assert path.endswith("/chat/completions")
    assert body["messages"][1]["content"] == [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": f"data:image/webp;base64,{B64}"}},
    ]


@pytest.mark.anyio
async def test_vllm_and_openai_vision_models_by_name(monkeypatch):
    _patch(
        monkeypatch,
        {"data": [{"id": "Qwen/Qwen2.5-VL-7B-Instruct"}, {"id": "Qwen/Qwen3-32B"}]},
    )
    assert await VLLMProvider().vision_models() == ["Qwen/Qwen2.5-VL-7B-Instruct"]
    monkeypatch.undo()
    _patch(
        monkeypatch,
        {"data": [{"id": "gpt-4o"}, {"id": "gpt-4o-audio-preview"}, {"id": "gpt-3.5-turbo"}]},
    )
    assert await OpenAIProvider("k").vision_models() == ["gpt-4o"]


@pytest.mark.anyio
async def test_anthropic_sends_an_image_block(monkeypatch):
    seen = _patch(
        monkeypatch, {"content": [{"type": "text", "text": "seen"}], "stop_reason": "end_turn"}
    )
    out = await AnthropicProvider("k").complete_vision("sys", "look", [WEBP], "claude-sonnet-5-5")
    assert out == "seen"
    _, body = seen[-1]
    assert body["system"] == "sys"
    assert body["messages"][0]["content"] == [
        {"type": "image", "source": {"type": "base64", "media_type": "image/webp", "data": B64}},
        {"type": "text", "text": "look"},
    ]
    assert body["output_config"] == {"effort": "low"}  # think=False on a Claude 5 model


# ---- a paired computer's vision model ------------------------------------------------------


@pytest.fixture
async def nodes(tmp_path, monkeypatch):
    from tests.test_peer_compute import Node, pair

    monkeypatch.setenv("MNEMOSYNE_CONFIG_FILE", str(tmp_path / "config.toml"))
    a, b = Node(tmp_path, "A"), Node(tmp_path, "B")
    pair(a, b)
    b.ctx.summarizer.providers = {
        "vllm": FakeVisionProvider(
            models=["Qwen/Qwen3-32B", "Qwen/Qwen2.5-VL"],
            vision=["Qwen/Qwen2.5-VL"],
            description="Seen on the desktop.",
        ),
        "openai": FakeVisionProvider(models=["gpt-4o"], vision=["gpt-4o"]),
    }
    b.ctx.settings.default_provider = "vllm"
    yield a, b
    for n in (a, b):
        await n.ctx.jobs.shutdown()
        n.ctx.repo.close()


@pytest.mark.anyio
async def test_a_frame_described_by_the_desktops_vision_model(nodes):
    a, b = nodes
    peer = f"peer:{b.id}"
    seer = vision_of(a.ctx.summarizer.providers[peer])
    assert seer is not None
    assert await seer.vision_models() == ["vllm/Qwen/Qwen2.5-VL"]  # never openai's
    a.ctx.settings.default_provider = peer
    out = await vision.describe(a.ctx, WEBP, "webp", ocr_text="Q4", local_only=True)
    assert out == ("Seen on the desktop.", f"{peer}/vllm/Qwen/Qwen2.5-VL")
    call = b.ctx.summarizer.providers["vllm"].vision_calls[-1]
    assert call["images"] == [WEBP] and call["model"] == "Qwen/Qwen2.5-VL"
    assert call["think"] is False


@pytest.mark.anyio
async def test_the_vision_route_lends_only_lent_providers(nodes):
    a, b = nodes
    token = a.ctx.sync_peers.get(b.id).token
    body = {"provider": "openai", "system": "s", "user": "u", "images": [B64]}
    async with b.client(token) as client:
        refused = await client.post("/api/compute/vision", json=body)
        assert refused.status_code == 400
        assert b.ctx.summarizer.providers["openai"].vision_calls == []
        body["provider"] = "vllm"
        body["model"] = "Qwen/Qwen3-32B"  # not a vision model
        assert (await client.post("/api/compute/vision", json=body)).status_code == 400
        body["images"] = ["not base64!"]
        body["model"] = ""
        assert (await client.post("/api/compute/vision", json=body)).status_code == 400
    async with b.client() as admin:  # the owner's own token is not a paired computer's
        assert (await admin.post("/api/compute/vision", json=body)).status_code == 403


# ---- the recognition job --------------------------------------------------------------------


@pytest.mark.anyio
async def test_recognition_job_reads_and_describes_a_frame(ctx, monkeypatch):
    monkeypatch.setattr(keyframe_recognition, "ocr", lambda data, ext="webp": ("Q4 roadmap", "ocr"))
    seer = FakeVisionProvider(models=["vl"], vision=["vl"], description="A roadmap slide.")
    ctx.summarizer.providers = {"ollama": seer}
    ctx.settings.default_provider = "ollama"
    s = ctx.repo.save(Session(name="Video"))
    image = kf_service.store_image(ctx, s.id, WEBP)
    kf = ctx.repo.add_keyframe(s.id, Keyframe(at=3.0, image=image, note="plan"))
    job_id = keyframe_recognition.submit(ctx, s.id)
    assert job_id
    await asyncio.wait_for(ctx.jobs.wait(job_id), 10)
    got = next(k for k in ctx.repo.keyframes(s.id) if k.id == kf.id)
    assert got.ocr_text == "Q4 roadmap"
    assert got.description == "A roadmap slide."
    assert got.recognized_with == "ocr, ollama/vl"
    assert "Q4 roadmap" in seer.vision_calls[-1]["user"]


# ---- the live copilot ------------------------------------------------------------------------


def test_frames_hint_is_short():
    frames = [_frame(65, "a", note="n", description="A chart.", ocr="Revenue 4.2M")]
    hint = frames_hint(frames)
    assert hint.startswith("\n\nShown on screen since then")
    assert "[01:05] n — A chart. — Revenue 4.2M" in hint
    assert frames_hint([_frame(1, "b")]) == ""
    many = frames_hint([_frame(i, f"f{i}", description="d" * 300) for i in range(20)])
    assert len(many) < 1700


@pytest.mark.anyio
async def test_the_copilot_hears_of_new_frames_once(ctx, fake_provider):
    from mnemosyne.jobs import JobContext
    from mnemosyne.services.copilot import MIN_NEW_CHARS, copilot_runner

    class Live:
        committed: list = []

    session = ctx.repo.save(Session(name="live"))
    ctx.settings.default_provider = "fake"
    ctx.settings.copilot_board = False
    fake_provider.reply = json.dumps({"summary": ["so far"]})
    live = Live()
    live.committed = [TranscriptSegment(text="y" * MIN_NEW_CHARS, speaker="S", start=0, end=1)]
    ctx.live[session.id] = live
    ctx.copilot_frames[session.id] = [_frame(2, "k1", description="A roadmap slide.")]
    events: list = []
    job_ctx = JobContext.__new__(JobContext)
    job_ctx.update = lambda *a, **k: None
    job_ctx.emit = events.append
    task = asyncio.create_task(copilot_runner(ctx, session.id, tick=0.01)(job_ctx))
    for _ in range(300):
        if events:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    await task
    assert "A roadmap slide." in fake_provider.calls[-1]["transcript"]  # the user prompt
    assert session.id not in ctx.copilot_frames


def test_keyframe_lines_in_time_order():
    lines = keyframe_lines([_frame(20, "b"), _frame(10, "a"), _frame(5, "c", origin="suggested")])
    assert [t for t, _ in lines] == [10, 20]


@pytest.mark.anyio
async def test_demo_summary_names_the_first_frame():
    from mnemosyne import demo
    from mnemosyne.summarization.prompts import get_system_prompt, keyframe_block

    shown = keyframe_block(["[00:02] (frame abc12345) a", "[00:09] (frame def67890) b"], 8000)
    raw = await demo.DemoProvider().complete(get_system_prompt(5, extra=shown), "t", "demo-model")
    _, data = parse_summary_response(raw)
    assert [(s.keyframe_id, s.title) for s in data.screens] == [("abc12345", "Q4 roadmap")]
    raw = await demo.DemoProvider().complete(get_system_prompt(5), "t", "demo-model")
    assert parse_summary_response(raw)[1].screens == []


def test_editing_screens_by_hand():
    from mnemosyne.services.summary_edit import SummaryEdit, apply_edit

    data = _data([("k1", "Roadmap", "x")])
    kept = apply_edit(data, SummaryEdit(summary="s"), "me")  # an older client: left alone
    assert [s.title for s in kept.screens] == ["Roadmap"]
    edit = SummaryEdit(
        summary="s",
        screens=[
            ScreenItem(keyframe_id="k1", title=" Q4 roadmap "),
            ScreenItem(keyframe_id="k2", title="Budget"),
            ScreenItem(keyframe_id="nope", title="Not a frame"),
        ],
    )
    out = apply_edit(data, edit, "me", ["k1", "k2"])
    assert [(s.keyframe_id, s.title) for s in out.screens] == [
        ("k1", "Q4 roadmap"),
        ("k2", "Budget"),
    ]
