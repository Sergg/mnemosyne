"""Key frames in a share with a contact (docs/plans/2026-12-14-video-recording.md 9.1): an opt-in
part (`ShareParts.frames`, off by default) carrying the frames' metadata in `SharedMeeting.frames`
and their images through `GET /api/share/media/...`. Video never travels."""

import hashlib

import pytest

from mnemosyne.models.session import Keyframe, ScreenItem, SummaryData
from mnemosyne.models.shared_meeting import SharedMeeting
from mnemosyne.services import keyframes, shares
from tests.test_share_pull import meeting, pair, pull, share, webp  # noqa: F401 (fixture)

pytestmark = pytest.mark.anyio

ACCOUNT = "123456789012"


def with_frames(owner) -> tuple[str, dict[str, Keyframe], dict[str, bytes]]:
    """A meeting of the owner with a manual frame, an accepted one and a suggestion."""
    sid = meeting(owner)
    frames, blobs = {}, {}
    for name, origin, pad in [
        ("slide", "manual", b"one"),
        ("chart", "accepted", b"two"),
        ("maybe", "suggested", b"three"),
    ]:
        data = webp(640, 360, pad)
        image = keyframes.store_image(owner.ctx, sid, data)
        kf = Keyframe(
            at=10.0 + len(frames),
            note=f"{name} note {ACCOUNT}",
            origin=origin,
            image=image,
            ocr_text=f"{name} text {ACCOUNT}",
            description=f"{name} description",
            recognized_with="openai/gpt-4o",
            created_by="corey",
        )
        owner.repo.add_keyframe(sid, kf)
        frames[name], blobs[name] = kf, data
    data = owner.repo.get(sid).summary_data
    data.screens = [
        ScreenItem(id="s1", keyframe_id=frames["slide"].id, title="Plan", takeaway="Ship"),
        ScreenItem(id="s2", keyframe_id=frames["maybe"].id, title="Maybe", takeaway="No"),
    ]
    _set_summary(owner, sid, data)
    return sid, frames, blobs


def _set_summary(owner, sid, data: SummaryData) -> None:
    s = owner.repo.get(sid)
    s.summary_data = data
    owner.repo.save(s)


def build(owner, recipient, sid) -> SharedMeeting:
    return shares.build_shared_meeting(owner.ctx, sid, recipient.person)


async def test_frames_are_off_by_default(pair):  # noqa: F811
    owner, recipient = pair
    sid, _frames, _ = with_frames(owner)
    share(owner, recipient, sid)
    sm = build(owner, recipient, sid)
    assert sm.parts.frames is False
    assert sm.frames == []
    assert sm.summary_data.screens == []


async def test_a_share_with_frames_carries_the_ones_that_count(pair):  # noqa: F811
    owner, recipient = pair
    sid, frames, _ = with_frames(owner)
    share(owner, recipient, sid, frames=True)
    sm = build(owner, recipient, sid)
    assert [f.id for f in sm.frames] == [frames["slide"].id, frames["chart"].id]
    first = sm.frames[0]
    assert (first.width, first.height, first.ext) == (640, 360, "webp")
    assert first.sha256 == frames["slide"].image[:64]
    assert first.screen_text == f"slide text {ACCOUNT}"
    # Who made them and with which model stays home.
    dumped = sm.model_dump_json()
    assert "gpt-4o" not in dumped and "corey" not in dumped
    # Only the summary's items about frames that went out.
    assert [s.id for s in sm.summary_data.screens] == ["s1"]
    assert shares.verify_shared_meeting(sm, owner.person)


async def test_hide_identifiers_covers_the_frames_texts(pair):  # noqa: F811
    owner, recipient = pair
    sid, _frames, _ = with_frames(owner)
    share(owner, recipient, sid, frames=True, hide_identifiers=True)
    sm = build(owner, recipient, sid)
    for f in sm.frames:
        assert ACCOUNT not in f.note and ACCOUNT not in f.screen_text


async def test_frames_and_their_images_arrive_and_are_read_only(pair):  # noqa: F811
    owner, recipient = pair
    sid, frames, blobs = with_frames(owner)
    share(owner, recipient, sid, frames=True)
    st = await pull(owner, recipient)
    assert st.state == "ok" and st.received == 1
    got = recipient.repo.keyframes(sid)
    assert [k.id for k in got] == [frames["slide"].id, frames["chart"].id]
    sha = frames["slide"].image[:64]
    data, kind = keyframes.read_image(recipient.ctx, sid, sha)
    assert data == blobs["slide"] and kind == "webp"
    async with recipient.admin() as c:
        r = await c.get(f"/api/sessions/{sid}/keyframes/{got[0].id}/image")
        assert r.status_code == 200 and r.content == blobs["slide"]
        r = await c.patch(f"/api/sessions/{sid}/keyframes/{got[0].id}", json={"note": "mine"})
        assert r.status_code == 403
    # No video ever: the copy has no segments.
    assert recipient.repo.video_segments(sid) == []

    # Turned off again: the frames and their images go.
    share(owner, recipient, sid, frames=False)
    owner.repo._touch(sid)
    await pull(owner, recipient)
    assert recipient.repo.keyframes(sid) == []
    assert keyframes.image_path(recipient.ctx, sid, sha) is None


async def test_the_media_route_serves_a_frame_only_with_the_part(pair):  # noqa: F811
    owner, recipient = pair
    sid, frames, blobs = with_frames(owner)
    share(owner, recipient, sid)  # frames off
    secret = recipient.secret
    from mnemosyne.services import contacts

    _, token = contacts.tokens(secret, owner.person, recipient.person)
    import httpx

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=owner.app),
        base_url="http://owner-machine",
        headers={"Authorization": f"Bearer {token}"},
    ) as c:
        sha = frames["slide"].image[:64]
        assert (await c.get(f"/api/share/media/{sid}/{sha}")).status_code == 404
        share(owner, recipient, sid, frames=True)
        r = await c.get(f"/api/share/media/{sid}/{sha}")
        assert r.status_code == 200 and r.content == blobs["slide"]
        assert r.headers["content-type"] == "image/webp"
        # A suggestion that was never accepted is not shared.
        maybe = frames["maybe"].image[:64]
        assert (await c.get(f"/api/share/media/{sid}/{maybe}")).status_code == 404
        assert hashlib.sha256(r.content).hexdigest() == sha
