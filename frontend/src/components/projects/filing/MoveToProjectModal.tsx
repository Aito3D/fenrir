import { useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Loader2 } from 'lucide-react';
import { api } from '../../../api/client';
import type { MoveToProjectResult } from '../../../api/client';
import { Button } from '../../Button';
import { ProjectOptionButton, ProjectSearchInput } from '../ProjectCodeChip';
import { projectKeys, useProjectSearch, useProjectTree } from '../projectQueries';
import { catalogKeys } from '../catalog/useProjectCatalog';
import { DIALOG_CLOSING_CARD_CLS, DIALOG_CLOSING_OVERLAY_CLS, OVERLAY_CLS } from '../dialogStyles';
import { useDialogExit } from '../useDialogExit';
import { focusRingCls } from '../../formStyles';
import { useToast } from '../../../contexts/ToastContext';
import { useIsolatedEscape } from '../../../hooks/useIsolatedEscape';

interface PickedProject {
  id: number;
  code: string | null;
  name: string;
}

/** 'auto' = the item comes from each file name; 'new' = the typed name. */
type ItemChoice = 'auto' | 'new' | number;

interface Props {
  /** The File Manager files to move (the first one drives the suggestions). */
  fileIds: number[];
  /** The file's name when one file is moved (shown under the title). */
  fileName?: string;
  onClose: () => void;
  /** After a successful move, before the dialog closes (clears the selection). */
  onMoved?: (result: MoveToProjectResult) => void;
}

type Translate = (key: string, opts?: Record<string, unknown>) => string;

/** Skip codes from the backend → the short reason shown to the user. Copy
 *  errors and concurrent changes read the same: try again. */
const SKIP_REASON_KEYS: Record<string, string> = {
  not_printable: 'notPrintable',
  source_missing: 'sourceMissing',
  already_in_project: 'alreadyInProject',
  trashed: 'trashed',
  not_found: 'notFound',
  not_owner: 'notOwner',
  copy_failed: 'retry',
  conflict: 'retry',
  error: 'retry',
};

/** Why files were skipped: one reason as is, several each with their count
 *  ("not a 3MF/G-code file (2), file missing on disk (1)"). Unknown codes
 *  show the backend's own reason. */
function skipReasons(t: Translate, skipped: MoveToProjectResult['skipped']): string {
  const counts = new Map<string, number>();
  for (const s of skipped) {
    const key = SKIP_REASON_KEYS[s.code];
    const label = key ? t(`projectsPdm.filing.skipReason.${key}`) : s.reason || s.code;
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  if (counts.size === 1) return [...counts.keys()][0];
  return [...counts.entries()].map(([reason, n]) => `${reason} (${n})`).join(', ');
}

/** One summary line for a move (the toast shows a single line): files moved
 *  (copies included), the copy note, then the skipped count and why. */
function moveResultMessage(t: Translate, result: MoveToProjectResult, code: string): string {
  const filed = result.moved.length + result.copied.length;
  const parts: string[] = [];
  if (filed > 0) parts.push(t('projectsPdm.filing.moved', { count: filed, code }));
  if (result.copied.length > 0) parts.push(t('projectsPdm.filing.copiedNote'));
  if (result.skipped.length > 0) {
    parts.push(
      t('projectsPdm.filing.skippedWithReasons', {
        count: result.skipped.length,
        reasons: skipReasons(t, result.skipped),
      }),
    );
  }
  return parts.join(' · ');
}

const optionCls = (selected: boolean) =>
  `flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-sm text-white transition-colors ${
    selected ? 'bg-bambu-green/20 ring-1 ring-bambu-green/60' : 'hover:bg-bambu-dark-tertiary/40'
  } ${focusRingCls}`;
const radioRowCls =
  'flex min-h-[40px] cursor-pointer items-center gap-3 rounded-lg border border-bambu-dark-tertiary px-3 py-2 text-sm text-white hover:bg-bambu-dark-tertiary has-[:checked]:border-bambu-green/60';

type Suggestion = Awaited<ReturnType<typeof api.getFileProjectSuggestions>>[number];
type ProjectSearch = ReturnType<typeof useProjectSearch>;

/** The project chooser: the first file's suggestions, then the project search
 *  and its results (the search state lives in the modal). */
function ProjectChooser({ suggestions, search, searching, project, onPick }: {
  suggestions: Suggestion[];
  search: Pick<ProjectSearch, 'q' | 'setQ' | 'results'>;
  searching: boolean;
  project: PickedProject | null;
  onPick: (p: PickedProject, itemId?: number | null) => void;
}) {
  const { t } = useTranslation();
  const { q, setQ, results } = search;
  return (
    <>
      {suggestions.length > 0 && (
        <section className="space-y-1">
          <h3 className="text-xs font-medium uppercase tracking-wide text-bambu-gray">{t('projectsPdm.filing.suggested')}</h3>
          <ul className="space-y-0.5">
            {suggestions.map((s) => {
              const selected = project?.id === s.project_id;
              return (
                <li key={s.project_id}>
                  <ProjectOptionButton
                    code={s.code}
                    name={s.name}
                    pressed={selected}
                    onClick={() => onPick({ id: s.project_id, code: s.code, name: s.name }, s.item_id)}
                    className={optionCls(selected)}
                  >
                    {s.item_name && <span className="flex-shrink-0 truncate text-xs text-bambu-gray">{s.item_name}</span>}
                  </ProjectOptionButton>
                </li>
              );
            })}
          </ul>
        </section>
      )}

      <section className="space-y-1">
        <ProjectSearchInput
          value={q}
          onChange={setQ}
          label={t('projectsPdm.filing.searchProject')}
          className="flex items-center gap-2 rounded-md border border-bambu-dark-tertiary bg-bambu-dark px-2 py-1.5"
        >
          {searching && <Loader2 aria-hidden="true" className="h-3.5 w-3.5 animate-spin text-bambu-gray" />}
        </ProjectSearchInput>
        {results.length > 0 && (
          <ul className="max-h-48 space-y-0.5 overflow-y-auto">
            {results.map((p) => {
              const selected = project?.id === p.id;
              return (
                <li key={p.id}>
                  <ProjectOptionButton
                    code={p.code}
                    name={p.name}
                    pressed={selected}
                    onClick={() => onPick({ id: p.id, code: p.code, name: p.name })}
                    className={optionCls(selected)}
                  />
                </li>
              );
            })}
          </ul>
        )}
      </section>
    </>
  );
}

/** Which Impression item the files go into: automatic, an existing one, or a new one. */
function TargetItemFieldset({ items, treeLoading, itemChoice, onItemChoice, newItemName, onNewItemName }: {
  items: { id: number; name: string }[];
  treeLoading: boolean;
  itemChoice: ItemChoice;
  onItemChoice: (choice: ItemChoice) => void;
  newItemName: string;
  onNewItemName: (name: string) => void;
}) {
  const { t } = useTranslation();
  return (
    <fieldset className="space-y-2">
      <legend className="mb-1 text-xs font-medium uppercase tracking-wide text-bambu-gray">
        {t('projectsPdm.filing.targetItem')}
      </legend>
      <label className={radioRowCls}>
        <input
          type="radio"
          name="move-to-project-item"
          checked={itemChoice === 'auto'}
          onChange={() => onItemChoice('auto')}
          className="accent-bambu-green"
        />
        <span>{t('projectsPdm.filing.autoItem')}</span>
      </label>
      {treeLoading ? (
        <p role="status" className="flex items-center gap-2 px-3 text-sm text-bambu-gray-light">
          <Loader2 className="h-4 w-4 animate-spin text-bambu-green" aria-hidden="true" />
          {t('common.loading')}
        </p>
      ) : (
        items.map((item) => (
          <label key={item.id} className={radioRowCls}>
            <input
              type="radio"
              name="move-to-project-item"
              checked={itemChoice === item.id}
              onChange={() => onItemChoice(item.id)}
              className="accent-bambu-green"
            />
            <span className="min-w-0 break-words">{item.name}</span>
          </label>
        ))
      )}
      <label className={radioRowCls}>
        <input
          type="radio"
          name="move-to-project-item"
          checked={itemChoice === 'new'}
          onChange={() => onItemChoice('new')}
          className="accent-bambu-green"
        />
        <span>{t('projectsPdm.filing.newItem')}</span>
      </label>
      {itemChoice === 'new' && (
        <input
          type="text"
          autoFocus
          value={newItemName}
          onChange={(e) => onNewItemName(e.target.value)}
          aria-label={t('projectsPdm.filing.newItem')}
          placeholder={t('projectsPdm.filing.newItemPlaceholder')}
          maxLength={200}
          className="w-full rounded-md border border-bambu-dark-tertiary bg-bambu-dark px-3 py-2 text-sm text-white placeholder:text-bambu-gray focus:border-bambu-green focus:outline-none"
        />
      )}
    </fieldset>
  );
}

/** File Manager → project: suggestions for the first file, a project search,
 *  then which Impression item the files go into. */
export function MoveToProjectModal({ fileIds, fileName, onClose, onMoved }: Props) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const dialogRef = useRef<HTMLDivElement>(null);
  const { closing, requestClose } = useDialogExit(onClose);
  useIsolatedEscape(requestClose, dialogRef);

  const [project, setProject] = useState<PickedProject | null>(null);
  const [itemChoice, setItemChoice] = useState<ItemChoice>('auto');
  const [newItemName, setNewItemName] = useState('');

  const firstFileId = fileIds[0];
  const { data: suggestions = [] } = useQuery({
    queryKey: ['file-project-suggestions', firstFileId],
    queryFn: () => api.getFileProjectSuggestions(firstFileId),
    enabled: firstFileId !== undefined,
    retry: false,
  });
  const { q, setQ, results, isFetching: searching } = useProjectSearch('move-to-project', suggestions.map((s) => s.project_id));
  const { data: tree, isLoading: treeLoading } = useProjectTree(project?.id, { enabled: project !== null, retry: false });
  const items = tree?.sections.find((s) => s.section === 'impression')?.items ?? [];

  const move = useMutation({
    mutationFn: (target: PickedProject) =>
      api.importLibraryFilesToProject(target.id, {
        file_ids: fileIds,
        ...(typeof itemChoice === 'number' ? { item_id: itemChoice } : {}),
        ...(itemChoice === 'new' ? { new_item_name: newItemName.trim() } : {}),
      }),
    onSuccess: (result, target) => {
      for (const key of [
        ['library-files'],
        ['library-folders'],
        ['library-stats'],
        projectKeys.tree(target.id),
        ['project-files', target.id],
        ['project-file-progress', target.id],
        catalogKeys.all(), // the catalog row's file count and recommended revision
      ]) {
        queryClient.invalidateQueries({ queryKey: key });
      }
      const filed = result.moved.length + result.copied.length;
      showToast(
        moveResultMessage(t, result, target.code ?? target.name),
        result.skipped.length > 0 ? 'warning' : filed > 0 ? 'success' : 'info',
      );
      onMoved?.(result);
      requestClose();
    },
    onError: (error: Error) => showToast(error.message, 'error'),
  });

  const pick = (p: PickedProject, itemId: number | null = null) => {
    setProject(p);
    setItemChoice(itemId ?? 'auto');
  };

  const canMove =
    project !== null && !move.isPending && (itemChoice !== 'new' || newItemName.trim() !== '');
  const title = t('projectsPdm.filing.moveTitle');
  const subject =
    fileIds.length === 1 && fileName ? fileName : t('projectsPdm.filing.fileCount', { count: fileIds.length });

  return createPortal(
    <div className={closing ? `${OVERLAY_CLS} ${DIALOG_CLOSING_OVERLAY_CLS}` : OVERLAY_CLS} onClick={closing ? undefined : requestClose}>
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        tabIndex={-1}
        inert={closing || undefined}
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[90vh] w-full max-w-lg flex-col gap-4 overflow-y-auto rounded-xl border border-bambu-dark-tertiary bg-bambu-dark-secondary p-5 focus:outline-none animate-modal-in${closing ? ` ${DIALOG_CLOSING_CARD_CLS}` : ''}`}
      >
        <div className="min-w-0">
          <h2 className="text-lg font-semibold text-white">{title}</h2>
          <p className="mt-0.5 truncate text-sm text-bambu-gray" title={subject} data-testid="move-to-project-subject">
            {subject}
          </p>
        </div>

        <ProjectChooser
          suggestions={suggestions}
          search={{ q, setQ, results }}
          searching={searching}
          project={project}
          onPick={pick}
        />

        {project && (
          <TargetItemFieldset
            items={items}
            treeLoading={treeLoading}
            itemChoice={itemChoice}
            onItemChoice={setItemChoice}
            newItemName={newItemName}
            onNewItemName={setNewItemName}
          />
        )}

        <div className="flex justify-end gap-2">
          <Button type="button" variant="secondary" onClick={requestClose}>
            {t('common.cancel')}
          </Button>
          <Button
            type="button"
            disabled={!canMove}
            onClick={() => project && move.mutate(project)}
            aria-label={t('projectsPdm.filing.move')}
          >
            {move.isPending ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : t('projectsPdm.filing.move')}
          </Button>
        </div>
      </div>
    </div>,
    document.body,
  );
}
