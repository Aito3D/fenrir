import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { MouseEvent as ReactMouseEvent, TouchEvent as ReactTouchEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { MouseSensor, TouchSensor, useSensor, useSensors } from '@dnd-kit/core';
import type {
  DragEndEvent,
  DragOverEvent,
  DragStartEvent,
  DropAnimationFunctionArguments,
  MouseSensorOptions,
  TouchSensorOptions,
  UniqueIdentifier,
} from '@dnd-kit/core';
import type { ProjectCatalogItem, ProjectFolder } from '../../../api/client';
import { descendantIds, folderPath } from './catalogRules';
import type { TreeNode } from './catalogRules';

/** The catalog tree's drag-and-drop: filing a project or a folder by dropping it on a folder row
 *  (or the "Not in a folder" head), spring-loaded folders, the ghost's landing and the
 *  screen-reader announcements. The tree renders; this decides. */

/** dnd-kit ids: `project:<id>` and `folder:<id>` rows, `root` for the "Not in a folder" head. */
type DragItem = { kind: 'project'; id: number } | { kind: 'folder'; id: number };
type GroupKey = number | 'root';
/** Where a drop files things: the folder (null = top level) and the row that stands for it. */
interface DropTarget {
  folderId: number | null;
  key: GroupKey;
}
type Validity = 'valid' | 'noop' | 'invalid';

export const dragId = (item: DragItem) => `${item.kind}:${item.id}`;
function parseDragId(id: UniqueIdentifier): DragItem | 'root' | null {
  if (id === 'root') return 'root';
  const [kind, raw] = String(id).split(':');
  const n = Number(raw);
  if ((kind === 'project' || kind === 'folder') && Number.isFinite(n)) return { kind, id: n };
  return null;
}
const rowKey = (key: GroupKey) => (key === 'root' ? 'root' : `f${key}`);

const EASE_SIGNATURE = 'cubic-bezier(0.22, 1, 0.36, 1)'; // var(--ease-signature)
/** How long a drag hovers a closed folder before it springs open (Finder: ~0.6 s). */
const SPRING_OPEN_MS = 600;
const RECEIVE_MS = 700;
const LANDED_MS = 900;

/** The press on a row's controls is theirs — a folder's menu, a form field — except the
 *  folder's own toggle, which is also the row's grip (it is most of the row). */
function grabbable(target: EventTarget | null): boolean {
  if (!(target instanceof Element)) return true;
  const hit = target.closest('[data-drag-grip], button, a, input, select, textarea');
  return hit === null || hit.hasAttribute('data-drag-grip');
}
class RowMouseSensor extends MouseSensor {
  static activators = [
    {
      eventName: 'onMouseDown' as const,
      handler: ({ nativeEvent: event }: ReactMouseEvent, { onActivation }: MouseSensorOptions) => {
        if (event.button !== 0 || !grabbable(event.target)) return false;
        onActivation?.({ event });
        return true;
      },
    },
  ];
}
class RowTouchSensor extends TouchSensor {
  static activators = [
    {
      eventName: 'onTouchStart' as const,
      handler: ({ nativeEvent: event }: ReactTouchEvent, { onActivation }: TouchSensorOptions) => {
        if (event.touches.length > 1 || !grabbable(event.target)) return false;
        onActivation?.({ event });
        return true;
      },
    },
  ];
}

/** One drag's live state. `target` is where a drop would file the row right now. */
interface DragState {
  item: DragItem;
  target: DropTarget | null;
}

/** The tree's drop geometry, read off the flattened nodes: which folder each row files into,
 *  and the rows that make up each folder's group (the folder's own row excluded). */
function dropGeometry(nodes: readonly TreeNode[]) {
  const folderOfRow = new Map<string, GroupKey>();
  const groups = new Map<GroupKey, string[]>();
  const stack: number[] = []; // open folder ids by depth
  let inRoot = false;
  nodes.forEach((node) => {
    if (node.kind === 'unfiled') {
      stack.length = 0;
      inRoot = true;
      groups.set('root', []);
      return;
    }
    const depth = node.depth;
    const key = node.kind === 'folder' ? `f${node.folder.id}` : `p${node.item.id}`;
    const parent: GroupKey = inRoot ? 'root' : depth > 0 && stack[depth - 1] !== undefined ? stack[depth - 1] : 'root';
    folderOfRow.set(key, parent);
    // The row belongs to its folder's group and to every open folder above it.
    for (let d = 0; d < Math.min(depth, stack.length); d++) groups.get(stack[d])?.push(key);
    if (inRoot) groups.get('root')?.push(key);
    if (node.kind === 'folder') {
      stack.length = depth;
      stack[depth] = node.folder.id;
      groups.set(node.folder.id, []);
    }
  });
  return { folderOfRow, groups };
}

interface CatalogDndArgs {
  nodes: TreeNode[];
  folders: ProjectFolder[];
  onSetFolderOpen: (folderId: number, open: boolean) => void;
  onMoveProject: (projectId: number, folderId: number | null) => void;
  onMoveFolder: (folderId: number, parentId: number | null) => void;
}

export function useCatalogDnd({ nodes, folders, onSetFolderOpen, onMoveProject, onMoveFolder }: CatalogDndArgs) {
  const { t } = useTranslation();
  const [drag, setDrag] = useState<DragState | null>(null);
  const [receiving, setReceiving] = useState<{ key: GroupKey; nonce: number } | null>(null);
  const [landed, setLanded] = useState<{ key: string; nonce: number } | null>(null);

  const sensors = useSensors(
    // 5px before a press becomes a drag, so a click still selects and a grab feels immediate.
    useSensor(RowMouseSensor, { activationConstraint: { distance: 5 } }),
    // Press and hold on touch: a swipe still scrolls the list.
    useSensor(RowTouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
  );

  const itemsById = useMemo(() => {
    const out = new Map<number, ProjectCatalogItem>();
    nodes.forEach((n) => n.kind === 'project' && out.set(n.item.id, n.item));
    return out;
  }, [nodes]);
  const foldersById = useMemo(() => new Map(folders.map((f) => [f.id, f])), [folders]);
  const { folderOfRow, groups } = useMemo(() => dropGeometry(nodes), [nodes]);
  const collapsedIds = useMemo(() => new Set(nodes.flatMap((n) => (n.kind === 'folder' && n.collapsed ? [n.folder.id] : []))), [nodes]);

  /** Where a drop on `overId` would file the dragged row; null over itself or outside the list. */
  const resolveTarget = useCallback(
    (item: DragItem, overId: UniqueIdentifier | undefined): DropTarget | null => {
      if (overId === undefined || overId === dragId(item)) return null;
      const parsed = parseDragId(overId);
      if (parsed === null) return null;
      if (parsed === 'root') return { folderId: null, key: 'root' };
      if (parsed.kind === 'folder') return { folderId: parsed.id, key: parsed.id };
      const key = folderOfRow.get(`p${parsed.id}`) ?? 'root';
      return { folderId: key === 'root' ? null : key, key };
    },
    [folderOfRow],
  );

  const validity = useCallback(
    (item: DragItem, target: DropTarget): Validity => {
      if (item.kind === 'project') {
        const current = folderOfRow.get(`p${item.id}`) ?? 'root';
        return current === target.key ? 'noop' : 'valid';
      }
      if (descendantIds(folders, item.id).has(target.key as number)) return 'invalid';
      return (foldersById.get(item.id)?.parent_id ?? null) === target.folderId ? 'noop' : 'valid';
    },
    [folderOfRow, folders, foldersById],
  );

  const targetValidity = drag?.target ? validity(drag.item, drag.target) : null;
  const highlightKey = drag?.target && targetValidity !== 'invalid' ? drag.target.key : null;
  const tintedRows = useMemo(() => new Set(highlightKey === null ? [] : groups.get(highlightKey) ?? []), [groups, highlightKey]);

  // The ghost's landing, read by the drop animation: into the target row, or back home.
  const dropOutcome = useRef<{ kind: 'absorb'; rect: DOMRect } | { kind: 'return' }>({ kind: 'return' });
  const rowEls = useRef(new Map<string, HTMLElement>());
  const registerEl = useCallback((key: string, el: HTMLElement | null) => {
    if (el) rowEls.current.set(key, el);
    else rowEls.current.delete(key);
  }, []);
  // Folders a hover sprang open during this drag; closed again unless the drop went inside.
  const sprung = useRef(new Set<number>());

  useEffect(() => {
    document.body.classList.toggle('catalog-dragging', drag !== null);
    return () => document.body.classList.remove('catalog-dragging');
  }, [drag]);

  // Spring-loaded folders: a drag parked over a closed folder opens it after a beat.
  const springKey = drag?.target && targetValidity !== 'invalid' && drag.target.key !== 'root' && collapsedIds.has(drag.target.key) ? drag.target.key : null;
  useEffect(() => {
    if (springKey === null) return;
    const timer = window.setTimeout(() => {
      sprung.current.add(springKey);
      onSetFolderOpen(springKey, true);
    }, SPRING_OPEN_MS);
    return () => window.clearTimeout(timer);
  }, [springKey, onSetFolderOpen]);

  useEffect(() => {
    if (!receiving) return;
    const timer = window.setTimeout(() => setReceiving(null), RECEIVE_MS);
    return () => window.clearTimeout(timer);
  }, [receiving]);
  useEffect(() => {
    if (!landed) return;
    const timer = window.setTimeout(() => setLanded(null), LANDED_MS);
    return () => window.clearTimeout(timer);
  }, [landed]);

  const unspring = (keep: number | null) => {
    const keepIds = new Set<number>();
    for (let id = keep; id !== null; id = foldersById.get(id)?.parent_id ?? null) {
      if (keepIds.has(id)) break;
      keepIds.add(id);
    }
    sprung.current.forEach((id) => !keepIds.has(id) && onSetFolderOpen(id, false));
    sprung.current.clear();
  };

  const onDragStart = ({ active }: DragStartEvent) => {
    const item = parseDragId(active.id);
    if (item === null || item === 'root') return;
    sprung.current.clear();
    setDrag({ item, target: null });
  };
  const onDragOver = ({ active, over }: DragOverEvent) => {
    const item = parseDragId(active.id);
    if (item === null || item === 'root') return;
    const target = resolveTarget(item, over?.id);
    setDrag((cur) => (cur && cur.target?.key === target?.key && cur.target?.folderId === target?.folderId ? cur : { item, target }));
  };
  const onDragEnd = ({ active, over }: DragEndEvent) => {
    const item = parseDragId(active.id);
    const target = item === null || item === 'root' ? null : resolveTarget(item, over?.id);
    const v = item !== null && item !== 'root' && target ? validity(item, target) : null;
    if (item && item !== 'root' && target && v !== 'invalid') {
      // The ghost settles onto the folder's own row (the drop may have been on a row inside it).
      const el = rowEls.current.get(rowKey(target.key));
      dropOutcome.current = el ? { kind: 'absorb', rect: el.getBoundingClientRect() } : { kind: 'return' };
      setReceiving((r) => ({ key: target.key, nonce: (r?.nonce ?? 0) + 1 }));
      if (v === 'valid') {
        setLanded((l) => ({ key: item.kind === 'project' ? `p${item.id}` : `f${item.id}`, nonce: (l?.nonce ?? 0) + 1 }));
        if (item.kind === 'project') onMoveProject(item.id, target.folderId);
        else onMoveFolder(item.id, target.folderId);
      }
      unspring(target.folderId);
    } else {
      dropOutcome.current = { kind: 'return' };
      unspring(null);
    }
    setDrag(null);
  };
  const onDragCancel = () => {
    dropOutcome.current = { kind: 'return' };
    unspring(null);
    setDrag(null);
  };

  /** The ghost's drop: it settles onto the row it was dropped on and dissolves, or flies
   *  home when nothing took it (dnd-kit's own return flight, on the app's curve). */
  const dropAnimation = useCallback(({ active, dragOverlay, transform }: DropAnimationFunctionArguments) => {
    const node = dragOverlay.node;
    if (typeof node.animate !== 'function') return;
    const outcome = dropOutcome.current;
    const from = `translate3d(${transform.x}px, ${transform.y}px, 0)`;
    if (outcome.kind === 'absorb') {
      const dx = outcome.rect.left - dragOverlay.rect.left;
      const dy = outcome.rect.top - dragOverlay.rect.top;
      const to = `translate3d(${transform.x + dx}px, ${transform.y + dy}px, 0)`;
      const animation = node.animate(
        [{ transform: from, opacity: 1, scale: '1' }, { transform: to, opacity: 0, scale: '0.97' }],
        { duration: 200, easing: EASE_SIGNATURE, fill: 'forwards' },
      );
      return new Promise<void>((resolve) => { animation.onfinish = () => resolve(); });
    }
    const to = `translate3d(${transform.x - (dragOverlay.rect.left - active.rect.left)}px, ${transform.y - (dragOverlay.rect.top - active.rect.top)}px, 0)`;
    node.firstElementChild?.classList.add('catalog-ghost-dropping');
    active.node.style.opacity = '0';
    const animation = node.animate([{ transform: from }, { transform: to }], { duration: 250, easing: EASE_SIGNATURE, fill: 'forwards' });
    return new Promise<void>((resolve) => {
      animation.onfinish = () => {
        active.node.style.opacity = '';
        resolve();
      };
    });
  }, []);

  const announceTarget = (over: { id: UniqueIdentifier } | null, item: DragItem) => {
    const target = resolveTarget(item, over?.id);
    if (!target) return undefined;
    return target.folderId === null ? t('projectsPdm.catalog.notInFolder') : t('projectsPdm.catalog.inFolder', { path: folderPath(folders, target.folderId).join(' › ') });
  };
  const nameOf = (item: DragItem) => (item.kind === 'project' ? itemsById.get(item.id)?.name : foldersById.get(item.id)?.name) ?? '';
  const announcements = {
    onDragStart: ({ active }: { active: { id: UniqueIdentifier } }) => {
      const item = parseDragId(active.id);
      return item && item !== 'root' ? nameOf(item) : undefined;
    },
    onDragOver: ({ active, over }: { active: { id: UniqueIdentifier }; over: { id: UniqueIdentifier } | null }) => {
      const item = parseDragId(active.id);
      return item && item !== 'root' ? announceTarget(over, item) : undefined;
    },
    onDragEnd: ({ active, over }: { active: { id: UniqueIdentifier }; over: { id: UniqueIdentifier } | null }) => {
      const item = parseDragId(active.id);
      return item && item !== 'root' ? announceTarget(over, item) : undefined;
    },
    onDragCancel: () => undefined,
  };

  return {
    sensors,
    drag,
    receiving,
    landed,
    targetValidity,
    highlightKey,
    tintedRows,
    registerEl,
    itemsById,
    dropAnimation,
    announcements,
    onDragStart,
    onDragOver,
    onDragEnd,
    onDragCancel,
  };
}
