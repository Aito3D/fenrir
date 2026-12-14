import { useEffect, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Loader2 } from 'lucide-react';
import { Card, CardContent } from './Card';
import { Button } from './Button';

interface ConfirmModalProps {
  title: string;
  message: string;
  confirmText?: string;
  cancelText?: string;
  cancelVariant?: 'primary' | 'secondary' | 'danger' | 'ghost';
  cardClassName?: string;
  // Tailwind z-index utility applied to the fixed overlay. Defaults to
  // ``z-50``. Use a higher value (e.g. ``z-[110]``) when this confirm
  // dialog is rendered from inside another modal that uses ``z-[100]`` —
  // without it the confirm dialog sits behind its parent (#1336 follow-up).
  overlayZIndex?: string;
  variant?: 'danger' | 'warning' | 'default';
  isLoading?: boolean;
  loadingText?: string;
  // Disable the confirm button without a loading spinner. Used when an
  // external precondition forbids the action (e.g. #1734 — a related queue
  // item is mid-print, so the archive delete must be blocked at the UI
  // layer too even though the backend will 409 anyway).
  confirmDisabled?: boolean;
  // Replaces the default confirm button with the caller's own control, for a
  // confirm that is a gesture rather than a click (Aito's hold-to-trash). The
  // control commits on its own; `onConfirm` is then never called by the modal.
  confirmControl?: ReactNode;
  // Escape closes THIS modal only. For a confirm opened over another dialog
  // that also closes on a window-level Escape (Aito's detail panel): without
  // it, one press closes both. Wherever focus is — a confirm takes none.
  isolateEscape?: boolean;
  /** Full-width buttons stacked, confirm on top — for a confirm label too long to share a row. */
  stacked?: boolean;
  // Optional extra content rendered between the message and the buttons —
  // used for opt-in checkboxes (e.g. the "Also remove from statistics"
  // toggle in the archive delete confirmation, #1343).
  children?: ReactNode;
  // When false, a click on the backdrop and Escape do nothing; only the
  // buttons close it. For a dialog holding typed input (the maintenance
  // reset comment) that a stray click would otherwise throw away.
  dismissible?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export function ConfirmModal({
  title,
  message,
  confirmText,
  cancelText,
  cancelVariant,
  cardClassName,
  overlayZIndex,
  variant = 'default',
  isLoading = false,
  loadingText,
  confirmDisabled = false,
  confirmControl,
  isolateEscape = false,
  stacked = false,
  children,
  dismissible = true,
  onConfirm,
  onCancel,
}: ConfirmModalProps) {
  const { t } = useTranslation();
  const resolvedConfirmText = confirmText ?? t('common.confirm');
  const resolvedCancelText = cancelText ?? t('common.cancel');
  const resolvedLoadingText = loadingText ?? t('common.loading');
  // Cancel plays the exit (.animate-modal-out, 150ms) before `onCancel` fires.
  // setTimeout rather than animationend: reduced motion and jsdom never fire it.
  // `closing` resets too, so a caller whose onCancel keeps the modal mounted
  // gets it back instead of an invisible overlay.
  const [closing, setClosing] = useState(false);
  const onCancelRef = useRef(onCancel);
  onCancelRef.current = onCancel;
  useEffect(() => {
    if (!closing) return;
    const id = window.setTimeout(() => {
      setClosing(false);
      onCancelRef.current();
    }, 150);
    return () => window.clearTimeout(id);
  }, [closing]);
  const requestCancel = () => setClosing(true);

  // Close on Escape key (but not while loading)
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      // Claimed before anything else sees it: the window capture phase runs
      // first, so the host's own bubble-phase Escape never fires.
      if (isolateEscape) e.stopPropagation();
      if (!isLoading && dismissible) setClosing(true);
    };
    window.addEventListener('keydown', handleKeyDown, isolateEscape);
    return () => window.removeEventListener('keydown', handleKeyDown, isolateEscape);
  }, [isLoading, isolateEscape, dismissible]);

  const variantStyles = {
    danger: {
      icon: 'text-red-600 dark:text-red-400',
      button: 'bg-red-500 hover:bg-red-600',
    },
    warning: {
      icon: 'text-yellow-600 dark:text-yellow-400',
      button: 'bg-yellow-500 hover:bg-yellow-600 text-black',
    },
    default: {
      icon: 'text-bambu-green',
      button: 'bg-bambu-green hover:bg-bambu-green-dark',
    },
  };

  const styles = variantStyles[variant];

  return (
    <div
      data-confirm-modal
      className={`fixed inset-0 bg-black/50 flex items-center justify-center p-4 ${closing ? 'animate-overlay-out' : 'animate-overlay-in'} ${overlayZIndex ?? 'z-50'}`}
      onClick={isLoading || !dismissible ? undefined : requestCancel}
    >
      <Card
        className={`w-full max-w-md ${closing ? 'animate-modal-out' : 'animate-modal-in'} ${cardClassName ?? ''}`}
        onClick={(e: React.MouseEvent) => e.stopPropagation()}
      >
        <CardContent className="p-6">
          <div className="flex items-start gap-4">
            <div className={`p-2 rounded-full bg-bambu-dark ${styles.icon}`}>
              <AlertTriangle className="w-6 h-6" />
            </div>
            <div className="flex-1">
              <h3 className="text-lg font-semibold text-white mb-2">{title}</h3>
              <p className="text-bambu-gray text-sm whitespace-pre-line">{message}</p>
              {children && <div className="mt-4">{children}</div>}
            </div>
          </div>
          <div className={stacked ? 'flex flex-col-reverse gap-2 mt-6' : 'flex gap-3 mt-6'}>
            <Button
              variant={cancelVariant ?? 'secondary'}
              onClick={requestCancel}
              className={stacked ? 'w-full' : 'flex-1'}
              disabled={isLoading}
            >
              {resolvedCancelText}
            </Button>
            {confirmControl ?? (
              <Button
                onClick={onConfirm}
                className={`flex-1 ${styles.button}`}
                disabled={isLoading || confirmDisabled || closing}
              >
                {isLoading ? (
                  <>
                    <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                    {resolvedLoadingText}
                  </>
                ) : (
                  resolvedConfirmText
                )}
              </Button>
            )}
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
