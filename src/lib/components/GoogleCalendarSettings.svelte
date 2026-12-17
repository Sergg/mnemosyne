<script lang="ts">
	import {
		connectGoogleCalendar,
		disconnectGoogleCalendar,
		getGoogleCalendarStatus,
		getSettings,
		listGoogleCalendars,
		updateSettings
	} from '$lib/api/backend.js';
	import { openLink } from '$lib/app/externalLink.js';
	import { toastState } from '$lib/stores/toast.svelte.js';
	import type { GoogleCalendar, GoogleCalendarStatus } from '$lib/types/index.js';

	// The calendar source "google" (backend services/google_calendar.py): Google Calendar's API
	// after a Google sign-in of its own (read-only calendar access, not Drive's). The OAuth client
	// is the app's one Google client, shared with Google Drive (Settings → Notes).
	let {
		chosen = $bindable(''), // calendar_google_calendars: comma-separated ids, blank = primary
		showCalendars = true
	}: { chosen?: string | null; showCalendars?: boolean } = $props();

	let status = $state<GoogleCalendarStatus | null>(null);
	let unavailable = $state(false); // not the owner of this computer
	let calendars = $state<GoogleCalendar[] | null>(null);
	let listError = $state('');
	let clientId = $state('');
	let secret = $state('');
	let busy = $state(false);
	let waiting = $state(false); // the browser is open for the sign-in
	let showHelp = $state(false);

	const inputClass =
		'w-full bg-gray-800 border border-gray-700 rounded px-2 py-1 text-sm text-gray-200 placeholder-gray-600 focus:outline-none focus:border-blue-500';
	const chosenIds = $derived((chosen ?? '').split(',').map((x) => x.trim()).filter(Boolean));

	async function load() {
		try {
			status = await getGoogleCalendarStatus();
			unavailable = false;
		} catch {
			status = null;
			unavailable = true;
			return;
		}
		if (!status.configured) {
			const s = await getSettings().catch(() => null);
			clientId = s?.values.gdrive_client_id ?? '';
		}
		if (status.connected && showCalendars) await loadCalendars();
	}

	async function loadCalendars() {
		calendars = null;
		listError = '';
		try {
			calendars = await listGoogleCalendars();
		} catch (e) {
			calendars = [];
			listError = e instanceof Error ? e.message.replace(/^\d+: /, '') : 'Could not read the calendars';
		}
	}

	$effect(() => {
		void load();
	});

	async function saveClient() {
		busy = true;
		try {
			await updateSettings({ gdrive_client_id: clientId.trim(), gdrive_client_secret: secret.trim() });
			secret = '';
			await load();
		} catch (e) {
			toastState.error(e instanceof Error ? e.message.replace(/^\d+: /, '') : 'Could not save');
		} finally {
			busy = false;
		}
	}

	async function connect() {
		try {
			if (status && !status.configured) await saveClient();
			const { url } = await connectGoogleCalendar();
			await openLink(url);
			waiting = true;
			// The sign-in finishes in the browser: look until it is done (at most 5 minutes).
			for (let i = 0; i < 150 && waiting; i++) {
				await new Promise((r) => setTimeout(r, 2000));
				const st = await getGoogleCalendarStatus().catch(() => null);
				if (st?.connected) {
					status = st;
					toastState.success(`Google Calendar connected${st.email ? ` as ${st.email}` : ''}`);
					if (showCalendars) await loadCalendars();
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
		if (!confirm('Sign out of Google Calendar? Meetings will no longer come from it.')) return;
		status = await disconnectGoogleCalendar().catch(() => status);
		calendars = null;
	}

	function toggle(id: string) {
		const next = chosenIds.includes(id) ? chosenIds.filter((c) => c !== id) : [...chosenIds, id];
		chosen = next.join(',');
	}
</script>

{#if unavailable}
	<p class="text-xs text-gray-500">Only this computer's owner can sign in to Google Calendar.</p>
{:else if status === null}
	<p class="text-xs text-gray-500">Checking Google Calendar…</p>
{:else}
	<div class="space-y-2" aria-label="Google Calendar">
		<p class="text-xs text-gray-500">
			Reads your meetings through the Google Calendar API, for accounts whose admin turned off the secret iCal
			address. Read-only, and a sign-in of its own (Google Drive is not part of it). It uses the app's Google OAuth
			client, the same one as Google Drive (Settings → Notes); the <strong class="text-gray-400">Google Calendar API</strong>
			must be turned on in that Cloud project.
		</p>
		{#if !status.configured}
			<div class="grid grid-cols-1 gap-2 md:grid-cols-2">
				<label>
					<span class="block text-xs text-gray-400 mb-1">OAuth client ID</span>
					<input bind:value={clientId} placeholder="….apps.googleusercontent.com" class={inputClass} />
				</label>
				<label>
					<span class="block text-xs text-gray-400 mb-1">Client secret</span>
					<input type="password" bind:value={secret} placeholder="GOCSPX-…" class={inputClass} />
				</label>
			</div>
		{/if}
		<div class="flex flex-wrap items-center gap-2">
			{#if status.connected}
				<span class="text-xs text-green-400">Signed in{status.email ? ` as ${status.email}` : ''}</span>
				<button onclick={disconnect} class="px-2 py-1 text-xs rounded text-gray-400 hover:text-red-400">Sign out</button>
			{:else}
				<button
					onclick={connect}
					disabled={busy || waiting || (!status.configured && !(clientId.trim() && secret.trim()))}
					class="px-3 py-1 text-sm rounded bg-blue-600 hover:bg-blue-700 text-white disabled:bg-gray-700 disabled:text-gray-500"
				>{waiting ? 'Waiting for the browser…' : 'Sign in with Google'}</button>
			{/if}
			<button onclick={() => (showHelp = !showHelp)} class="text-xs text-gray-500 hover:text-gray-300">Where do I get the client ID?</button>
		</div>
		{#if showHelp}
			<ol class="list-decimal pl-5 text-xs text-gray-400 space-y-1">
				<li>Google Cloud console → a project (your company's, or a new one) → APIs &amp; Services → Library → enable <b>Google Calendar API</b> (and Google Drive API if you also send meetings to Drive).</li>
				<li>OAuth consent screen: user type <b>Internal</b> for a Workspace domain (no review needed), add the scope <code>…/auth/calendar.readonly</code>.</li>
				<li>Credentials → Create credentials → OAuth client ID → Application type <b>Desktop app</b>. Copy the client ID and secret here.</li>
				<li>Sign in: the browser asks you to allow reading your calendars; it comes back to this computer.</li>
			</ol>
		{/if}
		{#if status.connected && showCalendars}
			{#if calendars === null}
				<p class="text-xs text-gray-500">Looking for calendars…</p>
			{:else if listError}
				<p class="text-xs text-amber-300">{listError}</p>
			{:else if calendars.length > 0}
				<ul class="space-y-1">
					{#each calendars as c (c.id)}
						<li>
							<label class="flex items-center gap-2 text-sm text-gray-300">
								<input type="checkbox" checked={chosenIds.includes(c.id)} onchange={() => toggle(c.id)} class="rounded border-gray-600 bg-gray-800" />
								{c.name}
								{#if c.primary}<span class="text-xs text-gray-500">· primary</span>{/if}
							</label>
						</li>
					{/each}
				</ul>
				<p class="text-xs text-gray-500">Leave all unticked to use your primary calendar.</p>
			{/if}
			<button onclick={loadCalendars} class="text-xs text-gray-500 hover:text-gray-300">Look again</button>
		{/if}
	</div>
{/if}
