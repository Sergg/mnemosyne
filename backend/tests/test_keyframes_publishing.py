"""Key frames in a publication (docs/plans/2026-12-14-video-recording.md 9.1):
`PublicationSelection.keyframes` (None = none) adds the chosen frames as sealed images and lists
them in the manifest's additive `frames`; the caption is the frame's note only, redacted. Text read
off the screen and descriptions never go out."""

from mnemosyne.models.publication import PublicationSelection
from mnemosyne.models.session import Keyframe
from mnemosyne.services import keyframes, publishing
from mnemosyne.services import publication_format as pf
from tests.test_notes_media import webp
from tests.test_publishing import _key_and_id, _meeting, _open, _publish, seals  # noqa: F401

OCR = "Password: hunter2 on screen"
DESCRIPTION = "A slide that says Cy Park earns 100k"


def _with_frames(ctx):
    s = _meeting(ctx)
    frames = []
    for i, (note, origin) in enumerate(
        [("Roadmap from Cy Park, account 123456789012", "manual"), ("maybe", "suggested")]
    ):
        image = keyframes.store_image(ctx, s.id, webp(320 + i, 200))
        kf = Keyframe(
            at=5.0 + i, note=note, origin=origin, image=image, ocr_text=OCR, description=DESCRIPTION
        )
        ctx.repo.add_keyframe(s.id, kf)
        frames.append(kf)
    return ctx.repo.get(s.id), frames


def test_no_frames_unless_chosen_and_the_manifest_is_unchanged(ctx):
    s, frames = _with_frames(ctx)
    content, _ = publishing.build_content(ctx, s, PublicationSelection())
    assert "frames" not in content and "images" not in content
    manifest, _ = publishing.build_manifest(ctx, s, PublicationSelection(), "a" * 16, 1)
    assert b'"frames"' not in pf.manifest_bytes(manifest)
    content, _ = publishing.build_content(ctx, s, PublicationSelection(keyframes=[]))
    assert "frames" not in content


def test_chosen_frames_carry_the_redacted_note_and_never_what_was_read(ctx):
    s, (kf, suggestion) = _with_frames(ctx)
    sel = PublicationSelection(keyframes=[kf.id, suggestion.id], attendees=["Ana Lopez"])
    content, _ = publishing.build_content(ctx, s, sel)
    sha = kf.image[:64]
    # An unaccepted suggestion never goes out, even when named.
    (frame,) = content["frames"]
    assert (frame["image"], frame["at"]) == (sha, 5.0)
    caption = frame["caption"]
    assert caption.startswith("Roadmap from")
    assert "Cy Park" not in caption and "123456789012" not in caption
    assert content["images"] == [{"id": sha, "ext": "webp", "width": 320, "height": 200}]
    dumped = str(content)
    assert "hunter2" not in dumped and "100k" not in dumped


def test_publishing_seals_the_frames_and_the_preview_points_at_them(client, ctx, seals):  # noqa: F811
    s, (kf, _) = _with_frames(ctx)
    pub = _publish(client, s.id, keyframes=[kf.id])
    pub_id, key = _key_and_id(pub["url"])
    m = _open(client, pub["url"])
    sha = kf.image[:64]
    assert [(f.image, f.at) for f in m.frames] == [(sha, 5.0)]
    (ref,) = m.images
    assert ref.id == sha and ref.mime == "image/webp"
    blob = client.get(f"/pub/{pub_id}/{ref.sha256}").content
    data, _kind = keyframes.read_image(ctx, s.id, sha)
    assert pf.open_image(pub_id, ref, blob, key) == data
    assert "hunter2" not in m.model_dump_json()

    d = client.get(f"/api/sessions/{s.id}/publication/defaults").json()
    p = client.post(
        f"/api/sessions/{s.id}/publication/preview", json={**d, "keyframes": [kf.id]}
    ).json()
    assert p["images"][0]["preview_url"] == f"/api/sessions/{s.id}/keyframes/{kf.id}/image"
    assert p["frames"][0]["image"] == sha


def test_a_frame_whose_image_is_gone_is_refused_before_the_job(client, ctx):
    s, (kf, _) = _with_frames(ctx)
    keyframes.image_path(ctx, s.id, kf.image[:64]).unlink()
    r = client.put(
        f"/api/sessions/{s.id}/publication", json={"where": "local", "keyframes": [kf.id]}
    )
    assert r.status_code in (400, 409, 422), r.text
