import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { RefObject } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { api, ApiError } from '../../../api/client';
import type { ProjectFileOut, ProjectTreeResponse, ResliceResult } from '../../../api/client';
import { useToast } from '../../../contexts/ToastContext';
import { failureMessage } from '../failureMessage';
import { projectTreeQuery } from '../projectQueries';

interface ResliceRun {
  itemId: number;
  jobId: number;
  percent: number | null;
  error: string | null;
  /** undefined = slice only; a task id or null = open the print flow for that order / none once done. */
  queueTaskId: number | null | undefined;
}

export interface ResliceJobs {
  runFor: (itemId: number) => ResliceRun | undefined;
  start: (itemId: number, revisionId: number, fileId: number, pipelineId: number, queueTaskId: number | null | undefined) => Promise<void>;
  dismiss: (itemId: number) => void;
  /** Head of the queue of finished "Trancher + file" runs: the panel opens the print flow for it;
   *  `clearPrintNext` drops it so the next one (if any) shows. */
  printNext: { file: ProjectFileOut; taskId: number | null } | null;
  clearPrintNext: () => void;
}

const POLL_MS = 1500;

/** The tracker while the re-slice UI is off (RESLICE_UI_ENABLED): no runs, no polling. */
export const NO_RESLICE: ResliceJobs = {
  runFor: () => undefined,
  start: async () => {},
  dismiss: () => {},
  printNext: null,
  clearPrintNext: () => {},
};

/** Re-trancher runs of one project, keyed by item (one run per item at a time).
 *  Lives with the files panel: leaving the page stops polling, but the backend still
 *  creates the revision; "Trancher + file" then does not open the print flow. */
export function useResliceJobs(projectId: number): ResliceJobs {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [runs, setRuns] = useState<ReadonlyMap<number, ResliceRun>>(() => new Map());
  const [printQueue, setPrintQueue] = useState<NonNullable<ResliceJobs['printNext']>[]>([]);
  const runsRef = useRef(runs);
  useEffect(() => {
    runsRef.current = runs;
  }, [runs]);
  // Unmount-only guard for a completion in flight. Not the poll effect's `cancelled`: that
  // effect restarts whenever the number of pending runs changes, which a completion itself
  // causes (its run is removed before the tree loads) as does another item starting a run.
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const update = useCallback((itemId: number, next: ResliceRun | null) => {
    setRuns((prev) => {
      const map = new Map(prev);
      if (next) map.set(itemId, next);
      else map.delete(itemId);
      return map;
    });
  }, []);

  const start = useCallback<ResliceJobs['start']>(
    async (itemId, revisionId, fileId, pipelineId, queueTaskId) => {
      try {
        const res = await api.resliceProjectRevision(revisionId, { file_id: fileId, pipeline_id: pipelineId });
        update(itemId, { itemId, jobId: res.job_id, percent: null, error: null, queueTaskId });
      } catch (e) {
        showToast(failureMessage(t, 'projectsPdm.reslice.startFailed', e), 'error');
      }
    },
    [showToast, t, update],
  );

  const finish = useCallback(
    async (run: ResliceRun, result: ResliceResult) => {
      update(run.itemId, null);
      let tree: ProjectTreeResponse | undefined;
      try {
        tree = await queryClient.fetchQuery<ProjectTreeResponse>({ ...projectTreeQuery(projectId), staleTime: 0 });
      } catch {
        // The revision exists anyway; the panel refetches on its own.
      }
      if (!mountedRef.current) return;
      const { file, values } = finishedRevision(tree, result);
      if (run.queueTaskId !== undefined && !file) {
        showToast(t('projectsPdm.reslice.queueSkipped', values), 'info');
        return;
      }
      showToast(t('projectsPdm.reslice.done', values), 'success');
      if (run.queueTaskId !== undefined && file) {
        const entry = { file, taskId: run.queueTaskId };
        setPrintQueue((q) => [...q, entry]);
      }
    },
    [projectId, queryClient, showToast, t, update],
  );

  const pending = [...runs.values()].filter((r) => r.error === null).length;
  useResliceJobPoll(pending, runsRef, finish, update, t);

  return useMemo(
    () => ({
      runFor: (itemId: number) => runs.get(itemId),
      start,
      dismiss: (itemId: number) => update(itemId, null),
      printNext: printQueue[0] ?? null,
      clearPrintNext: () => setPrintQueue((q) => q.slice(1)),
    }),
    [runs, printQueue, start, update],
  );
}

/** The finished run's new file, looked up in the freshly read tree (undefined when the
 *  result names none or the tree is missing it), and the toast values: the item's name
 *  (the result's filename when the tree lacks the item) and the new revision number. */
function finishedRevision(tree: ProjectTreeResponse | undefined, result: ResliceResult) {
  const items = tree?.sections.flatMap((s) => s.items) ?? [];
  const file =
    result.file_id === null
      ? undefined
      : items.flatMap((i) => i.revisions).flatMap((r) => r.files).find((f) => f.id === result.file_id);
  const name = items.find((i) => i.id === result.item_id)?.name ?? result.filename;
  return { file, values: { name, number: result.revision_number } };
}

/** Polls every pending (error-free) run each POLL_MS while there is at least one; restarts
 *  whenever the count of pending runs changes. One poll round in flight at a time. */
function useResliceJobPoll(
  pending: number,
  runsRef: RefObject<ReadonlyMap<number, ResliceRun>>,
  finish: (run: ResliceRun, result: ResliceResult) => Promise<void>,
  update: (itemId: number, next: ResliceRun | null) => void,
  t: TFunction,
) {
  useEffect(() => {
    if (pending === 0) return;
    let cancelled = false;
    let polling = false; // one poll round in flight at a time (see SliceJobTrackerContext)
    const timer = setInterval(async () => {
      if (cancelled || polling) return;
      polling = true;
      try {
        await pollRuns(runsRef, () => cancelled, finish, update, t);
      } finally {
        polling = false;
      }
    }, POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [pending, finish, t, update, runsRef]);
}

/** One poll round: reads each pending run's job and finishes, fails or advances it. Stops
 *  as soon as the poll is cancelled; skips a run dismissed or replaced meanwhile. */
async function pollRuns(
  runsRef: RefObject<ReadonlyMap<number, ResliceRun>>,
  isCancelled: () => boolean,
  finish: (run: ResliceRun, result: ResliceResult) => Promise<void>,
  update: (itemId: number, next: ResliceRun | null) => void,
  t: TFunction,
) {
  for (const run of [...runsRef.current.values()].filter((r) => r.error === null)) {
    try {
      const state = await api.getSliceJob(run.jobId);
      if (isCancelled()) return;
      // Dismissed or replaced while the request was in flight.
      if (runsRef.current.get(run.itemId)?.jobId !== run.jobId) continue;
      if (state.status === 'completed' && state.result && 'revision_id' in state.result) {
        await finish(run, state.result);
      } else if (state.status === 'failed' || state.status === 'completed') {
        // A completed job without a revision would otherwise poll forever.
        update(run.itemId, { ...run, error: state.error_detail || t('common.unknownError') });
      } else {
        update(run.itemId, { ...run, percent: state.progress ? Math.round(state.progress.total_percent) : null });
      }
    } catch (e) {
      // A 404 means the job is gone (restart, expiry, no read permission): stop, don't spin forever.
      if (e instanceof ApiError && e.status === 404) {
        if (runsRef.current.get(run.itemId)?.jobId === run.jobId) {
          update(run.itemId, { ...run, error: t('projectsPdm.reslice.jobLost') });
        }
      }
      // anything else is transient: retry next tick
    }
  }
}
