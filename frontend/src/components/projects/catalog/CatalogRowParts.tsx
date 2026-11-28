import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Box, Flame, FolderInput } from 'lucide-react';
import type { SelectHTMLAttributes } from 'react';
import { api } from '../../../api/client';
import type { ProjectCatalogItem, ProjectFolder } from '../../../api/client';
import { descendantIds, folderPath, indent, isInProduction, splitHighlight } from './catalogRules';
import { Skeleton } from '../../Skeleton';
import { focusRingCls } from '../../formStyles';

/** The pieces a project row is built from, shared by the desktop tree and the phone list. */

/** Text with the search terms marked. */
export function Highlight({ text, q }: { text: string; q: string }) {
  return (
    <>
      {splitHighlight(text, q).map((seg, i) =>
        seg.hit ? <mark key={i} className="rounded-sm bg-bambu-green/30 text-inherit">{seg.text}</mark> : <span key={i}>{seg.text}</span>,
      )}
    </>
  );
}

/** The row's picture: the thumbnail fades in as it loads instead of popping (a lazily loaded
 *  one arrives while the list is on screen). A cached image is complete before React can
 *  listen for `load`, so the ref reads `complete` as well. */
export function Thumb({ item, className }: { item: ProjectCatalogItem; className: string }) {
  const [loaded, setLoaded] = useState(false);
  return (
    <div className={`${className} flex shrink-0 items-center justify-center overflow-hidden rounded-lg border border-bambu-dark-tertiary bg-bambu-dark`}>
      {item.thumbnail_file_id !== null ? (
        <img
          src={api.getLibraryFileThumbnailUrl(item.thumbnail_file_id)}
          alt=""
          loading="lazy"
          ref={(el) => {
            if (el?.complete) setLoaded(true);
          }}
          onLoad={() => setLoaded(true)}
          onError={() => setLoaded(true)}
          className={`h-full w-full object-cover brightness-125 contrast-110 transition-opacity duration-200 ease-out ${loaded ? 'opacity-100' : 'opacity-0'}`}
        />
      ) : (
        <Box className="h-4 w-4 text-bambu-gray/40" aria-hidden />
      )}
    </div>
  );
}

/** The printed count: green once the target is met, a dash when never printed. */
export function PrintedCell({ item }: { item: ProjectCatalogItem }) {
  if (item.target_count) {
    const done = item.printed_count >= item.target_count;
    return <span className={done ? 'text-bambu-green' : 'text-white'}>{`${item.printed_count}/${item.target_count}`}</span>;
  }
  return item.printed_count > 0 ? <span className="text-white">{item.printed_count}</span> : <span className="text-bambu-gray/50">—</span>;
}

/** The project code, search terms marked; nothing when the project has none. */
export function CodeMark({ item, q }: { item: ProjectCatalogItem; q: string }) {
  return item.code && <span className="font-mono text-[11px] text-bambu-green"><Highlight text={item.code} q={q} /></span>;
}

/** The flame on a project with an open order. */
export function InProductionFlame({ item }: { item: ProjectCatalogItem }) {
  const { t } = useTranslation();
  return isInProduction(item) && <Flame className="h-3.5 w-3.5 shrink-0 text-amber-300" aria-label={t('projectsPdm.catalog.inProduction')} />;
}

/** The folder picker of every "Move to folder…": the top level, then each folder by its path.
 *  `exclude` (a folder being moved) drops that folder's own subtree. Escape calls `onCancel`. */
export function FolderMoveSelect({
  folders,
  value,
  exclude,
  onPick,
  onCancel,
  ...rest
}: {
  folders: ProjectFolder[];
  value: number | null;
  exclude?: number;
  onPick: (folderId: number | null) => void;
  onCancel?: () => void;
} & Omit<SelectHTMLAttributes<HTMLSelectElement>, 'value' | 'onChange'>) {
  const { t } = useTranslation();
  const blocked = exclude === undefined ? null : descendantIds(folders, exclude);
  return (
    <select autoFocus aria-label={t('projectsPdm.catalog.moveTo')} defaultValue={value ?? ''} {...rest}
      onChange={(e) => onPick(e.target.value ? Number(e.target.value) : null)}
      onKeyDown={(e) => e.key === 'Escape' && onCancel?.()}>
      <option value="">{t('projectsPdm.catalog.atTop')}</option>
      {folders.filter((f) => !blocked?.has(f.id)).map((f) => <option key={f.id} value={f.id}>{folderPath(folders, f.id).join(' › ')}</option>)}
    </select>
  );
}

/** The list could not be fetched: say so (an empty list would read as "no projects") and offer a retry. */
export function CatalogLoadError({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation();
  return (
    <div role="alert" className="flex flex-col items-center gap-3 px-4 py-10 text-center text-sm text-bambu-gray">
      <span className="flex items-center gap-2 text-red-400"><AlertTriangle className="h-4 w-4" aria-hidden />{t('projectsPdm.catalog.loadFailed')}</span>
      <button type="button" onClick={onRetry}
        className={`btn-press rounded-lg border border-bambu-dark-tertiary px-3 py-1.5 text-white hover:bg-bambu-dark-tertiary ${focusRingCls}`}>{t('common.retry')}</button>
    </div>
  );
}

/** Placeholder rows while the first list loads. */
export function RowSkeletons({ thumb }: { thumb: string }) {
  return (
    <ul data-testid="catalog-skeleton" aria-busy="true" className="divide-y divide-bambu-dark-tertiary/60">
      {[0, 1, 2, 3, 4].map((i) => (
        <li key={i} className="flex items-center gap-3 px-3 py-2">
          <Skeleton className={`${thumb} shrink-0 rounded-lg`} />
          <div className="flex-1 space-y-1.5">
            <Skeleton className="h-3.5 w-1/2 rounded" />
            <Skeleton className="h-2.5 w-3/4 rounded" />
          </div>
        </li>
      ))}
    </ul>
  );
}

/** The inline "Move to folder…" picker under a row (the row's ⋯ menu opens it). */
export function MovePicker({ depth, folders, value, exclude, onPick, onCancel }: {
  /** The row's depth when the picker sits outside the row's own indented box. */
  depth?: number;
  folders: ProjectFolder[];
  value: number | null;
  exclude?: number;
  onPick: (folderId: number | null) => void;
  onCancel: () => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="animate-rise-sm flex basis-full items-center gap-2 py-1 pr-3 text-xs text-bambu-gray" style={depth === undefined ? undefined : indent(depth)} onClick={(e) => e.stopPropagation()}>
      <FolderInput className="h-3.5 w-3.5" aria-hidden />
      <FolderMoveSelect folders={folders} value={value} exclude={exclude} onPick={onPick} onCancel={onCancel}
        className="rounded border border-bambu-dark-tertiary bg-bambu-dark px-2 py-1 text-xs text-white" />
      <button type="button" onClick={onCancel} className={`ml-auto rounded px-1 hover:text-white ${focusRingCls}`}>{t('common.cancel')}</button>
    </div>
  );
}
