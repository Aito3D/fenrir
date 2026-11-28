import { memo } from 'react';
import { useTranslation } from 'react-i18next';
import { useDraggable, useDroppable } from '@dnd-kit/core';
import { Folder, MoreVertical } from 'lucide-react';
import type { ProjectCatalogItem, ProjectFolder } from '../../../api/client';
import { focusRingCls } from '../../formStyles';
import { formatRelativeTime } from '../../../utils/date';
import { folderPath, indent, missingFileFact, revealStyle } from './catalogRules';
import type { RowCommon, TreeNode } from './catalogRules';
import { CodeMark, Highlight, InProductionFlame, MovePicker, PrintedCell, Thumb } from './CatalogRowParts';
import { dragId } from './useCatalogDnd';

/** The one-line facts under a project's title: client, files · recommended revision, material, activity. */
function factsLine(item: ProjectCatalogItem, t: (k: string, o?: Record<string, unknown>) => string): string {
  const parts: string[] = [];
  if (item.client_names.length > 0) parts.push(item.client_names.join(', '));
  if (item.files_count > 0) parts.push(t('projectsPdm.catalog.filesCount', { count: item.files_count }));
  const missing = missingFileFact(item, t);
  if (missing) parts.push(missing);
  else if (item.recommended) parts.push(`R${item.recommended.number} ${item.recommended.item_name}`);
  if (item.recommended?.filament_types.length) parts.push(item.recommended.filament_types.join(', '));
  parts.push(formatRelativeTime(item.last_activity, 'system', t));
  return parts.join(' · ');
}

/** What a project row shows — in the list and, unchanged, under the pointer while it is dragged. */
export function ProjectRowBody({ item, q, path }: { item: ProjectCatalogItem; q: string; path: string[] }) {
  const { t } = useTranslation();
  return (
    <>
      <Thumb item={item} className="h-10 w-10" />
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <CodeMark item={item} q={q} />
          <span className="truncate text-sm text-white"><Highlight text={item.name} q={q} /></span>
          <InProductionFlame item={item} />
        </div>
        {path.length > 0 && (
          <div className="flex items-center gap-1 text-[11px] text-bambu-gray/70"><Folder className="h-3 w-3" aria-hidden />{path.join(' › ')}</div>
        )}
        <div className="truncate text-[11px] text-bambu-gray">{factsLine(item, t)}</div>
      </div>
      <span className="text-xs"><PrintedCell item={item} /></span>
    </>
  );
}

export const ProjectRow = memo(function ProjectRow({
  node,
  q,
  filtering,
  folders,
  selected,
  tabbable,
  landed,
  moving,
  onSelect,
  onOpenMenu,
  onMoveProject,
  onMovingChange,
  canDrag,
  tinted,
  revealSlot,
}: RowCommon & {
  /** Opens the row's ⋯ menu; absent, the row has none. */
  onOpenMenu?: (item: ProjectCatalogItem, anchor: HTMLButtonElement) => void;
  node: Extract<TreeNode, { kind: 'project' }>;
  q: string;
  filtering: boolean;
  folders: ProjectFolder[];
  selected: boolean;
  /** The row Tab lands on (roving tabindex: the selection, else the first row). */
  tabbable: boolean;
  landed: boolean;
  /** Its "Move to folder…" picker is open. */
  moving: boolean;
  onSelect: (projectId: number) => void;
  onMoveProject: (projectId: number, folderId: number | null) => void;
  onMovingChange: (projectId: number | null) => void;
}) {
  const { t } = useTranslation();
  const { item, depth } = node;
  const id = dragId({ kind: 'project', id: item.id });
  const { setNodeRef: setDragRef, listeners, isDragging } = useDraggable({ id, disabled: !canDrag });
  const { setNodeRef: setDropRef } = useDroppable({ id, disabled: !canDrag });
  const path = filtering ? folderPath(folders, item.folder_id) : [];
  return (
    <li className={revealSlot >= 0 ? 'catalog-row-reveal' : undefined} style={revealStyle(revealSlot)}>
      <div
        ref={(el) => {
          setDragRef(el);
          setDropRef(el);
        }}
        aria-current={selected || undefined}
        data-testid={`catalog-row-${item.id}`}
        data-catalog-row
        data-project-row={item.id}
        tabIndex={tabbable ? 0 : -1}
        onClick={() => onSelect(item.id)}
        {...listeners}
        className={`flex cursor-pointer touch-manipulation items-center gap-3 px-3 py-2 ${focusRingCls} ${
          selected ? 'bg-bambu-green/10 shadow-[inset_3px_0_0_theme(colors.bambu.green)]' : tinted ? 'bg-bambu-green/[0.06]' : 'hover:bg-bambu-dark-tertiary/40'
        } ${isDragging ? 'opacity-40' : ''} ${landed ? 'catalog-landed' : ''}`}
        style={indent(depth)}
      >
        <ProjectRowBody item={item} q={q} path={path} />
        {onOpenMenu && (
          <button type="button" aria-label={t('projectsPdm.catalog.projectActions')} aria-haspopup="menu"
            onClick={(e) => {
              e.stopPropagation();
              onOpenMenu(item, e.currentTarget);
            }}
            className={`-mr-1 rounded p-1 text-bambu-gray opacity-60 transition-opacity duration-100 hover:bg-bambu-dark-tertiary hover:text-white hover:opacity-100 focus-visible:opacity-100 ${focusRingCls}`}>
            <MoreVertical className="h-4 w-4" />
          </button>
        )}
      </div>
      {moving && (
        <MovePicker depth={depth} folders={folders} value={item.folder_id}
          onPick={(folderId) => { onMoveProject(item.id, folderId); onMovingChange(null); }} onCancel={() => onMovingChange(null)} />
      )}
    </li>
  );
});

