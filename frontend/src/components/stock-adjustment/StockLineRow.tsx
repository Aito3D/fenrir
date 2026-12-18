import { useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Minus, Plus, X } from 'lucide-react';
import { ItemSwatch } from '../orders/ItemSwatch';
import { formatQty } from '../orders/orderBoard';
import { TONE } from '../orders/orderStatus';
import { SCAN_GAP_MS, SCAN_MIN_KEYS } from '../orders/useScan';
import { focusRingCls } from '../formStyles';
import { availableOf, countOf, deltaOf, deltaTone, formatDelta, stockOf, type StockLine } from './stockList';

/** A number the operator types: shows their own `text` until they leave the field, the list's value otherwise. */
function QtyInput({ value, text, typed, label, className, onType, onKey, onLeave }: {
  value: string; text: string | null; typed: boolean; label: string; className: string; onType: (raw: string) => void;
  onKey: (e: KeyboardEvent<HTMLInputElement>) => void; onLeave: () => void;
}) {
  return (
    <input
      type="text"
      inputMode="numeric"
      autoComplete="off"
      aria-label={label}
      data-typed={typed}
      data-scan-through="true"
      value={text ?? value}
      onFocus={e => e.target.select()}
      onChange={e => onType(e.target.value)}
      onBlur={onLeave}
      onKeyDown={onKey}
      className={`min-w-0 bg-transparent text-center text-base font-semibold tabular-nums focus:outline-none disabled:opacity-60 ${className}`}
    />
  );
}

const STEP_CLS = `grid min-h-[44px] w-[44px] flex-none place-items-center text-bambu-gray-light hover:bg-bambu-dark-tertiary hover:text-white disabled:opacity-40 ${focusRingCls}`;
const boxCls = (typed: boolean) =>
  `rounded-lg border bg-bambu-dark focus-within:ring-2 focus-within:ring-bambu-green/20 ${typed ? 'border-bambu-green' : 'border-bambu-dark-tertiary'}`;

/** One product of the list. The two fields say the same thing two ways; the outlined one was typed and is what is sent. */
export function StockLineRow({ line, problem, warning, onDelta, onStep, onCount, onRestore, onRemove }: {
  line: StockLine;
  problem: string | null;
  /** Shown when there is no problem; never blocks. */
  warning: string | null;
  onDelta: (raw: string) => void;
  onStep: (by: 1 | -1) => void;
  onCount: (raw: string) => void;
  onRestore: (line: StockLine) => void;
  onRemove: () => void;
}) {
  const { t } = useTranslation();
  const { name, sku } = line.item;
  const delta = deltaOf(line);
  const [typing, setTyping] = useState<{ field: 'delta' | 'count'; raw: string } | null>(null);
  const textOf = (field: 'delta' | 'count') => (typing?.field === field ? typing.raw : null);
  const type = (field: 'delta' | 'count', send: (raw: string) => void) => (raw: string) => { setTyping({ field, raw }); send(raw); };
  // The line before the current burst of fast keys: a barcode scanned into the field is taken back out of it.
  const burst = useRef({ line, last: 0, keys: 0 });
  const onKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.timeStamp - burst.current.last > SCAN_GAP_MS) burst.current = { line, last: 0, keys: 0 };
    burst.current.last = e.timeStamp;
    if (e.key === 'Enter') {
      if (burst.current.keys >= SCAN_MIN_KEYS) onRestore(burst.current.line);
      e.currentTarget.blur();
      leave();
    } else if (e.key.length === 1) burst.current.keys += 1;
  };
  const leave = () => setTyping(null);
  // Safari leaves the focus in the field when a button is tapped: drop the typed text here too.
  const step = (by: 1 | -1) => { leave(); onStep(by); };
  const free = availableOf(line);
  const freeText = free !== null && free !== stockOf(line) ? t('orders.edit.availableN', { n: formatQty(free) }) : null;
  return (
    <li className="relative grid grid-cols-[1fr_7rem] items-center gap-x-3 gap-y-2 rounded-xl border border-bambu-dark-tertiary bg-bambu-dark-secondary p-3 md:grid-cols-[minmax(0,1fr)_4.5rem_11rem_6.5rem_44px] md:gap-x-4 md:py-2">
      <div className="col-span-2 flex min-w-0 items-center gap-3 pr-11 md:col-span-1 md:pr-0">
        <ItemSwatch item={line.item} />
        <div className="min-w-0">
          <p className="line-clamp-2 text-sm font-medium text-white md:line-clamp-1" title={name}>{name}</p>
          <p className="truncate text-xs text-bambu-gray">
            <span className="font-mono">{sku}</span>
            <span className="md:hidden"> · {t('stockAdjustment.inStock', { n: formatQty(stockOf(line)) })}</span>
            {freeText && ` · ${freeText}`}
          </p>
          {problem && <p role="status" className={`text-xs ${TONE.danger.text}`}>{problem}</p>}
          {!problem && warning && <p role="status" className={`text-xs ${TONE.warning.text}`}>{warning}</p>}
        </div>
      </div>
      <span className="hidden text-center text-sm tabular-nums text-bambu-gray-light md:block">{formatQty(stockOf(line))}</span>
      <div>
        <span aria-hidden="true" className="mb-1 block text-xs text-bambu-gray md:hidden">{t('stockAdjustment.delta')}</span>
        <div className={`flex overflow-hidden ${boxCls(line.mode === 'delta')}`}>
          <button type="button" onClick={() => step(-1)} aria-label={t('stockAdjustment.takeOne', { name })} className={STEP_CLS}>
            <Minus aria-hidden="true" className="h-4 w-4" />
          </button>
          <QtyInput value={formatDelta(delta)} text={textOf('delta')} onKey={onKey} onLeave={leave} typed={line.mode === 'delta'} label={t('stockAdjustment.deltaOf', { name })} onType={type('delta', onDelta)} className={`w-full flex-1 ${deltaTone(delta)}`} />
          <button type="button" onClick={() => step(1)} aria-label={t('stockAdjustment.addOne', { name })} className={STEP_CLS}>
            <Plus aria-hidden="true" className="h-4 w-4" />
          </button>
        </div>
      </div>
      <div>
        <span aria-hidden="true" className="mb-1 block text-xs text-bambu-gray md:hidden">{t('stockAdjustment.counted')}</span>
        <div className={`flex ${boxCls(line.mode === 'count')}`}>
          <QtyInput value={formatQty(countOf(line))} text={textOf('count')} onKey={onKey} onLeave={leave} typed={line.mode === 'count'} label={t('stockAdjustment.countedOf', { name })} onType={type('count', onCount)} className="min-h-[44px] w-full text-white" />
        </div>
      </div>
      <button type="button" onClick={onRemove} aria-label={t('stockAdjustment.remove', { name })}
        className={`absolute right-1 top-1 grid h-[44px] w-[44px] place-items-center rounded-lg text-bambu-gray hover:text-white disabled:opacity-40 md:static ${focusRingCls}`}>
        <X aria-hidden="true" className="h-4 w-4" />
      </button>
    </li>
  );
}
