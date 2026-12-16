<script lang="ts">
	import type { SettingsUpdate } from '$lib/types/index.js';
	import { forgetRememberedVideo } from '$lib/api/backend.js';
	import { toastState } from '$lib/stores/toast.svelte.js';
	import { videoState } from '$lib/stores/video.svelte.js';
	import { kindLabel } from '$lib/video/timeline.js';

	// Settings → Recording → Video: saved with the rest of the form (SettingsPanel's Save). How long
	// video is kept is in Storage, beside the audio's period.
	let { form = $bindable(), locked }: { form: SettingsUpdate; locked: (field: string) => boolean } = $props();

	$effect(() => {
		void videoState.loadDoctor();
	});
	const doctor = $derived(videoState.doctor);

	const ENCODERS: [string, string][] = [
		['auto', 'Automatic (the best this computer has)'],
		['nvenc', 'NVIDIA (NVENC)'],
		['vaapi', 'Intel / AMD (VA-API)'],
		['qsv', 'Intel (Quick Sync, Windows)'],
		['amf', 'AMD (AMF, Windows)'],
		['videotoolbox', 'Apple (VideoToolbox)'],
		['software', 'Software (x264, uses the CPU)']
	];
	const ENCODER_NAME: Record<string, string> = { nvenc: 'NVIDIA', vaapi: 'VA-API', qsv: 'Quick Sync', amf: 'AMF', videotoolbox: 'VideoToolbox', software: 'software' };

	async function forget(kind?: string) {
		try {
			await forgetRememberedVideo(kind);
			await videoState.loadRemembered();
			toastState.success(kind ? `The ${kindLabel(kind).toLowerCase()} source is forgotten` : 'Remembered sources forgotten');
		} catch (e) {
			toastState.error(e instanceof Error ? e.message.replace(/^\d+: /, '') : 'Could not forget them');
		}
	}

	const inputClass =
		'bg-gray-800 border border-gray-700 rounded px-2 py-1.5 text-sm text-gray-200 disabled:opacity-60 w-full';
	const labelClass = 'block text-xs text-gray-500 mb-1';
	const check = 'rounded border-gray-600 bg-gray-800';
</script>

<section aria-label="Video settings">
	<h3 class="text-lg font-semibold text-gray-200 mb-1">Video</h3>
	<p class="text-xs text-gray-500 mb-3">
		Record the screen beside the audio: a window, one screen or all monitors. The audio never waits for the video; if the
		video cannot start, the meeting is recorded without it. Key frames are pictures of moments you mark, read and described for
		the summary.
	</p>
	{#if doctor}
		{#if doctor.team_server}
			<p class="mb-3 text-xs text-amber-300/80">A team server records no video.</p>
		{:else if !doctor.kinds.length}
			<p class="mb-3 text-xs text-amber-300/80">
				Video is not possible on this computer{doctor.missing.length ? `: install ${doctor.missing.join(', ')}` : ''}{doctor.error ? ` (${doctor.error})` : ''}.
			</p>
		{:else}
			<p class="mb-3 text-xs text-gray-500">
				This computer can record: {doctor.kinds.map(kindLabel).join(', ')}{doctor.encoders.length ? ` · encoders: ${doctor.encoders.map((e) => ENCODER_NAME[e] ?? e).join(', ')}` : ''}{doctor.missing.length ? ` · missing: ${doctor.missing.join(', ')}` : ''}.
			</p>
		{/if}
		{#if !doctor.playback_h264}
			<p class="mb-3 text-xs text-amber-300/80">This window cannot play H.264 video: recorded video will not play here until the GStreamer plugins for it (gst-libav) are installed.</p>
		{/if}
	{/if}
	<div class="grid grid-cols-2 gap-3">
		<label>
			<span class={labelClass}>Record video by default</span>
			<select bind:value={form.video_default} disabled={locked('video_default')} class={inputClass}>
				<option value="off">Off</option>
				<option value="window">A window</option>
				<option value="monitor">One screen</option>
				<option value="all_monitors">All monitors</option>
			</select>
		</label>
		<label>
			<span class={labelClass}>Frames per second</span>
			<select bind:value={form.video_fps} disabled={locked('video_fps')} class={inputClass}>
				{#each [5, 10, 15, 30] as fps (fps)}
					<option value={fps}>{fps}{fps === 10 ? ' (enough for slides and screens)' : ''}</option>
				{/each}
			</select>
		</label>
		<label class="col-span-2">
			<span class="flex items-center gap-2">
				<input type="checkbox" bind:checked={form.video_remember_source} disabled={locked('video_remember_source')} class={check} />
				<span class="text-sm text-gray-300">Remember the source I choose, and use it again without asking</span>
			</span>
			<span class="block text-[11px] text-gray-600 mt-1">
				Automatic recordings record video only from a remembered source; without one you are told and can choose.
			</span>
		</label>
		{#if videoState.remembered.length}
			<div class="col-span-2 text-xs text-gray-400 space-y-1">
				{#each videoState.remembered as r (r.kind)}
					<div class="flex items-center gap-2">
						<span>{kindLabel(r.kind)}{r.label ? `: ${r.label}` : ''}</span>
						<button type="button" onclick={() => forget(r.kind)} class="text-gray-500 hover:text-red-400">forget</button>
					</div>
				{/each}
				<button type="button" onclick={() => forget()} class="text-blue-400 hover:text-blue-300">Forget remembered sources</button>
			</div>
		{/if}
		<label>
			<span class={labelClass}>Quality</span>
			<select bind:value={form.video_quality} disabled={locked('video_quality')} class={inputClass}>
				<option value="small">Small files</option>
				<option value="balanced">Balanced</option>
				<option value="sharp">Sharp (larger files)</option>
			</select>
		</label>
		<label>
			<span class={labelClass}>Encoder</span>
			<select bind:value={form.video_encoder} disabled={locked('video_encoder')} class={inputClass}>
				{#each ENCODERS as [value, name] (value)}
					<option {value} disabled={value !== 'auto' && !!doctor && !doctor.encoders.includes(value)}>{name}</option>
				{/each}
			</select>
		</label>
		<label>
			<span class={labelClass}>Largest width (pixels, 0 = automatic)</span>
			<input type="number" min="0" max="7680" step="2" bind:value={form.video_max_width} disabled={locked('video_max_width')} class={inputClass} />
		</label>
		<label class="flex items-center gap-2 self-end pb-1.5">
			<input type="checkbox" bind:checked={form.video_cursor} disabled={locked('video_cursor')} class={check} />
			<span class="text-sm text-gray-300">Show the mouse pointer</span>
		</label>
		<p class="col-span-2 text-[11px] text-gray-600 -mt-1">How long video is kept is set under Storage (General), beside the audio.</p>

		<h4 class="col-span-2 text-sm font-semibold text-gray-300 mt-2">Key frames</h4>
		<label class="flex items-center gap-2 col-span-2">
			<input type="checkbox" bind:checked={form.bookmark_snaps_frame} disabled={locked('bookmark_snaps_frame')} class={check} />
			<span class="text-sm text-gray-300">A bookmark while video records also keeps a key frame</span>
		</label>
		<label class="flex items-center gap-2 col-span-2">
			<input type="checkbox" bind:checked={form.keyframe_ocr} disabled={locked('keyframe_ocr')} class={check} />
			<span class="text-sm text-gray-300">Read the text on key frames</span>
		</label>
		<label>
			<span class={labelClass}>Describe key frames</span>
			<select bind:value={form.keyframe_describe} disabled={locked('keyframe_describe')} class={inputClass}>
				<option value="auto">With a vision model, when there is one</option>
				<option value="off">Off</option>
			</select>
		</label>
		<label>
			<span class={labelClass}>Vision model (provider/model, blank = the summary provider's)</span>
			<input type="text" bind:value={form.vision_model} disabled={locked('vision_model') || form.keyframe_describe === 'off'} placeholder="e.g. ollama/qwen2.5vl:7b" class={inputClass} />
		</label>
		<p class="col-span-2 text-[11px] text-gray-600 -mt-1">Local-only meetings never go to a cloud model; text read from a frame is redacted like the transcript first.</p>
		<label class="flex items-center gap-2 col-span-2">
			<input type="checkbox" bind:checked={form.keyframe_auto_suggest} disabled={locked('keyframe_auto_suggest')} class={check} />
			<span class="text-sm text-gray-300">Suggest frames where the slide changes (after the recording; you keep or hide them)</span>
		</label>
	</div>
</section>
