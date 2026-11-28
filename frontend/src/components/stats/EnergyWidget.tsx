import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Loader2 } from 'lucide-react';
import {
  AreaChart,
  Area,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ResponsiveContainer,
} from 'recharts';
import { api } from '../../api/client';
import { parseLocalDateKey } from '../../utils/date';
import { CHART_TOOLTIP_STYLE } from './chartTheme';

/** Energy consumption over the selected timeframe, from the hourly
 *  smart-plug snapshot history (kWh/day area chart + headline stats). */
export function EnergyWidget({
  dateFrom,
  dateTo,
  currency,
  totalPrints,
  createdById,
}: {
  dateFrom?: string;
  dateTo?: string;
  currency: string;
  totalPrints: number;
  /** The page's user filter. Plug energy is not per user, so kWh per print is hidden with it. */
  createdById?: number;
}) {
  const { t } = useTranslation();

  // Without a range the server answers with the last 30 days, not all time.
  const hasDateRange = !!(dateFrom || dateTo);
  const { data, isLoading, isError } = useQuery({
    queryKey: ['energyHistory', dateFrom, dateTo],
    queryFn: () => api.getEnergyHistory({ dateFrom, dateTo, bucket: 'day' }),
  });

  const chartData = useMemo(
    () =>
      (data?.buckets ?? []).map((b) => ({
        label: parseLocalDateKey(b.period).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }),
        kwh: b.kwh,
      })),
    [data],
  );

  if (isLoading) {
    return (
      <div className="flex justify-center py-4">
        <Loader2 className="w-6 h-6 text-bambu-green animate-spin" />
      </div>
    );
  }

  // A failed request is not "no plugs".
  if (isError) {
    return <p className="text-bambu-gray text-center py-4">{t('common.errorLoading')}</p>;
  }
  if (!data || data.plugs.length === 0) {
    return <p className="text-bambu-gray text-center py-4">{t('stats.energyNoPlugs')}</p>;
  }
  if (data.total_kwh <= 0) {
    return <p className="text-bambu-gray text-center py-4">{t('stats.energyNoData')}</p>;
  }

  const daysWithData = data.buckets.filter((b) => b.kwh > 0).length;
  const stats: { label: string; value: string; warning?: boolean }[] = [
    { label: t('stats.energyTotalLabel'), value: `${data.total_kwh.toFixed(2)} kWh`, warning: data.warming_up },
    { label: t('stats.energyCostLabel'), value: `${currency} ${data.total_cost.toFixed(2)}` },
    {
      label: t('stats.energyAvgPerDay'),
      value: daysWithData > 0 ? `${(data.total_kwh / daysWithData).toFixed(2)} kWh` : '—',
    },
    // kWh and print count must cover the same window and the same users to be divided.
    ...(totalPrints > 0 && hasDateRange && createdById === undefined
      ? [{ label: t('stats.energyAvgPerPrint'), value: `${(data.total_kwh / totalPrints).toFixed(2)} kWh` }]
      : []),
  ];

  return (
    <div className="space-y-4">
      {!hasDateRange && <p className="text-xs text-bambu-gray">{t('stats.last30Days')}</p>}
      <div className="flex flex-wrap gap-x-8 gap-y-2">
        {stats.map((s) => (
          <div key={s.label}>
            <p className="text-xs text-bambu-gray flex items-center gap-1">
              {s.label}
              {s.warning && (
                <AlertTriangle
                  className="w-3 h-3 text-yellow-400"
                  aria-label={t('stats.energyWarmingUpTooltip')}
                />
              )}
            </p>
            <p className="text-lg font-bold text-white">{s.value}</p>
          </div>
        ))}
      </div>

      <ResponsiveContainer width="100%" height={200}>
        <AreaChart data={chartData}>
          <defs>
            <linearGradient id="energyGradient" x1="0" y1="0" x2="0" y2="1">
              <stop offset="5%" stopColor="#eab308" stopOpacity={0.3} />
              <stop offset="95%" stopColor="#eab308" stopOpacity={0} />
            </linearGradient>
          </defs>
          <CartesianGrid strokeDasharray="3 3" stroke="#3d3d3d" />
          <XAxis dataKey="label" stroke="#9ca3af" tick={{ fontSize: 11 }} />
          <YAxis stroke="#9ca3af" tick={{ fontSize: 11 }} unit=" kWh" width={70} />
          <Tooltip
            contentStyle={CHART_TOOLTIP_STYLE}
            labelStyle={{ color: '#fff' }}
            formatter={(v: number | undefined) => [`${Number(v ?? 0).toFixed(3)} kWh`, t('stats.energyUsed')]}
          />
          <Area
            type="monotone"
            dataKey="kwh"
            stroke="#eab308"
            strokeWidth={2}
            fill="url(#energyGradient)"
          />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}
