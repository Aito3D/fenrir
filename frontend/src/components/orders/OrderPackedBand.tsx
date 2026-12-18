import { useState } from 'react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { HandHelping, Loader2, Pencil, Printer, Tag } from 'lucide-react';
import type { OrderPanelRow, OrderPicklist } from '../../api/client';
import { boxablePicklists, waitingPackages } from './orderBoard';
import type { ParcelEdit } from './orderBoard';
import { FIT_VIEWPORT } from './orderStatus';
import { EDIT_BTN } from './orderLinesShared';
import { OrderHandoverBar } from './OrderHandoverBar';
import { OrderParcelEditBar } from './OrderParcelEditBar';
import { OrderShippingLabelModal } from './OrderShippingLabelModal';

/** The "packed" band's header buttons: reprint a packed picklist's sheet, edit a waiting parcel, or hand it over. */
export function OrderPackedActions({
  row,
  lead,
  showEdit,
  opening,
  onOpenParcel,
  onHandover,
  printing,
  onPrint,
}: {
  row: OrderPanelRow;
  /** The order's own edit button, shown here when nothing is left to prepare. */
  lead?: ReactNode;
  /** False while a pick / pack check is open. */
  showEdit: boolean;
  opening: string | null;
  onOpenParcel: (packageId: string) => void;
  onHandover: (packageId: string) => void;
  printing: boolean;
  /** Reprints the whole sheet of a picklist already boxed (the prep band only offers open ones). */
  onPrint: (picklist: OrderPicklist) => void;
}) {
  const { t } = useTranslation();
  const open = new Set(boxablePicklists(row).map(p => p.id));
  const [labelling, setLabelling] = useState(false);
  return (
    <span className={`flex basis-full flex-wrap items-center gap-2 lg:ml-auto lg:basis-auto ${FIT_VIEWPORT}`}>
      {lead}
      {(row.picklists ?? []).filter(p => !open.has(p.id)).map(p => (
        <button
          key={p.id}
          type="button"
          disabled={printing}
          aria-label={`${t('orders.prep.reprint')} · ${p.number}`}
          onClick={() => onPrint(p)}
          className="btn-press inline-flex items-center gap-1.5 rounded-md border border-bambu-dark-tertiary bg-bambu-dark/60 px-2.5 py-1 text-xs text-white hover:border-bambu-green hover:text-bambu-green disabled:opacity-50"
        >
          {printing ? <Loader2 aria-hidden="true" className="h-3.5 w-3.5 animate-spin" /> : <Printer aria-hidden="true" className="h-3.5 w-3.5" />}
          {t('orders.prep.reprint')} · <span className="font-mono">{p.number}</span>
        </button>
      ))}
      {waitingPackages(row).map((p, _i, all) => (
        <span key={p.id} className="contents">
        {showEdit && (
          <button
            type="button"
            data-opens={`parcel-${p.id}`}
            disabled={opening !== null}
            onClick={() => onOpenParcel(p.id)}
            className={EDIT_BTN}
          >
            {opening === `parcel-${p.id}` ? <Loader2 aria-hidden="true" className="h-3.5 w-3.5 animate-spin" /> : <Pencil aria-hidden="true" className="h-3.5 w-3.5" />}
            {all.length > 1 ? t('orders.parcelEdit.openNumber', { number: p.number }) : t('orders.parcelEdit.open')}
          </button>
        )}
        <button
          type="button"
          data-opens={`handover-${p.id}`}
          onClick={() => onHandover(p.id)}
          className="btn-press inline-flex items-center gap-1.5 rounded-md border border-bambu-dark-tertiary bg-bambu-dark/60 px-2.5 py-1 text-xs text-white hover:border-blue-400 hover:text-blue-400"
        >
          <HandHelping aria-hidden="true" className="h-3.5 w-3.5" />
          {all.length > 1 ? t('orders.handover.openNumber', { number: p.number }) : t('orders.handover.open')}
        </button>
        </span>
      ))}
      <button
        type="button"
        onClick={() => setLabelling(true)}
        className="btn-press inline-flex items-center gap-1.5 rounded-md border border-bambu-dark-tertiary bg-bambu-dark/60 px-2.5 py-1 text-xs text-white hover:border-bambu-green hover:text-bambu-green"
      >
        <Tag aria-hidden="true" className="h-3.5 w-3.5" />
        {t('orders.label.open')}
      </button>
      {labelling && <OrderShippingLabelModal row={row} onClose={() => setLabelling(false)} />}
    </span>
  );
}

/** The bars under the "packed" band: the open parcel edit, the open hand-over. */
export function OrderPackedBars({
  row,
  parcel,
  handover,
  onParcelClose,
  onParcelBusy,
  onParcelSaved,
  onHandoverClose,
}: {
  row: OrderPanelRow;
  parcel: ParcelEdit | null;
  /** The package id of the open hand-over bar, already known to still be waiting. */
  handover: string | null;
  onParcelClose: () => void;
  onParcelBusy: (busy: boolean) => void;
  onParcelSaved: () => void;
  onHandoverClose: () => void;
}) {
  return (
    <>
      {parcel && (
        <tr className="max-md:block">
          <td colSpan={5} className="max-md:block pt-2 animate-rise-sm">
            <OrderParcelEditBar row={row} parcel={parcel} onClose={onParcelClose} onBusy={onParcelBusy} onSaved={onParcelSaved} />
          </td>
        </tr>
      )}
      {handover && (
        <tr className="max-md:block">
          <td colSpan={5} className="max-md:block pt-2 animate-rise-sm">
            <OrderHandoverBar key={handover} row={row} packageId={handover} onClose={onHandoverClose} />
          </td>
        </tr>
      )}
    </>
  );
}
