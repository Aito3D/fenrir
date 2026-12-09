import { useTranslation } from 'react-i18next';
import { Empty, Panel, Tile } from '../aito/stats/primitives';
import { Skeleton } from '../Skeleton';
import { bucketLabel } from './lib/buckets';
import { formatFcp } from './lib/format';
import type { ResultResponse } from './lib/types';
import { useRevenueResource } from './useRevenueResource';

const NOTE = 'text-[11px] text-bambu-gray';
const dayMonth = (day: string) => `${day.slice(8, 10)}/${day.slice(5, 7)}`;
const DASH = '—';
const signed = (n: number) => `${n > 0 ? '+' : ''}${formatFcp(n)}`;

/** The stock at cost over its readings, placed by date: month ends first, then every day. Two points at least. */
function StockTrend({ points, label }: { points: Array<{ day: string; cost: number }>; label: string }) {
  const costs = points.map((p) => p.cost);
  const min = Math.min(...costs);
  const span = Math.max(...costs) - min || 1;
  const t0 = Date.parse(points[0].day);
  const days = Date.parse(points[points.length - 1].day) - t0 || 1;
  const path = points.map((p) => `${((Date.parse(p.day) - t0) / days) * 100},${28 - ((p.cost - min) / span) * 26}`).join(' ');
  return (
    <svg role="img" aria-label={label} viewBox="0 0 100 30" preserveAspectRatio="none" className="h-8 w-full text-bambu-green">
      <polyline points={path} fill="none" stroke="currentColor" strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
    </svg>
  );
}

/** « Do I make money? »: revenue minus every cost per month, and the sales the month needs to cover its charges. */
export function RevenueResult({ version }: { version: unknown }) {
  const { t } = useTranslation();
  const { data, error } = useRevenueResource<ResultResponse>('/api/v1/revenue/result', version);
  const month = data?.months[data.months.length - 1];
  const be = data?.breakEven ?? null;
  const stock = data?.stock ?? [];
  const now = stock[stock.length - 1];
  const gap = data?.filamentGap ?? null;
  return (
    <Panel title={t('revenue.result.title')}>
      {error ? <p role="alert" className="text-sm text-status-error">{error}</p> : !data ? <Skeleton className="h-32 w-full" /> : (
        <div className="space-y-2">
          {month && !month.partial && (
            <div className="grid grid-cols-[repeat(auto-fit,minmax(13.5rem,1fr))] gap-2">
              {month.fixedEstimated > 0 ? (
                <>
                  {/* Never one merged figure: what the books say, then what the month will look like once the usual charges are entered. */}
                  <Tile label={t('revenue.result.realResult')} value={formatFcp(month.resultReal)} tone={month.resultReal < 0 ? 'alert' : undefined} />
                  <Tile label={t('revenue.result.projectedResult')} value={formatFcp(month.result)} tone={month.result < 0 ? 'alert' : undefined}
                    hint={t('revenue.result.estimatedNote', { amount: formatFcp(month.fixedEstimated) })} />
                </>
              ) : (
                <Tile label={t('revenue.result.month')} value={formatFcp(month.result)} tone={month.result < 0 ? 'alert' : undefined} />
              )}
              {be && (
                <>
                  <Tile label={t('revenue.result.breakEven')} value={formatFcp(be.amount)} />
                  <Tile label={t('revenue.result.reached')} value={`${Math.round(be.reached * 100)} %`}
                    hint={be.day === null ? t('revenue.result.notThisMonth') : t(be.projected ? 'revenue.result.expectedOn' : 'revenue.result.reachedOn', { day: dayMonth(be.day) })} />
                </>
              )}
            </div>
          )}
          {!be && <Empty>{t('revenue.result.noRate')}</Empty>}
          {data.fixedMonthly === 0 && <p className={NOTE}>{t('revenue.result.noFixed')}</p>}
          {data.costsSince && data.months.some((m) => m.partial) && (
            <p className={NOTE}>{t('revenue.result.partial', { day: `${dayMonth(data.costsSince)}/${data.costsSince.slice(0, 4)}` })}</p>
          )}
          <div className="overflow-x-auto">
            <table aria-label={t('revenue.result.title')} className="w-full min-w-[720px] text-[13px] tabular-nums">
              <thead className="text-xs text-bambu-gray">
                <tr>
                  <th className="px-2 py-1 text-left font-normal">{t('revenue.result.colMonth')}</th>
                  {(['colRevenue', 'colVariable', 'colLabor', 'colFixed', 'colDepreciation', 'colResult', 'colCoverage'] as const).map((k) => (
                    <th key={k} scope="col" className="px-2 py-1 text-right font-normal">{t(`revenue.result.${k}`)}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {[...data.months].reverse().map((m) => (
                  <tr key={m.month} className="border-t border-bambu-dark-tertiary">
                    <td className="px-2 py-1 text-left text-bambu-gray-light">{bucketLabel(m.month, 'month')}</td>
                    <td className="px-2 py-1 text-right text-white">{formatFcp(m.ht)}</td>
                    <td className="px-2 py-1 text-right text-bambu-gray-light">{m.partial ? DASH : formatFcp(m.variable)}</td>
                    <td className="px-2 py-1 text-right text-bambu-gray-light">{m.partial ? DASH : formatFcp(m.labor)}</td>
                    <td className="px-2 py-1 text-right text-bambu-gray-light">
                      {formatFcp(m.fixed)}
                      {m.fixedEstimated > 0 && <span className="ml-1 text-amber-700 dark:text-amber-400">≈ +{formatFcp(m.fixedEstimated)}</span>}
                    </td>
                    <td className="px-2 py-1 text-right text-bambu-gray-light">{m.partial ? DASH : formatFcp(m.depreciation)}</td>
                    <td className={`px-2 py-1 text-right font-medium ${!m.partial && m.result < 0 ? 'text-status-error' : 'text-white'}`}>{m.partial ? DASH : formatFcp(m.result)}</td>
                    <td className={`px-2 py-1 text-right ${m.coverage !== null && m.coverage < 0.8 && !m.partial ? 'text-amber-700 dark:text-amber-400' : 'text-bambu-gray'}`}>
                      {m.partial || m.coverage === null ? DASH : `${Math.round(m.coverage * 100)} %`}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {/* Buying stock turns cash into goods, it is not a loss: the result above never counts a purchase, this shows where the money sits. */}
          {now ? (
            <>
              <div className="grid grid-cols-[repeat(auto-fit,minmax(13.5rem,1fr))] gap-2">
                <Tile label={t('revenue.result.stockCost')} value={formatFcp(now.cost)}
                  hint={stock.length > 1 ? t('revenue.result.stockSince', { delta: signed(now.cost - stock[0].cost), day: `${dayMonth(stock[0].day)}/${stock[0].day.slice(0, 4)}` }) : undefined} />
                <Tile label={t('revenue.result.stockSale')} value={formatFcp(now.sale)}
                  hint={t('revenue.result.stockMargin', { amount: formatFcp(now.sale - now.cost) })} />
              </div>
              {stock.length > 1 && <StockTrend points={stock} label={t('revenue.result.stockTrend')} />}
              {now.noCost > 0 && <p className={NOTE}>{t('revenue.result.stockNoCost', { n: now.noCost })}</p>}
            </>
          ) : <p className={NOTE}>{t('revenue.result.stockEmpty')}</p>}
          {gap && (
            <p className={NOTE}>
              {t('revenue.result.filamentGap', {
                from: bucketLabel(gap.months[0].month, 'month'),
                to: bucketLabel(gap.months[gap.months.length - 1].month, 'month'),
                books: formatFcp(gap.books),
                printed: formatFcp(gap.printed),
                gap: signed(gap.books - gap.printed),
              })}
            </p>
          )}
        </div>
      )}
    </Panel>
  );
}
