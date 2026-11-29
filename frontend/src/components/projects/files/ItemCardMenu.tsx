import type { RefObject } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Calculator, FileDown, GitFork, History, Info, PanelBottomOpen, Pencil, Scissors, Tag, Trash2, Upload } from 'lucide-react';
import type { ProjectFileOut, ProjectRevisionOut } from '../../../api/client';
import { useCalcConfig } from '../../../hooks/useCalcConfig';
import { ContextMenu } from '../../ContextMenu';
import type { ContextMenuItem } from '../../ContextMenu';
import { calculatorPrefillUrl } from '../../../utils/archivePricing';

interface Props {
  at: { x: number; y: number };
  anchorRef: RefObject<HTMLButtonElement | null>;
  onClose: () => void;
  shown: ProjectRevisionOut | undefined;
  /** The file with print time and grams (opens the calculator prefilled). */
  timed: ProjectFileOut | undefined;
  /** The file the card shows (tags, file details). */
  display: ProjectFileOut | undefined;
  historyFile: ProjectFileOut | undefined;
  sliceFailed: boolean;
  can: { update: boolean; slice: boolean; uploadSliced: boolean; readLibrary: boolean; editLibrary: boolean; delete: boolean };
  on: {
    toggleDetails: () => void;
    rename: () => void;
    history: (file: ProjectFileOut) => void;
    downloadSliced: (revision: ProjectRevisionOut) => void;
    slice: (revision: ProjectRevisionOut) => void;
    uploadSliced: () => void;
    fork: (revision: ProjectRevisionOut) => void;
    tags: () => void;
    fileDetails: (file: ProjectFileOut) => void;
    delete: () => void;
  };
}

/** The card's ⋯ menu: the tray's details, rename, then the File Manager card's own entries (minus
 *  Print, Preview, Download, which are icons here, and Move to project): calculator, history,
 *  sliced download, slice, hand-sliced upload, fork, tags, file details, delete. */
export function ItemCardMenu({ at, anchorRef, onClose, shown, timed, display, historyFile, sliceFailed, can, on }: Props) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const calcConfig = useCalcConfig();
  // The tray's "Details" (its own icon) and the library file's "File details" (Info) are distinct.
  const items: ContextMenuItem[] = [
    { label: t('projectsPdm.files.details'), icon: <PanelBottomOpen className="h-4 w-4" />, onClick: on.toggleDetails },
    ...(can.update ? [{ label: t('projectsPdm.files.rename'), icon: <Pencil className="h-4 w-4" />, onClick: on.rename }] : []),
    ...(timed
      ? [{
          label: t('archives.menu.openInCalculator'),
          icon: <Calculator className="h-4 w-4" />,
          onClick: () =>
            navigate(
              calculatorPrefillUrl(
                { filament_used_grams: timed.filament_used_grams ?? null, print_time_seconds: timed.print_time_seconds ?? null, filament_type: timed.filament_type ?? null, filament_vendor: timed.filament_vendor },
                calcConfig,
                [shown?.print_profile?.printer_model as string | undefined, timed.sliced_for_model],
              ),
            ),
        }]
      : []),
    ...(can.readLibrary && historyFile
      ? [{ label: t('fileManager.fileHistory.menuLabel'), icon: <History className="h-4 w-4" />, onClick: () => on.history(historyFile) }]
      : []),
    ...(shown?.sliced_file
      ? [{ label: t('projectsPdm.slice.downloadSliced'), icon: <FileDown className="h-4 w-4" />, onClick: () => on.downloadSliced(shown) }]
      : []),
    ...(can.slice && shown
      ? [{
          label: sliceFailed ? t('queue.retrySlice') : t('slice.action'),
          icon: <Scissors className="h-4 w-4" />,
          onClick: () => on.slice(shown),
        }]
      : []),
    ...(can.uploadSliced
      ? [{ label: t('projectsPdm.slice.uploadAction'), icon: <Upload className="h-4 w-4" />, onClick: on.uploadSliced }]
      : []),
    ...(can.update && shown
      ? [{ label: t('projectsPdm.files.fork'), icon: <GitFork className="h-4 w-4" />, onClick: () => on.fork(shown) }]
      : []),
    ...(can.editLibrary && display
      ? [{ label: t('fileManager.tags.title'), icon: <Tag className="h-4 w-4" />, onClick: on.tags }]
      : []),
    ...(can.readLibrary && display
      ? [{ label: t('fileManager.details.title'), icon: <Info className="h-4 w-4" />, onClick: () => on.fileDetails(display) }]
      : []),
    ...(can.delete
      ? [{ label: t('common.delete'), icon: <Trash2 className="h-4 w-4" />, danger: true, onClick: on.delete }]
      : []),
  ];
  return createPortal(
    <ContextMenu x={at.x} y={at.y} items={items} onClose={onClose} anchorRef={anchorRef} />,
    document.body,
  );
}
