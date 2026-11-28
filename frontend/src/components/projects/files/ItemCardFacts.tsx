import { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import type { ProjectFileOut, ProjectRevisionOut } from '../../../api/client';
import { useCalcConfig } from '../../../hooks/useCalcConfig';
import { useUiSettings } from '../../../hooks/useUiSettings';
import { estimateArchiveSalePrice } from '../../../utils/archivePricing';
import { formatMoney } from '../../../utils/pricing';
import { formatFileSize } from '../../../utils/file';
import { formatDuration } from '../../../utils/date';
import { SliceLine } from './SliceLine';
import type { RevisionSliceState } from './useRevisionSlice';
import { printProfileLine } from './filesUi';

interface Props {
  shown: ProjectRevisionOut;
  /** The file with print time and grams: the server slice, or a legacy revision's own sliced file. */
  timed: ProjectFileOut | undefined;
  /** The file the card shows (its size closes the author line). */
  display: ProjectFileOut | undefined;
  slice: { state: RevisionSliceState; percent: number | null; error: string | null };
  /** The slice state changed while on screen (a short entrance for the slice line). */
  changed: boolean;
  onRetry?: () => void;
  onUpload?: () => void;
}

/** The card's facts for the shown revision: print time and grams with the calculator's price and
 *  cost, one meta line (profile, colours, layers, objects), the slice line, and author · date · size. */
export function ItemCardFacts({ shown, timed, display, slice, changed, onRetry, onUpload }: Props) {
  const { t, i18n } = useTranslation();
  const profileLine = printProfileLine(shown.print_profile ?? null);
  // The archive card's rows for the sliced file: calculator costs and price, layers, objects, material.
  const calcConfig = useCalcConfig();
  const { data: uiSettings } = useUiSettings();
  const currencyCode = uiSettings?.currency || 'USD';
  const printerHints = [shown.print_profile?.printer_model as string | undefined, timed?.sliced_for_model];
  // The archive card's calculator estimate, for the headline price and its cost (PrintFacts' maths).
  const estimate = useMemo(
    () =>
      timed && calcConfig
        ? estimateArchiveSalePrice(
            {
              print_time_seconds: timed.print_time_seconds ?? null,
              filament_used_grams: timed.filament_used_grams ?? null,
              filament_type: timed.filament_type ?? null,
              filament_vendor: timed.filament_vendor,
            },
            calcConfig.filaments,
            calcConfig.printers,
            calcConfig.defaults,
            printerHints,
          )
        : null,
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the hints are a fresh array each render; their values are what matter
    [timed, calcConfig, ...printerHints],
  );
  const priceTitle = estimate
    ? [
        t('archives.card.suggestedPriceTooltip', {
          filament: estimate.filamentName,
          printer: estimate.printerName,
          unitCost: formatMoney(estimate.unitCost, currencyCode),
          sizeMargin: estimate.sizeMargin.toFixed(3),
        }),
        ...(estimate.filamentMatched
          ? []
          : [t('archives.card.suggestedPriceNoFilamentMatch', { material: timed?.filament_type || '—', filament: estimate.filamentName })]),
        ...(estimate.floorApplied ? [t('archives.card.suggestedPriceFloor')] : []),
      ].join('\n')
    : undefined;
  const layers = timed?.total_layers && timed.total_layers > 0 ? timed.total_layers : null;
  const objects = timed?.object_count && timed.object_count > 0 ? timed.object_count : null;
  const colours = (timed?.filament_color ?? '').split(',').map((c) => c.trim()).filter(Boolean);
  // One meta line: the print profile (or, without one, what the sliced file says), colours, layers, objects.
  // The printer's family name is the shop's one brand: "H2S", not "Bambu Lab H2S", on the card (the tooltip keeps it).
  const metaFull = profileLine ?? [timed?.sliced_for_model, timed?.layer_height ? `${timed.layer_height} mm` : null, timed?.filament_type].filter(Boolean).join(' · ');
  const metaLead = metaFull.replace(/^Bambu Lab /, '');
  const metaTitle = [metaFull, layers ? t(layers === 1 ? 'archives.card.layer' : 'archives.card.layers', { count: layers }) : null,
    objects ? t(objects === 1 ? 'archives.card.object' : 'archives.card.objects', { count: objects }) : null].filter(Boolean).join(' · ');

  return (
    <div className="animate-fade-in">
      {timed && (
        <div className="mt-1.5 flex items-end gap-4">
          <div className="min-w-0">
            <div className="text-[10px] uppercase tracking-wide text-bambu-gray/70">{t('projectsPdm.files.headPrint')}</div>
            <div className="truncate text-sm font-medium text-white">
              <span>{timed.print_time_seconds ? formatDuration(timed.print_time_seconds) : '—'}</span>
              {timed.filament_used_grams ? (
                <>
                  <span className="font-normal text-bambu-gray/50">{' · '}</span>
                  <span className="font-normal text-bambu-gray">{`${timed.filament_used_grams.toFixed(1)} g`}</span>
                </>
              ) : null}
            </div>
          </div>
          {estimate && (
            <div className="ml-auto shrink-0 text-right">
              <div className="text-[10px] uppercase tracking-wide text-bambu-gray/70">{t('projectsPdm.files.headPrice')}</div>
              <div data-testid="print-facts-price" title={priceTitle} className="text-sm font-semibold text-white">
                {formatMoney(estimate.totalTtc, currencyCode)}
              </div>
              <div data-testid="print-facts-machine-cost" title={t('calculator.machineCost')} className="-mt-0.5 text-[11px]">
                {t('projectsPdm.files.headCost', { amount: formatMoney(estimate.machineCost, currencyCode) })}
              </div>
            </div>
          )}
        </div>
      )}
      {(metaLead || colours.length > 0 || layers || objects) && (
        <div className="mt-1.5 flex min-w-0 items-center gap-1 overflow-hidden whitespace-nowrap" title={metaTitle}>
          {metaLead && <span className="truncate">{metaLead}</span>}
          {colours.length > 0 && (
            <span data-testid="print-facts-material" className="flex shrink-0 items-center gap-0.5">
              {colours.map((color, i) => (
                <span key={`${color}-${i}`} className="h-3 w-3 rounded-full border border-black/20" style={{ backgroundColor: color }} title={color} />
              ))}
            </span>
          )}
          {layers && (
            <>
              <span className="shrink-0 text-bambu-gray/50">·</span>
              <span data-testid="print-facts-layers" className="shrink-0">{t(layers === 1 ? 'archives.card.layer' : 'archives.card.layers', { count: layers })}</span>
            </>
          )}
          {objects && (
            <>
              <span className="shrink-0 text-bambu-gray/50">·</span>
              <span data-testid="print-facts-objects" className="shrink-0">{t(objects === 1 ? 'archives.card.object' : 'archives.card.objects', { count: objects })}</span>
            </>
          )}
        </div>
      )}
      <SliceLine key={`${shown.id}-${slice.state}`} state={slice.state} percent={slice.percent} error={slice.error}
        changed={changed} onRetry={onRetry} onUpload={onUpload} />
      <div className="mt-1.5 flex items-center gap-1 text-[11px]">
        <span className="truncate">
          {[shown.created_by ? t('projectsPdm.files.byAuthor', { name: shown.created_by }) : null,
            new Date(shown.created_at).toLocaleDateString(i18n.language)].filter(Boolean).join(' · ')}
        </span>
        {display && (
          <>
            <span className="shrink-0 text-bambu-gray/50">·</span>
            <span className="shrink-0">{formatFileSize(display.file_size)}</span>
          </>
        )}
      </div>
    </div>
  );
}
