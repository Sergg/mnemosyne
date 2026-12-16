/**
 * Playback state for the active session's audio. The <audio> element lives in
 * AudioPlayer.svelte and registers itself here; the transcript asks to seek.
 */
class PlayerState {
  currentTime = $state(0);
  duration = $state(0);
  playing = $state(false);
  /** The session has audio that can be played. */
  available = $state(false);
  /**
   * The <audio> element exists. It is created on the first play or seek, not when a meeting
   * opens: in the AppImage a broken media stack made WebKit's web process crash (white
   * window) as soon as an <audio> element loaded metadata.
   */
  wanted = $state(false);

  /** Where the playing file starts on the meeting's timeline: 0 for the mixed audio (the joined
   * timeline), a part's offset when one recording's own file is chosen. */
  offset = $state(0);
  /** The playback rate, for followers (the screen video). */
  rate = $state(1);

  /** The playback position on the meeting's timeline (the transcript's, the video's). */
  get meetingTime(): number {
    return this.offset + this.currentTime;
  }

  /** The position on the meeting's timeline read from the element now, between timeupdates
   * (those come about four times a second): for keeping the video in step, a frame's time. */
  exactMeetingTime(): number {
    const t = this.el && !this.el.seeking ? this.el.currentTime : this.currentTime;
    return this.offset + (Number.isFinite(t) ? t : this.currentTime);
  }

  /** Whether the element is playing now (not paused, not waiting for data). */
  get running(): boolean {
    return !!this.el && !this.el.paused && !this.el.seeking && this.el.readyState >= 3;
  }

  setRate(rate: number) {
    if (this.el) this.el.playbackRate = rate;
    this.rate = rate;
  }

  /** The element's duration, or how far it can seek when it does not know it (an Ogg file
   * still loading reports Infinity, which made the seek bar useless). */
  measure() {
    const el = this.el;
    if (!el) return;
    let d = el.duration;
    if (!Number.isFinite(d) && el.seekable.length) d = el.seekable.end(el.seekable.length - 1);
    if (Number.isFinite(d) && d > 0) this.duration = d;
  }

  /** Seek to a time on the meeting's timeline. */
  seekMeeting(t: number, play = true) {
    this.seek(Math.max(0, t - this.offset), play);
  }

  /** Pause when playback reaches this time (a speaker sample); null = play on. */
  stopAt: number | null = null;

  private el: HTMLAudioElement | null = null;
  private pending: { seek: number | null; play: boolean } | null = null;

  attach(el: HTMLAudioElement | null) {
    this.el = el;
  }

  /** Called by AudioPlayer once metadata is loaded: apply the first request. */
  ready() {
    const p = this.pending;
    this.pending = null;
    if (!p || !this.el) return;
    if (p.seek !== null) this.el.currentTime = Math.max(0, p.seek);
    if (p.play) void this.el.play().catch(() => {});
  }

  /** Play [start, end] and pause (a speaker's sample). */
  playRange(start: number, end: number) {
    this.seek(start, true);
    this.stopAt = end;
  }

  /** Called on every timeupdate. */
  timeUpdate(t: number) {
    this.currentTime = t;
    if (this.stopAt !== null && t >= this.stopAt) {
      this.stopAt = null;
      this.el?.pause();
    }
  }

  seek(seconds: number, play = true) {
    this.stopAt = null;
    if (!this.el) {
      this.pending = { seek: seconds, play };
      this.wanted = true;
      return;
    }
    this.el.currentTime = Math.max(0, seconds);
    if (play) void this.el.play().catch(() => {});
  }

  toggle() {
    this.stopAt = null;
    if (!this.el) {
      this.pending = { seek: null, play: true };
      this.wanted = true;
      return;
    }
    if (this.el.paused) void this.el.play().catch(() => {});
    else this.el.pause();
  }

  reset() {
    this.currentTime = 0;
    this.duration = 0;
    this.playing = false;
    this.available = false;
    this.wanted = false;
    this.offset = 0;
    this.rate = 1;
    this.pending = null;
  }
}

export const playerState = new PlayerState();
