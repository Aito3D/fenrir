import { CheckCircle, Clock, Play, XCircle } from 'lucide-react';
import {
  fileStatus,
  plannedCount,
  unsuccessfulCount,
  type FileCounts,
  type FileStatus,
} from '../../../utils/projectFileProgress';

type TFunction = (key: string, options?: Record<string, unknown>) => string;

const FILE_STATUS_TEXT: Record<FileStatus, string> = {
  done: 'text-status-ok',
  printing: 'text-blue-700 dark:text-blue-400',
  queued: 'text-violet-700 dark:text-violet-400',
  inProgress: 'text-status-warning',
  none: 'text-bambu-gray',
};

const FILE_STATUS_BAR: Record<FileStatus, string> = {
  done: 'bg-status-ok',
  printing: 'bg-blue-500',
  queued: 'bg-violet-500',
  inProgress: 'bg-status-warning',
  none: 'bg-bambu-gray',
};

/**
 * Per-file print status (#1897): completed, printing and queued prints, out of
 * Copies per File when the project sets it. Green once completed prints reach
 * the target, blue while a print of the file is running, violet when its jobs
 * only wait in the queue, amber when it is short of the target with nothing
 * running or queued, gray with nothing yet. Failed and rejected prints show as one
 * red count, so a file whose prints all failed does not look like one nobody
 * started; the tooltip splits them.
 */
export function FileProgressBadge({
  counts,
  target,
  t,
}: {
  counts: FileCounts;
  target: number | null | undefined;
  t: TFunction;
}) {
  const status = fileStatus(counts, target);
  // Without a target there is nothing to fall short of: no badge until something happened.
  const unsuccessful = unsuccessfulCount(counts);
  if (!target && status === 'none' && unsuccessful === 0) return null;

  // Same order as the filters above the list: queued, printing, failed, done.
  const tooltip = [
    t('projectDetail.files.queuedCount', { count: counts.queued }),
    t('projectDetail.files.printingCount', { count: counts.printing }),
    t('projectDetail.files.failedCount', { count: counts.failed }),
    t('projectDetail.files.rejectedCount', { count: counts.rejected }),
    target
      ? t('projectDetail.files.progressTooltip', { done: counts.completed, target })
      : t('projectDetail.files.printedCount', { count: counts.completed }),
  ].join('\n');

  // Completed comes last, next to the target it is counted against.
  const parts = (
    <>
      {counts.queued > 0 && (
        <>
          <span className="inline-flex items-center gap-0.5">
            {counts.queued}
            <Clock className="w-3 h-3" aria-hidden="true" />
          </span>
          <span aria-hidden="true">·</span>
        </>
      )}
      {counts.printing > 0 && (
        <>
          <span className="inline-flex items-center gap-0.5">
            {counts.printing}
            <Play className="w-3 h-3" aria-hidden="true" />
          </span>
          <span aria-hidden="true">·</span>
        </>
      )}
      {unsuccessful > 0 && (
        <>
          <span className="inline-flex items-center gap-0.5 text-status-error" data-testid="file-unsuccessful-count">
            {unsuccessful}
            <XCircle className="w-3 h-3" aria-hidden="true" />
          </span>
          <span aria-hidden="true">·</span>
        </>
      )}
      <span className="inline-flex items-center gap-0.5">
        {counts.completed}
        <CheckCircle className="w-3 h-3" aria-hidden="true" />
      </span>
    </>
  );

  if (!target) {
    return (
      <span
        className="shrink-0 inline-flex items-center gap-1 text-xs px-1.5 py-0.5 rounded-full bg-bambu-dark text-bambu-gray"
        title={tooltip}
        data-testid="file-progress-badge"
      >
        {parts}
      </span>
    );
  }

  const donePct = Math.min((counts.completed / target) * 100, 100);
  const plannedPct = Math.min((plannedCount(counts) / target) * 100, 100) - donePct;
  return (
    <div className="shrink-0 min-w-20" title={tooltip} data-testid="file-progress-badge" data-status={status}>
      <p className={`text-xs font-medium flex items-center justify-end gap-1 ${FILE_STATUS_TEXT[status]}`}>
        {parts}
        <span>/ {target}</span>
      </p>
      <div className="h-1 bg-bambu-dark rounded-full overflow-hidden mt-1 flex">
        <div className={`h-full ${FILE_STATUS_BAR[status]}`} style={{ width: `${donePct}%` }} />
        {plannedPct > 0 && (
          <div className={`h-full ${FILE_STATUS_BAR[status]} opacity-40`} style={{ width: `${plannedPct}%` }} />
        )}
      </div>
    </div>
  );
}
