import { useCallback, useRef, useState } from 'react';
import type { ViewerLinkState } from '../../viewer/viewerLink';
import { useArrivals } from '../../../hooks/useArrivals';
import { useTranslation } from 'react-i18next';
import { Plus } from 'lucide-react';
import type { ProjectItemOut, ProjectSection } from '../../../api/client';
import { useAuth } from '../../../contexts/AuthContext';
import { useToast } from '../../../contexts/ToastContext';
import { inputCls, focusRingCls } from '../../formStyles';
import { ItemCard } from './ItemCard';
import { NewItemDropCard } from './NewItemDropCard';
import type { FileActions } from './useFileActions';
import { itemNameFromFile, itemNameKey } from './fileDrop';
import { useFileDropZone } from './useFileDropZone';
import { PRINTABLE_ACCEPT, SECTION_LABEL_KEYS } from './filesUi';

interface Props {
  section: ProjectSection;
  items: ProjectItemOut[];
  actions: FileActions;
  /** A copied link: open this item's viewer on this tab, once. */
  autoOpen?: { itemId: number; tab: 'model' | 'toolpath'; state?: ViewerLinkState | null } | null;
  onAutoOpened?: () => void;
}

export function SectionBlock({ section, items, actions, autoOpen = null, onAutoOpened }: Props) {
  const { t } = useTranslation();
  const { hasPermission } = useAuth();
  const { showToast } = useToast();
  const canUpdate = hasPermission('projects:update');
  const [creating, setCreating] = useState(false);
  const arrived = useArrivals(items.map((i) => i.id));
  // The cards on screen at the section's first render settle in with a short cascade (the pane
  // remounts per selected project); later arrivals rise on their own, below.
  const [initial] = useState(() => new Map(items.map((i, at) => [i.id, Math.min(at, 6)])));
  // The dashed "drop to create" cell is the row's last card: it takes the slot after them.
  const [dropSlot] = useState(() => Math.min(items.length, 6));
  const [name, setName] = useState('');
  const [files, setFiles] = useState<File[]>([]);
  const [submitting, setSubmitting] = useState(false);
  // The item whose details tray is open (one at a time). One stable toggle, so memoised cards stay put.
  const [openId, setOpenId] = useState<number | null>(null);
  const toggleOpen = useCallback((itemId: number) => setOpenId((id) => (id === itemId ? null : itemId)), []);
  const chooser = useRef<HTMLInputElement>(null);
  // Name keys of items being created from a drop: a second drop of the same name waits its turn.
  const creatingKeys = useRef(new Set<string>());

  /** Creates the item, then uploads its first revision; a refused upload deletes the new item,
   *  so no empty card is left behind. True once both landed. */
  const createWithFiles = async (itemName: string, picked: File[]): Promise<boolean> => {
    const id = await actions.createItem(section, itemName);
    if (id === undefined) return false;
    if (await actions.uploadRevision(id, picked)) return true;
    await actions.deleteItem(id);
    return false;
  };

  const onDropFiles = async (dropped: File[]) => {
    if (!actions.acceptsFiles(dropped)) return;
    const itemName = itemNameFromFile(dropped[0].name);
    const key = itemNameKey(itemName);
    const existing = items.find((i) => i.name_key === key);
    if (existing || creatingKeys.current.has(key)) {
      if (!existing || actions.isBusy(existing.id)) showToast(t('projectsPdm.files.itemBusy', { name: existing?.name ?? itemName }), 'error');
      else await actions.uploadRevision(existing.id, dropped);
      return;
    }
    creatingKeys.current.add(key);
    try {
      await createWithFiles(itemName, dropped);
    } finally {
      creatingKeys.current.delete(key);
    }
  };
  const { dragOver, ...dropHandlers } = useFileDropZone({ canDrop: canUpdate, onFiles: onDropFiles });

  const closeForm = () => {
    setCreating(false);
    setName('');
    setFiles([]);
  };

  const submit = async () => {
    const trimmed = name.trim();
    if (!trimmed || !files.length || submitting) return;
    setSubmitting(true);
    try {
      if (await createWithFiles(trimmed, files)) closeForm();
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section
      className={`rounded-xl border bg-bambu-dark-secondary transition-colors duration-150 ${dragOver ? 'border-bambu-green' : 'border-bambu-dark-tertiary'}`}
      {...dropHandlers}
    >
      <div className="flex flex-wrap items-center gap-2 p-2">
        <h3 className="min-w-0 flex-1 basis-32 text-sm font-semibold text-white">
          <span className="flex min-h-[44px] items-center gap-1.5 md:min-h-0">
            <span>{t(SECTION_LABEL_KEYS[section])}</span>{' '}
            <span className="text-xs font-normal text-bambu-gray">{items.length}</span>
          </span>
        </h3>
        {canUpdate && (
          <button type="button" onClick={() => { if (creating) closeForm(); else setCreating(true); }}
            className={`btn-press inline-flex min-h-[44px] items-center gap-1 rounded-lg px-2 py-1 text-xs text-bambu-green hover:bg-bambu-dark-tertiary md:min-h-0 ${focusRingCls}`}>
            <Plus className="h-3.5 w-3.5" />{t('projectsPdm.files.newItem')}
          </button>
        )}
      </div>
      <div className="space-y-2 px-2 pb-2">
        {creating && (
          <form className="animate-rise-sm flex flex-wrap items-center gap-2" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
            <input autoFocus value={name} onChange={(e) => setName(e.target.value)} disabled={submitting}
              aria-label={t('projectsPdm.files.itemNameLabel')} placeholder={t('projectsPdm.files.itemNameLabel')}
              className={`${inputCls} min-w-0 flex-1 basis-40`} />
            <button type="button" onClick={() => chooser.current?.click()}
              className={`min-h-[44px] rounded-lg bg-bambu-dark-tertiary px-3 py-1.5 text-xs text-white md:min-h-0 ${focusRingCls}`}>
              {files.length ? files.map((f) => f.name).join(', ') : t('projectsPdm.files.chooseFiles')}
            </button>
            <input ref={chooser} type="file" accept={PRINTABLE_ACCEPT} className="hidden" data-testid={`new-item-files-${section}`}
              onChange={(e) => {
                const picked = Array.from(e.target.files ?? []);
                if (!actions.acceptsFiles(picked)) {
                  e.target.value = '';
                  return;
                }
                setFiles(picked);
                if (picked.length && !name.trim()) setName(itemNameFromFile(picked[0].name));
              }} />
            <button type="submit" disabled={!name.trim() || !files.length || submitting}
              className={`min-h-[44px] rounded-lg bg-bambu-green px-3 py-1.5 text-xs text-white disabled:opacity-50 md:min-h-0 ${focusRingCls}`}>
              {submitting ? t('projectsPdm.files.uploading') : t('projectsPdm.files.newItem')}
            </button>
          </form>
        )}
        {items.length === 0 && !creating && <p className="px-1 py-2 text-xs text-bambu-gray">{t('projectsPdm.files.emptySection')}</p>}
        {(items.length > 0 || canUpdate) && (
          // Dense flow: the full-width tray sits right after its card in the DOM, and the cards
          // after it fill the rest of that card's row, so the tray opens under the row.
          <ul className="grid grid-flow-row-dense grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
            {items.map((item) => (
              <ItemCard key={item.id} item={item} actions={actions} open={openId === item.id}
                onToggleDetails={toggleOpen} entering={arrived.has(item.id)}
                revealSlot={initial.get(item.id) ?? -1}
                autoOpen={autoOpen?.itemId === item.id ? { tab: autoOpen.tab, state: autoOpen.state ?? null } : null} onAutoOpened={onAutoOpened} />
            ))}
            {canUpdate && <NewItemDropCard section={section} onFiles={onDropFiles} revealSlot={dropSlot} />}
          </ul>
        )}
      </div>
    </section>
  );
}
