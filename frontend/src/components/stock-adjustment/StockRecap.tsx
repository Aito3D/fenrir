import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2, PackageMinus, TriangleAlert } from 'lucide-react';
import { AitoDialogShell } from '../aito/AitoDialogShell';
import { Button } from '../Button';
import { Sheet } from '../mobile/Sheet';
import { useDismissableDialog } from '../../hooks/useDismissableDialog';
import { useIsMobile } from '../../hooks/useIsMobile';
import { formatQty } from '../orders/orderBoard';
import { TONE } from '../orders/orderStatus';
import { countOf, deltaOf, deltaTone, formatDelta, stockMoved, stockOf, type StockLine } from './stockList';

interface Props {
  lines: StockLine[];
  subtitle: string;
  /** The live stock is being read: nothing can be sent on old figures. */
  reading: boolean;
  sending: boolean;
  canSend: boolean;
  error: string | null;
  onSend: () => void;
  onClose: () => void;
}

/** What is about to be written to Zoho, on the stock just read: a bottom sheet on a phone, a dialog elsewhere. */
export function StockRecap(props: Props) {
  return useIsMobile() ? <RecapSheet {...props} /> : <RecapDialog {...props} />;
}

function RecapSheet(props: Props) {
  const { t } = useTranslation();
  return (
    <Sheet label={t('stockAdjustment.recapTitle')} onClose={props.onClose}>
      {close => (
        <>
          <h2 className="text-base font-semibold text-white">{t('stockAdjustment.recapTitle')}</h2>
          <p className="mb-3 text-sm text-bambu-gray">{props.subtitle}</p>
          <RecapBody {...props} onBack={close} />
        </>
      )}
    </Sheet>
  );
}

function RecapDialog(props: Props) {
  const { t } = useTranslation();
  const { closing, requestClose, dialogRef } = useDismissableDialog(props.onClose, { animationMs: 170, busy: props.sending });
  return (
    <AitoDialogShell label={t('stockAdjustment.recapTitle')} testId="stock-recap" icon={PackageMinus} subtitle={props.subtitle}
      closing={closing} requestClose={requestClose} dialogRef={dialogRef} busy={props.sending} ariaBusy={props.reading} maxWidthCls="max-w-[600px]" capHeight>
      <div className="flex min-h-0 flex-col px-6 pb-5"><RecapBody {...props} onBack={requestClose} /></div>
    </AitoDialogShell>
  );
}

function RecapBody({ lines, reading, sending, canSend, error, onSend, onBack }: Props & { onBack: () => void }): ReactNode {
  const { t } = useTranslation();
  return (
    <>
      <ul className="max-h-[50dvh] divide-y divide-bambu-dark-tertiary overflow-y-auto overscroll-y-contain">
        {lines.map(line => (
          <li key={line.item.id} className="flex items-center gap-3 py-2 text-sm">
            <span className="min-w-0 flex-1 text-white">
              {line.item.name}
              {stockMoved(line) && (
                <span className={`mt-0.5 flex items-center gap-1 text-xs ${TONE.warning.text}`}>
                  <TriangleAlert aria-hidden="true" className="h-3.5 w-3.5 flex-none" />
                  <span>{t('stockAdjustment.moved', { from: formatQty(line.typedAt), to: formatQty(stockOf(line)) })}</span>
                </span>
              )}
            </span>
            <span className="whitespace-nowrap tabular-nums text-bambu-gray-light">{formatQty(stockOf(line))} → {formatQty(countOf(line))}</span>
            <b className={`w-10 text-right tabular-nums ${deltaTone(deltaOf(line))}`}>{formatDelta(deltaOf(line))}</b>
          </li>
        ))}
        {lines.length === 0 && !reading && <li className="py-4 text-sm text-bambu-gray">{t('stockAdjustment.nothing')}</li>}
      </ul>
      {error && <p role="alert" className={`mt-3 rounded-lg px-3 py-2 text-sm ${TONE.danger.soft} ${TONE.danger.text}`}>{error}</p>}
      <div className="mt-4 flex justify-end gap-2">
        <Button variant="secondary" onClick={onBack} disabled={sending}>{t('common.back')}</Button>
        <Button onClick={onSend} disabled={!canSend || reading || sending}>
          {(reading || sending) && <Loader2 aria-hidden="true" className="h-4 w-4 animate-spin" />}
          {t('stockAdjustment.send')}
        </Button>
      </div>
    </>
  );
}
