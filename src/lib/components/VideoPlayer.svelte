<script lang="ts">
	import { untrack } from 'svelte';
	import type { SessionDetail } from '$lib/types/index.js';
	import { attachVideo, deleteSessionVideo, moveVideo, videoUrl } from '$lib/api/backend.js';
	import { audioState } from '$lib/stores/audio.svelte.js';
	import { canChange } from '$lib/app/access.js';
	import { takeKeyframe } from '$lib/app/controller.svelte.js';
	import { withReason } from '$lib/app/records.js';
	import { playerState } from '$lib/stores/player.svelte.js';
	import { sessionState } from '$lib/stores/session.svelte.js';
	import { toastState } from '$lib/stores/toast.svelte.js';
	import { videoState } from '$lib/stores/video.svelte.js';
	import { kindLabel, localTime, nextAfter, ordered, segmentAt } from '$lib/video/timeline.js';

	// The meeting's screen video. The audio is the timeline and the video follows it (muted): the
	// audio player's position, play/pause and rate. Without playable audio the video plays by itself.
	const session = $derived(sessionState.activeSession);
	const segments = $derived(ordered(session?.video_segments ?? []));
	const follows = $derived(playerState.available);
	const mine = $derived(canChange(session));

	let el = $state<HTMLVideoElement>();
	let ready = $state(false);
	let failed = $state(false);
	// Created on demand, like the audio element (a broken media stack crashed WebKit on load).
	let opened = $state(false);
	// Without audio to follow: the segment chosen and the time within it.
	let ownSegment = $state<string | null>(null);
	let ownTime = $state(0);

	let lastSession: string | null = null;
	$effect(() => {
		const id = session?.id ?? null;
		if (id !== lastSession) {
			lastSession = id;
			opened = false;
			ownSegment = null;
			ownTime = 0;
			failed = false;
		}
	});

	const shown = $derived(opened || (follows && playerState.wanted));
	// While the seek bar is dragged: the time under the thumb (the video shows it, the audio
	// seeks once on release: an Ogg seek is a search through the file).
	let scrub = $state<number | null>(null);
	const t = $derived(
		scrub ??
			(follows
				? playerState.meetingTime
				: (segments.find((s) => s.id === ownSegment)?.offset ?? segments[0]?.offset ?? 0) + ownTime)
	);
	// The meeting's timeline as far as there is audio or video.
	const total = $derived(
		Math.max(
			follows ? playerState.offset + playerState.duration : 0,
			...segments.map((s) => s.offset + Math.max(0, s.duration))
		)
	);
	let big = $state(false);
	const current = $derived(
		follows ? segmentAt(segments, t) : (segments.find((s) => s.id === ownSegment) ?? segments[0] ?? null)
	);
	const src = $derived(session && current ? videoUrl(session.id, current.id) : null);
	const frameStep = $derived(1 / Math.max(1, Math.min(60, (current?.fps ?? 0) || 10)));
	const next = $derived(current ? null : nextAfter(segments, t));

	// A new file: wait for its metadata before seeking in it.
	$effect(() => {
		void src;
		ready = false;
		failed = false;
	});

	// Follow the audio. Paused (or dragging): the exact frame of the time. Playing: every
	// animation frame against the audio element's own clock (timeupdate comes only ~4 times a
	// second, and the old 0.35 s tolerance left the picture that much behind for good). Small
	// drift is taken up by the rate, in steps (each rate change costs the pipeline a little),
	// a large one (a jump) by a seek.
	$effect(() => {
		if (!el || !ready || !current || !follows) return;
		const video = el;
		const seg = current;
		if (scrub !== null || !playerState.playing) {
			if (!video.paused) video.pause();
			const want = localTime(seg, t);
			if (Math.abs(video.currentTime - want) > 0.02) video.currentTime = want;
			return;
		}
		let stopped = false;
		let raf = 0;
		let rateAt = 0;
		const base = playerState.rate;
		const start = localTime(seg, untrack(() => playerState.exactMeetingTime()));
		if (Math.abs(video.currentTime - start) > 0.1) video.currentTime = start;
		video.playbackRate = base;
		const step = () => {
			if (stopped) return;
			const want = localTime(seg, playerState.exactMeetingTime());
			const drift = video.currentTime - want; // > 0: the picture is ahead
			if (!playerState.running) {
				if (!video.paused) video.pause();
			} else {
				if (Math.abs(drift) > 1) video.currentTime = want;
				else if (!video.seeking && performance.now() - rateAt > 400) {
					const nudge = Math.abs(drift) < 0.03 ? 0 : Math.round(Math.max(-0.25, Math.min(0.25, drift * 0.8)) * 20) / 20;
					const rate = base * (1 - nudge);
					if (Math.abs(video.playbackRate - rate) > 0.001) {
						video.playbackRate = rate;
						rateAt = performance.now();
					}
				}
				if (video.paused && !video.seeking) void video.play().catch(() => {});
			}
			raf = requestAnimationFrame(step);
		};
		raf = requestAnimationFrame(step);
		return () => {
			stopped = true;
			cancelAnimationFrame(raf);
		};
	});

	/** Go to a moment of the meeting, keeping play or pause. */
	function seekTo(at: number) {
		const to = Math.max(0, Math.min(at, total || at));
		if (follows) playerState.seekMeeting(to, playerState.playing);
		else {
			const seg = segmentAt(segments, to) ?? nextAfter(segments, to);
			if (!seg) return;
			ownSegment = seg.id;
			ownTime = Math.max(0, to - seg.offset);
			if (el && current?.id === seg.id) el.currentTime = ownTime;
		}
		opened = true;
	}

	/** The moment shown now, as exactly as the players know it. */
	function exactNow(): number {
		if (scrub !== null) return scrub;
		if (follows) return playerState.exactMeetingTime();
		return current && el ? current.offset + el.currentTime : t;
	}

	function stepFrames(n: number) {
		if (follows && playerState.playing) playerState.toggle();
		else if (!follows && el && !el.paused) el.pause();
		seekTo(exactNow() + n * frameStep);
	}

	function onKey(e: KeyboardEvent) {
		const tag = (e.target as HTMLElement | null)?.tagName ?? '';
		if (/^(INPUT|SELECT|TEXTAREA)$/.test(tag) || e.ctrlKey || e.metaKey || e.altKey) return;
		if (tag === 'BUTTON' && (e.key === ' ' || e.key === 'Enter')) return; // the button's own click
		const now = exactNow();
		if (e.key === ' ' || e.key === 'k') {
			if (follows) playerState.toggle();
			else if (el) void (el.paused ? el.play() : el.pause());
		} else if (e.key === 'ArrowLeft') seekTo(now - (e.shiftKey ? 1 : 5));
		else if (e.key === 'ArrowRight') seekTo(now + (e.shiftKey ? 1 : 5));
		else if (e.key === 'j') seekTo(now - 10);
		else if (e.key === 'l') seekTo(now + 10);
		else if (e.key === ',') stepFrames(-1);
		else if (e.key === '.') stepFrames(1);
		else if (e.key === 'Home') seekTo(0);
		else if (e.key === 'f') big = !big;
		else return;
		e.preventDefault();
	}

	// The time box: click it and type a time to go there.
	let typing = $state<string | null>(null);
	function goTyped() {
		const at = typing === null ? null : parseClock(typing);
		typing = null;
		if (at === null) {
			toastState.error('Give the time as m:ss or h:mm:ss, for example 12:30.5');
			return;
		}
		seekTo(at);
	}
	const RATES = [0.75, 1, 1.25, 1.5, 2];

	function open() {
		opened = true;
		if (follows && !playerState.playing) playerState.toggle();
	}

	function pick(id: string) {
		const seg = segments.find((s) => s.id === id);
		if (!seg) return;
		if (follows) playerState.seekMeeting(seg.offset, playerState.playing);
		else {
			ownSegment = id;
			ownTime = 0;
		}
		opened = true;
	}

	async function removeVideo() {
		const s = session;
		if (!s || !confirm(`Delete the screen video of "${s.name}"? The audio, transcript and key frames are kept.`)) return;
		try {
			let updated: SessionDetail | null = null;
			if (!(await withReason(async (reason) => (updated = await deleteSessionVideo(s.id, reason))))) return;
			if (updated) sessionState.update(updated);
			else await sessionState.refreshActive();
			toastState.success('Video deleted; the audio is kept');
		} catch (e) {
			toastState.error(e instanceof Error ? e.message.replace(/^\d+: /, '') : 'Could not delete the video');
		}
	}

	// A video file of this call (Zoom, Meet, OBS...) put beside the audio; placed by its sound.
	const canAttach = $derived(
		!!session &&
			mine &&
			!session.origin &&
			!session.shared_from &&
			!!session.audio_file &&
			!(audioState.isRecording && audioState.activeSessionId === session.id)
	);
	let picker = $state<HTMLInputElement>();
	let uploading = $state<number | null>(null);

	async function attach(file: File | undefined) {
		const s = session;
		if (!s || !file) return;
		uploading = 0;
		try {
			await attachVideo(s.id, file, { onProgress: (f) => (uploading = f) });
			toastState.info(`Attaching ${file.name}: matching it to the meeting's sound…`);
		} catch (e) {
			toastState.error(e instanceof Error ? e.message.replace(/^\d+: /, '') : 'Could not attach the video');
		} finally {
			uploading = null;
			if (picker) picker.value = '';
		}
	}

	/** "1:05", "65", "1:02:03" → seconds; null when it is not a time. */
	function parseClock(text: string): number | null {
		const bits = text.trim().replace(/,/g, '.').split(':').map((b) => Number(b));
		if (!bits.length || bits.some((b) => !Number.isFinite(b) || b < 0)) return null;
		return bits.reduce((acc, b) => acc * 60 + b, 0);
	}

	async function move() {
		const s = session;
		const seg = current;
		if (!s || !seg) return;
		const answer = prompt('Where does this video start in the meeting? (m:ss.s)', fine(seg.offset));
		if (answer === null) return;
		const at = parseClock(answer);
		if (at === null) {
			toastState.error('Give the time as m:ss, for example 1:05');
			return;
		}
		try {
			await moveVideo(s.id, seg.id, at);
			await sessionState.refreshActive();
			if (follows) playerState.seekMeeting(at, playerState.playing);
		} catch (e) {
			toastState.error(e instanceof Error ? e.message.replace(/^\d+: /, '') : 'Could not move the video');
		}
	}

	const clock = (sec: number) => `${Math.floor(sec / 60)}:${String(Math.floor(sec % 60)).padStart(2, '0')}`;
	/** "1:02:03.4" / "12:30.4": tenths for the exact place. */
	const fine = (sec: number) => {
		const v = Math.max(0, sec);
		const h = Math.floor(v / 3600);
		const m = Math.floor((v % 3600) / 60);
		const rest = (v % 60).toFixed(1).padStart(4, '0');
		return h ? `${h}:${String(m).padStart(2, '0')}:${rest}` : `${m}:${rest}`;
	};
	const segName = (s: (typeof segments)[number]) =>
		`${clock(s.offset)} · ${s.label || kindLabel(s.kind)}`;
</script>

<input
	bind:this={picker}
	type="file"
	accept="video/*,.mp4,.mkv,.webm,.mov,.m4v,.avi,.3gp"
	class="hidden"
	onchange={(e) => void attach((e.currentTarget as HTMLInputElement).files?.[0])}
/>
{#if session && !segments.length && canAttach}
	<div class="mb-3 flex items-center gap-2 text-xs text-gray-500">
		{#if uploading !== null}
			<span>Uploading the video… {Math.round(uploading * 100)}%</span>
		{:else}
			<button
				onclick={() => picker?.click()}
				class="px-2 py-0.5 rounded bg-gray-800 hover:bg-gray-700 border border-gray-700 text-gray-300"
				title="A recording of this call with its picture (Zoom, Meet, OBS…): placed where its sound matches the meeting's"
			>Attach a video of this call…</button>
		{/if}
	</div>
{:else if session && segments.length}
	<!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
	<section
		class="mb-3 rounded-lg border border-gray-800 bg-gray-900/60 p-2 space-y-2 focus:outline-none focus-visible:ring-1 focus-visible:ring-sky-700"
		aria-label="Video"
		tabindex="0"
		onkeydown={onKey}
	>
		<div class="relative overflow-hidden rounded bg-black aspect-video mx-auto {big ? 'max-h-[85vh]' : 'max-h-[55vh]'}" style:aspect-ratio={current?.width && current?.height ? `${current.width} / ${current.height}` : undefined}>
			{#if !current}
				<p class="absolute inset-0 flex flex-col items-center justify-center gap-1 text-sm text-gray-500">
					No video was recorded here
					{#if next}
						<button onclick={() => pick(next.id)} class="text-xs text-blue-400 hover:text-blue-300">Video from {clock(next.offset)}</button>
					{/if}
				</p>
			{:else if !shown}
				<button onclick={open} class="absolute inset-0 flex items-center justify-center gap-2 text-sm text-gray-300 hover:text-white" title="Play the meeting with its video">
					<span class="w-10 h-10 rounded-full bg-gray-800/80 border border-gray-600 flex items-center justify-center">▶</span>
					Show the video
				</button>
			{:else if failed}
				<p class="absolute inset-0 flex items-center justify-center px-4 text-center text-sm text-gray-500">
					{videoState.doctor && !videoState.doctor.playback_h264
						? 'This window cannot play H.264 video: install the GStreamer plugins for it (gst-libav).'
						: 'The video cannot be played here.'}
				</p>
			{:else}
				<!-- svelte-ignore a11y_media_has_caption -->
				<video
					bind:this={el}
					{src}
					muted
					playsinline
					preload="metadata"
					controls={!follows}
					class="h-full w-full"
					onclick={() => follows && playerState.toggle()}
					onloadedmetadata={() => {
						ready = true;
						if (current && el) el.currentTime = follows ? localTime(current, t) : ownTime;
					}}
					ontimeupdate={() => {
						if (!follows && el) ownTime = el.currentTime;
					}}
					onerror={() => {
						failed = true;
						void videoState.loadDoctor();
					}}
				></video>
			{/if}
		</div>
		{#if follows && shown}
			<div class="flex items-center gap-2 text-xs text-gray-400">
				<button
					onclick={() => playerState.toggle()}
					class="w-7 h-7 rounded-full bg-gray-800 hover:bg-gray-700 border border-gray-700 text-gray-200 flex items-center justify-center"
					title="Play / pause (Space)"
					aria-label={playerState.playing ? 'Pause' : 'Play'}
				>{playerState.playing ? '❚❚' : '▶'}</button>
				<button onclick={() => seekTo(exactNow() - 5)} class="px-1 hover:text-gray-100" title="Back 5 s (←, Shift+← 1 s)">−5</button>
				<button onclick={() => stepFrames(-1)} class="px-1 hover:text-gray-100" title="Previous frame (,)" aria-label="Previous frame">◂|</button>
				<button onclick={() => stepFrames(1)} class="px-1 hover:text-gray-100" title="Next frame (.)" aria-label="Next frame">|▸</button>
				<button onclick={() => seekTo(exactNow() + 5)} class="px-1 hover:text-gray-100" title="Forward 5 s (→, Shift+→ 1 s)">+5</button>
				<div class="relative flex-1 flex items-center">
					{#if total > 0}
						{#each segments as s (s.id)}
							<span
								class="pointer-events-none absolute top-1/2 h-1 -translate-y-1/2 rounded bg-sky-900/70"
								style:left="{(s.offset / total) * 100}%"
								style:width="{(Math.max(0, s.duration) / total) * 100}%"
							></span>
						{/each}
						{#each session.keyframes ?? [] as kf (kf.id)}
							<span class="pointer-events-none absolute top-1/2 h-3 w-0.5 -translate-y-1/2 bg-amber-400/80" style:left="{(kf.at / total) * 100}%"></span>
						{/each}
					{/if}
					<input
						type="range"
						min="0"
						max={total || 0}
						step="0.05"
						value={t}
						oninput={(e) => {
							scrub = Number((e.currentTarget as HTMLInputElement).value);
							opened = true;
						}}
						onchange={(e) => {
							const at = Number((e.currentTarget as HTMLInputElement).value);
							scrub = null;
							seekTo(at);
						}}
						aria-label="Position in the meeting"
						class="relative w-full accent-sky-500 bg-transparent"
					/>
				</div>
				{#if typing !== null}
					<!-- svelte-ignore a11y_autofocus -->
					<input
						bind:value={typing}
						autofocus
						onkeydown={(e) => {
							if (e.key === 'Enter') goTyped();
							else if (e.key === 'Escape') typing = null;
						}}
						onblur={() => (typing = null)}
						class="w-24 rounded border border-gray-700 bg-gray-800 px-1 py-0.5 font-mono text-gray-100"
						aria-label="Go to a time (m:ss)"
					/>
				{:else}
					<button
						onclick={() => (typing = fine(exactNow()))}
						class="font-mono text-gray-300 hover:text-white tabular-nums"
						title="Type a time to go to it"
					>{fine(t)} / {clock(total)}</button>
				{/if}
				<select
					value={String(playerState.rate)}
					onchange={(e) => playerState.setRate(Number((e.currentTarget as HTMLSelectElement).value))}
					aria-label="Playback speed"
					class="bg-gray-800 border border-gray-700 rounded px-1 py-0.5 text-xs text-gray-300"
				>
					{#each RATES as r (r)}<option value={String(r)}>{r}×</option>{/each}
				</select>
				<button onclick={() => (big = !big)} class="px-1 hover:text-gray-100" title="{big ? 'Smaller' : 'Larger'} video (f)">{big ? '⤡' : '⤢'}</button>
			</div>
		{/if}
		<div class="flex flex-wrap items-center gap-2 text-xs text-gray-500">
			{#if current}
				<span class="truncate" title="Part {current.part + 1}">{current.label || kindLabel(current.kind)}{current.width ? ` · ${current.width}×${current.height}` : ''}</span>
			{/if}
			{#if segments.length > 1}
				<select
					value={current?.id ?? ''}
					onchange={(e) => pick((e.currentTarget as HTMLSelectElement).value)}
					aria-label="Video segment"
					class="bg-gray-800 border border-gray-700 rounded px-1.5 py-0.5 text-xs text-gray-300"
				>
					{#if !current}<option value="">No video here</option>{/if}
					{#each segments as s (s.id)}
						<option value={s.id}>{segName(s)}</option>
					{/each}
				</select>
			{/if}
			<span class="flex-1"></span>
			{#if mine && current}
				<button
					onclick={() => void takeKeyframe(exactNow())}
					class="px-2 py-0.5 rounded bg-gray-800 hover:bg-gray-700 border border-gray-700 text-sky-300"
					title="Keep the frame at {fine(t)} as a key frame (from the video file, full quality)"
				>Mark this frame</button>
			{/if}
			{#if canAttach && current}
				<button onclick={move} class="px-2 py-0.5 text-gray-500 hover:text-gray-300" title="Change where this video starts in the meeting">Move…</button>
			{/if}
			{#if canAttach}
				{#if uploading !== null}
					<span>Uploading… {Math.round(uploading * 100)}%</span>
				{:else}
					<button onclick={() => picker?.click()} class="px-2 py-0.5 text-gray-500 hover:text-gray-300" title="Attach another video file of this call">Attach video…</button>
				{/if}
			{/if}
			{#if mine && !session.origin && !session.shared_from}
				<button onclick={removeVideo} class="px-2 py-0.5 text-gray-500 hover:text-red-400" title="Delete the video, keep the audio">Delete video</button>
			{/if}
		</div>
	</section>
{/if}
