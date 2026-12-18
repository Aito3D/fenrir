import type { TFunction } from 'i18next';
import { ApiError } from '../../api/client';
import type { OrderHandoverOutcome } from '../../api/client';

/** The order moved under the operator (changed, gone from the board, or being written): its screen is out of date. */
export const isRefused = (e: unknown): boolean => e instanceof ApiError && (e.status === 400 || e.status === 404 || e.status === 409);

const REASON_CODES = ['version', 'below_floor', 'line_invoiced', 'unknown_item', 'service_line', 'nothing_changed', 'package_shipped', 'package_changed',
  'picklist_open', 'unknown_line', 'bad_quantity', 'too_many', 'picklist_shared', 'picklist_packed',
  'nothing_to_pack', 'unknown_package', 'unknown_picklist', 'bad_discount', 'create_failed', 'order_invoiced', 'order_paid', 'payment_open', 'ref_reused',
  'quote_converted', 'quote_not_editable', 'not_declined', 'undo_too_late', 'not_this_quote', 'not_accepted', 'invoice_stale', 'nothing_to_amend'];

/** The refusal code: the server sends it as the plain-string detail, which becomes the message. */
const reasonCode = (e: ApiError): string | null => {
  const code = e.code ?? e.message;
  return REASON_CODES.includes(code) ? code : null;
};

/** Zoho busy, a refusal, or the message Books answered a 502 with. `scope` holds wordings that override
 *  `orders.err` for some reasons (the quote dialog's). */
export const errorReason = (t: TFunction, e: unknown, scope = 'orders.err'): string =>
  e instanceof ApiError && e.status === 503 ? t('orders.busy')
  : e instanceof ApiError && e.status === 400 && reasonCode(e)
    ? t(`${scope}.${reasonCode(e)}`, { defaultValue: t(`orders.err.${reasonCode(e)}`, { defaultValue: t('orders.parcel.stale') }) })
  : isRefused(e) ? t('orders.parcel.stale')
  : e instanceof Error ? e.message : '';

/** The words of a step an answered hand-over or invoice call failed on (`outcome.failed_step` is set). */
export const failedStepText = (t: TFunction, o: OrderHandoverOutcome): string => {
  const reason = o.error ?? '';
  return o.failed_step === 'credit' && o.error === 'credit_off_board' ? t('orders.handover.creditOffBoard')
    : o.failed_step === 'invoice' && o.error === 'prefill_refused' ? t('orders.handover.prefillRefused')
    : o.failed_step === 'invoice' || o.failed_step === 'sent' ? t('orders.handover.invoiceFailed', { reason })
    : t('orders.handover.failed', { reason });
};
