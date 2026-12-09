import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, ChevronDown, Pencil } from 'lucide-react';
import { DeleteHoldButton } from './DeleteHoldButton';
import { Tooltip } from '../Tooltip';
import { ProjectProgress } from './ProjectProgress';
import { TaskStepFields } from './TaskStepFields';
import { TaskStepList } from './TaskStepList';
import { isTaskFinished, taskSteps } from './services';
import { Money } from '../calculator/shared';
import { focusRingCls } from '../formStyles';
import { useCurrency } from '../../hooks/useCurrency';
import { taskTotal } from '../../utils/taskDraft';
import type { TaskDraft } from '../../utils/taskDraft';
import type { SectionRevisionSummary } from '../../api/client';
import { TaskDropZone, TaskProjectRow } from '../projects/aito/TaskProjectRow';
import { useTaskProjectLink } from '../projects/aito/useOrderProjectLinks';
import type { ServiceId } from './services';

/** How long the removal fold plays before `onRemove` actually fires — matches
 *  the fold's `duration-200` below. */
const REMOVE_FOLD_MS = 200;

export interface TaskRowProps {
  task: TaskDraft;
  index: number;
  onChange: (next: TaskDraft) => void;
  /** Absent, not merely disabled, when this row cannot be removed (see
   *  TaskEditor's `minRows`) — the control disappears entirely rather than
   *  sitting there inert. */
  onRemove?: () => void;
  /** Whether the row's body is showing the edit form (`TaskStepFields`,
   *  Task 11) instead of the read-only `TaskStepList`. Owned by the caller. */
  editing: boolean;
  /** Absent: no pencil (the user may not edit tasks). */
  onToggleEdit?: () => void;
  /** Called when focus leaves this row, so a debounced save can flush early
   *  rather than waiting out its timer. Optional: the create modal holds its
   *  tasks locally and has nothing to flush. */
  onRowBlur?: (task: TaskDraft) => void;
  /** Passed straight to `TaskStepList` — see its own prop doc. Required, not
   *  defaulted: a default is exactly how a caller with no quote (the create
   *  modal) would silently inherit the wrong answer. */
  canTick: boolean;
  /** True while this row's create POST is still in flight — see
   *  `TaskEditor`'s `pendingUids`. Disables the edit form (`TaskStepFields`)
   *  so nothing typed here can be silently overwritten once the POST
   *  resolves, and hides the delete control the same way `onRemove` being
   *  absent already does for a row that cannot be removed. Defaults to
   *  false, so every existing caller (and every persisted row) is
   *  unaffected. */
  pending?: boolean;
  /** Present only under `TaskEditor`'s accordion mode (the create drawer).
   *  When set, the header (chevron + name + count + total) becomes a
   *  disclosure button toggling `collapsed`; absent, the header stays the
   *  plain always-open heading the detail panel relies on. The accessible
   *  name is the header's own text, so no extra label is needed. */
  onToggleCollapse?: () => void;
  /** Folds progress and the body (form/step list, the latter carrying each
   *  step's own description) away, leaving the one-line header. Only
   *  meaningful with `onToggleCollapse`. The body stays mounted but `inert`
   *  so the fold animates height both ways — EXCEPT `TaskStepFields`, which
   *  keeps a conditional mount: a collapsed row in edit mode must not run
   *  ImpressionFields' three reference-data queries (see the body's own
   *  comment below). */
  collapsed?: boolean;
  /** The drag grab handle, rendered in the header's control cluster (before
   *  the pencil). Built by SortableTaskRow — the listeners and aria wiring
   *  live there — so this row stays presentational and callers without
   *  reordering (or with it currently unavailable) simply pass nothing. */
  dragHandle?: ReactNode;
  /** True while THIS row is the one being dragged: lifts it visually above
   *  its sliding siblings. Distinct from the list-wide fold (that arrives
   *  through `collapsed`). */
  dragging?: boolean;
  /** The parent project has been invoiced: the pencil and the remove control
   *  render DISABLED, each under a tooltip naming the reason, rather than
   *  vanishing the way a missing permission makes them vanish — a state the
   *  operator can see is different from a right they never had. Ticks are
   *  untouched (see TaskEditor's `locked`). The caller also forces `editing`
   *  off, so no form is ever on screen behind the greyed pencil. */
  locked?: boolean;
  /** The Aito order (card) this task belongs to. Present only in the detail
   *  panel, for a user who may read projects: the row then grows its "Projet"
   *  line, per-step file summaries and a native file drop target. Absent (the
   *  create drawer) = none of that, and no request. */
  orderId?: number;
}

/** One task of a project: title/description, the five services (each
 *  optional — an empty service is a disabled one), the task total, and the
 *  hold-to-remove control. Purely presentational: every edit is reported
 *  upward through `onChange` with a new object, never applied in place, so
 *  the same row serves a local draft array (create modal) or a row wired to
 *  a PATCH (detail panel) without knowing which.
 *
 *  Always open in the DETAIL panel: the row was collapsible when it held a
 *  form, and the cost of that was a click between the user and the one
 *  control they reach for most — Done. Now that read mode is a short step
 *  list, the row is simply a card there. The CREATE drawer opts back into
 *  collapsing via `onToggleCollapse` (accordion, see TaskEditor): a draft
 *  list can grow long and nothing in it is ever ticked, so compactness wins.
 *
 *  `TaskStepFields` (edit mode) still mounts only behind the pencil — and
 *  never while collapsed — so an open row in read mode still runs none of
 *  ImpressionFields' three reference-data queries. */
export function TaskRow({
  task,
  index,
  onChange,
  onRemove,
  editing,
  onToggleEdit,
  onRowBlur,
  canTick,
  pending = false,
  onToggleCollapse,
  collapsed = false,
  dragHandle,
  dragging = false,
  locked = false,
  orderId,
}: TaskRowProps) {
  const { t } = useTranslation();
  const currency = useCurrency();

  // The row's exit: a confirmed hold folds the whole card away (the same
  // grid 1fr→0fr idiom as the body fold below) and only THEN reports the
  // remove upward, so the rows underneath ride the fold instead of teleporting
  // up when this one unmounts. `setTimeout`, not `transitionend` — that event
  // never fires once reduced motion (or jsdom) drops the transition, and a
  // task that cannot be deleted is worse than one that skips its exit. The
  // callback rides a ref so the fold always fires the CURRENT index closure:
  // a sibling removed during these 200ms shifts this row's index, and the
  // mount-time closure would delete the wrong task.
  const [removing, setRemoving] = useState(false);
  const onRemoveRef = useRef(onRemove);
  onRemoveRef.current = onRemove;
  useEffect(() => {
    if (!removing) return;
    const id = window.setTimeout(() => onRemoveRef.current?.(), REMOVE_FOLD_MS);
    return () => window.clearTimeout(id);
  }, [removing]);

  const name = task.title.trim() || t('aito.taskFallbackName', { n: index + 1 });
  const finished = isTaskFinished(task);
  const steps = taskSteps(task);
  const link = useTaskProjectLink(orderId, task.id);
  const sectionSummaries = link?.project
    ? (link.sections as Partial<Record<ServiceId, SectionRevisionSummary[]>>)
    : undefined;
  const printCounts = link?.project
    ? { printed: link.printed, rejected: link.rejected, queued: link.queued, target: link.target }
    : undefined;
  // A control that greys out under the lock gets the reason as a tooltip —
  // one wrapper per control, since a disabled button cannot take focus and
  // the wrapper is what keyboard users land on. Unlocked, the control is
  // rendered bare, so nothing changes for the common case.
  // `align="end"`: these two sit at the task column's right edge, where a
  // centred bubble would be clipped by the column's own overflow.
  const lockable = (control: ReactNode) =>
    locked ? (
      <Tooltip content={t('aito.tasksLockedInvoiced')} align="end">
        {control}
      </Tooltip>
    ) : (
      control
    );

  const card = (
    <div
      // Finishing the last step turns the whole row green. That is the largest
      // state change in the panel and it used to arrive on a single frame, so
      // it gets the same 300ms the pills and the progress bar use — one tick,
      // one settling motion, wherever it shows up. The transition composes with
      // the mount `animate-rise` above: an animation and a transition on the
      // same element drive different properties here.
      //
      // `card-shadow` unconditionally: this is the ONLY thing in the panel
      // that casts one (see PanelCard's doc) — it is what ranks the task
      // column as the front plane against the four bordered-only reference
      // cards in the left column. The background stays a single declaration
      // per state, never two stacked `bg-*` utilities: those race each other
      // in Tailwind's generated stylesheet rather than composing.
      //
      // Finished used to be a flat `bg-bambu-green/5` — a 5%-alpha wash with
      // nothing under it. That was fine back when the whole panel was one
      // `bg-bambu-dark-secondary` tier, but Task 10 put the task column on
      // `bg-bambu-dark` canvas: blended, 5% green over that near-black canvas
      // reads as DARKER than an unfinished sibling's plain
      // `bg-bambu-dark-secondary`, i.e. a completed task looked recessed
      // instead of complete — the opposite of what finishing a task should
      // signal. `color-mix` against `--color-bambu-dark-secondary` (the
      // surface tier, not the canvas) fixes both problems at once: it is a
      // single background declaration (no cascade race) and it composes the
      // green tint over the same surface every other card sits on, in every
      // palette and in light mode, since it names the theme variable rather
      // than a literal colour.
      className={`animate-rise group rounded-[.6rem] border card-shadow transition-colors duration-300 ease-[var(--ease-signature)] motion-reduce:transition-none ${
        finished
          ? 'border-bambu-green/40 bg-[color-mix(in_srgb,var(--color-bambu-green)_5%,var(--color-bambu-dark-secondary))]'
          : 'border-bambu-dark-tertiary bg-bambu-dark-secondary'
      }${dragging ? ' scale-[1.02] shadow-xl' : ''}`}
      onBlur={(e) => {
        // focusout bubbles in React, so one handler covers every input in the
        // row. relatedTarget is where focus went: inside the row means the
        // user is still editing it, so there is nothing to flush yet.
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) onRowBlur?.(task);
      }}
    >
      <div className="flex items-center gap-2 p-3">
        {(() => {
          // One definition of the header payload, whatever wraps it — the
          // two branches below only differ in the wrapper, so a future badge
          // or style tweak cannot silently land in one and not the other.
          const headerContent = (
            <>
              <span className="text-sm font-medium text-white truncate min-w-0">{name}</span>
              {finished && (
                <Check className="w-3.5 h-3.5 flex-shrink-0 text-bambu-green" aria-label={t('aito.taskFinished')} />
              )}
              {steps.length > 0 && (
                <span className="text-xs text-bambu-gray flex-shrink-0 tabular-nums">
                  {t('aito.stepsCount', { done: steps.filter((s) => s.done).length, total: steps.length })}
                </span>
              )}
              <Money
                currency={currency}
                value={taskTotal(task)}
                className="ml-auto flex-shrink-0 text-sm text-white"
              />
            </>
          );
          return onToggleCollapse ? (
            // The whole header line is the disclosure control — a chevron
            // alone would be a sliver of a hit target on the one gesture
            // accordion mode is built around. Same chevron idiom as the
            // drawer's Section header (aria-hidden icon, rotate-180 open).
            <h4 className="flex-1 min-w-0">
              <button
                type="button"
                aria-expanded={!collapsed}
                onClick={onToggleCollapse}
                className={`flex w-full min-w-0 items-center gap-2 rounded-md text-left ${focusRingCls}`}
              >
                <ChevronDown
                  aria-hidden="true"
                  className={`h-3.5 w-3.5 flex-shrink-0 text-bambu-gray transition-transform duration-200 motion-reduce:transition-none ${
                    collapsed ? '' : 'rotate-180'
                  }`}
                />
                {headerContent}
              </button>
            </h4>
          ) : (
            <h4 className="flex-1 min-w-0 flex items-center gap-2">{headerContent}</h4>
          );
        })()}
        {/* Hidden only on a stepless row that is ALREADY showing its form:
            there, the pencil would switch to a read mode consisting of the
            words "No steps yet". A stepless row can also arrive here CLOSED
            — `TaskEditor` opens one form at a time, so a second unpriced row
            loses the slot to the newest one — and that row needs the pencil
            or it is a dead header line with no way back into its own form. */}
        {dragHandle}
        {onToggleEdit &&
          (steps.length > 0 || !editing) &&
          lockable(
            <button
              type="button"
              aria-label={t('aito.editTask')}
              aria-pressed={editing}
              title={locked ? undefined : t('aito.editTask')}
              onClick={onToggleEdit}
              disabled={locked}
              // `disabled:pointer-events-none` lets the hover reach the
              // tooltip wrapper: a disabled button swallows pointer events
              // in some browsers, and the wrapper is where the hint lives.
              className={`flex-shrink-0 p-1 -m-1 rounded-md transition-colors disabled:opacity-40 disabled:pointer-events-none ${focusRingCls} ${
                editing ? 'text-bambu-green' : 'text-bambu-gray hover:text-white'
              }`}
            >
              <Pencil className="w-3.5 h-3.5" />
            </button>,
          )}
        {onRemove &&
          // The confirmed hold starts the fold; the fold's timeout is what
          // finally calls `onRemove` — see the `removing` doc above.
          lockable(
            <DeleteHoldButton
              onDelete={() => setRemoving(true)}
              label={t('aito.removeTask')}
              hint={t('aito.holdToDelete')}
              disabled={locked}
            />,
          )}
      </div>

      {/* The task's own progress, under its header. `ProjectProgress` renders
          nothing at zero steps, so an unpriced row shows no empty track.
          Collapsed folds it away with the body: the header line IS the whole
          row.

          The body stays MOUNTED while collapsed so the fold can animate height
          both ways — a grid row interpolating 1fr↔0fr, the same idiom (and the
          same two curves) as the drawer's Section, whose chevron this header
          already borrows. `inert` is what keeps the closed state honest:
          height 0 hides the body but alone would leave it in Tab order. Only
          `TaskStepFields` keeps its `!collapsed` mount gate — a collapsed row
          in edit mode must still not run ImpressionFields' three
          reference-data queries (see the `collapsed` prop doc), which costs
          that one case its exit animation: the form vanishes inside the
          closing wrapper, and the wrapper still bridges the height. The
          read-only `TaskStepList` is cheap to keep mounted — its one query is
          `enabled`-gated and cache-shared. In the detail panel (`collapsed`
          never true) the wrapper sits statically open and changes nothing. */}
      <div
        inert={collapsed}
        className={`grid motion-reduce:transition-none ${
          collapsed
            ? 'grid-rows-[0fr] opacity-0 transition-[grid-template-rows,opacity] duration-200 ease-[var(--ease-exit)]'
            : 'grid-rows-[1fr] opacity-100 transition-[grid-template-rows,opacity] duration-[250ms] ease-[var(--ease-signature)]'
        }`}
      >
        <div className="min-h-0 overflow-hidden">
          {orderId !== undefined && (
            <div className="px-3 pb-2">
              {task.id === null ? (
                <p className="text-xs text-bambu-gray">{t('projectsPdm.aito.saveTaskFirst')}</p>
              ) : (
                <TaskProjectRow orderId={orderId} task={task} taskId={task.id} link={link} />
              )}
            </div>
          )}
          <div className="px-3 pb-2">
            <ProjectProgress
              done={steps.filter((s) => s.done).length}
              total={steps.length}
              testId={`task-progress-${index}`}
            />
          </div>

          {/* Keyed by mode: the read body and the edit form differ wildly in
              height, so the pencil swap re-enters with a soft rise rather
              than teleporting — a remount, not a height morph. */}
          <div key={editing ? 'edit' : 'read'} className="px-3 pb-3 space-y-3 animate-rise-sm">
            {editing ? (
              !collapsed && <TaskStepFields task={task} onChange={onChange} disabled={pending} />
            ) : (
              <TaskStepList
                task={task}
                onChange={onChange}
                canTick={canTick}
                sectionSummaries={sectionSummaries}
                printCounts={printCounts}
              />
            )}
          </div>
        </div>
      </div>
    </div>
  );

  return (
    // The removal fold wrapper — the same grid 1fr↔0fr idiom as the body
    // fold, wrapped around the WHOLE card so header, progress and body leave
    // as one. `grid-rows-[1fr]` at rest so the flip to `0fr` transitions from
    // a defined track size; the inner `overflow-hidden` is removal-only so
    // the card's shadow is never clipped at rest. `inert` + pointer-events
    // keep a folding row from taking one last click or Tab stop.
    <div
      inert={removing}
      className={
        removing
          ? 'grid grid-rows-[0fr] opacity-0 transition-[grid-template-rows,opacity] duration-200 ease-[var(--ease-exit)] motion-reduce:transition-none pointer-events-none'
          : 'grid grid-rows-[1fr]'
      }
    >
    {/* `min-w-0`: a grid item's auto minimum is its min-content, so a long
        unbroken title (a pasted URL) would widen the card past the column. */}
    <div className={removing ? 'min-h-0 min-w-0 overflow-hidden' : 'min-h-0 min-w-0'}>
    {orderId === undefined ? (
      card
    ) : (
      // Same wrapper for the row's whole life (orderId never changes under a
      // mounted row), so a task graduating from unsaved to saved keeps its tree.
      <TaskDropZone orderId={orderId} taskId={task.id} link={link}>
        {card}
      </TaskDropZone>
    )}
    </div>
    </div>
  );
}
