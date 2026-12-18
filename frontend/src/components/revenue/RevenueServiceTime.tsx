import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { bearerAuthHeaders } from '../../api/client';
import { useToast } from '../../contexts/ToastContext';
import { focusRingCls } from '../formStyles';
import { Toggle } from '../Toggle';
import { RevenueClosablePanel } from './RevenueClosablePanel';
import { failureMessage, readJsonBody } from './lib/dashboard';
import type { ServicesView } from './lib/types';

const INPUT = `w-28 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark px-2.5 py-1.5 text-right text-sm text-white disabled:opacity-60 ${focusRingCls}`;
const num = (raw: string) => (raw.trim() === '' || !Number.isFinite(Number(raw)) ? null : Number(raw));

/** How the Services view turns sales and prints into hours of labour: a time per print, and which items sell by the hour. */
export function RevenueServiceTime({ time, onSaved, onClose, returnFocus }: {
  time: ServicesView['time'];
  onSaved: () => void;
  onClose: () => void;
  returnFocus?: () => void;
}) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const [minutes, setMinutes] = useState<number | null>(time.minutesPerPrint);
  const [items, setItems] = useState(time.items);
  const [busy, setBusy] = useState(false);
  const patch = (itemId: string, change: Partial<(typeof items)[number]>) => setItems((rows) => rows.map((r) => (r.itemId === itemId ? { ...r, ...change } : r)));

  const save = async () => {
    setBusy(true);
    try {
      const res = await fetch('/api/v1/revenue/service-time', {
        method: 'PUT',
        headers: { ...bearerAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({
          minutesPerPrint: minutes ?? 0,
          items: Object.fromEntries(items.map((i) => [i.itemId, { timed: i.timed, hourlyBase: i.hourlyBase || null }])),
        }),
      });
      if (!res.ok) throw new Error(failureMessage(res.status, await readJsonBody(res)));
      showToast(t('revenue.services.time.saved'), 'success');
      onSaved();
    } catch (e) {
      showToast(e instanceof Error ? e.message : String(e), 'error');
    } finally {
      setBusy(false);
    }
  };

  return (
    <RevenueClosablePanel title={t('revenue.services.time.title')} onClose={onClose} returnFocus={returnFocus}>
      <p className="text-[11px] text-bambu-gray">{t('revenue.services.time.hint')}</p>
      <label className="mt-2 flex items-center justify-between gap-3 text-sm text-white">
        {t('revenue.services.time.minutesPerPrint')}
        <input type="number" min={0} max={600} disabled={busy} className={INPUT} value={minutes ?? ''} onChange={(e) => setMinutes(num(e.target.value))} />
      </label>
      <div className="mt-2 divide-y divide-bambu-dark-tertiary text-sm text-white">
        {items.map((i) => (
          <div key={i.itemId} className="flex items-center gap-3 py-2">
            <Toggle aria-label={`${t('revenue.services.time.timed')} · ${i.name}`} disabled={busy} checked={i.timed} onChange={(timed) => patch(i.itemId, { timed })} />
            <span className={`min-w-0 flex-1 truncate ${i.timed ? '' : 'text-bambu-gray'}`}>{i.name}</span>
            <input type="number" min={1} max={1e7} disabled={busy || !i.timed} className={INPUT} aria-label={`${t('revenue.services.time.hourlyBase')} · ${i.name}`}
              value={i.hourlyBase ?? ''} onChange={(e) => patch(i.itemId, { hourlyBase: num(e.target.value) })} />
          </div>
        ))}
      </div>
      <div className="mt-3 flex justify-end">
        <button type="button" disabled={busy} onClick={() => void save()}
          className={`rounded-lg bg-bambu-green px-3 py-1.5 text-sm font-medium text-white disabled:opacity-50 ${focusRingCls}`}>
          {t('revenue.services.time.save')}
        </button>
      </div>
    </RevenueClosablePanel>
  );
}
