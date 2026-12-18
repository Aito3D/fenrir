import { useMemo, type ReactNode } from 'react';
import { ChevronLeft, ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Empty, Panel, Tile } from '../aito/stats/primitives';
import { focusRingCls } from '../formStyles';
import { Skeleton } from '../Skeleton';
import { bucketLabel } from './lib/buckets';
import { formatAmount, formatFcp } from './lib/format';
import type { ServicesFamily, ServicesRow, ServicesView } from './lib/types';
import { useRevenueResource } from './useRevenueResource';

/** The first month print and labour costs exist (the backend's `COSTS_START`). */
export const SERVICES_FIRST_MONTH = '2026-07';
const DASH = '—';
const NOTE = 'text-[11px] text-bambu-gray';
const STEP = `rounded-md border border-bambu-dark-tertiary p-1 text-white disabled:opacity-40 ${focusRingCls}`;
const REVENUE_BG = 'bg-bambu-green';
const CHARGE_BG = 'bg-status-warning';

const shiftMonth = (month: string, delta: number) => {
  const n = Number(month.slice(0, 4)) * 12 + Number(month.slice(5, 7)) - 1 + delta;
  return `${Math.floor(n / 12)}-${String((n % 12) + 1).padStart(2, '0')}`;
};
const pct = (part: number, whole: number) => (whole > 0 ? `${Math.round((part / whole) * 100)} %` : DASH);
/** A bar's width in %, never negative (a credit note can bring a service below zero). */
const width = (part: number, whole: number) => (whole > 0 ? Math.min(100, Math.max(0, (part / whole) * 100)) : 0);
/** Shades of one hue, so a stacked bar's parts stay apart without a second colour. */
const shade = (i: number) => Math.max(0.3, 1 - i * 0.17);
const hours = (h: number) => `${h.toLocaleString('fr-FR', { maximumFractionDigits: 1 })} h`;

function Stack({ parts, total, scale, bg, gap }: { parts: Array<{ key: string; label: string; amount: number }>; total: number; scale: number; bg: string; gap: string | null }) {
  return (
    <div className="flex h-8 overflow-hidden rounded-md bg-bambu-dark">
      {parts.filter((p) => p.amount > 0).map((p, i) => (
        <span key={p.key} data-bar title={`${p.label} · ${formatFcp(p.amount)}`} style={{ width: `${width(p.amount, scale)}%`, opacity: shade(i) }}
          className={`flex items-center overflow-hidden whitespace-nowrap border-r-2 border-bambu-dark-secondary px-2 text-xs font-semibold text-bambu-dark ${bg}`}>
          {p.label}
        </span>
      ))}
      {gap !== null && total < scale && (
        <span data-bar style={{ width: `${width(scale - total, scale)}%` }}
          className="flex items-center overflow-hidden whitespace-nowrap bg-[repeating-linear-gradient(45deg,transparent,transparent_6px,rgb(255_255_255/0.06)_6px,rgb(255_255_255/0.06)_12px)] px-2 text-xs text-bambu-gray-light">
          {gap}
        </span>
      )}
    </div>
  );
}

function Row({ label, amount, revenue, bg, delta, children }: { label: string; amount: number; revenue: number; bg: string; /** Against the period before, e.g. « +12 % ». */ delta?: string; children: ReactNode }) {
  return (
    <details className="border-t border-bambu-dark-tertiary first:border-t-0">
      <summary className={`cursor-pointer list-none py-2 [&::-webkit-details-marker]:hidden ${focusRingCls}`}>
        <span className="grid grid-cols-[1fr_auto_3.5rem] items-baseline gap-2 text-sm text-white">
          <span className="truncate">
            {label}
            {delta ? <span className="ml-2 text-[11px] tabular-nums text-bambu-gray">{delta}</span> : null}
          </span>
          <span className="tabular-nums">{formatFcp(amount)}</span>
          <span className="text-right text-xs tabular-nums text-bambu-gray">{pct(amount, revenue)}</span>
        </span>
        <span className="mt-1 block h-1.5 overflow-hidden rounded-full bg-bambu-dark">
          <span data-bar className={`block h-full rounded-full ${bg}`} style={{ width: `${width(amount, revenue)}%` }} />
        </span>
      </summary>
      <div className="space-y-1 pb-2 pl-3 text-[13px] text-bambu-gray-light">{children}</div>
    </details>
  );
}

function Line({ label, detail, amount, revenue, tag }: { label: string; detail?: string; amount: number; revenue: number; tag?: string }) {
  return (
    <div className="grid grid-cols-[1fr_auto_3.5rem] items-baseline gap-2">
      <span className="min-w-0 truncate">
        {label}
        {detail ? <span className="ml-2 text-[11px] text-bambu-gray">{detail}</span> : null}
        {tag ? <span className="ml-2 rounded border border-bambu-dark-tertiary px-1 text-[10px] text-bambu-gray">{tag}</span> : null}
      </span>
      <span className="tabular-nums">{formatAmount(amount)}</span>
      <span className="text-right text-[11px] tabular-nums text-bambu-gray">{pct(amount, revenue)}</span>
    </div>
  );
}

/** One month of the services: every revenue beside every charge, on one scale, and each service after its labour. */
export function RevenueServices({ month, onMonth, today, version, reloadKey = 0, canManage, onEditTime }: {
  /** yyyy-MM, or null for the running month. */
  month: string | null;
  onMonth: (month: string | null) => void;
  today: string;
  version: unknown;
  /** Bumped when a setting only this view reads was saved: the page's own data does not move then. */
  reloadKey?: number;
  canManage: boolean;
  onEditTime?: (time: ServicesView['time']) => void;
}) {
  const { t } = useTranslation();
  const running = today.slice(0, 7);
  const shown = month ?? running;
  const stamp = useMemo(() => [version, reloadKey], [version, reloadKey]);
  const { data, error } = useRevenueResource<ServicesView>(`/api/v1/revenue/services?month=${shown}`, stamp);
  const step = (delta: number) => {
    const next = shiftMonth(shown, delta);
    onMonth(next === running ? null : next);
  };
  const familyLabel = (f: ServicesFamily) => t(`revenue.services.family.${f.key}`);
  const lineLabel = (f: ServicesFamily, label: string) =>
    label || t(f.key === 'filament' ? 'revenue.services.unknownMaterial' : 'revenue.services.unknownPrinter');
  const change = (now: number, prev: number | null) => (prev ? `${now >= prev ? '+' : '−'}${Math.abs(Math.round(((now - prev) / Math.abs(prev)) * 100))} %` : undefined);
  const vsPrev = (now: number, prev: number | null) => (prev ? t('revenue.services.vsPrev', { pct: change(now, prev) }) : undefined);

  const header = (
    <div className="flex items-center gap-2">
      <button type="button" className={STEP} aria-label={t('revenue.services.prevMonth')} disabled={shown <= SERVICES_FIRST_MONTH} onClick={() => step(-1)}>
        <ChevronLeft className="h-4 w-4" aria-hidden="true" />
      </button>
      <span className="min-w-[9rem] text-center text-sm font-medium text-white">
        {bucketLabel(shown, 'month')}
        {data?.running && data.month === shown ? <span className="ml-2 text-xs text-bambu-gray">{t('revenue.services.toDate')}</span> : null}
      </span>
      <button type="button" className={STEP} aria-label={t('revenue.services.nextMonth')} disabled={shown >= running} onClick={() => step(1)}>
        <ChevronRight className="h-4 w-4" aria-hidden="true" />
      </button>
    </div>
  );
  if (error) return <>{header}<p role="alert" className="text-sm text-status-error">{error}</p></>;
  // The month before stays in the hook while the next one loads: its figures never sit under another month's label.
  if (!data || data.month !== shown) return <>{header}<Skeleton className="h-64 w-full" /></>;

  const { revenue, charges, result } = data;
  const scale = Math.max(revenue, charges);
  const top = data.families[0];
  const ranking = [...data.services].sort((a, b) => b.left - a.left);
  const directOf = (s: ServicesRow) => Object.values(s.direct).reduce((a, b) => a + b, 0);
  const trendMax = Math.max(1, ...data.trend.flatMap((m) => [m.revenue, m.charges]));
  const cell = 'px-2 py-1.5 text-right tabular-nums';

  return (
    <>
      {header}
      <div className="grid grid-cols-[repeat(auto-fit,minmax(13.5rem,1fr))] gap-2">
        <Tile label={t('revenue.services.tileRevenue')} value={formatFcp(revenue)} hint={vsPrev(revenue, data.prevRevenue)} />
        <Tile label={t('revenue.services.tileCharges')} value={formatFcp(charges)} hint={vsPrev(charges, data.prevCharges)} />
        <Tile label={t('revenue.services.left')} value={formatFcp(result)} tone={result < 0 ? 'alert' : undefined}
          hint={[revenue > 0 ? t('revenue.services.margin', { pct: String(Math.round((result / revenue) * 100)).replace('-', '−') }) : null, vsPrev(result, data.prevResult)].filter(Boolean).join(' · ') || undefined} />
        <Tile label={t('revenue.services.per100')} value={data.per100 === null ? DASH : t('revenue.services.per100Value', { amount: Math.round(data.per100) })}
          hint={top && revenue > 0 ? t('revenue.services.per100Hint', { amount: Math.round((top.amount / revenue) * 100), family: familyLabel(top) }) : undefined} />
      </div>

      <Panel title={t('revenue.services.balance')}>
        <p className={NOTE}>{t('revenue.services.balanceHint')}</p>
        <p className="mt-2 text-xs text-bambu-gray">{t('revenue.services.revenueBar')}</p>
        <Stack parts={data.services.map((s) => ({ key: s.key, label: s.name, amount: s.revenue }))} total={revenue} scale={scale} bg={REVENUE_BG}
          gap={t('revenue.services.shortfall', { amount: formatFcp(charges - revenue) })} />
        <p className="mt-2 text-xs text-bambu-gray">{t('revenue.services.chargesBar')}</p>
        <Stack parts={data.families.map((f) => ({ key: f.key, label: familyLabel(f), amount: f.amount }))} total={charges} scale={scale} bg={CHARGE_BG}
          gap={t('revenue.services.surplus', { amount: formatFcp(revenue - charges) })} />
      </Panel>

      <div className="grid items-start gap-3 md:grid-cols-2">
        <Panel title={t('revenue.services.revenue')}>
          <div role="region" aria-label={t('revenue.services.revenue')}>
            <p className={NOTE}>{t('revenue.services.revenueHint')}</p>
            {data.services.filter((s) => s.revenue !== 0).length === 0 && <Empty>{t('revenue.services.empty')}</Empty>}
            {data.services.filter((s) => s.revenue !== 0).map((s) => (
              <Row key={s.key} label={s.name} amount={s.revenue} revenue={revenue} bg={REVENUE_BG} delta={change(s.revenue, s.prevRevenue)}>
                <p className={NOTE}>{t('revenue.services.unitsCustomers', { units: s.units.toLocaleString('fr-FR'), customers: s.customers })}</p>
                {s.items.length > 1 && s.items.map((i) => <Line key={i.itemId} label={i.name} amount={i.revenue} revenue={revenue} />)}
                {s.topCustomers?.map((c) => <Line key={c.name} label={c.name || t('revenue.services.unidentified')} amount={c.revenue} revenue={revenue} />)}
                {s.topCustomers && s.otherCustomers > 0 && <p className={NOTE}>{t('revenue.services.others', { n: s.otherCustomers })}</p>}
              </Row>
            ))}
          </div>
        </Panel>
        <Panel title={t('revenue.services.charges')}>
          <div role="region" aria-label={t('revenue.services.charges')}>
            <p className={NOTE}>{t('revenue.services.chargesHint')}</p>
            {data.families.map((f) => (
              <Row key={f.key} label={familyLabel(f)} amount={f.amount} revenue={revenue} bg={CHARGE_BG} delta={change(f.amount, f.prevAmount)}>
                {f.lines.map((l, i) => (
                  <Line key={`${l.label}-${i}`} label={lineLabel(f, l.label)} detail={l.detail} amount={l.amount} revenue={revenue}
                    tag={l.estimated ? t('revenue.services.estimated') : undefined} />
                ))}
              </Row>
            ))}
          </div>
        </Panel>
      </div>

      <div className="grid items-start gap-3 md:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <Panel title={t('revenue.services.ranking')}
          action={canManage && onEditTime ? (
            <button type="button" onClick={() => onEditTime(data.time)} className={`text-xs text-bambu-green underline-offset-2 hover:underline ${focusRingCls}`}>
              {t('revenue.services.time.open')}
            </button>
          ) : undefined}>
          <p className={NOTE}>{t('revenue.services.rankingHint')}</p>
          {data.overAllocated && <p role="status" className="mt-1 text-xs text-status-warning">{t('revenue.services.overAllocated')}</p>}
          <div className="overflow-x-auto">
            <table aria-label={t('revenue.services.ranking')} className="mt-1 w-full min-w-[560px] text-[13px]">
              <thead className="text-xs text-bambu-gray">
                <tr>
                  <th scope="col" className="px-2 py-1 text-left font-normal">{t('revenue.services.colService')}</th>
                  {(['colRevenue', 'colDirect', 'colHours', 'colLabor', 'colLeft'] as const).map((k) => (
                    <th key={k} scope="col" className="px-2 py-1 text-right font-normal">{t(`revenue.services.${k}`)}</th>
                  ))}
                </tr>
              </thead>
              <tbody className="text-bambu-gray-light">
                {ranking.map((s) => (
                  <tr key={s.key} className="border-t border-bambu-dark-tertiary">
                    <th scope="row" className="px-2 py-1.5 text-left font-normal text-white">{s.name}</th>
                    <td className={cell}>{formatAmount(s.revenue)}</td>
                    <td className={cell}>{directOf(s) ? formatAmount(directOf(s)) : DASH}</td>
                    <td className={cell}>{s.hours ? hours(s.hours) : DASH}</td>
                    <td className={cell}>{s.labor ? formatAmount(s.labor) : DASH}</td>
                    <td className={`${cell} ${s.left < 0 ? 'text-status-error' : 'text-white'}`}>{formatAmount(s.left)}</td>
                  </tr>
                ))}
                <tr className="border-t border-bambu-dark-tertiary">
                  <th scope="row" className="px-2 py-1.5 text-left font-normal">{t('revenue.services.unsold')}</th>
                  <td className={cell} /><td className={cell} />
                  <td className={cell}>{hours(data.unsold.hours)}</td>
                  <td className={cell}>{formatAmount(data.unsold.cost)}</td>
                  <td className={`${cell} ${data.unsold.cost > 0 ? 'text-status-error' : ''}`}>{formatAmount(-data.unsold.cost)}</td>
                </tr>
                <tr className="border-t border-bambu-dark-tertiary">
                  <th scope="row" className="px-2 py-1.5 text-left font-normal">{t('revenue.services.fixedRow')}</th>
                  <td className={cell} /><td className={cell}>{formatAmount(data.fixed)}</td><td className={cell} /><td className={cell} />
                  <td className={`${cell} ${data.fixed > 0 ? 'text-status-error' : ''}`}>{formatAmount(-data.fixed)}</td>
                </tr>
                <tr className="border-t border-bambu-dark-tertiary font-semibold text-white">
                  <th scope="row" className="px-2 py-1.5 text-left">{t('revenue.services.resultRow')}</th>
                  <td className={cell}>{formatAmount(revenue)}</td>
                  <td className={cell} /><td className={cell}>{hours(data.paidHours)}</td><td className={cell} />
                  <td className={`${cell} ${result < 0 ? 'text-status-error' : ''}`}>{formatAmount(result)}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p className={`mt-1 ${NOTE}`}>{t('revenue.services.timeNote', { prints: data.prints, minutes: data.time.minutesPerPrint, rate: formatFcp(data.hourlyCost) })}</p>
        </Panel>
        <Panel title={t('revenue.services.trend')}>
          <div className="flex h-28 items-end gap-3" role="img" aria-label={t('revenue.services.trendHint')}>
            {data.trend.map((m) => (
              <div key={m.month} className="flex min-w-0 flex-1 flex-col items-center gap-1" title={`${formatFcp(m.revenue)} · ${formatFcp(m.charges)}`}>
                <div className="flex h-24 items-end gap-0.5">
                  <span className={`block w-3 rounded-t ${REVENUE_BG}`} style={{ height: `${(Math.max(0, m.revenue) / trendMax) * 100}%` }} />
                  <span className={`block w-3 rounded-t ${CHARGE_BG}`} style={{ height: `${(m.charges / trendMax) * 100}%` }} />
                </div>
                <span className="text-[11px] text-bambu-gray">{m.month.slice(5)}/{m.month.slice(2, 4)}</span>
              </div>
            ))}
          </div>
          <p className={`mt-1 ${NOTE}`}>{t('revenue.services.trendHint')}</p>
          {data.topCustomers && data.topCustomers.length > 0 && (
            <div className="mt-3 space-y-1 text-[13px] text-bambu-gray-light">
              <p className="text-xs uppercase tracking-wide text-bambu-gray">{t('revenue.services.topCustomers')}</p>
              {data.topCustomers.map((c) => <Line key={c.name} label={c.name || t('revenue.services.unidentified')} amount={c.revenue} revenue={revenue} />)}
            </div>
          )}
        </Panel>
      </div>
    </>
  );
}
