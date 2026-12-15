import { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { BookOpen, Check, Loader2, Pencil, Trash2 } from 'lucide-react';
import type { OrderPanelRow } from '../../api/client';
import { useToast } from '../../contexts/ToastContext';
import { HoldButton } from '../aito/HoldButton';
import { errorReason, isRefused } from './orderErrors';
import { FIT_VIEWPORT } from './orderStatus';
import { formatQty, parcelDiff, parcelLines, parcelWas } from './orderBoard';
import type { ParcelEdit } from './orderBoard';
import { useOrderActions } from './useOrderActions';

/** The bar under a parcel edit: the units now and before, what came from the shelf and went back, what the save does in Books. */
export function OrderParcelEditBar({ row, parcel, onClose, onBusy, onSaved }: { row: OrderPanelRow; parcel: ParcelEdit; onClose: () => void; onBusy: (busy: boolean) => void; onSaved?: () => void }) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const d = parcelDiff(parcel);
  const gone = useRef(false); // the hold-to-delete sent an empty parcel, whatever the rows show
  const { editParcel } = useOrderActions({
    parcelEdit: {
      onSuccess: () => {
        // What moved, in the bar's own words: "+2 from the shelf · −1 back to prepare" (a deleted parcel moved everything back).
        const moved = d.units > 0 && !gone.current ? [d.added > 0 && t('orders.parcelEdit.added', { n: formatQty(d.added) }), d.removed > 0 && t('orders.parcelEdit.removed', { n: formatQty(d.removed) })].filter(Boolean) : [];
        showToast([d.units > 0 && !gone.current ? t('orders.parcelEdit.done', { number: parcel.number, units: formatQty(d.units) }) : t('orders.parcelEdit.deleted', { number: parcel.number }), ...moved].join(' · '));
        onSaved?.();
        onClose();
      },
      onError: e => {
        showToast(t('orders.parcelEdit.failed', { reason: errorReason(t, e) }), 'error');
        if (isRefused(e)) onClose(); // the parcel shown is out of date: it is opened again from Books
      },
    },
  });
  const busy = editParcel.isPending;
  useEffect(() => onBusy(busy), [busy, onBusy]);
  const changed = d.added + d.removed > 0;
  const finish = !changed && !!parcel.pending; // nothing to change, but Books still owes the last step
  const empty = d.units <= 0;

  const sent = useRef(false); // a ref, so two clicks in one tick send one request
  const send = (lines: ReturnType<typeof parcelLines>) => {
    sent.current = true;
    gone.current = lines.length === 0;
    editParcel.mutate(
      { id: row.id, packageId: parcel.packageId, version: parcel.version, was: parcelWas(parcel), lines },
      { onSettled: () => { sent.current = false; } },
    );
  };
  const save = () => { if (!busy && !sent.current && (changed || finish)) send(parcelLines(parcel)); };
  const remove = () => { if (!busy && !sent.current) send([]); };

  return (
    <div className={`space-y-2 ${FIT_VIEWPORT} rounded-md border border-blue-500/40 bg-blue-500/10 px-3 py-2 text-xs`}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <Pencil aria-hidden="true" className="h-4 w-4 text-blue-400" />
        <span className="tabular-nums">
          <span className="font-semibold text-white">{t('orders.parcelEdit.summary', { number: parcel.number, units: formatQty(d.units) })}</span>
          {d.units !== d.wasUnits && <span className="text-bambu-gray"> {t('orders.parcelEdit.was', { n: formatQty(d.wasUnits) })}</span>}
          {d.added > 0 && <span className="text-green-400"> {`· ${t('orders.parcelEdit.added', { n: formatQty(d.added) })}`}</span>}
          {d.removed > 0 && <span className="text-yellow-400"> {`· ${t('orders.parcelEdit.removed', { n: formatQty(d.removed) })}`}</span>}
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-blue-500/20 pt-2">
        <BookOpen aria-hidden="true" className="h-4 w-4 text-blue-400" />
        <span className="text-bambu-gray">
          {empty ? t('orders.parcelEdit.deletes', { number: parcel.number, picklist: parcel.picklist }) : t('orders.parcelEdit.writes', { picklist: parcel.picklist })}
        </span>
        <span className="ml-auto flex items-center gap-2">
          {/* Deletes the parcel as it stands, whatever the rows show: an empty parcel is a delete in Books. */}
          {!empty && (
            <HoldButton
              onHold={remove}
              disabled={busy}
              durationMs={1000}
              label={t('orders.parcelEdit.delete')}
              hint={t('aito.holdToDelete')}
              progress="bar"
              className="border border-bambu-dark-tertiary px-2.5 py-1 text-xs text-bambu-gray hover:border-red-400/45 hover:text-red-400 focus-visible:ring-red-400/40 data-[holding=true]:border-red-400 data-[holding=true]:text-red-400"
            >
              <Trash2 aria-hidden="true" className="relative h-3.5 w-3.5" />
              <span className="relative">{t('orders.parcelEdit.delete')}</span>
            </HoldButton>
          )}
          <button type="button" disabled={busy} onClick={onClose} className="btn-press rounded-md px-2.5 py-1 text-bambu-gray hover:text-white disabled:opacity-50">
            {t('common.cancel')}
          </button>
          <button
            type="button"
            disabled={busy || !(changed || finish)}
            onClick={save}
            className={`btn-press inline-flex items-center gap-1.5 rounded-md px-3 py-1 font-semibold text-white disabled:opacity-50 ${empty ? 'bg-red-500 hover:bg-red-400' : 'bg-blue-500 hover:bg-blue-400'}`}
          >
            {busy ? <Loader2 aria-hidden="true" className="h-3.5 w-3.5 animate-spin" /> : empty ? <Trash2 aria-hidden="true" className="h-3.5 w-3.5" /> : <Check aria-hidden="true" className="h-3.5 w-3.5" />}
            {t(busy ? 'orders.parcelEdit.saving' : empty ? 'orders.parcelEdit.delete' : finish ? 'orders.parcelEdit.finish' : 'orders.parcelEdit.save')}
          </button>
        </span>
      </div>
    </div>
  );
}
