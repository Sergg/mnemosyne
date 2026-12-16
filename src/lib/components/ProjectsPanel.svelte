<script lang="ts">
	import {
		createProject,
		deleteProject,
		getProject,
		listActionItems,
		updateActionItem,
		updateNotesItem,
		updateProject
	} from '$lib/api/backend.js';
	import { connectionState } from '$lib/stores/connection.svelte.js';
	import { projectColor, projectsState } from '$lib/stores/projects.svelte.js';
	import { sessionState } from '$lib/stores/session.svelte.js';
	import { toastState } from '$lib/stores/toast.svelte.js';
	import type { Project, ProjectDetail, ProjectInput, TaskItem } from '$lib/types/index.js';

	// Projects: the list, and one project's meetings, open action items and decisions, with
	// its settings (Obsidian folder, Google Drive folder, the rules that put meetings in it).
	let { onOpenSession }: { onOpenSession?: () => void } = $props();

	const canEdit = $derived(connectionState.ownsPersonal && !connectionState.inTeam);
	let showArchived = $state(false);
	let selected = $state<string | null>(null);
	let detail = $state<ProjectDetail | null>(null);
	let tasks = $state<TaskItem[]>([]);
	let editing = $state(false);
	let draft = $state<ProjectInput | null>(null);
	let busy = $state(false);
	let newName = $state('');

	$effect(() => {
		void projectsState.load(true);
	});

	const shown = $derived(projectsState.list.filter((i) => showArchived || !i.project.archived));
	const archivedCount = $derived(projectsState.list.filter((i) => i.project.archived).length);

	$effect(() => {
		if (!selected && shown.length) selected = shown[0].project.id;
	});

	const message = (e: unknown, fallback: string) => (e instanceof Error ? e.message.replace(/^\d+: /, '') : fallback);
	const day = (iso: string | null | undefined) =>
		iso ? new Date(iso).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }) : '';

	async function loadDetail(id: string) {
		try {
			const [d, open] = await Promise.all([getProject(id), listActionItems('open')]);
			if (selected !== id) return;
			detail = d;
			const ids = new Set(d.sessions.map((s) => s.id));
			tasks = open.filter((t) => ids.has(t.session_id));
		} catch (e) {
			if (selected === id) toastState.error(message(e, 'Could not open the project'));
		}
	}
	$effect(() => {
		const id = selected;
		detail = null;
		tasks = [];
		editing = false;
		if (id) void loadDetail(id);
	});

	function inputOf(p: Project): ProjectInput {
		return {
			name: p.name,
			description: p.description,
			color: p.color,
			obsidian_folder: p.obsidian_folder,
			drive_folder: p.drive_folder,
			match: p.match,
			match_people: p.match_people,
			match_series: [...(p.match_series ?? [])],
			match_organizations: p.match_organizations,
			archived: p.archived
		};
	}

	async function create() {
		const name = newName.trim();
		if (!name) return;
		busy = true;
		try {
			const p = await createProject({ name });
			newName = '';
			await projectsState.load(true);
			selected = p.id;
			editing = true;
			draft = inputOf(p);
		} catch (e) {
			toastState.error(message(e, 'Could not make the project'));
		} finally {
			busy = false;
		}
	}

	function startEdit() {
		if (!detail) return;
		draft = inputOf(detail.project);
		editing = true;
	}

	async function save(changes?: Partial<ProjectInput>) {
		if (!detail) return;
		const body = { ...(draft ?? inputOf(detail.project)), ...changes };
		busy = true;
		try {
			await updateProject(detail.project.id, body);
			editing = false;
			await projectsState.load(true);
			await loadDetail(detail.project.id);
		} catch (e) {
			toastState.error(message(e, 'Could not save the project'));
		} finally {
			busy = false;
		}
	}

	async function archive(on: boolean) {
		if (!detail) return;
		draft = inputOf(detail.project);
		await save({ archived: on });
		if (on && !showArchived) selected = null;
	}

	async function remove() {
		const p = detail?.project;
		if (!p) return;
		const n = detail?.meetings ?? 0;
		if (!confirm(`Delete the project “${p.name}”? Its ${n} meeting(s) stay, without a project; notes already in the vault stay where they are.`)) return;
		busy = true;
		try {
			await deleteProject(p.id);
			selected = null;
			await projectsState.load(true);
			await sessionState.loadSessions();
		} catch (e) {
			toastState.error(message(e, 'Could not delete the project'));
		} finally {
			busy = false;
		}
	}

	async function open(id: string) {
		sessionState.pendingOpen = null;
		onOpenSession?.();
		await sessionState.selectSession(id);
	}

	function showInLibrary() {
		if (!detail) return;
		projectsState.filter = detail.project.id;
		toastState.info(`The library shows only “${detail.project.name}”`);
	}

	async function tick(t: TaskItem) {
		try {
			if (t.source === 'notes') await updateNotesItem(t.session_id, t.item_id, { done: true });
			else await updateActionItem(t.session_id, t.idx, { done: true });
			tasks = tasks.filter((x) => x !== t);
		} catch (e) {
			toastState.error(message(e, 'Could not tick the item'));
		}
	}

	const field = 'w-full rounded border border-gray-700 bg-gray-800 px-2 py-1 text-sm text-gray-100';
	const COLORS = ['', '#60a5fa', '#34d399', '#fbbf24', '#f472b6', '#a78bfa', '#f87171', '#2dd4bf', '#fb923c'];
</script>

<div class="flex gap-4 min-h-[60vh]">
	<aside class="w-60 flex-shrink-0 space-y-2">
		<h2 class="text-lg font-semibold text-gray-100">Projects</h2>
		{#if canEdit}
			<form
				class="flex gap-1"
				onsubmit={(e) => {
					e.preventDefault();
					void create();
				}}
			>
				<input bind:value={newName} placeholder="New project" aria-label="New project name" class="{field} text-xs" />
				<button disabled={busy || !newName.trim()} class="px-2 rounded bg-blue-600 hover:bg-blue-700 text-white text-xs disabled:opacity-50">Add</button>
			</form>
		{/if}
		<ul class="space-y-0.5">
			{#each shown as info (info.project.id)}
				<li>
					<button
						onclick={() => (selected = info.project.id)}
						class="w-full flex items-center gap-2 rounded px-2 py-1.5 text-left text-sm {selected === info.project.id
							? 'bg-gray-800 text-gray-100'
							: 'text-gray-300 hover:bg-gray-800/50'}"
					>
						<span class="h-2.5 w-2.5 flex-shrink-0 rounded-full" style:background-color={projectColor(info.project)}></span>
						<span class="flex-1 truncate {info.project.archived ? 'italic text-gray-500' : ''}">{info.project.name}</span>
						<span class="text-xs text-gray-500">{info.meetings}</span>
					</button>
				</li>
			{/each}
		</ul>
		{#if !projectsState.list.length && projectsState.loaded}
			<p class="text-xs text-gray-500">
				No projects yet. A project gathers meetings: their Obsidian notes go to its folder beside a project note, and
				Google Drive uploads to its folder.
			</p>
		{/if}
		{#if archivedCount}
			<label class="flex items-center gap-1.5 text-xs text-gray-500">
				<input type="checkbox" bind:checked={showArchived} class="rounded border-gray-600 bg-gray-800" />
				Show archived ({archivedCount})
			</label>
		{/if}
	</aside>

	<section class="flex-1 min-w-0 space-y-4">
		{#if detail}
			{@const p = detail.project}
			<div class="flex items-start gap-3">
				<span class="mt-2 h-3 w-3 rounded-full" style:background-color={projectColor(p)}></span>
				<div class="flex-1 min-w-0">
					<h3 class="text-xl font-semibold text-gray-100 truncate">{p.name}{p.archived ? ' (archived)' : ''}</h3>
					{#if p.description}<p class="text-sm text-gray-400 whitespace-pre-wrap">{p.description}</p>{/if}
					<p class="mt-1 text-xs text-gray-500">
						{detail.meetings} meeting{detail.meetings === 1 ? '' : 's'}{detail.last_meeting_at ? ` · last ${day(detail.last_meeting_at)}` : ''}
						· Obsidian: <span class="font-mono">{detail.folder}/</span>
						· Drive: <span class="font-mono">{p.drive_folder || p.name}</span>
					</p>
				</div>
				<div class="flex gap-2 text-xs">
					<button onclick={showInLibrary} class="px-2 py-1 rounded text-gray-400 hover:text-gray-100" title="Show only this project's meetings in the list on the left">Filter library</button>
					{#if canEdit && !editing}
						<button onclick={startEdit} class="px-2 py-1 rounded bg-gray-800 hover:bg-gray-700 border border-gray-700 text-gray-200">Edit</button>
					{/if}
				</div>
			</div>

			{#if editing && draft}
				<form
					class="grid grid-cols-2 gap-3 rounded-lg border border-gray-800 bg-gray-900/60 p-3"
					onsubmit={(e) => {
						e.preventDefault();
						void save();
					}}
				>
					<label class="col-span-2 text-xs text-gray-400">Name
						<input bind:value={draft.name} class={field} required />
					</label>
					<label class="col-span-2 text-xs text-gray-400">Description
						<textarea bind:value={draft.description} rows="2" class={field}></textarea>
					</label>
					<div class="col-span-2 text-xs text-gray-400">Colour
						<div class="mt-1 flex gap-1.5">
							{#each COLORS as c (c)}
								<button
									type="button"
									onclick={() => draft && (draft.color = c)}
									aria-label={c ? `Colour ${c}` : 'Automatic colour'}
									class="h-5 w-5 rounded-full border {draft.color === c ? 'border-white' : 'border-gray-700'}"
									style:background-color={c || projectColor({ ...p, color: '' })}
								>{c ? '' : 'A'}</button>
							{/each}
						</div>
					</div>
					<label class="text-xs text-gray-400">Obsidian folder
						<input bind:value={draft.obsidian_folder} placeholder={`(default) ${detail.folder}`} class="{field} font-mono" />
						<span class="text-[11px] text-gray-600">Inside the vault. Blank: the notes folder / the project's name.</span>
					</label>
					<label class="text-xs text-gray-400">Google Drive folder
						<input bind:value={draft.drive_folder} placeholder={p.name} class={field} />
						<span class="text-[11px] text-gray-600">The client folder under the Drive root. Blank: the project's name.</span>
					</label>
					<p class="col-span-2 pt-1 text-xs font-semibold text-gray-300">New meetings join by themselves when…</p>
					<label class="text-xs text-gray-400">The title has
						<input bind:value={draft.match} placeholder="acme, pilot" class={field} />
					</label>
					<label class="text-xs text-gray-400">People in it (names, emails, @domain)
						<input bind:value={draft.match_people} placeholder="@acme.com, Jane Doe" class={field} />
					</label>
					<label class="text-xs text-gray-400">Organizations
						<input bind:value={draft.match_organizations} placeholder="Acme Inc" class={field} />
					</label>
					<div class="text-xs text-gray-400">Calendar series
						<p class="mt-1 text-gray-500">
							{draft.match_series?.length
								? `${draft.match_series.length} series (added with “+ series” in a meeting)`
								: 'None: use “+ series” next to the project in a meeting'}
							{#if draft.match_series?.length}
								<button type="button" onclick={() => draft && (draft.match_series = [])} class="ml-1 text-gray-400 hover:text-red-300">Clear</button>
							{/if}
						</p>
					</div>
					<p class="col-span-2 text-[11px] text-gray-600">
						Only meetings without a project, when they are made or named (the calendar names them). You can always change
						it in the meeting.
					</p>
					<div class="col-span-2 flex items-center gap-2">
						<button disabled={busy} class="px-3 py-1 rounded bg-blue-600 hover:bg-blue-700 text-white text-sm disabled:opacity-50">Save</button>
						<button type="button" onclick={() => (editing = false)} class="px-3 py-1 text-sm text-gray-400 hover:text-gray-200">Cancel</button>
						<span class="flex-1"></span>
						{#if p.archived}
							<button type="button" onclick={() => archive(false)} disabled={busy} class="text-xs text-gray-400 hover:text-gray-200">Unarchive</button>
						{:else}
							<button type="button" onclick={() => archive(true)} disabled={busy} class="text-xs text-gray-400 hover:text-gray-200" title="Keep it with its meetings, offer it for no new one">Archive</button>
						{/if}
						<button type="button" onclick={remove} disabled={busy} class="text-xs text-gray-500 hover:text-red-400">Delete</button>
					</div>
				</form>
			{/if}

			<div class="grid gap-4 lg:grid-cols-2">
				<div class="space-y-1">
					<h4 class="text-xs font-semibold uppercase tracking-wide text-gray-400">Meetings</h4>
					{#each detail.sessions as s (s.id)}
						<button onclick={() => open(s.id)} class="w-full flex items-center gap-2 rounded px-2 py-1.5 text-left hover:bg-gray-800/60">
							<span class="w-24 flex-shrink-0 text-xs text-gray-500">{day(s.created_at)}</span>
							<span class="flex-1 truncate text-sm text-gray-200">{s.name}</span>
							{#if s.has_summary}<span class="text-[10px] text-gray-500">summary</span>{/if}
						</button>
					{:else}
						<p class="text-xs text-gray-500">No meetings yet: choose this project in a meeting's header (next to its type).</p>
					{/each}
				</div>
				<div class="space-y-4">
					<div class="space-y-1">
						<h4 class="text-xs font-semibold uppercase tracking-wide text-gray-400">Open action items <span class="text-gray-600">({tasks.length})</span></h4>
						{#each tasks as t (`${t.session_id}:${t.item_id}:${t.idx}`)}
							<div class="flex items-start gap-2 text-sm">
								<input type="checkbox" onchange={() => tick(t)} aria-label="Done: {t.text}" class="mt-1 rounded border-gray-600 bg-gray-800" />
								<div class="min-w-0">
									<p class="text-gray-200">{t.text}{#if t.owner}<span class="text-gray-500"> · {t.owner}</span>{/if}{#if t.due}<span class="text-amber-300/80"> · {t.due}</span>{/if}</p>
									<button onclick={() => open(t.session_id)} class="text-[11px] text-gray-500 hover:text-gray-300">{t.session_name}</button>
								</div>
							</div>
						{:else}
							<p class="text-xs text-gray-500">Nothing open.</p>
						{/each}
					</div>
					<div class="space-y-1">
						<h4 class="text-xs font-semibold uppercase tracking-wide text-gray-400">Decisions</h4>
						{#each detail.decisions.slice(0, 40) as d, i (i)}
							<div class="text-sm">
								<p class="text-gray-200">{d.text}</p>
								<button onclick={() => open(d.session_id)} class="text-[11px] text-gray-500 hover:text-gray-300">{d.session_name} · {day(d.created_at)}</button>
							</div>
						{:else}
							<p class="text-xs text-gray-500">No decisions yet.</p>
						{/each}
					</div>
				</div>
			</div>
		{:else if selected}
			<p class="text-sm text-gray-500">Loading…</p>
		{/if}
	</section>
</div>
