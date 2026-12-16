<script lang="ts">
	import { getDrivePlan, getJob, uploadToDrive } from '$lib/api/backend.js';
	import { openLink } from '$lib/app/externalLink.js';
	import { jobsState } from '$lib/stores/jobs.svelte.js';
	import { sessionState } from '$lib/stores/session.svelte.js';
	import { toastState } from '$lib/stores/toast.svelte.js';
	import type { DrivePlan } from '$lib/types/index.js';

	// "Send to Google Drive" (backend services/gdrive.py): the meeting's video, audio and transcript
	// into <root>/<client>/, the client folder shared read-only with the configured readers.
	const session = $derived(sessionState.activeSession);
	let plan = $state<DrivePlan | null>(null);
	let client = $state('');
	let failed = $state(''); // the last upload's error
	let done = $state<{ url: string; folder: string } | null>(null);

	const job = $derived(session ? jobsState.active(session.id, 'gdrive_upload') : null);
	const pct = $derived(job?.progress != null ? Math.round(job.progress * 100) : null);
	const KIND: Record<string, string> = { video: 'video', audio: 'audio', transcript: 'transcript' };

	// Reload what would be sent when the meeting, its files or a finished upload change.
	$effect(() => {
		const id = session?.id;
		void session?.video_segments?.length;
		void session?.audio_file;
		void session?.transcript?.length;
		if (!id) return;
		getDrivePlan(id)
			.then((p) => {
				if (sessionState.activeSession?.id !== id) return;
				plan = p;
				client = p.client;
			})
			.catch(() => (plan = null)); // not this computer's owner: no button
	});
	$effect(() => {
		void session?.id;
		failed = '';
		done = null;
	});

	async function send() {
		if (!session || !plan) return;
		failed = '';
		done = null;
		const id = session.id;
		try {
			const { job_id } = await uploadToDrive(id, client.trim() === plan.client ? '' : client.trim());
			// Wait for the job here: its progress shows through jobsState meanwhile.
			for (;;) {
				await new Promise((r) => setTimeout(r, 1500));
				const j = await getJob(job_id).catch(() => null);
				if (!j || j.status === 'queued' || j.status === 'running') continue;
				if (sessionState.activeSession?.id !== id) return;
				if (j.status === 'completed') {
					const r = j.result as { url: string; folder: string; files: number; shared: string[] };
					done = { url: r.url, folder: r.folder };
					const sharedNote = r.shared?.length ? `, shared with ${r.shared.join(', ')}` : '';
					toastState.success(`${r.files} file${r.files === 1 ? '' : 's'} sent to ${r.folder}${sharedNote}`);
				} else {
					failed = j.error || 'The upload stopped';
				}
				return;
			}
		} catch (e) {
			failed = e instanceof Error ? e.message.replace(/^\d+: /, '') : 'Could not start the upload';
		}
	}
</script>

{#if session && plan?.configured}
	<div class="mb-6 border-b border-gray-800 pb-6" aria-label="Google Drive">
		<h3 class="mb-2 text-sm font-medium text-gray-300">Google Drive</h3>
		{#if plan.reason}
			<p class="text-xs text-gray-500">{plan.reason}.</p>
		{:else}
			<p class="mb-2 text-xs text-gray-500">
				Sends {plan.files.map((f) => KIND[f.kind] ?? f.kind).join(', ')} into the client folder{#if plan.viewers.length}, readable by {plan.viewers.join(', ')}{/if}. Sending again replaces the files.
			</p>
			<div class="flex flex-wrap items-center gap-2">
				<label class="flex items-center gap-2 text-xs text-gray-400">
					Client folder
					<input
						bind:value={client}
						disabled={!!job}
						class="w-56 bg-gray-800 border border-gray-700 rounded px-2 py-1 text-sm text-gray-200 focus:outline-none focus:border-blue-500"
					/>
				</label>
				<button
					onclick={send}
					disabled={!!job || !client.trim()}
					class="px-3 py-1 text-sm rounded bg-blue-600 hover:bg-blue-700 text-white disabled:bg-gray-700 disabled:text-gray-400"
				>
					{#if job}Sending{pct !== null ? ` ${pct}%` : '…'}{:else}Send to Google Drive{/if}
				</button>
				{#if done}
					<button onclick={() => done && openLink(done.url)} class="text-xs text-indigo-400 hover:text-indigo-300">Open {done.folder} in Drive</button>
				{/if}
			</div>
			{#if job?.message}<p class="mt-1 text-[11px] text-gray-500">{job.message}</p>{/if}
			{#if failed}<p class="mt-1 text-xs text-red-400">{failed}</p>{/if}
		{/if}
	</div>
{/if}
