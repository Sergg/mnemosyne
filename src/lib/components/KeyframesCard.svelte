<script lang="ts">
	import type { Keyframe } from '$lib/types/index.js';
	import { deleteKeyframe, keyframeImageUrl, recognizeKeyframes, updateKeyframe } from '$lib/api/backend.js';
	import { canChange } from '$lib/app/access.js';
	import { jobsState } from '$lib/stores/jobs.svelte.js';
	import { playerState } from '$lib/stores/player.svelte.js';
	import { sessionState } from '$lib/stores/session.svelte.js';
	import { toastState } from '$lib/stores/toast.svelte.js';

	// The meeting's key frames: moments of the screen video kept as pictures, read (OCR) and
	// described for the summary. Suggested ones (a slide changed) wait to be kept or hidden.
	const session = $derived(sessionState.activeSession);
	const frames = $derived([...(session?.keyframes ?? [])].sort((a, b) => a.at - b.at));
	const mine = $derived(canChange(session));
	const reading = $derived(session ? jobsState.active(session.id, 'keyframes') : null);

	let editing = $state<string | null>(null);
	let draft = $state('');
	let busy = $state(false);

	const clock = (s: number) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
	const message = (e: unknown, fallback: string) => (e instanceof Error ? e.message.replace(/^\d+: /, '') : fallback);

	/** Go to the frame's moment: the transcript line and both players. */
	function seek(at: number) {
		if (!session) return;
		const idx = session.transcript.findLastIndex((seg) => seg.start <= at + 0.5);
		if (session.transcript.length) sessionState.pendingOpen = { sessionId: session.id, idx: idx < 0 ? 0 : idx };
		if (playerState.available) playerState.seekMeeting(at, false);
	}

	async function change(kf: Keyframe, update: Parameters<typeof updateKeyframe>[2], fallback: string) {
		if (!session) return;
		busy = true;
		try {
			await updateKeyframe(session.id, kf.id, update);
			await sessionState.refreshActive();
		} catch (e) {
			toastState.error(message(e, fallback));
		} finally {
			busy = false;
		}
	}

	function startEdit(kf: Keyframe) {
		editing = kf.id;
		draft = kf.note;
	}

	async function saveNote(kf: Keyframe) {
		if (editing !== kf.id) return;
		editing = null;
		if (draft.trim() === kf.note) return;
		await change(kf, { note: draft.trim() }, 'Could not save the note');
	}

	async function remove(kf: Keyframe, hide = false) {
		if (!session) return;
		if (!hide && !confirm(`Delete the key frame at ${clock(kf.at)}?`)) return;
		busy = true;
		try {
			await deleteKeyframe(session.id, kf.id);
			await sessionState.refreshActive();
		} catch (e) {
			toastState.error(message(e, 'Could not delete the frame'));
		} finally {
			busy = false;
		}
	}

	async function readAgain() {
		if (!session) return;
		try {
			const { job_id } = await recognizeKeyframes(session.id);
			toastState.info(job_id ? 'Reading the key frames again' : 'Nothing to read');
		} catch (e) {
			toastState.error(message(e, 'Could not read the frames again'));
		}
	}

	// One frame at full size: fitted to the window, or 1:1 (click the picture) to read small text.
	let viewing = $state<string | null>(null);
	let actual = $state(false);
	const viewed = $derived(frames.find((f) => f.id === viewing) ?? null);
	function view(kf: Keyframe) {
		viewing = kf.id;
		actual = false;
	}
	function viewNext(n: number) {
		const i = frames.findIndex((f) => f.id === viewing);
		const next = frames[i + n];
		if (next) view(next);
	}
	function onViewerKey(e: KeyboardEvent) {
		if (!viewing) return;
		if (e.key === 'Escape') viewing = null;
		else if (e.key === 'ArrowRight') viewNext(1);
		else if (e.key === 'ArrowLeft') viewNext(-1);
		else return;
		e.preventDefault();
	}

	function focusEnd(node: HTMLInputElement) {
		node.focus();
		node.select();
	}
</script>

{#if session && frames.length}
	<section class="mb-3 space-y-2" aria-label="Key frames">
		<div class="flex items-center gap-3">
			<h3 class="text-xs font-semibold uppercase tracking-wide text-gray-400">Key frames <span class="text-gray-600">({frames.length})</span></h3>
			{#if reading}
				<span class="text-xs text-gray-500">{reading.message || 'Reading the frames…'}</span>
			{/if}
			<span class="flex-1"></span>
			{#if mine}
				<button
					onclick={readAgain}
					disabled={!!reading}
					class="text-xs text-gray-500 hover:text-gray-200 disabled:opacity-50"
					title="Read the text on every frame and describe it again"
				>Read again</button>
			{/if}
		</div>
		<div class="flex gap-3 overflow-x-auto pb-2">
			{#each frames as kf (kf.id)}
				{@const suggested = kf.origin === 'suggested'}
				<article
					class="w-60 flex-shrink-0 rounded-lg border bg-gray-900/60 p-2 space-y-1.5 text-xs {suggested ? 'border-dashed border-gray-700 opacity-60' : 'border-gray-800'}"
					aria-label="Key frame at {clock(kf.at)}"
				>
					<div class="group relative">
						<button onclick={() => (kf.image ? view(kf) : seek(kf.at))} class="block w-full overflow-hidden rounded bg-black" title={kf.image ? 'Open at full size' : `Go to ${clock(kf.at)}`}>
							{#if kf.image}
								<img src={keyframeImageUrl(session.id, kf)} alt={kf.note || `Screen at ${clock(kf.at)}`} loading="lazy" class="aspect-video w-full object-contain" />
							{:else}
								<span class="flex aspect-video items-center justify-center text-gray-600">No picture</span>
							{/if}
						</button>
						{#if kf.image}
							<span class="pointer-events-none absolute right-1 top-1 rounded bg-black/70 px-1 text-[10px] text-gray-300 opacity-0 group-hover:opacity-100">⤢ {kf.image.split('@')[1] ?? ''}</span>
						{/if}
					</div>
					<div class="flex items-center gap-2">
						<button onclick={() => seek(kf.at)} class="rounded-full bg-gray-800 px-2 py-0.5 font-mono text-sky-300 hover:bg-gray-700" title="Go to this moment">{clock(kf.at)}</button>
						{#if kf.origin === 'bookmark'}<span class="text-amber-400/80" title="Taken with a bookmark">🔖</span>{/if}
						{#if suggested}<span class="text-gray-500">Suggested</span>{/if}
						<span class="flex-1"></span>
						{#if mine && !suggested}
							<button onclick={() => remove(kf)} disabled={busy} class="px-1 text-gray-600 hover:text-red-400" aria-label="Delete the key frame at {clock(kf.at)}" title="Delete">✕</button>
						{/if}
					</div>
					{#if suggested && mine}
						<div class="flex gap-2">
							<button onclick={() => change(kf, { accept: true }, 'Could not keep the frame')} disabled={busy} class="rounded bg-gray-800 px-2 py-0.5 text-gray-200 hover:bg-gray-700">Accept</button>
							<button onclick={() => remove(kf, true)} disabled={busy} class="px-2 py-0.5 text-gray-500 hover:text-gray-300">Hide</button>
						</div>
					{/if}
					{#if editing === kf.id}
						<input
							bind:value={draft}
							use:focusEnd
							onkeydown={(e) => {
								if (e.key === 'Enter') void saveNote(kf);
								else if (e.key === 'Escape') editing = null;
							}}
							onblur={() => void saveNote(kf)}
							placeholder="A note for this frame"
							aria-label="Note for the frame at {clock(kf.at)}"
							class="w-full rounded border border-gray-700 bg-gray-800 px-1.5 py-0.5 text-xs text-gray-100"
						/>
					{:else if mine && !suggested}
						<button onclick={() => startEdit(kf)} class="block w-full text-left {kf.note ? 'text-gray-200' : 'text-gray-600'} hover:text-gray-100" title="Edit the note">
							{kf.note || 'Add a note…'}
						</button>
					{:else if kf.note}
						<p class="text-gray-200">{kf.note}</p>
					{/if}
					{#if kf.description}
						<p class="text-gray-400">{kf.description}</p>
					{/if}
					{#if kf.ocr_text}
						<details>
							<summary class="cursor-pointer text-gray-500 hover:text-gray-300">Text on screen</summary>
							<pre class="mt-1 max-h-32 overflow-y-auto whitespace-pre-wrap font-sans text-gray-300">{kf.ocr_text}</pre>
						</details>
					{:else if kf.ocr_text === null && reading}
						<p class="text-gray-600">Reading…</p>
					{/if}
					{#if kf.recognized_with}
						<p class="text-[10px] text-gray-600">Read with {kf.recognized_with}</p>
					{/if}
				</article>
			{/each}
		</div>
	</section>
{/if}

<svelte:window onkeydown={onViewerKey} />
{#if session && viewed?.image}
	<div class="fixed inset-0 z-50 flex flex-col bg-black/95" role="dialog" aria-modal="true" aria-label="Key frame at {clock(viewed.at)}">
		<div class="flex items-center gap-3 px-3 py-2 text-xs text-gray-300">
			<span class="font-mono text-sky-300">{clock(viewed.at)}</span>
			<span class="truncate">{viewed.note}</span>
			<span class="text-gray-500">{viewed.image.split('@')[1] ?? ''}</span>
			<span class="flex-1"></span>
			<button onclick={() => viewNext(-1)} class="px-2 hover:text-white" aria-label="Previous frame" title="Previous (←)">‹</button>
			<button onclick={() => viewNext(1)} class="px-2 hover:text-white" aria-label="Next frame" title="Next (→)">›</button>
			<button onclick={() => (actual = !actual)} class="px-2 hover:text-white">{actual ? 'Fit' : '1:1'}</button>
			<button
				onclick={() => {
					const at = viewed?.at ?? 0;
					viewing = null;
					seek(at);
				}}
				class="px-2 hover:text-white"
			>Go to this moment</button>
			<a href={keyframeImageUrl(session.id, viewed)} download class="px-2 hover:text-white">Download</a>
			<button onclick={() => (viewing = null)} class="px-2 text-lg leading-none hover:text-white" aria-label="Close" title="Close (Esc)">✕</button>
		</div>
		<div class="flex-1 overflow-auto {actual ? '' : 'flex items-center justify-center'}">
			<button onclick={() => (actual = !actual)} class="block {actual ? 'cursor-zoom-out' : 'cursor-zoom-in m-auto'}" title={actual ? 'Fit to the window' : 'Actual size'}>
				<img
					src={keyframeImageUrl(session.id, viewed)}
					alt={viewed.note || `Screen at ${clock(viewed.at)}`}
					class={actual ? 'max-w-none' : 'max-h-[calc(100vh-3rem)] max-w-full object-contain'}
				/>
			</button>
		</div>
	</div>
{/if}
