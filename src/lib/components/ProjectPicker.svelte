<script lang="ts">
	import { createProject, setSessionProject } from '$lib/api/backend.js';
	import { connectionState } from '$lib/stores/connection.svelte.js';
	import { projectColor, projectsState } from '$lib/stores/projects.svelte.js';
	import { sessionState } from '$lib/stores/session.svelte.js';
	import { toastState } from '$lib/stores/toast.svelte.js';

	// The open meeting's project: where its Obsidian note goes (the project's folder, beside
	// the project note) and its Google Drive folder. Projects are made here or in Projects.
	$effect(() => {
		void projectsState.load();
	});
	const session = $derived(sessionState.activeSession);
	const current = $derived(projectsState.byId(session?.project_id));
	// An archived project stays listed for the meetings that are in it.
	const options = $derived(
		current && current.archived ? [...projectsState.active, current] : projectsState.active
	);
	const inSeries = $derived(!!(current && session?.series && (current.match_series ?? []).includes(session.series)));

	let open = $state(false);
	let adding = $state(false);
	let newName = $state('');
	let busy = $state(false);
	let root = $state<HTMLElement | null>(null);

	function close() {
		open = false;
		adding = false;
		newName = '';
	}

	async function choose(id: string) {
		const s = session;
		if (!s || busy) return;
		busy = true;
		try {
			sessionState.update(await setSessionProject(s.id, id || 'none'));
			close();
			await Promise.all([projectsState.load(true), sessionState.loadSessions()]);
		} catch (err) {
			toastState.error(err instanceof Error ? err.message.replace(/^\d+: /, '') : 'Could not set the project');
		} finally {
			busy = false;
		}
	}

	async function create(e: SubmitEvent) {
		e.preventDefault();
		const name = newName.trim();
		if (!name || busy) return;
		busy = true;
		let id = '';
		try {
			id = (await createProject({ name })).id;
		} catch (err) {
			toastState.error(err instanceof Error ? err.message.replace(/^\d+: /, '') : 'Could not create the project');
		} finally {
			busy = false;
		}
		if (id) await choose(id);
	}

	function focus(el: HTMLInputElement) {
		el.focus();
	}

	const item = 'flex w-full items-center gap-2 px-3 py-1.5 text-left text-gray-200 hover:bg-gray-800 disabled:opacity-50';

	async function forSeries() {
		const s = session;
		if (!s || !current) return;
		try {
			sessionState.update(await setSessionProject(s.id, current.id, true));
			await projectsState.load(true);
			toastState.success(`Later meetings of this series go to “${current.name}”`);
		} catch (err) {
			toastState.error(err instanceof Error ? err.message.replace(/^\d+: /, '') : 'Could not change the project');
		}
	}
</script>

<svelte:window
	onclick={(e) => {
		if (open && root && !e.composedPath().includes(root)) close();
	}}
	onkeydown={(e) => {
		if (open && e.key === 'Escape') close();
	}}
/>

<!-- Projects are this computer's person's (never a team library's, never a member's). -->
{#if session && !session.shared_from && connectionState.ownsPersonal && !connectionState.inTeam}
	<span class="relative inline-flex items-center gap-1" bind:this={root}>
		<button
			onclick={() => (open ? close() : (open = true))}
			aria-expanded={open}
			aria-haspopup="menu"
			title="Project: its Obsidian folder and project note, its Google Drive folder"
			class="inline-flex max-w-44 items-center gap-1.5 rounded border border-gray-800 px-2 py-0.5 {current ? 'text-gray-200' : 'text-gray-500'} hover:text-gray-200"
		>
			{#if current}
				<span class="h-2 w-2 shrink-0 rounded-full" style:background-color={projectColor(current)} aria-hidden="true"></span>
			{/if}
			<span class="truncate">{current ? current.name : 'No project'}</span>
			<span class="text-[10px] text-gray-500" aria-hidden="true">▾</span>
		</button>
		{#if current && session.series && !inSeries}
			<button
				onclick={forSeries}
				class="px-1 text-gray-500 hover:text-gray-200"
				title="Put the later meetings of this calendar series in “{current.name}” too"
			>+ series</button>
		{/if}
		{#if open}
			<div
				class="absolute right-0 top-full z-30 mt-1 w-64 rounded-lg border border-gray-700 bg-gray-900 py-1 text-sm font-normal shadow-xl"
				role="menu"
			>
				<button role="menuitem" class={item} disabled={busy} onclick={() => choose('')}>
					<span class="h-2 w-2 shrink-0 rounded-full border border-gray-600" aria-hidden="true"></span>
					<span class="flex-1 text-gray-400">No project</span>
					{#if !current}<span class="text-blue-300">✓</span>{/if}
				</button>
				{#if options.length}
					<div class="my-1 border-t border-gray-800"></div>
					<div class="max-h-64 overflow-y-auto">
						{#each options as p (p.id)}
							<button role="menuitem" class={item} disabled={busy} onclick={() => choose(p.id)}>
								<span class="h-2 w-2 shrink-0 rounded-full" style:background-color={projectColor(p)} aria-hidden="true"></span>
								<span class="flex-1 truncate">{p.name}{#if p.archived}<span class="text-gray-500"> (archived)</span>{/if}</span>
								{#if current?.id === p.id}<span class="text-blue-300">✓</span>{/if}
							</button>
						{/each}
					</div>
				{/if}
				<div class="my-1 border-t border-gray-800"></div>
				{#if adding}
					<form class="flex items-center gap-1.5 px-2 py-1" onsubmit={create}>
						<input
							use:focus
							bind:value={newName}
							placeholder="Project name"
							aria-label="Name of the new project"
							class="min-w-0 flex-1 rounded border border-gray-700 bg-gray-950 px-2 py-1 text-sm text-gray-100 placeholder:text-gray-600 focus:border-blue-600 focus:outline-none"
						/>
						<button
							type="submit"
							disabled={busy || !newName.trim()}
							class="rounded bg-blue-600 px-2 py-1 text-xs text-white hover:bg-blue-500 disabled:opacity-40"
						>Add</button>
					</form>
				{:else}
					<button role="menuitem" class="{item} text-blue-300" onclick={() => (adding = true)}>
						<span class="w-2 text-center" aria-hidden="true">+</span>
						<span class="flex-1 text-blue-300">New project…</span>
					</button>
				{/if}
			</div>
		{/if}
	</span>
{/if}
