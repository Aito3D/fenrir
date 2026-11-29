import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { DndContext, DragOverlay, MeasuringStrategy, pointerWithin } from '@dnd-kit/core';
import { ArrowRight, FolderInput, FolderPlus, Pencil, Trash2 } from 'lucide-react';
import type { ProjectCatalogItem, ProjectFolder } from '../../../api/client';
import { ContextMenu } from '../../ContextMenu';
import type { ContextMenuItem } from '../../ContextMenu';
import { focusRingCls, inputCls } from '../../formStyles';
import { useReducedMotion } from '../../../hooks/useReducedMotion';
import { folderPath, indent } from './catalogRules';
import type { TreeNode } from './catalogRules';
import { FolderRow, FolderRowBody, UnfiledRow } from './FolderRow';
import { ProjectRow, ProjectRowBody } from './ProjectRow';
import { useCatalogDnd } from './useCatalogDnd';

export interface CatalogTreeProps {
  nodes: TreeNode[];
  folders: ProjectFolder[];
  q: string;
  /** A search or a chip is active: rows are flat and carry their folder path. */
  filtering: boolean;
  selectedId: number | null;
  canUpdate: boolean;
  onSelect: (projectId: number) => void;
  /** Opens or closes one folder (a click on its row, or a drag hovering a closed folder springs it open). */
  onSetFolderOpen: (folderId: number, open: boolean) => void;
  onMoveProject: (projectId: number, folderId: number | null) => void;
  onCreateFolder: (name: string, parentId: number | null) => Promise<boolean>;
  onRenameFolder: (folderId: number, name: string) => Promise<boolean>;
  onDeleteFolder: (folderId: number) => void;
  /** Files a folder under another (null = top level); nesting has no depth limit. */
  onMoveFolder: (folderId: number, parentId: number | null) => void;
  /** Set when the user may delete projects: the project ⋯ menu gets a hold-to-delete entry. */
  onDeleteProject?: (projectId: number) => void;
  /** The inline "new folder" row: its parent while open, undefined while closed. */
  creating: { parentId: number | null } | null;
  onCreatingChange: (next: { parentId: number | null } | null) => void;
  /** The folder a click just opened: its rows cascade in once. */
  revealed?: { folderId: number; nonce: number } | null;
}

export function CatalogTree(props: CatalogTreeProps) {
  const { t } = useTranslation();
  const { nodes, folders, q, filtering, selectedId, canUpdate, creating, revealed, onDeleteProject } = props;
  const reducedMotion = useReducedMotion();
  const [movingFolder, setMovingFolder] = useState<number | null>(null);
  const [movingProject, setMovingProject] = useState<number | null>(null);
  const [renaming, setRenaming] = useState<{ id: number; name: string } | null>(null);
  const [menu, setMenu] = useState<{ items: ContextMenuItem[]; x: number; y: number } | null>(null);
  const closeMenu = useCallback(() => setMenu(null), []);
  // Keyboard reach: an opened ⋯ menu takes focus on its first entry (ContextMenu gives it back to the ⋯ on close).
  useEffect(() => {
    if (menu) document.querySelector<HTMLElement>('[data-context-menu] button:not(:disabled)')?.focus({ preventScroll: true });
  }, [menu]);
  const navigate = useNavigate();
  const menuAnchor = useRef<HTMLButtonElement>(null);
  // Filing by drag needs the tree: a search result's folder is not on screen to drop on.
  const canDrag = canUpdate && !filtering;

  const {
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
  } = useCatalogDnd({ nodes, folders, onSetFolderOpen: props.onSetFolderOpen, onMoveProject: props.onMoveProject, onMoveFolder: props.onMoveFolder });

  const submitNewFolder = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const name = (new FormData(e.currentTarget).get('name') as string).trim();
    const parent = (new FormData(e.currentTarget).get('parent') as string) || '';
    if (!name) return;
    if (await props.onCreateFolder(name, parent ? Number(parent) : null)) props.onCreatingChange(null);
  };

  const newFolderRow = creating && (
    <li className="animate-rise-sm px-3 py-2">
      <form onSubmit={(e) => void submitNewFolder(e)} className="flex flex-wrap items-center gap-2 text-sm">
        <FolderPlus className="h-4 w-4 text-amber-200/80" aria-hidden />
        <input name="name" autoFocus aria-label={t('projectsPdm.catalog.folderName')} placeholder={t('projectsPdm.catalog.folderName')}
          className={`${inputCls} min-w-[10rem] flex-1`} onKeyDown={(e) => e.key === 'Escape' && props.onCreatingChange(null)} />
        <select name="parent" defaultValue={creating.parentId ?? ''} aria-label={t('projectsPdm.catalog.parentFolder')}
          className="rounded-lg border border-bambu-dark-tertiary bg-bambu-dark px-2 py-2 text-xs text-bambu-gray-light">
          <option value="">{t('projectsPdm.catalog.atTop')}</option>
          {folders.map((f) => (
            <option key={f.id} value={f.id}>{t('projectsPdm.catalog.inFolder', { path: folderPath(folders, f.id).join(' › ') })}</option>
          ))}
        </select>
        <button type="submit" className={`btn-press rounded-lg bg-bambu-green px-2.5 py-1.5 text-xs font-medium text-white ${focusRingCls}`}>{t('projectsPdm.catalog.create')}</button>
        <button type="button" onClick={() => props.onCreatingChange(null)} className={`btn-press rounded px-2 py-1.5 text-xs text-bambu-gray hover:text-white ${focusRingCls}`}>{t('common.cancel')}</button>
      </form>
    </li>
  );

  const { onCreatingChange, onDeleteFolder } = props;
  const openFolderMenu = useCallback((folder: ProjectFolder, anchor: HTMLButtonElement) => {
    const r = anchor.getBoundingClientRect();
    menuAnchor.current = anchor;
    setMenu({
      x: r.right,
      y: r.bottom,
      items: [
        { label: t('projectsPdm.catalog.rename'), icon: <Pencil className="h-4 w-4" />, onClick: () => setRenaming({ id: folder.id, name: folder.name }) },
        { label: t('projectsPdm.catalog.newFolder'), icon: <FolderPlus className="h-4 w-4" />, onClick: () => onCreatingChange({ parentId: folder.id }) },
        { label: t('projectsPdm.catalog.moveTo'), icon: <FolderInput className="h-4 w-4" />, onClick: () => setMovingFolder(folder.id) },
        { label: t('projectsPdm.catalog.deleteFolder'), icon: <Trash2 className="h-4 w-4" />, danger: true, title: t('projectsPdm.catalog.deleteFolderHint'), onClick: () => onDeleteFolder(folder.id) },
      ],
    });
  }, [t, onCreatingChange, onDeleteFolder]);

  const openProjectMenu = useCallback((item: ProjectCatalogItem, anchor: HTMLButtonElement) => {
    const r = anchor.getBoundingClientRect();
    menuAnchor.current = anchor;
    const items: ContextMenuItem[] = [
      { label: t('projectsPdm.catalog.openProject'), icon: <ArrowRight className="h-4 w-4" />, onClick: () => navigate(`/projects/${item.id}`) },
    ];
    // Filing without a drag: the keyboard's and the search results' way into a folder.
    if (canUpdate) items.push({ label: t('projectsPdm.catalog.moveTo'), icon: <FolderInput className="h-4 w-4" />, onClick: () => setMovingProject(item.id) });
    if (onDeleteProject) {
      items.push(
        { label: '', divider: true, onClick: () => {} },
        { label: t('projectsPdm.catalog.deleteProject'), icon: <Trash2 className="h-4 w-4" />, hold: true, title: t('aito.holdToDelete'), onClick: () => onDeleteProject(item.id) },
      );
    }
    setMenu({ items, x: r.right, y: r.bottom });
  }, [t, navigate, canUpdate, onDeleteProject]);
  const tabId = selectedId !== null && itemsById.has(selectedId) ? selectedId : visibleFirstId(nodes);

  // The rows a click just unfolded: everything under that folder until the tree comes back
  // up to its level (or reaches the unfiled head), in list order.
  const revealSlots = useMemo(() => {
    const out = new Map<string, number>();
    if (!revealed) return out;
    const at = nodes.findIndex((n) => n.kind === 'folder' && n.folder.id === revealed.folderId);
    if (at === -1) return out;
    const depth = (nodes[at] as Extract<TreeNode, { kind: 'folder' }>).depth;
    for (let i = at + 1, slot = 0; i < nodes.length; i++, slot++) {
      const n = nodes[i];
      if (n.kind === 'unfiled' || n.depth <= depth) break;
      out.set(n.kind === 'folder' ? `f${n.folder.id}` : `p${n.item.id}`, slot);
    }
    return out;
  }, [nodes, revealed]);

  // The ghost under the pointer: the lifted row, laid out exactly as it is in the list (same
  // indent, same content) so the grab point stays under the finger.
  const dragNode = drag
    ? nodes.find((n) => (n.kind === 'project' && drag.item.kind === 'project' && n.item.id === drag.item.id) || (n.kind === 'folder' && drag.item.kind === 'folder' && n.folder.id === drag.item.id))
    : undefined;
  const ghost = dragNode && dragNode.kind !== 'unfiled' && (
    <div
      className="catalog-ghost rounded-lg border border-bambu-dark-tertiary bg-bambu-dark-secondary"
      data-invalid={targetValidity === 'invalid' || undefined}
      data-testid="catalog-drag-ghost"
    >
      {dragNode.kind === 'project' ? (
        <div className="flex items-center gap-3 px-3 py-2" style={indent(dragNode.depth)}>
          <ProjectRowBody item={dragNode.item} q={q} path={[]} />
        </div>
      ) : (
        <div className="flex items-center gap-2 px-3 py-1.5 text-sm" style={indent(dragNode.depth)}>
          <FolderRowBody folder={dragNode.folder} collapsed={dragNode.collapsed} q={q} />
        </div>
      )}
    </div>
  );

  return (
    <DndContext
      sensors={sensors}
      collisionDetection={pointerWithin}
      // Rows move under a live drag (a folder springs open), so targets are re-measured while one runs; at rest nothing is.
      measuring={{ droppable: { strategy: MeasuringStrategy.WhileDragging } }}
      accessibility={{ announcements, screenReaderInstructions: { draggable: t('projectsPdm.catalog.dragHint') } }}
      onDragStart={onDragStart}
      onDragOver={onDragOver}
      onDragEnd={onDragEnd}
      onDragCancel={onDragCancel}
    >
      <ul aria-label={t('projectsPdm.title')} className={`divide-y divide-bambu-dark-tertiary/60 ${drag ? 'select-none' : ''}`}>
        {newFolderRow}
        {nodes.map((node) => {
          if (node.kind === 'unfiled') {
            return (
              <UnfiledRow key="unfiled" count={node.count} isTarget={highlightKey === 'root'} receiving={receiving?.key === 'root'} canDrag={canDrag} registerEl={registerEl} />
            );
          }
          if (node.kind === 'folder') {
            const key = `f${node.folder.id}`;
            return (
              <FolderRow
                  key={key}
                  node={node}
                  q={q}
                  folders={folders}
                  isTarget={highlightKey === node.folder.id}
                  receiving={receiving?.key === node.folder.id}
                  landed={landed?.key === key}
                  renaming={renaming?.id === node.folder.id ? renaming : null}
                  onRenamingChange={setRenaming}
                  moving={movingFolder === node.folder.id}
                  onMovingFolderChange={setMovingFolder}
                  onSetFolderOpen={props.onSetFolderOpen}
                  onRenameFolder={props.onRenameFolder}
                  onMoveFolder={props.onMoveFolder}
                  onOpenMenu={openFolderMenu}
                  canUpdate={canUpdate}
                  canDrag={canDrag}
                  tinted={tintedRows.has(key)}
                  revealSlot={revealSlots.get(key) ?? -1}
                  registerEl={registerEl}
                />
            );
          }
          const key = `p${node.item.id}`;
          return (
            <ProjectRow
              key={key}
              node={node}
              q={q}
              filtering={filtering}
              folders={folders}
              selected={node.item.id === selectedId}
              tabbable={node.item.id === tabId}
              landed={landed?.key === key}
              moving={movingProject === node.item.id}
              onSelect={props.onSelect}
              onOpenMenu={canUpdate || onDeleteProject ? openProjectMenu : undefined}
              onMoveProject={props.onMoveProject}
              onMovingChange={setMovingProject}
              canDrag={canDrag}
              tinted={tintedRows.has(key)}
              revealSlot={revealSlots.get(key) ?? -1}
            />
          );
        })}
        {/* With every project filed there is no "Not in a folder" head; a drag still needs the top level to drop on. */}
        {drag && !nodes.some((n) => n.kind === 'unfiled') && (
          <UnfiledRow key="unfiled" count={0} isTarget={highlightKey === 'root'} receiving={false} canDrag={canDrag} registerEl={registerEl} />
        )}
      </ul>
      {createPortal(
        <DragOverlay dropAnimation={reducedMotion ? null : dropAnimation}>{ghost}</DragOverlay>,
        document.body,
      )}
      {menu && createPortal(
        <ContextMenu x={menu.x} y={menu.y} items={menu.items} onClose={closeMenu} anchorRef={menuAnchor} />,
        document.body,
      )}
    </DndContext>
  );
}

const visibleFirstId = (nodes: readonly TreeNode[]): number | null => {
  const first = nodes.find((n) => n.kind === 'project');
  return first?.kind === 'project' ? first.item.id : null;
};
