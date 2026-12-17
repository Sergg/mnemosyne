/**
 * Screen video beside the audio (backend audio/video.py, routes/video.py): what this computer can
 * record, the kind chosen for the next recording, and the state of the video of the recording in
 * progress. The recording itself is audioState's; this store only follows the session it is told.
 */
import type {
  BackendEvent,
  RememberedSource,
  VideoDoctor,
  VideoKind,
  VideoRequest,
  VideoSources,
  VideoState
} from '$lib/types/index.js';
import * as api from '$lib/api/backend.js';
import { wsState } from './websocket.svelte.js';

export type RecordedKind = Exclude<VideoKind, 'off'>;
export const VIDEO_KINDS: RecordedKind[] = ['window', 'monitor', 'all_monitors'];

/** macOS: where Screen Recording is allowed. */
export const MAC_SCREEN_SETTINGS = 'x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture';

class VideoStore {
  /** What this computer can record (cached for the window's life; `loadDoctor(true)` asks again). */
  doctor = $state<VideoDoctor | null>(null);
  /** The doctor could not be asked (an older backend): no video control. */
  doctorFailed = $state(false);
  /** A Mac lists its displays; Linux leaves the choice to the system's dialog. */
  sources = $state<VideoSources | null>(null);
  remembered = $state<RememberedSource[]>([]);
  /** Settings: the default kind (also what automatic recordings use) and "remember the source". */
  defaultKind = $state<VideoKind>('off');
  rememberSource = $state(false);
  /** The kind chosen for the next recording made by hand, and on a Mac its display. */
  choice = $state<VideoKind>('off');
  displayId = $state<string | null>(null);
  /** Windows: the window chosen for a `window` recording (its HWND); null = the remembered or topmost one. */
  windowId = $state<string | null>(null);
  #chosen = false;
  #doctorRun: Promise<void> | null = null;

  /** The recording whose video is shown, and its video's last state. */
  sessionId = $state<string | null>(null);
  state = $state<VideoState | null>(null);
  busy = $state(false);

  /** Told about every `video_state` of the followed recording (the controller shows notices). */
  onChange: ((state: VideoState) => void) | null = null;
  #unsubscribe: (() => void) | null = null;

  listen() {
    this.#unsubscribe?.();
    this.#unsubscribe = wsState.onMessage((raw) => {
      const msg = raw as BackendEvent;
      if (msg.type !== 'video_state' || msg.session_id !== this.sessionId) return;
      const { type: _t, session_id: _s, ...state } = msg;
      this.state = state;
      this.onChange?.(state);
    });
  }

  /** Any kind can be recorded here (a team server, or a computer without the packages: none). */
  get possible(): boolean {
    return !!this.doctor && !this.doctor.team_server && this.doctor.kinds.length > 0;
  }

  can(kind: VideoKind): boolean {
    return kind === 'off' || (!!this.doctor && this.doctor.kinds.includes(kind));
  }

  /** The system will ask what to share (Linux portal, nothing remembered for this kind). */
  asks(kind: VideoKind): boolean {
    if (kind === 'off' || !this.doctor?.portal) return false;
    return !(this.rememberSource && this.remembered.some((r) => r.kind === kind));
  }

  /** The video of the followed recording records or is starting. */
  get active(): boolean {
    return this.state?.state === 'recording' || this.state?.state === 'starting';
  }

  async loadDoctor(force = false) {
    if (this.#doctorRun && !force) return this.#doctorRun;
    this.#doctorRun = (async () => {
      try {
        const [doctor, settings] = await Promise.all([api.getVideoDoctor(), api.getSettings()]);
        this.doctor = doctor;
        this.doctorFailed = false;
        this.applySettings(settings.values.video_default ?? 'off', settings.values.video_remember_source ?? false);
        if (doctor.kinds.length && !doctor.team_server) {
          this.sources = await api.getVideoSources().catch(() => null);
          await this.loadRemembered();
        }
      } catch {
        this.doctorFailed = true;
        this.#doctorRun = null; // asked again next time
      }
    })();
    return this.#doctorRun;
  }

  async loadRemembered() {
    try {
      this.remembered = await api.getRememberedVideo();
    } catch {
      this.remembered = []; // not this computer's owner: nothing remembered to show
    }
  }

  /** The settings changed: a choice not made by hand follows the default. */
  applySettings(defaultKind: VideoKind, remember: boolean) {
    this.defaultKind = defaultKind;
    this.rememberSource = remember;
    if (!this.#chosen) this.choice = this.can(defaultKind) ? defaultKind : 'off';
  }

  choose(kind: VideoKind) {
    this.#chosen = true;
    this.choice = kind;
  }

  /** What to send with a start: the choice made by hand, or for an automatic recording the
   * default (recorded only from a remembered source, never with a dialog). Null: no video. */
  request(auto = false): VideoRequest | null {
    if (!this.possible) return null;
    const kind = auto ? this.defaultKind : this.choice;
    if (kind === 'off' || !this.can(kind)) return null;
    if (auto) return { kind, auto: true };
    return {
      kind,
      auto: false,
      remember: this.rememberSource,
      ...(this.displayId && kind === 'monitor' ? { source_id: this.displayId } : {}),
      ...(this.windowId && kind === 'window' ? { source_id: this.windowId } : {})
    };
  }

  /** Ask again which windows are open (Windows lists them; they come and go). */
  async reloadSources() {
    this.sources = await api.getVideoSources().catch(() => this.sources);
    if (this.windowId && !this.sources?.windows.some((w) => w.id === this.windowId)) this.windowId = null;
  }

  /** Follow a recording's video (its start answer, or the active list after a reconnect). */
  follow(sessionId: string, state: VideoState | null | undefined) {
    this.sessionId = sessionId;
    this.state = state ?? null;
    // A remembered source may have been added by this start.
    if (state && this.rememberSource) void this.loadRemembered();
  }

  /** Ask the backend how the followed recording's video stands (after a reconnect or a restart). */
  async refresh(sessionId: string) {
    try {
      const active = (await api.getActiveRecordings()).find((a) => a.session_id === sessionId);
      if (active) this.follow(sessionId, active.video ?? null);
    } catch {
      /* the next event brings it */
    }
  }

  /** Record from another source (or start video in a recording without it). */
  /** Start the screen in a recording that has no video (it was started with audio only). */
  async startIn(sessionId: string, kind?: RecordedKind): Promise<VideoState | null> {
    if (this.sessionId !== sessionId) {
      this.sessionId = sessionId;
      this.state = null;
    }
    return this.switchSource(kind);
  }

  async switchSource(kind?: RecordedKind, sourceId?: string): Promise<VideoState | null> {
    const sid = this.sessionId;
    if (!sid || this.busy) return null;
    this.busy = true;
    try {
      const next = kind ?? this.recordedKind();
      const state = await api.switchVideo(sid, { kind: next, ...(sourceId ? { source_id: sourceId } : {}) });
      if (this.sessionId === sid) this.state = state;
      return state;
    } finally {
      this.busy = false;
    }
  }

  async stop(): Promise<void> {
    const sid = this.sessionId;
    if (!sid || this.busy) return;
    this.busy = true;
    try {
      const state = await api.stopVideo(sid);
      if (this.sessionId === sid) this.state = state;
    } finally {
      this.busy = false;
    }
  }

  /** The kind of the followed recording's video, else the choice, else a screen. */
  recordedKind(): RecordedKind {
    const k = this.state?.kind as VideoKind | undefined;
    if (k && k !== 'off' && VIDEO_KINDS.includes(k)) return k;
    if (this.choice !== 'off') return this.choice;
    return this.defaultKind !== 'off' ? this.defaultKind : 'monitor';
  }
}

export const videoState = new VideoStore();
