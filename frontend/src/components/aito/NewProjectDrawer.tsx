import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery } from '@tanstack/react-query';
import { Box, Check, ChevronDown, Plus, RotateCcw, X } from 'lucide-react';
import { api } from '../../api/client';
import type { AitoPriority, AitoTask, ZohoContact } from '../../api/client';
import { AiSummaryPanel } from './AiSummaryPanel';
import { CLIENT_HISTORY_LIMIT } from './ClientHistory';
import { ClientSection } from './ClientSection';
import { CreateChecklist } from './CreateChecklist';
import { HoldButton } from './HoldButton';
import { PriorityControl } from '../PriorityControl';
import { Import3mfPanel } from './Import3mfPanel';
import { NewContactForm } from './NewContactForm';
import { TaskEditor } from './TaskEditor';
import { AITO_SERVICE_LABEL_KEYS } from './services';
import { Money } from '../calculator/shared';
import { focusRingCls, inputCls, labelCls } from '../formStyles';
import { useCurrency } from '../../hooks/useCurrency';
import { useDismissableDialog } from '../../hooks/useDismissableDialog';
import { useNewProjectDraft } from '../../hooks/useNewProjectDraft';
import type { PersistedDraft } from '../../hooks/useNewProjectDraft';
import { useToast } from '../../contexts/ToastContext';
import { buildFallbackSummary, tasksSignature } from '../../utils/aitoSummary';
import { localDateKey } from '../../utils/date';
import { prioritySurcharge, suggestPriority } from '../../utils/pricing';
import {
  defaultClientDraft,
  draftFromContact,
  formatPhone,
  isSocialNetwork,
  visibleClientDraftErrors,
  contactNameStandsOut,
} from '../../utils/clientDraft';
import type { ClientDraft, SocialNetwork } from '../../utils/clientDraft';
import { tasksMissingMaindoeuvreDescription } from '../../utils/maindoeuvreValidation';
import { islandLabel, visibleShippingDraftErrors } from '../../utils/shippingDraft';
import type { ShippingDraft } from '../../utils/shippingDraft';
import {
  emptyTaskDraft,
  freshenTaskDraft,
  hasPricedService,
  isBlankTaskDraft,
  projectHasPricedService,
  projectTotal,
  // The identity a row's blur-reveal is recorded under, shared with TaskEditor —
  // `onRowBlur` hands back the task, not the key, so both must agree on the same
  // function or a revealed row would never be recognised as revealed.
  rowKey,
  taskDraftFromAitoTask,
  taskTotal,
} from '../../utils/taskDraft';
import type { TaskDraft } from '../../utils/taskDraft';
import { useAitoZohoStatus } from '../../hooks/useAitoZohoStatus';
import { useAitoShippingServices } from '../../hooks/useAitoShippingServices';

export interface NewProjectDrawerProps {
  onClose: () => void;
  onCreate: (
    description: string,
    draft: ClientDraft,
    tasks: TaskDraft[],
    shipping: ShippingDraft | null,
    dueDate: string | null,
    /** True when `description` is a summary the drawer knows does not
     *  describe `tasks` — see `create` below. The server then summarises the
     *  tasks it actually creates. */
    regenerateDescription: boolean,
    priority: AitoPriority,
    /** Passed only by a seeded drawer, always `{ keepStoredDraft: true }`:
     *  a seeded drawer never wrote the stored draft, so what is stored is the
     *  operator's own unrelated card and a successful create must not wipe
     *  it. */
    options?: { keepStoredDraft: boolean },
  ) => void;
  /** Start from this instead of the persisted draft (a new order from a PDM
   *  project): the description as a hand-written summary, one task with this
   *  title. A seeded drawer ignores, never writes and never clears the persisted draft
   *  — closing it discards its edits. */
  seed?: { description: string; taskTitle: string };
}

/** Everything a seeded drawer opens with, in the persisted-draft shape so the
 *  state initialisers below read one source either way. */
function seededDraft(seed: { description: string; taskTitle: string }): PersistedDraft {
  return {
    tasks: [{ ...emptyTaskDraft(), title: seed.taskTitle }],
    client: null,
    summaryText: seed.description,
    // The project's own words: a summary pass must not replace them.
    summaryEdited: seed.description.trim() !== '',
    summarySignature: '',
    shipping: null,
    dueDate: '',
    priority: 'normal',
    priorityTouched: false,
    socialPrefilledFor: [],
  };
}

type SectionId = 'work' | 'client';

/** A numbered, collapsible step of the drawer's main column: number-or-✓,
 *  title, a one-line hint, and a chevron. The number is `aria-hidden` so the
 *  header's accessible name reads "The work — 1 of 2 complete" rather than
 *  leading with a bare digit. */
function Section({
  index,
  title,
  hint,
  hintTone,
  open,
  done,
  onToggle,
  testId,
  children,
}: {
  index: number;
  title: string;
  hint: string;
  hintTone: 'neutral' | 'ok' | 'warn';
  open: boolean;
  done: boolean;
  onToggle: () => void;
  testId: string;
  children: ReactNode;
}) {
  return (
    <div className="flex-shrink-0 overflow-hidden rounded-[.6rem] border border-bambu-dark-tertiary">
      <button
        type="button"
        data-testid={testId}
        aria-expanded={open}
        onClick={onToggle}
        className={`flex w-full items-center gap-3 bg-white/[0.015] px-3.5 py-2.5 text-left transition-colors hover:bg-white/[0.035] ${focusRingCls}`}
      >
        <span
          aria-hidden="true"
          className={`flex h-6 w-6 flex-shrink-0 items-center justify-center rounded-full border text-xs font-bold transition-colors duration-300 motion-reduce:transition-none ${
            done ? 'border-bambu-green bg-bambu-green text-white' : 'border-bambu-dark-tertiary text-bambu-gray'
          }`}
        >
          {done ? <Check className="h-3.5 w-3.5 animate-tick-in" /> : index}
        </span>
        <span className="flex-shrink-0 whitespace-nowrap text-sm font-semibold text-white">{title}</span>
        <span
          className={`min-w-0 flex-1 truncate text-xs ${
            hintTone === 'ok' ? 'text-bambu-green-light' : hintTone === 'warn' ? 'text-amber-400' : 'text-bambu-gray'
          }`}
        >
          {hint}
        </span>
        <ChevronDown
          aria-hidden="true"
          className={`h-3.5 w-3.5 flex-shrink-0 text-bambu-gray transition-transform duration-200 motion-reduce:transition-none ${
            open ? 'rotate-180' : ''
          }`}
        />
      </button>
      {/* Mounted whether open or not, so the collapse can animate height both
          ways (a grid row interpolating 1fr↔0fr) instead of the body
          teleporting away. `inert` is what keeps the closed state honest:
          height 0 hides the fields but alone would leave them in Tab order. */}
      <div
        inert={!open}
        className={`grid motion-reduce:transition-none ${
          open
            ? 'grid-rows-[1fr] opacity-100 transition-[grid-template-rows,opacity] duration-[250ms] ease-[var(--ease-signature)]'
            : 'grid-rows-[0fr] opacity-0 transition-[grid-template-rows,opacity] duration-200 ease-[var(--ease-exit)]'
        }`}
      >
        <div className="min-h-0 overflow-hidden">
          <div className="border-t border-bambu-dark-tertiary p-3.5">{children}</div>
        </div>
      </div>
    </div>
  );
}

/** The new-project workbench: a full-height drawer over the board, work first
 *  and client last, with a rail carrying the receipt, the AI summary, the
 *  "before you create" checklist and the actions.
 *
 *  Three rules govern the interaction, and each one is why a piece of state
 *  here exists rather than inside a child:
 *
 *  - **Nothing is lost by closing.** There is no Cancel: the whole draft is
 *    mirrored into `localStorage` (`useNewProjectDraft`) on every change, so ✕,
 *    Escape and a backdrop click all just hide the drawer. Wiping it takes a
 *    deliberate 0.5s hold on ↺.
 *  - **The summary is generated, not typed.** `summaryText`/`summaryEdited`
 *    live here (they persist with the draft); `AiSummaryPanel` only renders
 *    them and asks for a regeneration when `generateNonce` bumps — which
 *    happens on opening the Client section with a task signature the last
 *    summary didn't describe.
 *  - **Errors are revealed, never thrown.** A rule only names its offender
 *    once the user has left the surface it belongs to (`revealedTaskKeys`,
 *    `clientRevealed`), or once they have asked to create. That is why Create
 *    is `aria-disabled` rather than `disabled`: a disabled button swallows the
 *    click, and the click is exactly what reveals why it is disabled. */
export function NewProjectDrawer({ onClose, onCreate, seed }: NewProjectDrawerProps) {
  const { t } = useTranslation();
  const persistence = useNewProjectDraft();
  // Read once, like `persistence.initial`: a seed applies to the opening state.
  const [seedInitial] = useState<PersistedDraft | null>(() => (seed ? seededDraft(seed) : null));
  const restored = seedInitial ?? persistence.initial;
  const [tasks, setTasks] = useState<TaskDraft[]>(() => restored?.tasks ?? [emptyTaskDraft()]);
  const [draft, setDraft] = useState<ClientDraft | null>(() => restored?.client ?? null);
  const [summaryText, setSummaryText] = useState(() => restored?.summaryText ?? '');
  const [summaryEdited, setSummaryEdited] = useState(() => restored?.summaryEdited ?? false);
  const summarySignatureRef = useRef(restored?.summarySignature ?? '');
  const [generateNonce, setGenerateNonce] = useState(0);
  const [shipping, setShipping] = useState<ShippingDraft | null>(() => restored?.shipping ?? null);
  const [dueDate, setDueDate] = useState<string>(() => restored?.dueDate ?? '');
  const [priority, setPriority] = useState<AitoPriority>(() => restored?.priority ?? 'normal');
  // Once the operator clicks a level, the due date stops suggesting one.
  const [priorityTouched, setPriorityTouched] = useState(() => restored?.priorityTouched ?? false);
  // Same query key ImpressionFields runs, so this reuses its cache.
  const defaultsQuery = useQuery({
    queryKey: ['calculatorDefaults'],
    queryFn: api.getCalculatorDefaults,
    staleTime: 60_000,
  });
  const [openSections, setOpenSections] = useState<Set<SectionId>>(() => new Set<SectionId>(['work']));
  // Seeded from the RESTORED rows, not empty. "Revealed" means "the user has
  // already left this surface", and a row that survived a close/reopen, a
  // reload or a card duplicate (`useDuplicateProject` writes this same blob) was left
  // in a previous session — so its errors are owed to the user immediately.
  // Empty here is what let a restored draft carrying a priced, undescribed
  // labour step render its error and keep Create live at the same time.
  const [revealedTaskKeys, setRevealedTaskKeys] = useState<Set<string>>(
    // A seeded row is new work, not one left in a previous session.
    () => new Set(seedInitial ? [] : (restored?.tasks ?? []).map(rowKey)),
  );
  const [clientRevealed, setClientRevealed] = useState(false);
  const [creatingClient, setCreatingClient] = useState(false);

  const currency = useCurrency();

  const statusQuery = useAitoZohoStatus();
  // Same query ClientSection runs (identical key), so React Query dedupes
  // this onto its one request — this is only here so the rail receipt, the
  // client-section hint suffix and the checklist can show the island's LABEL
  // without any of them fetching on their own.
  const shippingServicesQuery = useAitoShippingServices();
  const { showToast } = useToast();
  // Same key and options as ClientHistory's own query, so React Query dedupes
  // — the precedent is the Zoho status query this drawer and ClientSection
  // both run. The drawer needs the data for the handle prefill below.
  const historyClientId = draft && !draft.isDefault ? draft.id : '';
  const historyQuery = useQuery({
    queryKey: ['aito-client-history', historyClientId],
    queryFn: () => api.getAitoClientHistory(historyClientId, CLIENT_HISTORY_LIMIT),
    enabled: historyClientId !== '',
    staleTime: 60_000,
  });
  // Every client id the social prefill has already run for — a LIST, not the
  // last one, and persisted alongside the draft (see `PersistedDraft`'s own
  // doc). A scalar "last id" would forget client A the moment client B is
  // picked, so re-picking A later would look unprefilled again and refill a
  // handle the operator had deliberately cleared; and an in-memory-only ref
  // would forget EVERY id the instant the drawer unmounts (AitoPage only
  // mounts it while open), so a close/reopen with the same persisted client
  // would refill just the same way. Once per client id, for the life of the
  // draft, is only true if this list survives both of those.
  const socialPrefilledForRef = useRef<string[]>(restored?.socialPrefilledFor ?? []);
  // Bumped whenever `socialPrefilledForRef` gains an id WITHOUT a paired
  // `setDraft` call (the prefill didn't apply — the operator already had an
  // opinion about the social field). The persistence effect below has no
  // other dependency that changes in that case, so without this the "seen"
  // marker would never reach localStorage and a later un-pick of the field
  // would look unprefilled again and get refilled. See the prefill effect.
  const [socialPrefilledForTick, setSocialPrefilledForTick] = useState(0);
  // Shared with the panel header's pill and ShippingCard's read view — see
  // `islandLabel`'s own doc for why the degrade (catalogue unresolved) has
  // to be the same computation on all three surfaces rather than each
  // inventing its own.
  const shippingIslandLabel = shipping ? islandLabel(shipping.island, shippingServicesQuery.data?.services ?? []) : '';
  const defaultId = statusQuery.data?.default_contact_id ?? '';
  const defaultName = statusQuery.data?.default_contact_name ?? '';
  // The status endpoint always returns a default contact — even a fallback one
  // — so it can ride along without a second round trip once Zoho *is*
  // configured. That default must never be treated as permission to create:
  // while `configured` is false there is no real client behind that id.
  const configured = statusQuery.data?.configured === true;

  // Seed the draft once the default contact is known. Also re-seeds after a
  // reset, which deliberately sets `draft` back to null.
  useEffect(() => {
    if (!draft && defaultId) setDraft(defaultClientDraft(defaultId, defaultName));
  }, [draft, defaultId, defaultName]);

  // Zoho never stores the social handle; the client's own past cards do.
  // Fill the EMPTY social field from the newest one, once per client id.
  //
  // The client id is recorded as "seen" the FIRST time this effect evaluates
  // for it with a non-null `latestSocial`, whether or not the prefill ends
  // up applying below. Otherwise: operator picks a network pill before the
  // history lands, then un-picks it — the draft is back to null/'', the id
  // was never recorded (the emptiness check bailed first), and the effect
  // fills the recalled handle right back in on the next render.
  const latestSocial = historyQuery.data?.latest_social ?? null;
  useEffect(() => {
    if (!draft || draft.isDefault || !latestSocial) return;
    if (socialPrefilledForRef.current.includes(draft.id)) return;
    socialPrefilledForRef.current = [...socialPrefilledForRef.current, draft.id];
    setSocialPrefilledForTick((n) => n + 1);
    if (draft.socialNetwork !== null || draft.socialHandle !== '') return;
    if (!isSocialNetwork(latestSocial.network)) return;
    setDraft({ ...draft, socialNetwork: latestSocial.network, socialHandle: latestSocial.handle });
  }, [draft, latestSocial]);

  // The person the drawer pre-selects for a returning company: the newest
  // card's person once the history has answered (or failed), `undefined`
  // while it is still in flight so the picker waits — see its own doc.
  const preferredPersonId: string | null | undefined =
    historyClientId === ''
      ? null
      : historyQuery.isSuccess || historyQuery.isError
        ? (historyQuery.data?.latest_contact_person_id ?? null)
        : undefined;

  // Escape and a backdrop click are both "dismiss the thing on top": while the
  // create-client sub-form is showing that means stepping back to the client
  // section (same as its Back button), never discarding whatever the user
  // typed into it. Only when no sub-form is showing do they close the drawer —
  // which loses nothing, since the draft is persisted. Passed to the hook as
  // `onEscape`; reused verbatim for the backdrop's `onMouseDown` below.
  const dismiss = (requestClose: () => void) => {
    if (creatingClient) setCreatingClient(false);
    else requestClose();
  };

  const {
    closing,
    requestClose,
    dialogRef: panelRef,
  } = useDismissableDialog(onClose, { animationMs: 220, onEscape: dismiss });

  // Persist on every meaningful change. Section open-states and the reveal
  // sets are deliberately absent: they are about this visit, not the draft.
  // `generateNonce` is here not because its own value is persisted, but
  // because it is the one piece of state that always bumps in the same
  // synchronous block as `summarySignatureRef` (see `openClient`) — so it is
  // what makes this effect re-run and re-read the ref's CURRENT value
  // whenever the signature changes on its own, instead of persisting it only
  // as a side effect of some other field changing later. `resetDraft`'s ref
  // clear needs no such proxy: it always lands alongside a tasks/draft/
  // summaryText/summaryEdited/shipping reset, which already reruns this.
  // `socialPrefilledForRef` needs `socialPrefilledForTick` as its proxy: the
  // prefill effect above mutates the ref whenever it sees a client id for the
  // first time, but only pairs that with a `setDraft` call when the prefill
  // actually applies. When it doesn't (the operator already had an opinion
  // about the social field), nothing else in this dependency list changes,
  // so without the tick the "seen" marker would never reach localStorage.
  useEffect(() => {
    // A seeded drawer is a one-off: the stored draft is the operator's own
    // half-written card and must survive it untouched.
    if (seedInitial) return;
    persistence.save({
      tasks,
      client: draft,
      summaryText,
      summaryEdited,
      summarySignature: summarySignatureRef.current,
      shipping,
      dueDate,
      priority,
      priorityTouched,
      socialPrefilledFor: socialPrefilledForRef.current,
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tasks, draft, summaryText, summaryEdited, shipping, dueDate, priority, priorityTouched, generateNonce, socialPrefilledForTick]);

  const toggleSection = (id: SectionId) =>
    setOpenSections((current) => {
      const next = new Set(current);
      if (!next.delete(id)) next.add(id);
      return next;
    });

  // Opening the Client section is the signal that task entry is finished, so
  // it — and only it — triggers the one summarize call. Re-opening with the
  // same signature spends nothing; a hand-edited summary is never overwritten
  // (the panel's own latch honours `edited`, and this skips the bump anyway so
  // the nonce doesn't drift).
  const openClient = () => {
    const opening = !openSections.has('client');
    toggleSection('client');
    if (!opening) return;
    const signature = tasksSignature(tasks);
    if (!summaryEdited && signature !== summarySignatureRef.current) {
      summarySignatureRef.current = signature;
      setGenerateNonce((n) => n + 1);
    }
  };

  // Reuse from the recall block. Fresh rows (no id, no ticks, new uids) land
  // BELOW what was typed; the untouched empty row a new draft opens with is
  // replaced rather than kept. The rows count as revealed so a task that
  // arrived unpriced names itself at once. The Client section is open when
  // this runs, so the signature check `openClient` performs on opening would
  // never fire — it is repeated here under the same hand-edited guard.
  const reuseTasks = (source: AitoTask[]) =>
    appendTasks(source.map((task) => freshenTaskDraft(taskDraftFromAitoTask(task))));

  // Shared by the recall block and the .3mf import: both hand over finished drafts.
  const appendTasks = (fresh: TaskDraft[]) => {
    if (fresh.length === 0) return;
    const next = [...tasks.filter((task) => !isBlankTaskDraft(task)), ...fresh];
    setTasks(next);
    setRevealedTaskKeys((prev) => {
      const keys = new Set(prev);
      fresh.forEach((task) => keys.add(rowKey(task)));
      return keys;
    });
    const signature = tasksSignature(next);
    if (!summaryEdited && signature !== summarySignatureRef.current) {
      summarySignatureRef.current = signature;
      setGenerateNonce((n) => n + 1);
    }
    showToast(t('aito.tasksReused', { count: fresh.length }), 'success');
  };

  // The .3mf under import (design 2026-11-14). `n` keys the panel, so picking another file
  // starts it from scratch instead of mixing two files' plates.
  const [importFile, setImportFile] = useState<{ file: File; n: number } | null>(null);
  const importInputRef = useRef<HTMLInputElement>(null);
  const startImport = (file: File | undefined) => {
    if (!file) return;
    if (!file.name.toLowerCase().endsWith('.3mf')) {
      showToast(t('aito.import3mf.onlyThreeMf'), 'error');
      return;
    }
    setImportFile((prev) => ({ file, n: (prev?.n ?? 0) + 1 }));
  };

  const resetDraft = () => {
    if (!seedInitial) persistence.clear();
    setTasks([emptyTaskDraft()]);
    setDraft(null); // re-seeded by the default-contact effect above
    setSummaryText('');
    setSummaryEdited(false);
    // Cleared, so the next Client visit sees a stale signature and asks for a
    // fresh summary. The NONCE is deliberately left where it is: it is a
    // monotonic ticket, not a counter of this draft's generations.
    // `AiSummaryPanel` outlives the reset (nothing here unmounts it) and
    // dedupes on its own high-water mark, so rewinding the nonce to 0 would
    // make the next bump land on a number the panel had already seen and it
    // would silently ignore the request — the reset would quietly cost the
    // user their AI summary for the rest of the session.
    summarySignatureRef.current = '';
    setRevealedTaskKeys(new Set());
    setClientRevealed(false);
    setCreatingClient(false);
    setShipping(null);
    setDueDate('');
    setPriority('normal');
    setPriorityTouched(false);
    // A later pick of any client (including one already in the list) must
    // prefill again against a wiped draft.
    socialPrefilledForRef.current = [];
  };

  // Base = net task total, shipping excluded — what the backend surcharges (net_cost).
  const surcharge = defaultsQuery.data ? prioritySurcharge(priority, projectTotal(tasks), defaultsQuery.data) : 0;
  const onDueDateChange = (next: string) => {
    setDueDate(next);
    if (!priorityTouched && defaultsQuery.data) {
      setPriority(suggestPriority(next || null, localDateKey(new Date()), defaultsQuery.data));
    }
  };

  const taskName = (task: TaskDraft, index: number) => task.title.trim() || t('aito.taskFallbackName', { n: index + 1 });

  const pricedCount = tasks.filter(hasPricedService).length;
  const hasUnpriced = pricedCount < tasks.length;
  const allPriced = projectHasPricedService(tasks);
  const revealedUnpricedIndex = tasks.findIndex(
    (task) => !hasPricedService(task) && revealedTaskKeys.has(rowKey(task)),
  );
  const revealedUnpricedName =
    revealedUnpricedIndex === -1 ? null : taskName(tasks[revealedUnpricedIndex], revealedUnpricedIndex);

  const phone = draft ? formatPhone({ countryCode: draft.countryCode, nationalNumber: draft.nationalNumber }) : '';
  const email = draft?.email.trim() ?? '';
  const socialHandle = draft?.socialHandle.trim() ?? '';
  // Any one of the three. Mirrors NewContactForm.reachable and the create
  // route's own check — all three must move together or the button and the
  // server disagree about what a reachable client is.
  const clientReachable = phone !== '' || email !== '' || socialHandle !== '';
  // `visibleClientDraftErrors` only reports blurred fields, so this is what the
  // user can currently see — and gating on exactly that (not on raw validity)
  // matters: a contact whose *stored* phone or email is already malformed must
  // never disable Create before the user has touched anything, with no message
  // on screen explaining why. Clicking Create is what reveals it.
  const visibleErrors = draft ? visibleClientDraftErrors(draft) : { phone: null, email: null };
  const clientValid = draft === null || (visibleErrors.phone === null && visibleErrors.email === null);
  // Visible, not raw: a shipment the user has started but not finished must
  // not disable Create with nothing on screen saying why. Clicking Create is
  // what blurs every field (revealEverything) and turns the checklist line
  // amber, and only then does this go false.
  const shippingValid =
    shipping === null || Object.values(visibleShippingDraftErrors(shipping)).every((error) => error === null);
  // Visible, not raw — the same rule `clientValid` and `shippingValid` follow:
  // a labour step the user has just switched on must not disable Create with
  // nothing on screen saying why. The block's own FieldError renders as soon
  // as the row is revealed, and clicking Create reveals every row.
  const maindoeuvreValid = !tasksMissingMaindoeuvreDescription(
    tasks.filter((task) => revealedTaskKeys.has(rowKey(task))),
  );
  const canCreate = allPriced && maindoeuvreValid && clientReachable && clientValid && configured && shippingValid;

  const summaryState = summaryText.trim() !== '' ? 'ready' : generateNonce > 0 ? 'generating' : 'waiting';

  const revealEverything = () => {
    setRevealedTaskKeys(new Set(tasks.map(rowKey)));
    setClientRevealed(true);
    // The same reveal the old modal's submit did: fields the user never left
    // start reporting their errors.
    if (draft) setDraft({ ...draft, blurred: { phone: true, email: true } });
    if (shipping) {
      setShipping({ ...shipping, blurred: { island: true, firstName: true, lastName: true, phone: true } });
    }
  };

  const create = () => {
    if (!canCreate || !draft) {
      revealEverything();
      return;
    }
    // `canCreate` is computed from what is VISIBLE, and a contact can arrive
    // from the directory already carrying a malformed phone or email that the
    // user never blurred — no message on screen, nothing disabled. Asking to
    // create is the moment those fields count as left, so reveal them and then
    // re-check on the revealed draft, exactly as the old modal's `submit` did.
    // Skipping this half is how a bad number reaches Zoho silently.
    const revealed = { ...draft, blurred: { phone: true, email: true } };
    setDraft(revealed);
    const revealedErrors = visibleClientDraftErrors(revealed);
    if (revealedErrors.phone !== null || revealedErrors.email !== null) return;

    // Same discipline for the shipment: a field never left (island picked via
    // one atomic action, but the phone pre-filled from the client and never
    // touched) must still be checked before the request goes out, or an
    // incomplete shipment could reach the server unnoticed.
    let revealedShipping = shipping;
    if (shipping) {
      revealedShipping = { ...shipping, blurred: { island: true, firstName: true, lastName: true, phone: true } };
      setShipping(revealedShipping);
      const shippingErrors = visibleShippingDraftErrors(revealedShipping);
      if (Object.values(shippingErrors).some((error) => error !== null)) return;
    }

    // And the same discipline for labour. `maindoeuvreValid` above is
    // computed over the REVEALED rows only, so any path that puts a row into
    // `tasks` without also marking it revealed would slip a priced,
    // undescribed labour step past Create — the backend's push guard would
    // then refuse the quote, long after the card was made. Checked over the
    // WHOLE list here, exactly as the two halves above re-check their own
    // drafts, so the gate cannot depend on which rows happen to be revealed.
    if (tasksMissingMaindoeuvreDescription(tasks)) {
      setRevealedTaskKeys(new Set(tasks.map(rowKey)));
      return;
    }

    // The description is never empty: an unreachable or unconfigured AI leaves
    // the panel showing a fallback enumeration, and even that is rebuilt here
    // rather than trusting the panel to have run at all.
    const serviceLabel = (id: string) => t(AITO_SERVICE_LABEL_KEYS[id] ?? id);
    // Opening the Client section is the ONLY thing that asks for a summary
    // (`openClient`), so a client picked before the work — or work edited
    // with the Client section already open — reaches here with a summary of
    // some earlier task list, or with none while a request is still in
    // flight. Rather than teach the drawer every ordering, tell the server
    // the text is stale and let it summarise the tasks it actually creates.
    // Never over a hand-edit: that latch means "this is what I want it to
    // say", and it is what keeps a duplicated card's copied description too.
    const regenerateDescription =
      !summaryEdited && (summaryText.trim() === '' || tasksSignature(tasks) !== summarySignatureRef.current);
    const description = summaryText.trim() || buildFallbackSummary(tasks, serviceLabel);
    if (seedInitial) {
      onCreate(description, draft, tasks, revealedShipping, dueDate || null, regenerateDescription, priority, {
        keepStoredDraft: true,
      });
    } else {
      onCreate(description, draft, tasks, revealedShipping, dueDate || null, regenerateDescription, priority);
    }
  };

  const onClientCreated = (contact: ZohoContact, social: { network: SocialNetwork | null; handle: string }) => {
    // Seeded from the form rather than from `contact`: Zoho does not store the
    // handle, so the created contact comes back without it and the draft would
    // otherwise start empty — on the one path where the handle is most likely
    // to be the client's ONLY contact detail.
    setDraft({ ...draftFromContact(contact, defaultId), socialNetwork: social.network, socialHandle: social.handle });
    setCreatingClient(false);
  };

  return (
    <div
      // pointer-events-none while closing: the drawer is already spoken for,
      // and a click landing under it mid-exit would hit the board.
      className={`fixed inset-0 z-50 bg-black/60 ${
        closing ? 'animate-overlay-out pointer-events-none' : 'animate-overlay-in'
      }`}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) dismiss(requestClose);
      }}
    >
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-label={t('aito.modalTitle')}
        tabIndex={-1}
        className={`${closing ? 'animate-drawer-out' : 'animate-drawer-in'} fixed inset-y-0 right-0 z-50 flex w-full max-w-[1100px] flex-col border-l border-bambu-dark-tertiary bg-bambu-dark-secondary shadow-[-30px_0_60px_rgba(0,0,0,0.5)] focus:outline-none`}
      >
        <div className="flex flex-shrink-0 items-center gap-3 border-b border-bambu-dark-tertiary px-4 py-3">
          <h2 className="text-base font-semibold text-white">{t('aito.modalTitle')}</h2>
          <button
            type="button"
            aria-label={t('common.close')}
            // Not `dismiss`: ✕ closes the drawer even from the create-client
            // sub-form, where Escape/backdrop only step back.
            onClick={requestClose}
            className={`-m-1 ml-auto rounded-md p-1 text-bambu-gray transition-colors hover:bg-bambu-dark-tertiary hover:text-white ${focusRingCls}`}
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        {/* Phones: one scrolling column, the rail stacked under the form. */}
        <div className="grid min-h-0 flex-1 grid-cols-1 overflow-y-auto scrollbar-hide md:grid-cols-[minmax(0,1fr)_288px]">
          <div className="flex flex-col gap-3 border-b border-bambu-dark-tertiary p-4 scrollbar-hide md:overflow-y-auto md:border-b-0 md:border-r">
            <Section
              index={1}
              testId="drawer-section-work"
              title={t('aito.workSection')}
              hint={
                tasks.length === 0
                  ? t('aito.workHintNone')
                  : t('aito.workHintProgress', { done: pricedCount, total: tasks.length })
              }
              hintTone={allPriced ? 'ok' : 'neutral'}
              open={openSections.has('work')}
              done={allPriced}
              onToggle={() => toggleSection('work')}
            >
              <div
                data-testid="import-3mf-drop"
                // Files only: a text drag into a task field stays the browser's.
                onDragOver={(e) => e.dataTransfer.types.includes('Files') && e.preventDefault()}
                onDrop={(e) => {
                  if (e.dataTransfer.files.length === 0) return;
                  e.preventDefault();
                  startImport(e.dataTransfer.files[0]);
                }}
              >
              <TaskEditor
                value={tasks}
                onChange={setTasks}
                onRemove={(index) => setTasks(tasks.filter((_, i) => i !== index))}
                // Local drafts: a drop just reorders the array, and the
                // create POST persists it — position is the array index.
                onReorder={setTasks}
                // Zero tasks is a visible checklist error, not a hard floor:
                // being told "no" after the fact beats a ✕ that silently
                // refuses to work.
                minRows={0}
                // A project being created has no quote, so no step of it can be
                // authorised work yet.
                canTick={false}
                // The rail's receipt already carries the project total.
                showHeader={false}
                // One task open at a time: a quote's worth of drafts should
                // scan as a list of headers, not a wall of forms.
                accordion
                onRowBlur={(task) => setRevealedTaskKeys((prev) => new Set(prev).add(rowKey(task)))}
              />
              <input
                ref={importInputRef}
                data-testid="import-3mf-input"
                type="file"
                accept=".3mf"
                className="hidden"
                onChange={(e) => {
                  startImport(e.target.files?.[0]);
                  e.target.value = ''; // the same file can be picked again
                }}
              />
              <button
                type="button"
                onClick={() => importInputRef.current?.click()}
                className={`mt-2 inline-flex w-full items-center justify-center gap-1.5 rounded-[.6rem] border border-bambu-dark-tertiary py-2 text-sm text-bambu-gray transition-colors hover:border-bambu-green/40 hover:bg-bambu-green/[0.04] hover:text-bambu-green motion-reduce:transition-none ${focusRingCls}`}
              >
                <Box className="h-4 w-4" />
                {t('aito.import3mf.button')}
                <span className="text-xs opacity-70">{t('aito.import3mf.dropHint')}</span>
              </button>
              {importFile && (
                <Import3mfPanel
                  key={importFile.n}
                  file={importFile.file}
                  onAdd={appendTasks}
                  onClose={() => setImportFile(null)}
                />
              )}
              </div>
            </Section>

            <Section
              index={2}
              testId="drawer-section-client"
              title={t('aito.clientSectionTitle')}
              hint={
                clientReachable
                  ? `${draft?.name ?? ''} · ${phone || email || socialHandle}${
                      shipping && shippingIslandLabel ? ` · ✈ ${shippingIslandLabel}` : ''
                    }`
                  : t('aito.ruleClientContact')
              }
              hintTone={clientReachable ? 'ok' : 'warn'}
              open={openSections.has('client')}
              done={clientReachable && clientValid}
              onToggle={openClient}
            >
              {creatingClient ? (
                <NewContactForm onCancel={() => setCreatingClient(false)} onCreated={onClientCreated} />
              ) : draft ? (
                <div
                  // Replays on the way back from the create-client form (the
                  // ternary swaps element types, so this remounts): the
                  // returning section rises in just as the form did.
                  className="animate-rise"
                  onBlur={(e) => {
                    // focusout bubbles in React, so one handler covers every
                    // field; relatedTarget inside means the user is still in
                    // the section and there is nothing to reveal yet. Same
                    // idiom as `TaskRow`'s own blur containment check.
                    if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setClientRevealed(true);
                  }}
                >
                  <ClientSection
                    value={draft}
                    onChange={setDraft}
                    onCreateNew={() => setCreatingClient(true)}
                    defaultContactId={defaultId}
                    defaultContactName={defaultName}
                    shipping={shipping}
                    onShippingChange={setShipping}
                    onReuseTasks={reuseTasks}
                    preferredPersonId={preferredPersonId}
                  />
                  <div className="mt-3">
                    <label htmlFor="new-project-due-date" className={labelCls}>
                      {t('aito.dueDate')}
                    </label>
                    <input
                      id="new-project-due-date"
                      type="date"
                      value={dueDate}
                      onChange={(e) => onDueDateChange(e.target.value)}
                      className={inputCls}
                    />
                  </div>
                  <div className="mt-3">
                    <PriorityControl
                      value={priority}
                      onChange={(level) => {
                        setPriority(level);
                        setPriorityTouched(true);
                      }}
                      surcharge={surcharge}
                      currency={currency}
                      hint={!priorityTouched && priority !== 'normal' ? t('aito.prioritySuggested') : undefined}
                    />
                  </div>
                  {/* Soft, never blocking: one channel is enough to create the
                      project, but the missing one has a real consequence. */}
                  {phone !== '' && email === '' && (
                    <p className="mt-2 text-xs text-amber-400">{t('aito.warnNoEmail')}</p>
                  )}
                  {email !== '' && phone === '' && (
                    <p className="mt-2 text-xs text-amber-400">{t('aito.warnNoPhone')}</p>
                  )}
                </div>
              ) : statusQuery.isError ? (
                // The default-contact effect above never seeds `draft` when the
                // status request itself failed (as opposed to succeeding with
                // `configured: false`, which still carries a fallback contact) —
                // so without this branch the section body would render nothing
                // at all, and Create would sit silently disabled with no clue
                // why. `zohoUnreachable` (not `zohoNotConfigured`) is the point:
                // this is a request that failed, not a link the operator needs
                // to go configure.
                <div>
                  <label className={labelCls}>{t('aito.client')}</label>
                  <div className="p-3 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-sm text-bambu-gray">
                    {t('aito.zohoUnreachable')}
                  </div>
                </div>
              ) : null}
            </Section>
          </div>

          <div className="flex flex-col gap-4 md:overflow-y-auto bg-bambu-dark p-4 scrollbar-hide">
            <div>
              <div className="mb-2 text-[11px] font-bold uppercase tracking-wider text-bambu-gray">
                {t('aito.railSummary')}
              </div>
              <div className="space-y-1.5 text-sm">
                {tasks.map((task, index) => (
                  <div key={rowKey(task)} className="flex justify-between gap-2">
                    <span className="truncate text-bambu-gray-light">{taskName(task, index)}</span>
                    {hasPricedService(task) ? (
                      <Money currency={currency} value={taskTotal(task)} className="flex-shrink-0 text-white" />
                    ) : (
                      // The em dash is the receipt's version of the checklist's
                      // "needs a sub-task" line; the title spells that out for
                      // anyone who meets the dash first.
                      <span title={t('aito.taskNeedsSubTask')} className="flex-shrink-0 text-amber-400">
                        —
                      </span>
                    )}
                  </div>
                ))}
                {shipping && shipping.price !== null && (
                  <div data-testid="rail-shipping-row" className="flex justify-between gap-2 text-sky-400">
                    <span className="truncate">✈ {shippingIslandLabel}</span>
                    <Money currency={currency} value={shipping.price} className="flex-shrink-0" />
                  </div>
                )}
                <div className="flex justify-between gap-2">
                  <span className="truncate text-bambu-gray-light">{t('aito.client')}</span>
                  <span className="truncate text-white">{draft?.name ?? t('aito.noClient')}</span>
                </div>
                <div
                  data-testid="rail-project-total"
                  className="mt-1 flex justify-between gap-2 border-t border-bambu-dark-tertiary pt-2"
                >
                  <span className="font-semibold text-white">{t('aito.projectTotal')}</span>
                  <Money
                    currency={currency}
                    value={projectTotal(tasks) + (shipping?.price ?? 0) + Math.round(surcharge)}
                    className="flex-shrink-0 font-bold text-bambu-green-light"
                  />
                </div>
              </div>
            </div>

            <AiSummaryPanel
              tasks={tasks}
              value={summaryText}
              edited={summaryEdited}
              generateNonce={generateNonce}
              onChange={(text, edited) => {
                setSummaryText(text);
                setSummaryEdited(edited);
              }}
            />

            {/* Wrapped for scoping, not styling: the client section's header
                hint says the same "needs a phone, an email or a social
                network" this checklist does, so a test (or a screen reader
                user scanning the rail) needs the two to be distinguishable. */}
            <div data-testid="drawer-checklist">
              <CreateChecklist
                taskCount={tasks.length}
                revealedUnpricedName={revealedUnpricedName}
                hasUnpriced={hasUnpriced}
                summaryState={summaryState}
                clientAccountName={
                  draft
                    ? contactNameStandsOut(draft.name, draft.contactName)
                      ? `${draft.name} · ${draft.contactName}`
                      : draft.name
                    : t('aito.noClient')
                }
                clientReachable={clientReachable}
                clientContact={phone || email || socialHandle}
                clientRevealed={clientRevealed}
                shipping={shipping}
                shippingIslandLabel={shippingIslandLabel}
                labourDescriptionMissing={!maindoeuvreValid}
              />
            </div>

            <div className="mt-auto flex items-stretch gap-2">
              <HoldButton
                onHold={resetDraft}
                durationMs={500}
                progress="perimeter"
                label={t('aito.resetDraft')}
                hint={t('aito.holdToReset')}
                // Square and icon-only: destructive, so it stays a ghost until
                // touched rather than competing with Create beside it. Padding,
                // border and colour in full — `HoldButton`'s base supplies none
                // of them (see its doc).
                className={`w-9 flex-shrink-0 justify-center border border-bambu-dark-tertiary py-2 text-bambu-gray transition-colors hover:border-red-400/40 hover:text-red-400 data-[holding=true]:border-red-400 data-[holding=true]:text-red-400 ${focusRingCls}`}
              >
                <RotateCcw className="h-4 w-4" />
              </HoldButton>
              <button
                type="button"
                // Not `disabled`: a disabled button swallows the click, and the
                // click is what reveals the errors explaining the disabling.
                aria-disabled={!canCreate}
                onClick={create}
                className={`inline-flex flex-1 items-center justify-center gap-2 rounded-md bg-bambu-green px-4 py-2 text-sm font-semibold text-white transition-opacity ${focusRingCls} ${
                  canCreate ? 'hover:bg-bambu-green-light' : 'opacity-45'
                }`}
              >
                <Plus className="h-4 w-4" />
                {t('aito.create')}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
