import { listProjects } from '$lib/api/backend.js';
import type { Project, ProjectInfo } from '$lib/types/index.js';

/**
 * The projects (backend services/projects.py) for the picker in a meeting's header, the
 * library filter and the Projects view. Loaded once, again after a change.
 */
class ProjectsState {
  list = $state<ProjectInfo[]>([]);
  loaded = $state(false);
  /** The library shows only this project's meetings ("" = all, "none" = without a project). */
  filter = $state('');
  private loading: Promise<void> | null = null;

  /** Not archived: what a meeting can be put in. */
  get active(): Project[] {
    return this.list.map((i) => i.project).filter((p) => !p.archived);
  }

  byId(id: string | null | undefined): Project | null {
    if (!id || id === 'none') return null;
    return this.list.find((i) => i.project.id === id)?.project ?? null;
  }

  load(force = false): Promise<void> {
    if (this.loaded && !force) return Promise.resolve();
    this.loading ??= listProjects()
      .then((list) => {
        this.list = list;
        this.loaded = true;
        if (this.filter && this.filter !== 'none' && !this.byId(this.filter)) this.filter = '';
      })
      .catch(() => {})
      .finally(() => (this.loading = null));
    return this.loading;
  }
}

export const projectsState = new ProjectsState();

/** The chip colour of a project (its own, else one picked from its id). */
export function projectColor(p: Project): string {
  if (p.color) return p.color;
  const palette = ['#60a5fa', '#34d399', '#fbbf24', '#f472b6', '#a78bfa', '#f87171', '#2dd4bf', '#fb923c'];
  let h = 0;
  for (const c of p.id) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return palette[h % palette.length];
}
