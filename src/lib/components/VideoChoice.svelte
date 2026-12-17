<script lang="ts">
	import type { VideoKind } from '$lib/types/index.js';
	import { audioState } from '$lib/stores/audio.svelte.js';
	import { teamMemberState } from '$lib/stores/teamMember.svelte.js';
	import { videoState, VIDEO_KINDS } from '$lib/stores/video.svelte.js';
	import { kindLabel } from '$lib/video/timeline.js';

	// Before a recording: whether the screen is recorded too, and what of it. Only the kinds this
	// computer can record are offered (the backend's doctor); a team server records none.
	let { disabled = false }: { disabled?: boolean } = $props();

	$effect(() => {
		void videoState.loadDoctor();
	});

	const doctor = $derived(videoState.doctor);
	const displays = $derived(videoState.sources?.displays ?? []);
	const windows = $derived(videoState.sources?.windows ?? []);
	const options: VideoKind[] = ['off', ...VIDEO_KINDS];
</script>

<!-- A recording streamed to the team goes through the laptop recorder, which records no video. -->
{#if doctor && !doctor.team_server && !(teamMemberState.joined && teamMemberState.destination === 'team-host')}
	<div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs" aria-label="Video">
		<span class="text-gray-400">Video</span>
		<div class="flex rounded border border-gray-700 overflow-hidden" role="radiogroup" aria-label="Record the screen">
			{#each options as kind (kind)}
				<button
					type="button"
					role="radio"
					aria-checked={videoState.choice === kind}
					disabled={disabled || audioState.isRecording || !videoState.can(kind)}
					onclick={() => videoState.choose(kind)}
					title={videoState.can(kind) ? undefined : 'Not possible on this computer'}
					class="px-2 py-1 border-l border-gray-700 first:border-l-0 disabled:opacity-40 disabled:cursor-not-allowed
						{videoState.choice === kind ? 'bg-blue-900/60 text-blue-100' : 'text-gray-400 hover:bg-gray-800 hover:text-gray-200'}"
				>{kind === 'off' ? 'Off' : kindLabel(kind)}</button>
			{/each}
		</div>
		{#if videoState.choice === 'monitor' && displays.length > 1}
			<select
				value={videoState.displayId ?? ''}
				onchange={(e) => (videoState.displayId = (e.currentTarget as HTMLSelectElement).value || null)}
				disabled={disabled || audioState.isRecording}
				aria-label="Which display"
				class="bg-gray-800 border border-gray-700 rounded px-1.5 py-1 text-xs text-gray-300"
			>
				<option value="">Main display</option>
				{#each displays as d (d.id)}
					<option value={d.id}>{d.name || `Display ${d.id}`}</option>
				{/each}
			</select>
		{/if}
		{#if videoState.choice === 'window' && windows.length}
			<select
				value={videoState.windowId ?? ''}
				onfocus={() => void videoState.reloadSources()}
				onchange={(e) => (videoState.windowId = (e.currentTarget as HTMLSelectElement).value || null)}
				disabled={disabled || audioState.isRecording}
				aria-label="Which window"
				class="max-w-64 bg-gray-800 border border-gray-700 rounded px-1.5 py-1 text-xs text-gray-300"
			>
				<option value="">The remembered or frontmost window</option>
				{#each windows as w (w.id)}
					<option value={w.id}>{w.name || `Window ${w.id}`}</option>
				{/each}
			</select>
		{/if}
		{#if !videoState.possible}
			<span class="text-gray-500">
				Video is not possible on this computer{doctor.missing.length ? `: install ${doctor.missing.join(', ')}` : doctor.error ? ` (${doctor.error})` : ''}.
			</span>
		{:else if videoState.asks(videoState.choice)}
			<span class="text-gray-500">When you start, the system asks what to share.</span>
		{/if}
	</div>
{/if}
