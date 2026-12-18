import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { PackageMinus } from 'lucide-react';
import { api, ApiError, type OrderItemHit } from '../api/client';
import { Button } from '../components/Button';
import { inputCls } from '../components/formStyles';
import { OrderItemSearch } from '../components/orders/OrderItemSearch';
import { TONE } from '../components/orders/orderStatus';
import { StockLineRow } from '../components/stock-adjustment/StockLineRow';
import { StockRecap } from '../components/stock-adjustment/StockRecap';
import {
  addItem, countOf, deltaOf, loadList, loadUnsure, MAX_LINES, removeItem, saveList, saveUnsure, setCount, setDelta, stepDelta, storageKey, takesReserved,
  withLiveStock,
} from '../components/stock-adjustment/stockList';
import { useAuth } from '../contexts/AuthContext';
import { useToast } from '../contexts/ToastContext';
import { formatRelativeTime } from '../utils/date';

const SEARCH = { key: 'stock-items', search: (q: string) => api.searchStockItems(q) };
const ERRORS = ['busy', 'unknown_item', 'serial_tracked', 'stock_changed', 'below_zero', 'not_applied', 'unclear', 'zoho_busy', 'not_configured'];

/** The list may be in Zoho all the same: the server says so, or it was not the server that answered. */
const isUnclear = (e: unknown) => !(e instanceof ApiError) || e.code === 'unclear' || (e.status >= 500 && !e.code);

export function StockAdjustmentPage() {
  const { t } = useTranslation();
  const { user, hasPermission } = useAuth();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const canSend = hasPermission('stock_adjust:write');
  const userKey = String(user?.id ?? 'local');

  const [lines, setLines] = useState(() => loadList(userKey));
  useEffect(() => saveList(userKey, lines), [userKey, lines]);
  // The same list open in another tab: sent or edited there, it must not be sent again from here.
  useEffect(() => {
    const onStorage = (e: StorageEvent) => { if (e.key === storageKey(userKey)) setLines(loadList(userKey)); };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, [userKey]);
  const [unsure, setUnsure] = useState(() => loadUnsure(userKey));
  useEffect(() => {
    if (lines.length > 0) return;
    setUnsure(false); // the warning is about that list, not the next one
    saveUnsure(userKey, false);
  }, [lines.length, userKey]);
  const markUnsure = (on: boolean) => { setUnsure(on); saveUnsure(userKey, on); };
  const [gone, setGone] = useState<string[]>([]); // products Zoho no longer offers
  const [pickedReason, setPickedReason] = useState<string | null>(null);
  const [recap, setRecap] = useState(false);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const info = useQuery({ queryKey: ['stock-adjustment'], queryFn: api.getStockAdjustment, refetchInterval: 60_000 });
  const reasons = info.data?.reasons ?? [];
  const reason = reasons.find(r => r.id === pickedReason) ?? reasons[0];
  const today = useQuery({
    queryKey: ['stock-adjustment', 'today', reason?.id],
    queryFn: () => api.getTodaysStockAdjustment(reason.id),
    enabled: !!reason,
  });

  const errorText = (e: unknown, sending: boolean): string => {
    if (e instanceof ApiError && e.code && ERRORS.includes(e.code)) {
      const ids = ((e.detail?.items ?? []) as { id: string }[]).map(i => i.id);
      const names = lines.filter(l => ids.includes(l.item.id)).map(l => l.item.name);
      return [t(`stockAdjustment.err.${e.code}`), names.join(', ')].filter(Boolean).join(' ');
    }
    if (e instanceof ApiError && e.code === 'refused') return t('stockAdjustment.err.refused', { reason: e.message });
    if (sending && isUnclear(e)) return t('stockAdjustment.err.unclear');
    return sending && e instanceof Error ? e.message : t('stockAdjustment.err.stock');
  };

  /** Put Zoho's current stock on these products. False when it could not be read. */
  async function readStock(ids: string[]): Promise<boolean> {
    if (!ids.length) return true;
    try {
      const { items } = await api.getLiveStockItems(ids);
      setLines(now => withLiveStock(now, items));
      setGone(now => [...now.filter(id => !ids.includes(id)), ...ids.filter(id => !items.some(i => i.id === id))]);
      return true;
    } catch (e) {
      setError(errorText(e, false));
      return false;
    }
  }

  const opened = useRef(false);
  useEffect(() => {
    if (opened.current) return;
    opened.current = true;
    void readStock(lines.map(l => l.item.id));
  });

  const add = (item: OrderItemHit) => {
    if (lines.length >= MAX_LINES) return;
    setLines(now => addItem(now, item));
    setError(null);
    void readStock([item.id]);
  };

  const problemOf = (line: (typeof lines)[number]) =>
    gone.includes(line.item.id) ? t('stockAdjustment.gone')
    : line.mode === 'delta' && line.value < 0 && countOf(line) < 0 ? t('stockAdjustment.tooMuch')
    : null;
  const shownError = error ?? (unsure && lines.length > 0 ? t('stockAdjustment.err.unclear') : null);
  const toSend = lines.filter(l => deltaOf(l) !== 0);
  const blocked = lines.some(l => problemOf(l) !== null);

  async function openRecap() {
    setError(null);
    setRecap(true);
    await reread();
  }
  async function reread() {
    setReading(true);
    const ok = await readStock(lines.map(l => l.item.id));
    setReading(false);
    return ok;
  }

  const send = useMutation({
    mutationFn: () => api.sendStockAdjustment({
      reason_id: reason.id,
      lines: toSend.map(l => ({ item_id: l.item.id, mode: l.mode, value: l.value, expected_stock: l.item.stock_on_hand ?? 0 })),
    }),
    onMutate: () => saveUnsure(userKey, true), // in case the page is closed before the answer
    onSuccess: ({ sent }) => {
      markUnsure(false);
      setLines([]);
      setRecap(false);
      showToast(sent ? t('stockAdjustment.sent', { reason: reason.label, n: sent }) : t('stockAdjustment.nothing'), 'success');
    },
    onError: async (e) => {
      markUnsure(isUnclear(e));
      setError(errorText(e, true));
      if (e instanceof ApiError && ['stock_changed', 'below_zero', 'unknown_item'].includes(e.code ?? '')) await reread();
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ['stock-adjustment'] });
      void queryClient.invalidateQueries({ queryKey: [SEARCH.key] });
    },
  });

  const target = !today.data || today.isError ? ''
    : today.data.adjustment ? t('stockAdjustment.addsToToday', { n: today.data.adjustment.items })
    : t('stockAdjustment.createsNew');

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4 md:p-8">
      <div className="flex flex-wrap items-center justify-between gap-3 vt-page-title">
        <h1 className="flex items-center gap-3 text-2xl font-bold text-white max-md:hidden">
          <PackageMinus aria-hidden="true" className="h-7 w-7 text-bambu-green" />
          {t('stockAdjustment.title')}
        </h1>
        {info.data && (
          <p className="text-xs text-bambu-gray">
            {info.data.loaded_at
              ? t('stockAdjustment.copyAge', { when: formatRelativeTime(info.data.loaded_at, 'system', t) })
              : t('stockAdjustment.noCopy')}
          </p>
        )}
      </div>

      <div className="relative z-10">
        <OrderItemSearch orderItemIds={new Set(lines.map(l => l.item.id))} currency="" disabled={recap || send.isPending || lines.length >= MAX_LINES}
          onAdd={add} label={t('stockAdjustment.search')} className="" inline source={SEARCH} stockOnly />
        {lines.length >= MAX_LINES && <p role="status" className={`mt-1 text-xs ${TONE.warning.text}`}>{t('stockAdjustment.full', { n: MAX_LINES })}</p>}
      </div>

      {shownError && !recap && <p role="alert" className={`rounded-lg px-3 py-2 text-sm ${TONE.danger.soft} ${TONE.danger.text}`}>{shownError}</p>}

      {lines.length === 0 ? (
        <p className="px-4 py-14 text-center text-bambu-gray">{t('stockAdjustment.empty')}</p>
      ) : (
        <fieldset disabled={send.isPending} className="min-w-0">
          <div aria-hidden="true" className="mb-1 hidden grid-cols-[minmax(0,1fr)_4.5rem_11rem_6.5rem_44px] gap-x-4 px-3 text-center text-xs text-bambu-gray md:grid">
            <span className="text-left">{t('stockAdjustment.product')}</span>
            <span>{t('stockAdjustment.stock')}</span>
            <span>{t('stockAdjustment.delta')}</span>
            <span>{t('stockAdjustment.counted')}</span>
          </div>
          <ul className="space-y-2">
            {lines.map(line => {
              const { id } = line.item;
              return (
                <StockLineRow key={id} line={line} problem={problemOf(line)} warning={takesReserved(line) ? t('stockAdjustment.takesReserved') : null}
                  onDelta={raw => setLines(now => setDelta(now, id, raw))}
                  onStep={by => setLines(now => stepDelta(now, id, by))}
                  onCount={raw => setLines(now => setCount(now, id, raw))}
                  onRestore={before => setLines(now => now.map(l => (l.item.id === id ? before : l)))}
                  onRemove={() => setLines(now => removeItem(now, id))} />
              );
            })}
          </ul>
        </fieldset>
      )}

      {canSend && reason && (
        <div className="sticky bottom-0 -mx-4 flex flex-wrap items-center gap-3 border-t border-bambu-dark-tertiary bg-bambu-dark-secondary px-4 pt-3 pb-[calc(0.75rem+env(safe-area-inset-bottom))] md:mx-0 md:rounded-xl md:border md:pb-3">
          <label className="flex w-full items-center gap-3 text-sm text-bambu-gray md:w-auto">
            {t('stockAdjustment.reason')}
            <select value={reason.id} disabled={send.isPending} onChange={e => setPickedReason(e.target.value)} className={`${inputCls} min-h-[44px] md:w-auto`}>
              {reasons.map(r => <option key={r.id} value={r.id}>{r.label}</option>)}
            </select>
          </label>
          <span data-testid="stock-target" className="min-w-0 flex-1 text-sm text-bambu-gray">{target}</span>
          <Button onClick={() => void openRecap()} disabled={toSend.length === 0 || blocked || send.isPending}>
            {t('stockAdjustment.review', { n: toSend.length })}
          </Button>
        </div>
      )}

      {recap && (
        <StockRecap lines={toSend} subtitle={[reason?.label, target].filter(Boolean).join(' · ')} reading={reading} sending={send.isPending}
          canSend={toSend.length > 0 && !blocked} error={shownError} onSend={() => { if (!send.isPending) { setError(null); send.mutate(); } }}
          onClose={() => setRecap(false)} />
      )}
    </div>
  );
}
