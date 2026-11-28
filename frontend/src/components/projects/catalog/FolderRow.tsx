import { memo } from 'react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { useDraggable, useDroppable } from '@dnd-kit/core';
import { ChevronRight, Flame, Folder, FolderOpen, Inbox, MoreVertical } from 'lucide-react';
import type { ProjectFolder } from '../../../api/client';
import { Tooltip } from '../../Tooltip';
import { focusRingCls, inputCls } from '../../formStyles';
import { indent, revealStyle } from './catalogRules';
import type { RowCommon, TreeNode } from './catalogRules';
import { Highlight, MovePicker } from './CatalogRowParts';
import { dragId } from './useCatalogDnd';

/** A folder row's glyphs and name — shared with its drag ghost. */
export function FolderRowBody({ folder, collapsed, q, children }: { folder: ProjectFolder; collapsed: boolean; q: string; children?: ReactNode }) {
  return (
    <>
      <ChevronRight className="catalog-chevron h-3.5 w-3.5 shrink-0 text-bambu-gray" data-open={!collapsed} aria-hidden />
      {collapsed ? (
        <Folder className="catalog-folder-icon h-4 w-4 shrink-0 text-amber-200/80" aria-hidden />
      ) : (
        <FolderOpen className="catalog-folder-icon h-4 w-4 shrink-0 text-amber-200/80" aria-hidden />
      )}
      {children ?? <span className="truncate font-medium text-white"><Highlight text={folder.name} q={q} /></span>}
      <span className="text-[11px] text-bambu-gray">{folder.project_count}</span>
      {folder.in_production_count > 0 && (
        <span className="flex items-center gap-0.5 text-[11px] text-amber-300"><Flame className="h-3 w-3" aria-hidden />{folder.in_production_count}</span>
      )}
    </>
  );
}

export const FolderRow = memo(function FolderRow({
  node,
  q,
  folders,
  isTarget,
  receiving,
  landed,
  renaming,
  onRenamingChange,
  moving,
  onMovingFolderChange,
  onSetFolderOpen,
  onRenameFolder,
  onMoveFolder,
  onOpenMenu,
  canUpdate,
  canDrag,
  tinted,
  revealSlot,
  registerEl,
}: RowCommon & {
  node: Extract<TreeNode, { kind: 'folder' }>;
  /** Hands the row's element to the tree (the drop animation lands the ghost on it). */
  registerEl: (key: string, el: HTMLElement | null) => void;
  q: string;
  folders: ProjectFolder[];
  isTarget: boolean;
  receiving: boolean;
  landed: boolean;
  /** The rename draft while this folder is being renamed, else null. */
  renaming: { id: number; name: string } | null;
  onRenamingChange: (next: { id: number; name: string } | null) => void;
  /** Its "Move to folder…" picker is open. */
  moving: boolean;
  onMovingFolderChange: (next: number | null) => void;
  onSetFolderOpen: (folderId: number, open: boolean) => void;
  onRenameFolder: (folderId: number, name: string) => Promise<boolean>;
  onMoveFolder: (folderId: number, parentId: number | null) => void;
  onOpenMenu: (folder: ProjectFolder, anchor: HTMLButtonElement) => void;
  canUpdate: boolean;
}) {
  const { t } = useTranslation();
  const { folder, depth, collapsed } = node;
  const id = dragId({ kind: 'folder', id: folder.id });
  const { setNodeRef: setDragRef, listeners, isDragging } = useDraggable({ id, disabled: !canDrag || renaming !== null });
  const { setNodeRef: setDropRef } = useDroppable({ id, disabled: !canDrag });
  return (
    <li
      ref={(el) => {
        setDragRef(el);
        setDropRef(el);
        registerEl(`f${folder.id}`, el);
      }}
      data-testid={`catalog-folder-${folder.id}`}
      data-catalog-row
      {...listeners}
      className={`group flex flex-wrap touch-manipulation items-center gap-2 px-3 py-1.5 text-sm ${
        isTarget ? 'bg-bambu-green/15 ring-1 ring-inset ring-bambu-green' : tinted ? 'bg-bambu-green/[0.06]' : 'hover:bg-bambu-dark-tertiary/40'
      } ${isDragging ? 'opacity-40' : ''} ${receiving ? 'catalog-receive' : ''} ${landed ? 'catalog-landed' : ''} ${revealSlot >= 0 ? 'catalog-row-reveal' : ''}`}
      style={{ ...indent(depth), ...revealStyle(revealSlot) }}
    >
      {renaming ? (
        // The rename field replaces the toggle: a form inside a <button> is invalid markup.
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <FolderRowBody folder={folder} collapsed={collapsed} q={q}>
            <form className="flex-1" onSubmit={(e) => { e.preventDefault(); void onRenameFolder(folder.id, renaming.name).then((ok) => ok && onRenamingChange(null)); }}>
              <input autoFocus value={renaming.name} aria-label={t('projectsPdm.catalog.folderName')} onChange={(e) => onRenamingChange({ id: folder.id, name: e.target.value })}
                onBlur={() => onRenamingChange(null)} onKeyDown={(e) => e.key === 'Escape' && onRenamingChange(null)} className={`${inputCls} py-0.5 text-sm`} />
            </form>
          </FolderRowBody>
        </div>
      ) : (
        <button type="button" aria-expanded={!collapsed} onClick={() => onSetFolderOpen(folder.id, collapsed)} data-drag-grip
          className={`flex min-w-0 flex-1 items-center gap-2 rounded text-left ${focusRingCls}`}>
          <FolderRowBody folder={folder} collapsed={collapsed} q={q} />
        </button>
      )}
      {canUpdate && (
        <Tooltip content={t('projectsPdm.catalog.folderActions')} side="bottom" align="end">
          <button type="button" aria-label={t('projectsPdm.catalog.folderActions')} aria-haspopup="menu"
            onClick={(e) => onOpenMenu(folder, e.currentTarget)}
            className={`rounded p-1 text-bambu-gray opacity-60 transition-opacity duration-100 hover:bg-bambu-dark-tertiary hover:text-white group-hover:opacity-100 ${focusRingCls}`}>
            <MoreVertical className="h-4 w-4" />
          </button>
        </Tooltip>
      )}
      {moving && (
        <MovePicker folders={folders} value={folder.parent_id} exclude={folder.id}
          onPick={(parentId) => { onMoveFolder(folder.id, parentId); onMovingFolderChange(null); }} onCancel={() => onMovingFolderChange(null)} />
      )}
    </li>
  );
});

export function UnfiledRow({
  count,
  isTarget,
  receiving,
  canDrag,
  registerEl,
}: {
  count: number;
  isTarget: boolean;
  receiving: boolean;
  canDrag: boolean;
  registerEl: (key: string, el: HTMLElement | null) => void;
}) {
  const { t } = useTranslation();
  const { setNodeRef } = useDroppable({ id: 'root', disabled: !canDrag });
  return (
    <li
      ref={(el) => {
        setNodeRef(el);
        registerEl('root', el);
      }}
      data-catalog-row
      data-testid="catalog-unfiled"
      className={`flex items-center gap-2 px-3 pb-1 pt-3 text-[11px] uppercase tracking-wide text-bambu-gray ${isTarget ? 'bg-bambu-green/15' : ''} ${receiving ? 'catalog-receive' : ''}`}>
      <Inbox className="catalog-folder-icon h-3.5 w-3.5" aria-hidden />{t('projectsPdm.catalog.notInFolder')}<span>{count}</span>
    </li>
  );
}
