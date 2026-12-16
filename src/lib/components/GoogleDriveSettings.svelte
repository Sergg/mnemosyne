<script lang="ts">
	import { connectDrive, disconnectDrive, getDriveStatus, getSettings, updateSettings } from '$lib/api/backend.js';
	import { openLink } from '$lib/app/externalLink.js';
	import { toastState } from '$lib/stores/toast.svelte.js';
	import type { DriveStatus } from '$lib/types/index.js';

	// Google Drive for the Export tab's "Send to Google Drive" (backend services/gdrive.py): the
	// OAuth client, the root folder, who may read each client folder, and the sign-in.
	let status = $state<DriveStatus | null>(null);
	let clientId = $state('');
	let secret = $state(''); // blank = keep the saved one
	let secretSet = $state(false);
	let root = $state('');
	let viewers = $state('');
	let saved = $state({ clientId: '', root: '', viewers: '' });
	let busy = $state(false);
	let waiting = $state(false); // the browser is open for the sign-in
	let showHelp = $state(false);

	const inputClass =
		'w-full bg-gray-800 border border-gray-700 rounded px-2 py-1 text-sm text-gray-200 placeholder-gray-600 focus:outline-none focus:border-blue-500';
	const dirty = $derived(
		secret.trim() !== '' || clientId !== saved.clientId || root !== saved.root || viewers !== saved.viewers
	);

	async function load() {
		try {
			const [st, settings] = await Promise.all([getDriveStatus(), getSettings()]);
			status = st;
			const v = settings.values;
			clientId = v.gdrive_client_id ?? '';
			root = v.gdrive_root ?? '';
			viewers = v.gdrive_viewers ?? '';
			secretSet = !!settings.secrets_set?.gdrive_client_secret;
			saved = { clientId, root, viewers };
		} catch {
			status = null; // not the owner of this computer: nothing to show
		}
	}

	$effect(() => {
		void load();
	});

	async function save() {
		busy = true;
		try {
			await updateSettings({
				gdrive_client_id: clientId.trim(),
				gdrive_root: root.trim(),
				gdrive_viewers: viewers.trim(),
				...(secret.trim() ? { gdrive_client_secret: secret.trim() } : {})
			});
			secret = '';
			await load();
			toastState.success('Google Drive settings saved');
		} catch (e) {
			toastState.error(e instanceof Error ? e.message.replace(/^\d+: /, '') : 'Could not save');
		} finally {
			busy = false;
		}
	}

	async function connect() {
		if (dirty) await save();
		try {
			const { url } = await connectDrive();
			await openLink(url);
			waiting = true;
			// The sign-in finishes in the browser: look until it is done (at most 5 minutes).
			for (let i = 0; i < 150 && waiting; i++) {
				await new Promise((r) => setTimeout(r, 2000));
				const st = await getDriveStatus().catch(() => null);
				if (st?.connected) {
					status = st;
					toastState.success(`Google Drive connected${st.email ? ` as ${st.email}` : ''}`);
					break;
				}
			}
		} catch (e) {
			toastState.error(e instanceof Error ? e.message.replace(/^\d+: /, '') : 'Could not start the sign-in');
		} finally {
			waiting = false;
		}
	}

	async function disconnect() {
		if (!confirm('Disconnect Google Drive? Files already sent stay in Drive.')) return;
		await disconnectDrive().catch(() => {});
		await load();
	}
</script>

{#if status}
	<section class="space-y-3 rounded-lg border border-gray-800 p-4" aria-label="Google Drive">
		<div class="flex items-center gap-2">
			<h3 class="text-sm font-medium text-gray-300">Google Drive</h3>
			{#if status.connected}
				<span class="text-xs text-green-400">connected{status.email ? ` as ${status.email}` : ''}</span>
			{:else}
				<span class="text-xs text-gray-500">not connected</span>
			{/if}
		</div>
		<p class="text-xs text-gray-500">
			The Export tab sends a meeting's video, audio and transcript to <em>root folder / client</em>, and gives the
			readers below read-only access to each client folder (once, without an e-mail).
		</p>
		<div class="grid grid-cols-1 gap-3 md:grid-cols-2">
			<label>
				<span class="block text-xs text-gray-400 mb-1">OAuth client ID</span>
				<input bind:value={clientId} placeholder="….apps.googleusercontent.com" class={inputClass} />
			</label>
			<label>
				<span class="block text-xs text-gray-400 mb-1">
					Client secret {#if secretSet}<span class="text-green-500 ml-1">set</span>{/if}
				</span>
				<input type="password" bind:value={secret} placeholder={secretSet ? '•••••••• (leave blank to keep)' : 'GOCSPX-…'} class={inputClass} />
			</label>
			<label>
				<span class="block text-xs text-gray-400 mb-1">Root folder (its link; blank = My Drive)</span>
				<input bind:value={root} placeholder="https://drive.google.com/drive/folders/…" class={inputClass} />
			</label>
			<label>
				<span class="block text-xs text-gray-400 mb-1">Read-only access for (comma separated)</span>
				<input bind:value={viewers} placeholder="service-account@project.iam.gserviceaccount.com" class={inputClass} />
			</label>
		</div>
		<div class="flex flex-wrap items-center gap-2">
			<button onclick={save} disabled={busy || !dirty} class="px-3 py-1 text-sm rounded bg-gray-800 hover:bg-gray-700 border border-gray-700 text-gray-300 disabled:opacity-50">Save</button>
			{#if status.connected}
				<button onclick={disconnect} class="px-3 py-1 text-sm rounded text-gray-400 hover:text-red-400">Disconnect</button>
			{:else}
				<button
					onclick={connect}
					disabled={busy || waiting || !clientId.trim() || !(secretSet || secret.trim())}
					class="px-3 py-1 text-sm rounded bg-blue-600 hover:bg-blue-700 text-white disabled:bg-gray-700 disabled:text-gray-500"
				>{waiting ? 'Waiting for the browser…' : 'Connect Google Drive'}</button>
			{/if}
			<button onclick={() => (showHelp = !showHelp)} class="text-xs text-gray-500 hover:text-gray-300">Where do I get the client ID?</button>
		</div>
		{#if showHelp}
			<ol class="list-decimal pl-5 text-xs text-gray-400 space-y-1">
				<li>Google Cloud console → a project (your company's, or a new one) → APIs &amp; Services → Library → enable <b>Google Drive API</b>.</li>
				<li>OAuth consent screen: user type <b>Internal</b> for a Workspace domain (no review needed), add the scope <code>…/auth/drive</code>.</li>
				<li>Credentials → Create credentials → OAuth client ID → Application type <b>Desktop app</b>. Copy the client ID and secret here.</li>
				<li>Connect: the browser asks you to sign in and allow access; it comes back to this computer.</li>
			</ol>
		{/if}
	</section>
{/if}
