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

	const NEW = '__new__';

	async function choose(value: string) {
		const s = session;
		if (!s) return;
		try {
			let id = value;
			if (value === NEW) {
				const name = prompt('Name of the new project')?.trim();
				if (!name) return;
				id = (await createProject({ name })).id;
			}
			sessionState.update(await setSessionProject(s.id, id || 'none'));
			await Promise.all([projectsState.load(true), sessionState.loadSessions()]);
		} catch (err) {
			toastState.error(err instanceof Error ? err.message.replace(/^\d+: /, '') : 'Could not set the project');
		}
	}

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

<!-- Projects are this computer's person's (never a team library's, never a member's). -->
{#if session && !session.shared_from && connectionState.ownsPersonal && !connectionState.inTeam}
	<div class="flex items-center gap-1">
		{#if current}
			<span class="h-2 w-2 rounded-full" style:background-color={projectColor(current)} aria-hidden="true"></span>
		{/if}
		<select
			value={current ? current.id : ''}
			onchange={(e) => {
				const el = e.currentTarget as HTMLSelectElement;
				void choose(el.value);
				if (el.value === NEW) el.value = current ? current.id : '';
			}}
			aria-label="Project"
			title="Project: its Obsidian folder and project note, its Google Drive folder"
			class="max-w-40 bg-transparent border border-gray-800 rounded px-1.5 py-0.5 text-xs {current ? 'text-gray-200' : 'text-gray-500'} hover:text-gray-200"
		>
			<option value="">No project</option>
			{#each options as p (p.id)}<option value={p.id}>{p.name}{p.archived ? ' (archived)' : ''}</option>{/each}
			<option value={NEW}>New project…</option>
		</select>
		{#if current && session.series && !inSeries}
			<button
				onclick={forSeries}
				class="text-xs text-gray-500 hover:text-gray-200 px-1"
				title="Put the later meetings of this calendar series in “{current.name}” too"
			>+ series</button>
		{/if}
	</div>
{/if}
