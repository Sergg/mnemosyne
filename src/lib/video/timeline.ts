/**
 * Where a meeting's screen video is on its timeline (docs/plans/2026-12-14-video-recording.md 6.3).
 * The audio is the timeline; each video segment sits on it at `offset` for `duration` seconds.
 * Parts are never joined for video, so there can be stretches without one.
 */
import type { VideoKind, VideoSegment } from '$lib/types/index.js';

type Seg = Pick<VideoSegment, 'id' | 'part' | 'offset' | 'duration'>;

/** The segments in timeline order. */
export function ordered<T extends Seg>(segments: readonly T[]): T[] {
  return [...segments].sort((a, b) => a.offset - b.offset || a.id.localeCompare(b.id));
}

/** The segment playing at `t` (offset <= t < offset + duration); null where no video was recorded.
 * Two that overlap (should not happen): the one that started later. */
export function segmentAt<T extends Seg>(segments: readonly T[], t: number): T | null {
  let found: T | null = null;
  for (const s of ordered(segments)) {
    if (s.offset <= t && t < s.offset + s.duration) found = s;
  }
  return found;
}

/** Seconds into the segment's own file for meeting time `t` (clamped to the file). */
export function localTime(seg: Seg, t: number): number {
  return Math.min(Math.max(0, t - seg.offset), Math.max(0, seg.duration));
}

/** The next segment that starts after `t`, for "video starts again at …". */
export function nextAfter<T extends Seg>(segments: readonly T[], t: number): T | null {
  return ordered(segments).find((s) => s.offset > t) ?? null;
}

/** The segments of one part (a source switch makes several), in timeline order. */
export function inPart<T extends Seg>(segments: readonly T[], part: number): T[] {
  return ordered(segments).filter((s) => s.part === part);
}

const KIND: Record<VideoKind, string> = {
  off: 'Off',
  window: 'Window',
  monitor: 'Screen',
  all_monitors: 'All monitors'
};

/** "Window", "Screen", "All monitors", "Video file" (an unknown kind as it came). */
export function kindLabel(kind: string): string {
  if (kind === 'file') return 'Video file';
  return KIND[kind as VideoKind] ?? kind;
}
