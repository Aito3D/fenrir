import { useEffect, useRef, useState } from 'react';
import type { RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { Loader2 } from 'lucide-react';
import { api } from '../../../api/client';
import type { LinkedProjectRef } from '../../../api/client';
import { useAuth } from '../../../contexts/AuthContext';
import { useToast } from '../../../contexts/ToastContext';
import { useFileDropZone } from '../files/useFileDropZone';
import { ProjectCodeChip } from '../ProjectCodeChip';
import { canDropFiles, DROP_HIGHLIGHT_CLS, useAcceptsSource, useUploadToTask } from './dropFiles';

interface Choice {
  taskId: number;
  title: string;
  project: LinkedProjectRef;
  files: File[];
}

/** Native file drop on a board card, as a hook so the handlers land on the
 *  card's own shell element (no extra wrapper in the DOM). One linked task takes
 *  the files; several ask which; none toasts and opens the card. Reacts only to
 *  OS file drags — dnd-kit reorders with pointer events and never reaches here.
 *  Spread `handlers` and `className` on the shell and render `overlay` inside it. */
export function useCardDrop({
  orderId,
  onExpand,
  disabled = false,
}: {
  orderId: number;
  onExpand?: () => void;
  disabled?: boolean;
}) {
  const { t } = useTranslation();
  const { hasPermission } = useAuth();
  const { busy, choices, setChoices, send, handleDrop } = useCardDropUpload(orderId, onExpand, t);
  const chooserRef = useRef<HTMLDivElement>(null);
  const chooserOpen = choices !== null;
  // Outside press dismisses the chooser and forgets the pending files.
  useEffect(() => {
    if (!chooserOpen) return;
    const close = (e: PointerEvent) => {
      if (!chooserRef.current?.contains(e.target as Node)) setChoices(null);
    };
    document.addEventListener('pointerdown', close);
    return () => document.removeEventListener('pointerdown', close);
  }, [chooserOpen, setChoices]);
  // projects:read too: choosing a task needs the order's links (aito:read + projects:read).
  // Not while a drop is still uploading: a second drop would upload duplicate revisions.
  const canDrop = !disabled && !busy && canDropFiles(hasPermission);

  // Claims every file drag over the card, or the browser opens the file.
  const { dragOver, onDragOver, onDragLeave, onDrop } = useFileDropZone({
    canDrop,
    fileDragsOnly: true,
    stopPropagation: 'drop',
    onFiles: handleDrop,
  });

  const overlay = renderOverlay({ busy, choices, chooserRef, setChoices, send, t });

  if (disabled) return { handlers: {}, className: '', title: undefined, overlay: null };
  return {
    handlers: { onDragOver, onDragLeave, onDrop },
    className: dragOver ? DROP_HIGHLIGHT_CLS : '',
    title: dragOver ? t('projectsPdm.aito.dropHere') : undefined,
    overlay,
  };
}

/** The drop upload: reads the order's linked tasks, then sends the files to the only one,
 *  offers a choice between several (`choices`), or toasts and opens the card for none.
 *  `busy` covers the links read and the upload. */
function useCardDropUpload(orderId: number, onExpand: (() => void) | undefined, t: TFunction) {
  const { showToast } = useToast();
  const upload = useUploadToTask();
  const acceptsSource = useAcceptsSource();
  const [busy, setBusyState] = useState(false);
  // Mirrors `busy` synchronously: two drops in one tick both see the first one's claim.
  const busyRef = useRef(false);
  const setBusy = (value: boolean) => {
    busyRef.current = value;
    setBusyState(value);
  };
  const [choices, setChoices] = useState<Choice[] | null>(null);

  const send = async (taskId: number, project: LinkedProjectRef, files: File[]) => {
    if (busyRef.current) return;
    setBusy(true);
    try {
      await upload(orderId, taskId, project, files);
    } finally {
      setBusy(false);
    }
  };

  const handleDrop = async (files: File[]) => {
    if (busyRef.current) return;
    if (!acceptsSource(files)) return; // before asking which task
    setBusy(true);
    let links;
    try {
      links = (await api.getOrderProjectLinks(orderId)).tasks.filter((l) => l.project);
    } catch {
      setBusy(false);
      showToast(t('projectsPdm.files.uploadFailed'), 'error');
      return;
    }
    setBusy(false);
    if (links.length === 0) {
      showToast(t('projectsPdm.aito.dropNeedsProject'), 'info');
      onExpand?.();
      return;
    }
    if (links.length === 1) {
      await send(links[0].task_id, links[0].project as LinkedProjectRef, files);
      return;
    }
    setChoices(
      links.map((l) => ({
        taskId: l.task_id,
        title: l.task_title?.trim() || `#${l.task_id}`,
        project: l.project as LinkedProjectRef,
        files,
      })),
    );
  };

  return { busy, choices, setChoices, send, handleDrop };
}

/** The busy spinner and the task chooser, rendered inside the card's shell. A plain render
 *  function, not a component: the elements sit directly in the card's tree. */
function renderOverlay({
  busy,
  choices,
  chooserRef,
  setChoices,
  send,
  t,
}: {
  busy: boolean;
  choices: Choice[] | null;
  chooserRef: RefObject<HTMLDivElement | null>;
  setChoices: (choices: Choice[] | null) => void;
  send: (taskId: number, project: LinkedProjectRef, files: File[]) => Promise<void>;
  t: TFunction;
}) {
  return (
    <>
      {busy && (
        <span
          role="status"
          data-testid="card-drop-busy"
          className="absolute right-2 top-2 z-40 rounded-full bg-bambu-dark/80 p-1"
        >
          <Loader2 className="h-4 w-4 animate-spin text-bambu-green" />
        </span>
      )}
      {choices && (
        <div
          ref={chooserRef}
          role="dialog"
          aria-label={t('projectsPdm.aito.dropChooseTask')}
          className="absolute inset-x-2 top-8 z-40 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark-secondary p-2 shadow-2xl"
          onClick={(e) => e.stopPropagation()}
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              e.stopPropagation();
              setChoices(null);
            }
          }}
        >
          <p className="mb-1 text-xs text-bambu-gray-light">{t('projectsPdm.aito.dropChooseTask')}</p>
          <ul className="space-y-1">
            {choices.map((c) => (
              <li key={c.taskId}>
                <button
                  type="button"
                  autoFocus={c === choices[0]}
                  className="flex w-full items-center justify-between gap-2 rounded-md px-2 py-1 text-left text-sm text-white hover:bg-bambu-dark-tertiary/60"
                  onClick={() => {
                    setChoices(null);
                    void send(c.taskId, c.project, c.files);
                  }}
                >
                  <span className="truncate">{c.title}</span>
                  <ProjectCodeChip code={c.project.code} />
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </>
  );
}
