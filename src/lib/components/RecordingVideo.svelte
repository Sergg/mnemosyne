<script lang="ts">
	import { startVideoInRecording, stopVideoOnly, switchVideoSource, takeKeyframe } from '$lib/app/controller.svelte.js';
	import { openLink } from '$lib/app/externalLink.js';
	import { audioState } from '$lib/stores/audio.svelte.js';
	import { MAC_SCREEN_SETTINGS, videoState } from '$lib/stores/video.svelte.js';
	import { kindLabel } from '$lib/video/timeline.js';

	// In the recording pill: the screen video of the recording in progress (what it records, a
	// lost source, a refusal), a Frame button, and a menu to change the source or stop the video.
	const vs = $derived(
		audioState.isRecording && !audioState.satellite && videoState.sessionId === audioState.activeSessionId
			? videoState.state
			: null
	);
	const shown = $derived(!!vs);
	// A recording without video (started with audio only): offer to record the screen too.
	const canStart = $derived(
		audioState.isRecording && !audioState.satellite && !audioState.inBrowser && videoState.possible && !vs
	);
	const name = $derived(vs ? vs.label || kindLabel(vs.kind) || 'Screen' : '');

	let open = $state(false);
	let root = $state<HTMLElement>();

	function run(action: () => unknown) {
		open = false;
		void action();
	}
</script>

<svelte:window
	onclick={(e) => {
		if (open && root && !root.contains(e.target as Node)) open = false;
	}}
	onkeydown={(e) => {
		if (open && e.key === 'Escape') open = false;
	}}
/>

{#if canStart}
	<button
		type="button"
		disabled={videoState.busy}
		onclick={() => void startVideoInRecording()}
		title="Record the screen too; the system asks which. The audio goes on."
		class="rounded border border-gray-700 px-2 py-0.5 text-xs text-gray-300 hover:bg-gray-800 disabled:opacity-50"
	>{videoState.busy ? 'Choosing…' : '+ Screen'}</button>
{/if}

{#if shown && vs}
	<span class="relative flex items-center" bind:this={root}>
		<button
			onclick={() => (open = !open)}
			aria-expanded={open}
			aria-label="Video: {vs.state === 'recording' ? name : vs.state}"
			title={vs.state === 'recording' || vs.state === 'starting' ? `Recording the screen: ${name}` : vs.reason || 'The screen is not recorded'}
			class="flex items-center gap-1 px-2 py-1 max-w-48 {vs.state === 'lost'
				? 'text-amber-300'
				: vs.state === 'failed'
					? 'text-red-300'
					: vs.state === 'stopped'
						? 'text-red-300/70 hover:text-white'
						: 'text-red-200 hover:text-white'}"
			data-testid="video-indicator"
		>
			<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="6" width="14" height="12" rx="2" /><path d="m16 10 6-3v10l-6-3" /></svg>
			<span class="truncate">
				{#if vs.state === 'starting'}Choosing…{:else if vs.state === 'stopped'}Video off{:else if vs.state === 'lost'}Video lost{:else if vs.state === 'failed'}No video{:else}{name}{/if}
			</span>
		</button>
		{#if vs.state === 'recording'}
			<button
				onclick={() => void takeKeyframe()}
				class="px-2 py-1 text-red-200 hover:text-white border-l border-red-800/70"
				title="Keep the frame on screen now as a key frame"
			>Frame</button>
		{/if}
		{#if open}
			<div class="absolute left-0 top-full z-30 mt-1 w-64 rounded-lg border border-gray-700 bg-gray-900 py-1 text-sm shadow-xl" role="menu">
				{#if vs.reason && vs.state !== 'recording'}
					<p class="px-3 py-1.5 text-xs {vs.state === 'lost' ? 'text-amber-300' : 'text-red-300'}">{vs.reason}</p>
				{/if}
				{#if vs.warning}
					<p class="px-3 py-1.5 text-xs text-gray-400">{vs.warning}</p>
				{/if}
				{#if vs.code === 'permission'}
					<button role="menuitem" class="block w-full px-3 py-1.5 text-left text-gray-200 hover:bg-gray-800" onclick={() => run(() => openLink(MAC_SCREEN_SETTINGS))}>
						Open System Settings
					</button>
				{/if}
				<button
					role="menuitem"
					disabled={videoState.busy}
					class="block w-full px-3 py-1.5 text-left text-gray-200 hover:bg-gray-800 disabled:opacity-50"
					onclick={() => run(() => switchVideoSource())}
				>
					{vs.state === 'lost' ? 'Choose another source' : vs.state === 'failed' ? 'Choose a source' : vs.state === 'stopped' ? 'Record the screen again' : 'Change video source'}
					<span class="block text-xs text-gray-500">The audio goes on</span>
				</button>
				{#if vs.state === 'recording' || vs.state === 'starting'}
					<button
						role="menuitem"
						disabled={videoState.busy}
						class="block w-full px-3 py-1.5 text-left text-gray-200 hover:bg-gray-800 disabled:opacity-50"
						onclick={() => run(stopVideoOnly)}
					>Stop video</button>
				{/if}
			</div>
		{/if}
	</span>
{/if}
