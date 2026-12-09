import { useTranslation } from 'react-i18next';
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { AXIS, GRID } from '../aito/stats/palette';
import { HBars, Legend, LegendList, Panel, Split, Tile } from '../aito/stats/primitives';
import { CHART_TOOLTIP_STYLE } from '../stats/chartTheme';
import { Skeleton } from '../Skeleton';
import { compactAxis, formatFcp } from './lib/format';
import type { ResultResponse, StockGroup } from './lib/types';
import { useRevenueResource } from './useRevenueResource';

const COST = '#00ae42';
const SALE = '#3d86e8';
const NOTE = 'text-[11px] text-bambu-gray';
const HEAD = 'mb-1.5 text-xs font-medium text-bambu-gray-light';
const dmy = (day: string) => `${day.slice(8, 10)}/${day.slice(5, 7)}/${day.slice(0, 4)}`;
const signed = (n: number) => `${n > 0 ? '+' : ''}${formatFcp(n)}`;
const ts = (day: string) => Date.parse(`${day}T00:00:00Z`);

/**
 * « Where did the money go? »: buying stock turns cash into goods, it is not a loss. The result never counts a
 * purchase, this shows the stock it became: its value over the year, what it is made of, its largest lines.
 */
export function RevenueStock({ version }: { version: unknown }) {
  const { t, i18n } = useTranslation();
  const { data, error } = useRevenueResource<ResultResponse>('/api/v1/revenue/result', version);
  const stock = data?.stock ?? [];
  const now = stock[stock.length - 1];
  const detail = data?.stockDetail ?? null;
  const month = new Intl.DateTimeFormat(i18n.language, { month: 'short', year: '2-digit', timeZone: 'UTC' });
  const name = (key: string | undefined) => t(key === 'cost' ? 'revenue.result.stockCost' : 'revenue.result.stockSale');
  const bars = (groups: StockGroup[]) => {
    const max = Math.max(...groups.map((g) => g.sale), 1);
    return groups.map((g) => ({
      key: g.name,
      label: g.name || t('revenue.result.stockUnnamed'),
      scale: g.sale / max,
      // The bar is the sale value: what it cost, then the margin on top.
      segments: [{ weight: g.cost, color: COST }, { weight: Math.max(g.sale - g.cost, 0), color: SALE }],
      value: formatFcp(g.cost),
      title: t('revenue.result.stockGroupHint', { items: g.items, units: g.units, sale: formatFcp(g.sale) }),
    }));
  };

  return (
    <Panel
      title={t('revenue.result.stockTitle')}
      action={
        <LegendList>
          <Legend color={COST}>{t('revenue.result.stockCost')}</Legend>
          <Legend color={SALE}>{t('revenue.result.stockSale')}</Legend>
        </LegendList>
      }
    >
      {error ? <p role="alert" className="text-sm text-status-error">{error}</p> : !data ? <Skeleton className="h-32 w-full" /> : !now ? (
        <p className={NOTE}>{t('revenue.result.stockEmpty')}</p>
      ) : (
        <div className="space-y-3">
          <div className="grid grid-cols-[repeat(auto-fit,minmax(13.5rem,1fr))] gap-2">
            <Tile label={t('revenue.result.stockCost')} value={formatFcp(now.cost)}
              hint={stock.length > 1 ? t('revenue.result.stockSince', { delta: signed(now.cost - stock[0].cost), day: dmy(stock[0].day) }) : undefined} />
            <Tile label={t('revenue.result.stockSale')} value={formatFcp(now.sale)}
              hint={t('revenue.result.stockMargin', { amount: formatFcp(now.sale - now.cost) })} />
          </div>
          {stock.length > 1 && (
            <div role="img" aria-label={t('revenue.result.stockTrend')}>
              <ResponsiveContainer width="100%" height={220}>
                <LineChart data={stock.map((s) => ({ ...s, ts: ts(s.day) }))} accessibilityLayer={false} margin={{ top: 8, right: 8, left: -4, bottom: 0 }}>
                  <CartesianGrid vertical={false} stroke={GRID} />
                  {/* A time axis: the points are month ends first, then every day. */}
                  <XAxis dataKey="ts" type="number" scale="time" domain={['dataMin', 'dataMax']} stroke={AXIS} tickLine={false} axisLine={{ stroke: GRID }}
                    tick={{ fontSize: 11 }} tickFormatter={(v: number) => month.format(v)} />
                  <YAxis stroke={AXIS} tickLine={false} axisLine={false} tick={{ fontSize: 11 }} tickFormatter={compactAxis} width={52} />
                  <Tooltip
                    contentStyle={CHART_TOOLTIP_STYLE}
                    animationDuration={120}
                    labelStyle={{ color: '#fff' }}
                    itemStyle={{ color: '#a0a0a0' }}
                    separator=": "
                    labelFormatter={(v) => dmy(new Date(Number(v)).toISOString().slice(0, 10))}
                    formatter={(value: number | undefined, key: string | undefined) => [value == null ? '—' : formatFcp(value), name(key)]}
                  />
                  <Line dataKey="sale" stroke={SALE} strokeWidth={2} dot={{ r: 2 }} isAnimationActive={false} />
                  <Line dataKey="cost" stroke={COST} strokeWidth={3} dot={{ r: 2 }} isAnimationActive={false} />
                </LineChart>
              </ResponsiveContainer>
            </div>
          )}
          {detail && (
            <>
              <p className={NOTE}>{t('revenue.result.stockDetailDay', { day: dmy(detail.day) })}</p>
              <Split>
                <div>
                  <h4 className={HEAD}>{t('revenue.result.stockByBrand')}</h4>
                  <HBars testId="stock-by-brand" rows={bars(detail.byBrand)} />
                </div>
                <div>
                  <h4 className={HEAD}>{t('revenue.result.stockByNature')}</h4>
                  <HBars testId="stock-by-nature" rows={bars(detail.byNature)} />
                </div>
              </Split>
              <div>
                <h4 className={HEAD}>{t('revenue.result.stockTop')}</h4>
                <div className="overflow-x-auto">
                  <table aria-label={t('revenue.result.stockTop')} className="w-full min-w-[560px] text-[13px] tabular-nums">
                    <thead className="text-xs text-bambu-gray">
                      <tr>
                        <th className="w-full px-2 py-1 text-left font-normal">{t('revenue.result.stockColItem')}</th>
                        <th scope="col" className="whitespace-nowrap px-2 py-1 text-right font-normal">{t('revenue.result.stockColUnits')}</th>
                        <th scope="col" className="whitespace-nowrap px-2 py-1 text-right font-normal">{t('revenue.result.stockCost')}</th>
                        <th scope="col" className="whitespace-nowrap px-2 py-1 text-right font-normal">{t('revenue.result.stockSale')}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {detail.top.map((l) => (
                        <tr key={l.name} className="border-t border-bambu-dark-tertiary">
                          <td className="w-full max-w-0 truncate px-2 py-1 text-left text-bambu-gray-light" title={l.name}>{l.name}</td>
                          <td className="whitespace-nowrap px-2 py-1 text-right text-bambu-gray-light">{l.units}</td>
                          <td className="whitespace-nowrap px-2 py-1 text-right text-white">{formatFcp(l.cost)}</td>
                          <td className="whitespace-nowrap px-2 py-1 text-right text-bambu-gray-light">{formatFcp(l.sale)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
              {detail.noCost.length > 0 && (
                <div>
                  <h4 className={HEAD}>{t('revenue.result.stockNoCost', { n: detail.noCost.length })}</h4>
                  <ul className="text-xs text-amber-700 dark:text-amber-400">
                    {detail.noCost.map((l) => <li key={l.name}>{l.name} · {l.units}</li>)}
                  </ul>
                </div>
              )}
            </>
          )}
        </div>
      )}
    </Panel>
  );
}
