<script lang="ts">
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
	const t = $derived(
		follows ? playerState.meetingTime : (segments.find((s) => s.id === ownSegment)?.offset ?? segments[0]?.offset ?? 0) + ownTime
	);
	const current = $derived(
		follows ? segmentAt(segments, t) : (segments.find((s) => s.id === ownSegment) ?? segments[0] ?? null)
	);
	const src = $derived(session && current ? videoUrl(session.id, current.id) : null);
	const next = $derived(current ? null : nextAfter(segments, t));

	// A new file: wait for its metadata before seeking in it.
	$effect(() => {
		void src;
		ready = false;
		failed = false;
	});

	// Follow the audio: position (when it drifts), play/pause and rate.
	$effect(() => {
		if (!el || !ready || !current || !follows) return;
		const want = localTime(current, t);
		if (Math.abs(el.currentTime - want) > 0.35) el.currentTime = want;
		if (el.playbackRate !== playerState.rate) el.playbackRate = playerState.rate;
		if (playerState.playing && el.paused) void el.play().catch(() => {});
		else if (!playerState.playing && !el.paused) el.pause();
	});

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
		const bits = text.trim().split(':').map((b) => Number(b));
		if (!bits.length || bits.some((b) => !Number.isFinite(b) || b < 0)) return null;
		return bits.reduce((acc, b) => acc * 60 + b, 0);
	}

	async function move() {
		const s = session;
		const seg = current;
		if (!s || !seg) return;
		const answer = prompt('Where does this video start in the meeting? (m:ss)', clock(seg.offset));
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
	<section class="mb-3 rounded-lg border border-gray-800 bg-gray-900/60 p-2 space-y-2" aria-label="Video">
		<div class="relative overflow-hidden rounded bg-black aspect-video max-h-[55vh] mx-auto" style:aspect-ratio={current?.width && current?.height ? `${current.width} / ${current.height}` : undefined}>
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
					onclick={() => void takeKeyframe(t)}
					class="px-2 py-0.5 rounded bg-gray-800 hover:bg-gray-700 border border-gray-700 text-sky-300"
					title="Keep the frame at {clock(t)} as a key frame"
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
