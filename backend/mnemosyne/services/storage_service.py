"""Disk usage and audio retention. Only audio is ever removed; transcripts, summaries,
notes and the images in them stay (retention and "delete audio" leave notes_media/<id>)."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from ..models.base import ApiModel
from ..models.session import SessionSummary
from ..storage.sqlite import SessionRepository

logger = logging.getLogger(__name__)


class SessionUsage(ApiModel):
    session_id: str
    name: str
    created_at: datetime
    audio_bytes: int  # its recordings folder, the video in it included
    media_bytes: int  # the images in the meeting's notes (kept when its audio is deleted)
    has_transcript: bool
    video_bytes: int = 0  # of audio_bytes, the screen video (audio/video.py)
    keyframes_bytes: int = 0  # key frame images (kept when audio or video is deleted)


class StorageReport(ApiModel):
    data_dir: str
    recordings_bytes: int
    notes_media_bytes: int
    database_bytes: int
    sessions_with_audio: int
    retention_days: int
    largest: list[SessionUsage]
    video_bytes: int = 0  # of recordings_bytes, the screen video
    keyframes_bytes: int = 0
    video_retention_days: int = 0


class CleanupResult(ApiModel):
    dry_run: bool
    sessions: list[SessionUsage]
    freed_bytes: int


class ErasureNotSealed(Exception):
    """The seal of an audio deletion could not be made, so nothing was deleted. The message is a
    plain reason for the person (services/records.py `seal_erasure`)."""


# Run before a meeting's audio goes: (session id, who, why, log) -> None, raising ErasureNotSealed.
# `log()` writes (once) the deletion's entry in the deletion log and returns its id.
EraseHook = Callable[[str, str, str, Callable[[], int]], None]


def dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def is_video_file(path: Path) -> bool:
    """A saved video segment (`video-<part>-<seg>.mp4[.enc]`) or one being recorded
    (`<rec>_video_<seg>.mp4`, its log)."""
    name = path.name
    return name.startswith("video-") or "_video_" in name


def video_size(folder: Path) -> int:
    if not folder.is_dir():
        return 0
    return sum(f.stat().st_size for f in folder.iterdir() if f.is_file() and is_video_file(f))


class StorageService:
    def __init__(
        self,
        repo: SessionRepository,
        data_dir: Path,
        recordings_dir: Path,
        notes_media_dir: Path | None = None,
    ):
        self.repo = repo
        self.data_dir = data_dir
        self.recordings_dir = recordings_dir
        self.notes_media_dir = notes_media_dir or data_dir / "notes_media"
        self.keyframes_dir = data_dir / "keyframes"
        # Set by AppContext.build: seals the erasure of the audio before it goes (records v2).
        self.before_erase: EraseHook | None = None
        # Set by AppContext: called with the session id once its audio is gone (the narrations
        # of the meeting's text go with it, services/narration.py `forget_meeting`).
        self.after_erase: Callable[[str], None] | None = None

    def _usage(self, s: SessionSummary) -> SessionUsage:
        return SessionUsage(
            session_id=s.id,
            name=s.name,
            created_at=s.created_at,
            audio_bytes=dir_size(self.recordings_dir / s.id),
            media_bytes=dir_size(self.notes_media_dir / s.id),
            has_transcript=s.has_transcript,
            video_bytes=video_size(self.recordings_dir / s.id),
            keyframes_bytes=dir_size(self.keyframes_dir / s.id),
        )

    def report(
        self, retention_days: int, top: int = 15, video_retention_days: int = 0
    ) -> StorageReport:
        usages = [self._usage(s) for s in self.repo.list_summaries() if not s.origin]
        with_audio = [u for u in usages if u.audio_bytes > 0]
        db = sum(p.stat().st_size for p in self.data_dir.glob("mnemosyne.db*") if p.is_file())
        return StorageReport(
            data_dir=str(self.data_dir),
            recordings_bytes=dir_size(self.recordings_dir),
            notes_media_bytes=dir_size(self.notes_media_dir),
            database_bytes=db,
            sessions_with_audio=len(with_audio),
            retention_days=retention_days,
            largest=sorted(with_audio, key=lambda u: u.audio_bytes + u.media_bytes, reverse=True)[
                :top
            ],
            video_bytes=sum(u.video_bytes for u in usages),
            keyframes_bytes=dir_size(self.keyframes_dir),
            video_retention_days=video_retention_days,
        )

    def delete_audio(
        self,
        session_id: str,
        reason: str = "manual",
        *,
        by: str = "",
        role: str = "",
        detail: str = "",
        deletion: int | None = None,
    ) -> int:
        """Remove a session's audio files and references. Returns bytes freed. The images in its
        notes (notes_media/<id>) stay.

        Before anything goes, the erasure is sealed (`before_erase`: the files' plaintext digests
        stay in the record) and the deletion is entered in the deletion log (`by`, `role`, `detail`
        = why, as the person gave it; `deletion` when the caller already logged it). Raises
        ErasureNotSealed, with nothing deleted, when the seal cannot be made. `reason` is only
        what the meeting's history says ("manual", "retention")."""
        session = self.repo.get(session_id)
        if session is None:
            raise KeyError(session_id)
        logged: list[int] = [] if deletion is None else [deletion]

        def log() -> int:
            if not logged:
                logged.append(self.repo.log_deletion(session, "audio", by, role, detail))
            return logged[0]

        if self.before_erase is not None:
            self.before_erase(session_id, by, detail, log)
        log()
        folder = self.recordings_dir / session_id
        freed = dir_size(folder)
        if not self.repo.clear_audio(session_id):
            raise KeyError(session_id)
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
        try:  # the meeting's history says where its audio went (services/history.py)
            self.repo.add_event(
                session_id, "audio_deleted", None, {"bytes": freed, "reason": reason}
            )
        except Exception:
            logger.warning("Could not log the audio deletion of %s", session_id, exc_info=True)
        if self.after_erase is not None:
            try:
                self.after_erase(session_id)
            except Exception:
                logger.warning("Cleanup after erasing %s's audio failed", session_id, exc_info=True)
        logger.info("Deleted audio for session %s (%d bytes)", session_id, freed)
        return freed

    def delete_video(
        self,
        session_id: str,
        reason: str = "manual",
        *,
        by: str = "",
        role: str = "",
        detail: str = "",
    ) -> int:
        """Remove only a meeting's screen video (its audio and key frames stay), sealed and logged
        like an audio deletion. Returns bytes freed; raises ErasureNotSealed with nothing
        deleted."""
        session = self.repo.get(session_id)
        if session is None:
            raise KeyError(session_id)
        files = [Path(v.path) for v in session.video_segments if v.path]
        logged: list[int] = []

        def log() -> int:
            if not logged:
                logged.append(self.repo.log_deletion(session, "video", by, role, detail))
            return logged[0]

        if self.before_erase is not None:
            self.before_erase(session_id, by, detail, log, files=files)
        log()
        folder = self.recordings_dir / session_id
        freed = video_size(folder)
        self.repo.set_video_segments(session_id, [])
        for f in folder.iterdir() if folder.is_dir() else []:
            if f.is_file() and is_video_file(f):
                f.unlink(missing_ok=True)
        try:
            self.repo.add_event(
                session_id, "video_deleted", None, {"bytes": freed, "reason": reason}
            )
        except Exception:
            logger.warning("Could not log the video deletion of %s", session_id, exc_info=True)
        logger.info("Deleted video for session %s (%d bytes)", session_id, freed)
        return freed

    def expired_video(self, retention_days: int, now: datetime | None = None) -> list[SessionUsage]:
        """Meetings older than the video retention period that still hold video."""
        if retention_days <= 0:
            return []
        cutoff = (now or datetime.now()) - timedelta(days=retention_days)
        return [
            u
            for u in (self._usage(s) for s in self.repo.list_summaries() if s.origin == "")
            if u.created_at < cutoff and u.video_bytes > 0
        ]

    def cleanup_video(
        self, retention_days: int, busy: set[str] | None = None, now: datetime | None = None
    ) -> CleanupResult:
        busy = busy or set()
        done, freed = [], 0
        for u in self.expired_video(retention_days, now):
            if u.session_id in busy:
                continue
            try:
                freed += self.delete_video(
                    u.session_id,
                    reason="retention",
                    by="retention",
                    role="system",
                    detail=f"video older than {retention_days} days",
                )
            except ErasureNotSealed as e:
                logger.warning("Video retention skipped session %s: %s", u.session_id, e)
                continue
            except KeyError:
                continue
            done.append(u)
        return CleanupResult(dry_run=False, sessions=done, freed_bytes=freed)

    def expired(self, retention_days: int, now: datetime | None = None) -> list[SessionUsage]:
        """Transcribed sessions older than the retention period that still hold audio."""
        if retention_days <= 0:
            return []
        cutoff = (now or datetime.now()) - timedelta(days=retention_days)
        return [
            u
            for u in (self._usage(s) for s in self.repo.list_summaries() if s.origin == "")
            if u.has_transcript and u.created_at < cutoff and u.audio_bytes > 0
        ]

    def cleanup(
        self,
        retention_days: int,
        dry_run: bool = False,
        busy: set[str] | None = None,
        now: datetime | None = None,
    ) -> CleanupResult:
        busy = busy or set()
        candidates = [u for u in self.expired(retention_days, now) if u.session_id not in busy]
        freed = 0
        if not dry_run:
            done = []
            for u in candidates:
                try:
                    freed += self.delete_audio(
                        u.session_id,
                        reason="retention",
                        by="retention",
                        role="system",
                        detail=f"older than {retention_days} days",
                    )
                except ErasureNotSealed as e:  # kept this pass; the next one tries again
                    logger.warning("Retention skipped session %s: %s", u.session_id, e)
                    continue
                done.append(u)
            candidates = done
        else:
            freed = sum(u.audio_bytes for u in candidates)
        return CleanupResult(dry_run=dry_run, sessions=candidates, freed_bytes=freed)
