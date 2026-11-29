import { memo, useCallback, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Loader2, Trash2, Undo2 } from 'lucide-react';
import { ArchiveGrid } from './archives/ArchiveGrid';
import { ArchiveToolbar } from './ArchiveToolbar';
import { CardView } from './CardView';
import { HoldButton } from './HoldButton';
import { Button } from '../Button';
import type { AitoProject } from '../../api/client';
import { useArchiveGroups } from '../../hooks/useArchiveGroups';
import { sortDone, type DoneSort } from '../../utils/aitoDoneArchive';
import { matchesSearch } from '../../utils/aitoSearch';
import { useProjectCodes } from '../projects/aito/useProjectCodes';
import { formatElapsedTime } from '../../utils/date';
import { restoreButtonCls, restoreHoldDurationMs } from './restoreButton';
import { useRestoreProject } from './useRestoreProject';

/** One deleted project, with the only action it has left.
 *
 *  Its own component for the reason `DoneCard` is: the restore mutation is
 *  per-project, and this is the one-per-project layer. */
const TrashCard = memo(function TrashCard({
  project,
  onExpandCard,
  canUpdate,
}: {
  project: AitoProject;
  onExpandCard: (id: number) => void;
  /** POST /{project_id}/restore enforces Permission.AITO_UPDATE — see
   *  AitoPage's own doc. */
  canUpdate: boolean;
}) {
  const { t } = useTranslation();
  // Stable for the memo here and CardView's: an inline closure per grid
  // render would re-render every card in the archive.
  const onExpand = useCallback(() => onExpandCard(project.id), [onExpandCard, project.id]);
  const restore = useRestoreProject();

  return (
    <CardView
      project={project}
      onExpand={onExpand}
      // `updated_at`, because a soft delete is the last write the row took.
      footerNote={t('aito.deletedOn', { date: formatElapsedTime(project.updated_at, t) })}
      actions={
        canUpdate ? (
          <HoldButton
            onHold={() => restore.run(project)}
            durationMs={restoreHoldDurationMs}
            disabled={restore.isPending}
            label={t('aito.restore')}
            hint={t('aito.holdToConfirm')}
            className={restoreButtonCls}
          >
            <Undo2 className="relative w-3.5 h-3.5" />
          </HoldButton>
        ) : undefined
      }
    />
  );
});

/** A soft delete is the last write the row took. */
const deletedAt = (project: AitoProject) => project.updated_at;

/** Deleted projects, as a grid — the same shape as the Done archive.
 *
 *  This replaced a modal holding a list of stripped-down rows. Two archives
 *  that behave differently is one archive too many: a card in the trash now
 *  looks like a card everywhere else, opens the same detail panel, is filtered
 *  by the same board search, and is restored by the same hold-to-confirm
 *  gesture Done uses.
 *
 *  Ordered by `updated_at` descending by default — most recently deleted
 *  first, which is the one you are almost always here for. The same sort
 *  menu as Done (one remembered preference serves both; only the word
 *  "deleted" differs), and a date sort groups the grid by month. No outcome
 *  pills: a trashed card can be a quote that was never answered, which is
 *  neither accepted nor declined, so those words would lie here.
 *
 *  The rows are the caller's: `AitoPage` owns the ['aito-trash'] query because
 *  it also has to resolve a trashed project for the detail panel, and the
 *  board query it normally looks in does not carry deleted rows. */
export function TrashGrid({
  projects,
  query,
  sort,
  onSort,
  isLoading,
  isError,
  onRetry,
  onExpandCard,
  canUpdate,
}: {
  projects: AitoProject[];
  query: string;
  sort: DoneSort;
  onSort: (next: DoneSort) => void;
  isLoading: boolean;
  isError: boolean;
  onRetry: () => void;
  onExpandCard: (id: number) => void;
  /** Gates the restore control on every card — see TrashCard's own doc. */
  canUpdate: boolean;
}) {
  const { t } = useTranslation();

  const projectCodes = useProjectCodes(query);
  const visible = useMemo(
    () =>
      sortDone(
        projects.filter((project) => matchesSearch(project, query, projectCodes[String(project.id)])),
        sort,
        deletedAt,
      ),
    [projects, query, sort, projectCodes],
  );
  const groupOf = useArchiveGroups(sort, deletedAt);

  if (isError) {
    return (
      <div className="flex-1 text-center py-8 animate-rise">
        <AlertTriangle className="w-10 h-10 text-red-400 mx-auto mb-3" />
        <p className="text-white font-medium">{t('aito.loadFailed')}</p>
        <Button variant="secondary" onClick={onRetry} className="mt-4 mx-auto">
          {t('common.retry')}
        </Button>
      </div>
    );
  }

  // Unlike the Done grid, this view arrives with nothing: it is the only part
  // of the board with a fetch of its own, and it starts that fetch when the
  // user switches to it. Without this the empty state below flashes "nothing
  // in the trash" over every load, which is a lie about half a second long.
  if (isLoading) {
    return (
      <div className="flex-1 text-center py-8">
        <Loader2 className="w-8 h-8 text-bambu-gray mx-auto animate-spin" />
      </div>
    );
  }

  if (visible.length === 0) {
    return (
      <div className="flex-1 text-center py-8 animate-rise">
        <Trash2 className="w-10 h-10 text-bambu-gray mx-auto mb-3" />
        <p className="text-white font-medium">
          {t(query.trim() ? 'aito.searchNoResults' : 'aito.trashEmpty')}
        </p>
      </div>
    );
  }

  return (
    <>
      <ArchiveToolbar sort={sort} onSort={onSort} dateLabel="deleted" />
      <ArchiveGrid
        projects={visible}
        groupOf={groupOf ?? undefined}
        renderCard={(project) => (
          <TrashCard project={project} onExpandCard={onExpandCard} canUpdate={canUpdate} />
        )}
      />
    </>
  );
}
