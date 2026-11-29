import type { ReactNode, RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { Download, ExternalLink, Eye, MoreVertical, Plus, Printer } from 'lucide-react';
import type { ProjectRevisionOut } from '../../../api/client';
import { Tooltip } from '../../Tooltip';
import { focusRingCls } from '../../formStyles';
import { STATUS_LABEL_KEYS } from './filesUi';
import { revisionNumberLabel } from './revisionLabel';

// 44px touch targets below md (px, not rem: the root rem is 14.4px); 32px-class icon buttons from md up, like the
// files panel's other icon buttons. The five share the footer row with the revision chips.
const actionBtn = `btn-press flex h-[44px] min-w-[44px] items-center justify-center rounded-md text-bambu-gray hover:bg-bambu-dark-tertiary hover:text-white md:h-8 md:min-w-8 ${focusRingCls}`;
// 44px touch targets below md (the chip row wraps on a phone card), compact chips from md up.
const chipBtn = `btn-press inline-flex h-[44px] min-w-[44px] items-center justify-center rounded-md border px-2 font-mono text-sm font-semibold md:h-8 md:min-w-[40px] ${focusRingCls}`;

interface Props {
  /** Newest first. */
  revisions: ProjectRevisionOut[];
  shown: ProjectRevisionOut | undefined;
  onPick: (revisionId: number) => void;
  newRevisionDisabled: boolean;
  onNewRevision: () => void;
  /** Each icon action is shown only when its handler is given. */
  onPrint?: () => void;
  /** The print file is sliced: the Print icon wears the accent. */
  printReady: boolean;
  onOpenInSlicer?: () => void;
  onPreview?: () => void;
  onDownload?: () => void;
  moreRef: RefObject<HTMLButtonElement | null>;
  menuOpen: boolean;
  /** The ⋯ button: opens the menu at the given point, or closes it when open. */
  onMore: (at: { x: number; y: number } | null) => void;
}

/** The card's one footer: the revision chips and the new-revision chip, then the icon actions
 *  and the ⋯ menu button. */
export function ItemCardFooter({
  revisions, shown, onPick, newRevisionDisabled, onNewRevision, onPrint, printReady, onOpenInSlicer, onPreview, onDownload,
  moreRef, menuOpen, onMore,
}: Props) {
  const { t } = useTranslation();
  // Every icon action says what it does in a tooltip (hover and keyboard focus), not a bare title.
  const icon = (label: string, node: ReactNode, onClick: () => void, extra = '') => (
    <Tooltip content={label}>
      <button type="button" aria-label={label} onClick={onClick} className={`${actionBtn} ${extra}`}>
        {node}
      </button>
    </Tooltip>
  );
  return (
    <div className="flex flex-wrap items-center gap-1.5 border-t border-bambu-dark-tertiary px-2 py-1.5">
      {revisions.map((r) => {
        const current = r === shown;
        return (
          <Tooltip key={r.id} content={`${revisionNumberLabel(r.number)} · ${t(STATUS_LABEL_KEYS[r.status])}`}>
            <button type="button" aria-pressed={current} onClick={() => onPick(r.id)}
              className={`${chipBtn} ${current ? 'border-bambu-green bg-bambu-green/15 text-white' : 'border-bambu-dark-tertiary text-bambu-gray hover:text-white'}`}>
              {revisionNumberLabel(r.number)}
            </button>
          </Tooltip>
        );
      })}
      <Tooltip content={t('projectsPdm.files.newRevision')}>
        <button type="button" aria-label={t('projectsPdm.files.newRevision')}
          disabled={newRevisionDisabled} onClick={onNewRevision}
          className={`${chipBtn} border-dashed border-bambu-dark-tertiary text-bambu-gray hover:border-bambu-green hover:text-bambu-green disabled:opacity-40 disabled:hover:border-bambu-dark-tertiary disabled:hover:text-bambu-gray`}>
          <Plus className="h-4 w-4" />
        </button>
      </Tooltip>
      <span className="ml-auto flex flex-nowrap items-center gap-0.5">
        {onPrint && icon(t('projectsPdm.print.print'), <Printer className="h-4 w-4" />, onPrint, printReady ? 'text-bambu-green' : '')}
        {onOpenInSlicer && icon(t('projectsPdm.slice.openInSlicer'), <ExternalLink className="h-4 w-4" />, onOpenInSlicer)}
        {onPreview && icon(t('projectsPdm.files.preview'), <Eye className="h-4 w-4" />, onPreview)}
        {onDownload && icon(t('projectsPdm.files.download'), <Download className="h-4 w-4" />, onDownload)}
        <Tooltip content={t('aito.moreActions')} align="end">
          <button ref={moreRef} type="button" aria-label={t('aito.moreActions')}
            aria-haspopup="menu" aria-expanded={menuOpen} className={actionBtn}
            onClick={(e) => {
              if (menuOpen) return onMore(null);
              const rect = e.currentTarget.getBoundingClientRect();
              onMore({ x: rect.right, y: rect.bottom });
            }}>
            <MoreVertical className="h-4 w-4" />
          </button>
        </Tooltip>
      </span>
    </div>
  );
}
