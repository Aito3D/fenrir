import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { FolderPlus, Plus } from 'lucide-react';
import { Skeleton } from '../components/Skeleton';
import { api } from '../api/client';
import { projectKeys } from '../components/projects/projectQueries';
import { Button } from '../components/Button';
import { Tooltip } from '../components/Tooltip';
import { useAuth } from '../contexts/AuthContext';
import { focusRingCls } from '../components/formStyles';
import { NewProjectModal } from '../components/projects/NewProjectModal';
import { CatalogPane } from '../components/projects/catalog/CatalogPane';
import { MobileCatalog } from '../components/projects/catalog/mobile/MobileCatalog';
import { decodeViewerState } from '../components/viewer/viewerLink';
import { CatalogToolbar } from '../components/projects/catalog/CatalogToolbar';
import type { CatalogStatus } from '../components/projects/catalog/CatalogToolbar';
import { CatalogTree } from '../components/projects/catalog/CatalogTree';
import {
  applyFilters,
  buildTree,
  isFiltering,
  isInProduction,
  isReady,
  materialsOf,
  sortItems,
  visibleProjects,
  EMPTY_FILTERS,
} from '../components/projects/catalog/catalogRules';
import type { CatalogChip, CatalogFilters, CatalogSort } from '../components/projects/catalog/catalogRules';
import { useCatalogMutations, useProjectCatalog, useProjectFolders } from '../components/projects/catalog/useProjectCatalog';
import { CatalogLoadError, RowSkeletons } from '../components/projects/catalog/CatalogRowParts';
import { useDebouncedValue } from '../hooks/useDebouncedValue';
import { useMediaQuery } from '../hooks/useMediaQuery';

const SORT_KEY = 'projects-catalog-sort';
const COLLAPSED_KEY = 'projects-catalog-collapsed';
const WIDE = '(min-width: 1024px)';
/** Below this the phone catalog takes over (spec 2026-11-01-projects-mobile-design). */
const PHONE = '(max-width: 767px)';

function readStored<T>(key: string, parse: (raw: string) => T, fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    return raw === null ? fallback : parse(raw);
  } catch {
    return fallback;
  }
}
function store(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Private mode: the choice lasts this visit.
  }
}

/** The live answer on the first render (not `useMediaQuery`'s `false`/`innerWidth` guess), `fallback` without matchMedia. */
const liveMatch = (query: string, fallback: boolean) => () =>
  typeof window.matchMedia === 'function' ? window.matchMedia(query).matches : fallback;
/** True from `lg` up: the pane sits beside the list; below, a row opens the project page. */
const useWide = () => useMediaQuery(WIDE, liveMatch(WIDE, true));
/** True on a phone: the folder browser (`MobileCatalog`) replaces the page. A wide answer wins. */
const usePhone = () => useMediaQuery(PHONE, liveMatch(PHONE, false));

/** /projects — the catalog (design 2026-10-31): one search, folders on the left, the selected
 *  project's printing files on the right. `?q=` and `?project=` live in the URL. */
export function ProjectListPage() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { hasPermission } = useAuth();
  const canUpdate = hasPermission('projects:update');
  const [params, setParams] = useSearchParams();
  const q = params.get('q') ?? '';
  const selectedId = params.get('project') ? Number(params.get('project')) : null;
  // A copied link to a file: `?file=<item>&tab=model|toolpath` opens its viewer once the pane is up.
  const fileParam = params.get('file') ? Number(params.get('file')) : null;
  const autoOpen = fileParam ? { itemId: fileParam, tab: params.get('tab') === 'toolpath' ? ('toolpath' as const) : ('model' as const), state: decodeViewerState(params.get('v')) } : null;
  const debounced = useDebouncedValue(q, 250);
  const [status, setStatus] = useState<CatalogStatus>('active');
  const [tagIds, setTagIds] = useState<number[]>([]);
  const [filters, setFilters] = useState<CatalogFilters>(EMPTY_FILTERS);
  const [sort, setSort] = useState<CatalogSort>(() => readStored(SORT_KEY, (r) => r as CatalogSort, 'activity'));
  const [collapsed, setCollapsed] = useState<ReadonlySet<number>>(() => new Set(readStored(COLLAPSED_KEY, (r) => JSON.parse(r) as number[], [])));
  const [creating, setCreating] = useState<{ parentId: number | null } | null>(null);
  // The folder a click just opened: its rows cascade in, then the mark is dropped.
  const [revealed, setRevealed] = useState<{ folderId: number; nonce: number } | null>(null);
  const [newProject, setNewProject] = useState(false);
  const searchRef = useRef<HTMLInputElement>(null);
  const wide = useWide();
  const phone = usePhone() && !wide;
  // The phone catalog's current folder: in the URL, so the browser's back walks up.
  const folderParam = params.get('folder') ? Number(params.get('folder')) : null;

  const setParam = useCallback(
    (key: string, value: string | null) =>
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          if (value) next.set(key, value);
          else next.delete(key);
          return next;
        },
        { replace: true },
      ),
    [setParams],
  );

  const { data: tags = [] } = useQuery({ queryKey: projectKeys.projectTags(), queryFn: api.getProjectTags });
  const usedTags = tags.filter((tag) => tag.project_count > 0);
  const { data: catalog, isLoading, isError, refetch } = useProjectCatalog({ q: debounced, status, tagIds });
  // Only when nothing is cached: a failed refetch keeps the list it already shows.
  const loadError = isError && !catalog;
  const retry = useCallback(() => void refetch(), [refetch]);
  const items = useMemo(() => catalog?.items ?? [], [catalog]);
  const { data: folders = [] } = useProjectFolders();
  const mutations = useCatalogMutations();
  // `mutate`/`mutateAsync` are stable, so these handlers are too and the memoised rows skip re-renders.
  const { mutateAsync: createFolder } = mutations.createFolder;
  const { mutateAsync: updateFolder } = mutations.updateFolder;
  const { mutate: deleteFolder } = mutations.deleteFolder;
  const { mutate: moveProject } = mutations.moveProject;
  const { mutate: deleteProject } = mutations.deleteProject;
  /** The folder and filing handlers both catalogs take. */
  const folderActions = useMemo(() => ({
    onCreateFolder: (name: string, parentId: number | null) => createFolder({ name, parent_id: parentId }),
    onRenameFolder: (id: number, name: string) => updateFolder({ id, name }),
    onDeleteFolder: (id: number) => deleteFolder(id),
    onMoveFolder: (id: number, parentId: number | null) => void updateFolder({ id, parent_id: parentId }),
    onMoveProject: (projectId: number, folderId: number | null) => moveProject({ projectId, folderId }),
  }), [createFolder, updateFolder, deleteFolder, moveProject]);
  const canDelete = hasPermission('projects:delete');
  const onDeleteProject = useMemo(() => (canDelete ? (id: number) => deleteProject(id) : undefined), [canDelete, deleteProject]);

  const materials = useMemo(() => materialsOf(items), [items]);
  const shown = useMemo(() => sortItems(applyFilters(items, filters), sort), [items, filters, sort]);
  // The debounced search, like the results: the raw one would flip the list before they arrive.
  const filtering = isFiltering(debounced, filters) || tagIds.length > 0;
  const nodes = useMemo(
    () => (filtering ? shown.map((item) => ({ kind: 'project' as const, item, depth: 0 })) : buildTree(folders, shown, collapsed)),
    [filtering, shown, folders, collapsed],
  );
  const ordered = useMemo(() => visibleProjects(nodes), [nodes]);
  const selected = shown.find((item) => item.id === selectedId) ?? null;

  // On a wide screen a selection is always shown: the first visible project when none (or a
  // vanished one) is in the URL. A selection inside a closed folder (a copied link) stays and
  // opens its folders, once per selected project so the user can still close them afterwards.
  const openedFor = useRef<number | null>(null);
  useEffect(() => {
    if (!wide || isLoading) return;
    const target = selectedId === null ? undefined : shown.find((item) => item.id === selectedId);
    if (!target) {
      if (ordered.length > 0) setParam('project', String(ordered[0].id));
      return;
    }
    if (filtering || openedFor.current === target.id) return;
    const byId = new Map(folders.map((f) => [f.id, f]));
    if (target.folder_id !== null && !byId.has(target.folder_id)) return; // folders not loaded yet
    openedFor.current = target.id;
    const closed: number[] = [];
    for (let id = target.folder_id, n = 0; id !== null && n <= folders.length; n++) {
      if (collapsed.has(id)) closed.push(id);
      id = byId.get(id)?.parent_id ?? null;
    }
    if (closed.length === 0) return;
    setCollapsed((prev) => {
      const next = new Set(prev);
      closed.forEach((id) => next.delete(id));
      store(COLLAPSED_KEY, JSON.stringify([...next]));
      return next;
    });
  }, [wide, ordered, shown, folders, collapsed, filtering, selectedId, isLoading, setParam]);

  const select = useCallback((id: number) => {
    if (wide) setParam('project', String(id));
    else navigate(`/projects/${id}`);
  }, [wide, setParam, navigate]);
  const setFolderOpen = useCallback((id: number, open: boolean) => {
    setCollapsed((prev) => {
      if (prev.has(id) !== open) return prev;
      const next = new Set(prev);
      if (open) next.delete(id);
      else next.add(id);
      store(COLLAPSED_KEY, JSON.stringify([...next]));
      return next;
    });
    if (open) setRevealed((r) => ({ folderId: id, nonce: (r?.nonce ?? 0) + 1 }));
  }, []);
  useEffect(() => {
    if (!revealed) return;
    const timer = window.setTimeout(() => setRevealed(null), 400);
    return () => window.clearTimeout(timer);
  }, [revealed]);
  // The list fades on a change of view (a chip, the sort, the status, the search starting or
  // ending) — not on every keystroke of the search, whose results arrive debounced anyway.
  const viewKey = [filtering, sort, status, [...filters.chips].join(), [...filters.materials].join(), tagIds.join()].join('|');
  const toggleChip = (chip: CatalogChip) =>
    setFilters((f) => {
      const chips = new Set(f.chips);
      if (chips.has(chip)) chips.delete(chip);
      else chips.add(chip);
      return { ...f, chips };
    });
  const toggleMaterial = (m: string) =>
    setFilters((f) => {
      const mats = new Set(f.materials);
      if (mats.has(m)) mats.delete(m);
      else mats.add(m);
      return { ...f, materials: mats };
    });
  const changeSort = (next: CatalogSort) => {
    setSort(next);
    store(SORT_KEY, next);
  };

  // Right after load the focus is on <body>, outside the page's own key handler: `/` still finds the search.
  useEffect(() => {
    const onDocKey = (e: globalThis.KeyboardEvent) => {
      if (e.key !== '/' || document.activeElement !== document.body) return;
      e.preventDefault();
      searchRef.current?.focus();
    };
    document.addEventListener('keydown', onDocKey);
    return () => document.removeEventListener('keydown', onDocKey);
  }, []);

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const target = e.target as HTMLElement;
    const typing = target instanceof HTMLInputElement || target instanceof HTMLSelectElement || target instanceof HTMLTextAreaElement;
    // Keys pressed in a dialog or a menu (portals bubble here too) are theirs.
    if (target.closest('[role=dialog], [role=menu], [data-context-menu]')) return;
    if (e.key === '/' && !typing) {
      e.preventDefault();
      searchRef.current?.focus();
      return;
    }
    const inSearch = target === searchRef.current;
    if (e.key === 'Escape' && inSearch && q) {
      setParam('q', null);
      return;
    }
    // The list keys act from the search box or a row only: Enter on any other button is that button's.
    const row = target.closest<HTMLElement>('[data-project-row]');
    if (!inSearch && target !== row) return;
    if (e.key === 'Enter') {
      // A row opens itself; the search opens the selection (only shown, so only acted on, on a wide screen).
      const id = row ? Number(row.dataset.projectRow) : wide ? selectedId : null;
      if (id !== null) navigate(`/projects/${id}`);
      return;
    }
    if ((e.key !== 'ArrowDown' && e.key !== 'ArrowUp') || !wide || ordered.length === 0) return;
    const at = ordered.findIndex((item) => item.id === selectedId);
    const next = ordered[Math.min(ordered.length - 1, Math.max(0, at + (e.key === 'ArrowDown' ? 1 : -1)))];
    if (next && next.id !== selectedId) {
      e.preventDefault();
      setParam('project', String(next.id));
      // Focus follows the selection from row to row (the next row is already on screen).
      if (row) row.closest('ul')?.querySelector<HTMLElement>(`[data-project-row="${next.id}"]`)?.focus();
    }
  };

  // The phone's folder from the URL, once it is known to exist (a stale link reads as the top).
  const phoneFolderId = folderParam !== null && folders.some((f) => f.id === folderParam) ? folderParam : null;

  if (phone) {
    return (
      <>
        <MobileCatalog
          items={shown}
          folders={folders}
          isLoading={isLoading}
          loadError={loadError}
          onRetry={retry}
          q={q}
          onQChange={(next) => setParam('q', next)}
          filtering={filtering}
          filters={filters}
          onToggleChip={toggleChip}
          onToggleMaterial={toggleMaterial}
          materials={materials}
          usedTags={usedTags}
          tagIds={tagIds}
          onToggleTag={(id) => setTagIds((cur) => (cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]))}
          sort={sort}
          onSortChange={changeSort}
          status={status}
          onStatusChange={setStatus}
          folderId={phoneFolderId}
          onFolderChange={(id) => setParam('folder', id === null ? null : String(id))}
          canCreate={hasPermission('projects:create')}
          canUpdate={canUpdate}
          onOpenProject={(id) => navigate(`/projects/${id}`)}
          onNewProject={() => setNewProject(true)}
          {...folderActions}
          hideFab={newProject}
          searchRef={searchRef}
        />
        {newProject && (
          <NewProjectModal
            onClose={() => setNewProject(false)}
            // Inside a folder the new project is filed there, then opened as usual.
            onCreated={phoneFolderId !== null ? (project) => { moveProject({ projectId: project.id, folderId: phoneFolderId }); navigate(`/projects/${project.id}`); } : undefined}
          />
        )}
      </>
    );
  }

  return (
    <div className="space-y-4 p-4 md:p-6" onKeyDown={onKeyDown}>
      <div className="animate-rise-lg flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white">{t('projectsPdm.title')}</h1>
          <p className="text-sm text-bambu-gray">
            {/* A truncated list reads "500 of 500+": more projects matched than the server lists. */}
            {t('projectsPdm.catalog.summary', { shown: shown.length, total: catalog?.truncated ? `${items.length}+` : items.length })}
            {' · '}
            {t('projectsPdm.catalog.inProduction')}: {items.filter(isInProduction).length}
            {' · '}
            {t('projectsPdm.catalog.readyToPrint')}: {items.filter(isReady).length}
          </p>
        </div>
        {hasPermission('projects:create') && (
          <Button onClick={() => setNewProject(true)}>
            <Plus className="mr-2 h-4 w-4" />
            {t('projectsPdm.newProject')}
          </Button>
        )}
      </div>

      <div className="animate-rise-lg [--enter-delay:80ms]">
      <CatalogToolbar
        searchRef={searchRef}
        q={q}
        onQChange={(next) => setParam('q', next)}
        filters={filters}
        onToggleChip={toggleChip}
        onToggleMaterial={toggleMaterial}
        materials={materials}
        sort={sort}
        onSortChange={changeSort}
        status={status}
        onStatusChange={setStatus}
        usedTags={usedTags}
        tagIds={tagIds}
        onToggleTag={(id) => setTagIds((cur) => (cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]))}
      />
      </div>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(320px,2fr)_3fr]">
        <section className="animate-rise-lg [--enter-delay:160ms] overflow-hidden rounded-xl border border-bambu-dark-tertiary bg-bambu-dark-secondary">
          <div className="flex items-center justify-between gap-2 border-b border-bambu-dark-tertiary px-3 py-2 text-[11px] uppercase tracking-wide text-bambu-gray">
            <span>{t('projectsPdm.title')}</span>
            <span className="flex items-center gap-2 normal-case tracking-normal">
              <Tooltip content={t('projectsPdm.catalog.dragHint')} side="bottom" align="end">
                <span className="hidden xl:inline">{t('projectsPdm.catalog.keyboardHelp')}</span>
              </Tooltip>
              {canUpdate && (
                <button type="button" onClick={() => setCreating({ parentId: null })}
                  className={`btn-press flex items-center gap-1 rounded border border-bambu-dark-tertiary px-2 py-1 text-bambu-gray hover:text-white ${focusRingCls}`}>
                  <FolderPlus className="h-3.5 w-3.5" aria-hidden />{t('projectsPdm.catalog.newFolder')}
                </button>
              )}
            </span>
          </div>
          <div key={viewKey} className="animate-fade-in max-h-[72vh] overflow-y-auto">
            {loadError ? (
              <CatalogLoadError onRetry={retry} />
            ) : isLoading ? (
              <RowSkeletons thumb="h-10 w-10" />
            ) : nodes.length === 0 && !creating ? (
              <p className="px-3 py-8 text-center text-sm text-bambu-gray">{filtering ? t('projectsPdm.emptySearch') : t('projectsPdm.empty')}</p>
            ) : (
              <CatalogTree
                nodes={nodes}
                folders={folders}
                q={debounced}
                filtering={filtering}
                selectedId={wide ? selectedId : null}
                canUpdate={canUpdate}
                onSelect={select}
                onSetFolderOpen={setFolderOpen}
                revealed={revealed}
                {...folderActions}
                onDeleteProject={onDeleteProject}
                creating={creating}
                onCreatingChange={setCreating}
              />
            )}
          </div>
        </section>
        {wide && (
          <section className="animate-rise-lg [--enter-delay:240ms] min-h-[40vh] rounded-xl border border-bambu-dark-tertiary bg-bambu-dark-secondary p-4">
            {selected ? (
              <CatalogPane key={selected.id} item={selected} folders={folders} autoOpen={autoOpen}
                onAutoOpened={() => { setParam('file', null); setParam('tab', null); setParam('v', null); }} />
            ) : isLoading ? (
              <div className="space-y-3" aria-hidden><Skeleton className="h-6 w-1/2 rounded" /><Skeleton className="h-24 w-full rounded-lg" /></div>
            ) : loadError ? null : (
              <p className="py-12 text-center text-sm text-bambu-gray">{t('projectsPdm.catalog.selectHint')}</p>
            )}
          </section>
        )}
      </div>

      {newProject && <NewProjectModal onClose={() => setNewProject(false)} />}
    </div>
  );
}
