import type { MutableRefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Loader2, RefreshCw } from 'lucide-react';
import type { AitoProject, AitoProjectUpdate } from '../../api/client';
import { useToast } from '../../contexts/ToastContext';
import { applyDescription } from '../../utils/aitoOptimistic';
import type { TaskDraft } from '../../utils/taskDraft';
import { focusRingCls, inputCls } from '../formStyles';
import { PanelCard } from './PanelCard';
import { useDescriptionEditor } from './useDescriptionEditor';
import { useProjectPatchMutation } from './useProjectPatchMutation';

type SaveState = ReturnType<typeof useDescriptionEditor>['descState'];

function SaveIndicator({ state }: { state: SaveState }) {
  const { t } = useTranslation();
  if (state === 'saving') return <Loader2 className="w-3.5 h-3.5 text-bambu-gray animate-spin" />;
  if (state === 'saved' || state === 'leaving') {
    return (
      <span
        className={`flex items-center gap-1 text-xs text-bambu-green ${
          state === 'leaving' ? 'animate-fade-out-sm' : 'animate-fade-in'
        }`}
      >
        <Check className="w-3.5 h-3.5" />
        {t('aito.saved')}
      </span>
    );
  }
  return null;
}

/** The panel's Product description card. Its own component so the editor's
 *  state (every keystroke of the draft) re-renders this card, not the whole
 *  panel.
 *
 *  `pendingSaveRef` is how the panel still reaches the edit session: it holds
 *  `saveDescription` while the textarea is open and null otherwise. The
 *  panel's Escape guard reads it ("editing?") and its backdrop close calls it,
 *  so a close never drops typed text. */
export function DescriptionCard({
  project,
  tasks,
  canUpdate,
  markExternalWrite,
  pendingSaveRef,
}: {
  project: AitoProject;
  tasks: TaskDraft[];
  /** PATCH /{id} enforces AITO_UPDATE: without it the text is plain. */
  canUpdate: boolean;
  markExternalWrite: () => void;
  pendingSaveRef: MutableRefObject<(() => void) | null>;
}) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  // A description edit shows immediately.
  const updateMutation = useProjectPatchMutation(project, (previous, patch: AitoProjectUpdate) =>
    patch.description !== undefined ? applyDescription(previous, project.id, patch.description) : previous,
  );
  const {
    editingDesc,
    setEditingDesc,
    draft,
    setDraft,
    descExpanded,
    setDescExpanded,
    descOverflows,
    descRef,
    descState,
    beginEditDescription,
    saveDescription,
    regenerateMutation,
  } = useDescriptionEditor({
    project,
    tasks,
    updateMutation,
    markExternalWrite,
    onRegenerateError: () => showToast(t('aito.summaryFallback'), 'error'),
  });
  // Same render-time ref write the panel used for its own editing flag.
  pendingSaveRef.current = editingDesc ? saveDescription : null;

  const textCls = `flex-1 text-sm text-white whitespace-pre-wrap break-words ${descExpanded ? '' : 'line-clamp-6'}`;

  return (
    <PanelCard
      title={t('aito.productDescription')}
      action={
        canUpdate ? (
          // Violet marks AI actions across Aito (see AiSummaryPanel).
          // Icon-only, so title + aria-label carry the name.
          <button
            type="button"
            onClick={() => regenerateMutation.mutate()}
            disabled={regenerateMutation.isPending || descState === 'saving' || editingDesc || tasks.length === 0}
            title={t('aito.regenerate')}
            aria-label={t('aito.regenerate')}
            className={`-m-1 inline-flex items-center rounded-md p-1 text-violet-300 transition-colors hover:text-violet-200 disabled:opacity-40 ${focusRingCls}`}
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${regenerateMutation.isPending ? 'animate-spin' : ''}`}
              aria-hidden="true"
            />
          </button>
        ) : undefined
      }
    >
      <div className="flex items-start justify-between gap-2">
        {editingDesc ? (
          <textarea
            autoFocus
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={saveDescription}
            maxLength={10000}
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                // Stop the panel's window-level Escape handler: the first
                // Escape abandons the edit, it does not close the panel.
                e.stopPropagation();
                setDraft(project.description);
                setEditingDesc(false);
              }
              if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') saveDescription();
            }}
            rows={5}
            className={`${inputCls} resize-none flex-1`}
          />
        ) : canUpdate ? (
          <p
            ref={descRef}
            role="button"
            tabIndex={0}
            aria-label={t('aito.editDescription')}
            onClick={beginEditDescription}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                beginEditDescription();
              }
            }}
            className={`${textCls} cursor-text rounded-md -m-1 p-1 hover:bg-bambu-dark-tertiary/40 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-bambu-green/40`}
          >
            {project.description}
          </p>
        ) : (
          <p ref={descRef} data-testid="panel-description" className={textCls}>
            {project.description}
          </p>
        )}
        <SaveIndicator state={descState} />
      </div>
      {/* Only when the clamp actually clipped something; a toggle on a
          three-line description would be a control that does nothing. Its
          own button, not a click on the text — that already opens the
          editor. */}
      {!editingDesc && descOverflows && (
        <button
          type="button"
          onClick={() => setDescExpanded((v) => !v)}
          className={`mt-1.5 text-xs text-bambu-green hover:text-bambu-green/80 ${focusRingCls}`}
        >
          {descExpanded ? t('aito.descriptionShowLess') : t('aito.descriptionShowMore')}
        </button>
      )}
    </PanelCard>
  );
}
