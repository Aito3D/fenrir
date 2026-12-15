import { useTranslation } from 'react-i18next';
import { AlertTriangle, Check, Package, Trash2, Undo2 } from 'lucide-react';
import type { OrderBoardLine } from '../../api/client';
import { editedDiscount, editedRate, formatQty, lineNet, lineTotal, shownDiscount } from './orderBoard';
import type { NewOrderDraftLine } from '../../hooks/useNewOrderDraft';
import { getCurrencySymbol } from '../../utils/currency';
import type { OrderCheck, OrderEdit, PanelGroup } from './orderBoard';
import { TONE } from './orderStatus';
import { formatMoney } from '../../utils/pricing';
import { GROUP, LINE_STATE, TRASH, dash } from './orderLinesShared';
import { OrderQtyStepper } from './OrderQtyStepper';
import { Tooltip } from '../Tooltip';

// A bordered field with its unit inside: the border lights up on the wrapper, the input itself is bare.
const FIELD = 'inline-flex h-8 items-center rounded-md border bg-bambu-dark px-2 transition-[border-color,box-shadow] duration-150 focus-within:border-bambu-green focus-within:ring-2 focus-within:ring-bambu-green/20';
const FIELD_INPUT = 'w-full min-w-0 bg-transparent text-right text-sm tabular-nums text-white placeholder:text-bambu-gray-dark focus:outline-none disabled:cursor-not-allowed [appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none';
// The same shape the server accepts: empty, "N%" or an amount.
const DISCOUNT_OK = /^(\d+(?:\.\d+)?%?)?$/;

/** One product row of a band: read-only, or carrying the stepper / trash of an open edit or pick check. */
export function OrderLineRow({
  groupId,
  line,
  currency,
  qty,
  ofQty,
  index,
  edit,
  check,
  checkLabel,
  saving,
  pending,
  editQty,
  onEdit,
  setGone,
  setCheck,
  scanTick,
}: {
  groupId: PanelGroup['id'];
  line: OrderBoardLine;
  currency: string;
  qty: number;
  ofQty: number | null;
  index: number;
  edit: OrderEdit | null;
  check: OrderCheck | null;
  checkLabel: string | null;
  saving: boolean;
  pending: boolean;
  editQty: (id: string, v: number) => void;
  /** The edit with one line's price or discount changed. */
  onEdit?: (next: OrderEdit) => void;
  setGone: (id: string, gone: boolean) => void;
  setCheck: (check: OrderCheck) => void;
  /** Bumped by each scan that lands on this line: the name cell flashes. */
  scanTick?: number;
}) {
  const { t } = useTranslation();
  const meta = GROUP[groupId];
  const todo = groupId === 'todo';
  const short = todo && (line.state === 'backorder' || line.state === 'to_order');
  const editing = todo && edit;
  const gone = !!edit && todo && edit.gone.has(line.id);
  const priced = line.rate > 0;
  // An item Books prices at 0 has no catalogue price to differ from.
  const priceGap = priced && line.item_rate ? line.rate - line.item_rate : 0;
  const badDiscount = !!editing && !DISCOUNT_OK.test(editedDiscount(edit, line));
  // Books has invoiced these units at this price: the server refuses to move it.
  const locked = saving || line.invoiced > 0;
  const total = (rate: number, quantity: number, discount: string) => lineTotal({ item: { rate }, quantity, discount } as NewOrderDraftLine);
  const before = total(line.rate, line.quantity, shownDiscount(line.discount)) ?? line.rate * line.quantity;
  const afterRaw = editing ? total(editedRate(edit, line), edit.qty[line.id] ?? line.quantity, editedDiscount(edit, line)) : null;
  const after = afterRaw !== null && Number.isFinite(afterRaw) ? afterRaw : null;
  return (
    <tr className={`max-md:grid max-md:grid-cols-[1fr_auto_auto] max-md:gap-x-3 transition-opacity duration-150 ease-out ${index ? 'border-t border-bambu-dark-tertiary/60' : ''} ${(todo && check && !(check.max[line.id] > 0)) || gone ? 'opacity-40' : ''}`}>
      {/* Keyed by the scan tick so each scan restarts the flash. */}
      <td key={scanTick} className={`relative max-md:col-span-3 border-l-2 py-2 pl-4 pr-3 ${TONE[meta.tone].rail} ${gone ? 'line-through' : ''} ${scanTick ? 'animate-row-flash flash-quick' : ''}`}>
        <div className="text-white">
          {line.name}
          {priceGap !== 0 && (
            <span className="ml-1.5 inline-flex align-middle">
              <Tooltip
                align="start"
                content={t('orders.line.priceDiffers', {
                  order: formatMoney(line.rate, currency),
                  zoho: formatMoney(line.item_rate!, currency),
                  diff: `${priceGap > 0 ? '+' : '−'}${formatMoney(Math.abs(priceGap), currency)}`,
                })}
              >
                <AlertTriangle role="img" aria-label={t('orders.line.priceDiffersLabel')} className={`h-3.5 w-3.5 ${TONE.warning.text}`} />
              </Tooltip>
            </span>
          )}
        </div>
        {editing && !gone ? (
          // While editing, the price has its own column: the subline says what the shelf holds.
          <div className="text-xs text-bambu-gray">
            {line.sku && <span className="font-mono">{line.sku}</span>}
            {line.stock_available !== null && (
              <span className={line.state === 'ready' ? TONE.success.text : ''}>
                {line.sku && ' · '}{formatQty(line.stock_available)} {t('orders.col.available').toLowerCase()}
              </span>
            )}
          </div>
        ) : (line.sku || priced) && (
          <div className="text-xs text-bambu-gray">
            {line.sku && <span className="font-mono">{line.sku}</span>}
            {line.sku && priced && ' · '}
            {priced && <span className="tabular-nums">{formatMoney(line.rate, currency)}</span>}
          </div>
        )}
      </td>
      <td className="whitespace-nowrap text-right tabular-nums text-white">
        {editing && gone ? (
          <span className="line-through">{formatQty(line.quantity)}</span>
        ) : editing ? (
          <>
            <OrderQtyStepper
              id={line.id}
              name={line.name}
              label={t('orders.edit.ordered')}
              value={edit.qty[line.id] ?? line.quantity}
              min={line.floor}
              positive // removing a line is the trash's job, never a 0
              checkbox={false}
              disabled={saving}
              onChange={v => editQty(line.id, v)}
            />
            {line.floor > 0 && (
              <span title={t('orders.edit.cannotRemove')} className="ml-1.5 text-[10px] text-bambu-gray">{t('orders.edit.min', { n: formatQty(line.floor) })}</span>
            )}
          </>
        ) : todo && check && checkLabel && check.max[line.id] > 0 ? (
          <OrderQtyStepper
            id={line.id}
            name={line.name}
            label={t(checkLabel)}
            value={Math.min(check.qty[line.id] ?? 0, check.max[line.id])}
            max={check.max[line.id]}
            disabled={pending}
            onChange={v => setCheck({ ...check, qty: { ...check.qty, [line.id]: v } })}
          />
        ) : (
          <><span className="md:hidden">{t('orders.col.qty')} </span>{formatQty(qty)}</>
        )}
        {ofQty !== null && !editing && <span className="ml-1 text-xs text-bambu-gray">{t('orders.ofOrdered', { n: formatQty(ofQty) })}</span>}
        {todo && line.invoiced > 0 && (
          <span className={`ml-1.5 rounded px-1.5 py-0.5 text-[10px] ${TONE.info.soft} ${TONE.info.text}`}>{t('orders.line.invoiced')}</span>
        )}
      </td>
      {editing && onEdit ? (
        <>
          <td className="pl-4 text-right">
            {gone ? dash : (
              <label className={`${FIELD} cursor-text w-32 ${editedRate(edit, line) !== line.rate ? 'border-bambu-green/60' : 'border-bambu-dark-tertiary'} ${locked ? 'opacity-50' : ''}`}>
                <input
                  type="number"
                  min={0}
                  step="any"
                  inputMode="decimal"
                  disabled={locked}
                  aria-label={`${t('orders.edit.price')} · ${line.name}`}
                  title={line.invoiced > 0 ? t('orders.err.line_invoiced') : editedRate(edit, line) !== line.rate ? formatMoney(line.rate, currency) : undefined}
                  value={Number.isNaN(editedRate(edit, line)) ? '' : editedRate(edit, line)}
                  // An emptied field is "no price yet" (NaN: the save stays off), never a price of 0.
                  onChange={e => onEdit({ ...edit, rate: { ...edit.rate, [line.id]: e.target.value === '' ? NaN : Number(e.target.value) } })}
                  className={FIELD_INPUT}
                />
                <span aria-hidden="true" className="pl-1 text-[10px] text-bambu-gray">{getCurrencySymbol(currency)}</span>
              </label>
            )}
          </td>
          <td className="pl-3 text-right">
            {gone ? dash : (
              <label className={`${FIELD} cursor-text w-24 ${badDiscount ? 'border-red-500' : editedDiscount(edit, line) ? 'border-bambu-green/60' : 'border-bambu-dark-tertiary'} ${locked ? 'opacity-50' : ''}`}>
                <input
                  type="text"
                  inputMode="decimal"
                  disabled={locked}
                  placeholder="10% · 500"
                  aria-label={`${t('orders.newOrder.discount')} · ${line.name}`}
                  aria-invalid={badDiscount}
                  title={line.invoiced > 0 ? t('orders.err.line_invoiced') : badDiscount ? t('orders.newOrder.discountInvalid') : undefined}
                  value={edit.discount[line.id] ?? shownDiscount(line.discount)}
                  onChange={e => onEdit({ ...edit, discount: { ...edit.discount, [line.id]: e.target.value } })}
                  className={FIELD_INPUT}
                />
              </label>
            )}
          </td>
        </>
      ) : (
        <>
        <td className={`text-right tabular-nums ${todo && line.state === 'ready' ? TONE.success.text : 'text-white'}`}>
        {todo && line.stock_available !== null ? <><span className="md:hidden">{t('orders.col.available')} </span>{formatQty(line.stock_available)}</> : dash}
        </td>
        <td className={`text-right tabular-nums ${short ? LINE_STATE[line.state].cls : ''}`}>
        {short ? <><span className="md:hidden">{t('orders.col.short')} </span>−{formatQty(line.shortfall)}</> : dash}
        </td>
        </>
      )}
      {editing ? (
        <td className="max-md:col-span-3 whitespace-nowrap pl-4">
          <span className="flex items-center justify-end gap-3">
          {!gone && (
            <span data-testid="edit-line-total" className="text-right tabular-nums">
              {after !== null && after !== before && before > 0 && <span className="mr-2 text-xs text-bambu-gray line-through">{formatMoney(before, currency)}</span>}
              <span className="font-semibold text-white">{after === null ? dash : formatMoney(after, currency)}</span>
            </span>
          )}
          {gone ? (
            <button type="button" disabled={saving} onClick={() => setGone(line.id, false)} className="inline-flex items-center gap-1 text-xs text-bambu-gray hover:text-white disabled:opacity-50">
              <Undo2 aria-hidden="true" className="h-3.5 w-3.5" />
              {t('orders.edit.restore')}
            </button>
          ) : (
            <button
              type="button"
              aria-label={`${t('orders.edit.remove')} · ${line.name}`}
              title={t(line.floor > 0 ? 'orders.edit.cannotRemove' : 'orders.edit.remove')}
              disabled={saving || line.floor > 0}
              onClick={() => setGone(line.id, true)}
              className={TRASH}
            >
              <Trash2 aria-hidden="true" className="h-3.5 w-3.5" />
            </button>
          )}
          </span>
        </td>
      ) : (
      <td className="max-md:col-span-3 whitespace-nowrap pl-4">
        {groupId === 'packed' && (
          <span className={`inline-flex items-center gap-1 ${TONE.info.text}`}>
            <Package aria-hidden="true" className="h-3.5 w-3.5" />
            {t('orders.line.packed')}
          </span>
        )}
        {groupId === 'shipped' && (
          <span className="inline-flex items-center gap-1 text-bambu-gray">
            <Check aria-hidden="true" className="h-3.5 w-3.5" />
            {t('orders.line.shipped')}
          </span>
        )}
        {(todo || groupId === 'other') && <span className={LINE_STATE[line.state].cls}>{t(LINE_STATE[line.state].label)}</span>}
        {todo && line.covered_by_po > 0 && (
          <span className="ml-1.5 text-xs text-bambu-gray">
            {line.po_numbers.join(', ')} · +{formatQty(line.covered_by_po)}
          </span>
        )}
        {priced && (
          <span data-testid="line-amount" className="float-right pl-4 text-right tabular-nums">
            {line.discount && <span className="mr-2 rounded bg-bambu-green/15 px-1.5 py-0.5 text-[11px] font-semibold text-bambu-green">−{shownDiscount(line.discount)}</span>}
            <span className="font-medium text-white">{formatMoney(lineNet(line, qty), currency)}</span>
            {line.discount && <s className="block text-xs text-bambu-gray">{formatMoney(line.rate * qty, currency)}</s>}
          </span>
        )}
      </td>
      )}
    </tr>
  );
}
