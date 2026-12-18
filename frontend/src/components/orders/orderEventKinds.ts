import type { OrderEvent } from '../../api/client';
import { formatMoney } from '../../utils/pricing';

// Explicit maps rather than template-literal keys: the i18n gate scans for literal keys.
const LABEL_KEY: Record<string, string> = {
  'order.received': 'orders.history.orderReceived',
  'order.created': 'orders.history.orderCreated',
  'order.ready': 'orders.history.orderReady',
  'order.packed': 'orders.history.orderPacked',
  'picklist.created': 'orders.history.picklistCreated',
  'picklist.cancelled': 'orders.history.picklistCancelled',
  'package.created': 'orders.history.packageCreated',
  'package.edited': 'orders.history.packageEdited',
  'handover.delivered': 'orders.history.handoverDelivered',
  'handover.shipped': 'orders.history.handoverShipped',
  'invoice.created': 'orders.history.invoiceCreated',
  'invoice.emailed': 'orders.history.invoiceEmailed',
  'invoice.amended': 'orders.history.invoiceAmended',
  'invoice.amend_failed': 'orders.history.invoiceAmendFailed',
  'payment.received': 'orders.history.paymentReceived',
  'order.edited': 'orders.history.orderEdited',
  'order.cancelled': 'orders.history.orderCancelled',
  'order.cancel_failed': 'orders.history.orderCancelFailed',
  'order.void_failed': 'orders.history.orderVoidFailed',
  'order.finished': 'orders.history.orderFinished',
  'note.added': 'orders.history.noteAdded',
  'sms.sent': 'orders.history.smsSent',
  'payment_link.sent': 'orders.history.paymentLinkSent',
  'payment_link.cancelled': 'orders.history.paymentLinkCancelled',
  'payment_link.updated': 'orders.history.paymentLinkUpdated',
  'terminal.started': 'orders.history.terminalStarted',
  'prep.printed': 'orders.history.prepPrinted',
  'tracking.viewed': 'orders.history.trackingViewed',
  'zoho.edited': 'orders.history.zohoEdited',
  'document.emailed': 'orders.history.documentEmailed',
  'credit.applied': 'orders.history.creditApplied',
  'contact.edited': 'orders.history.contactEdited',
  'quote.created': 'orders.history.quoteCreated',
  'quote.accepted': 'orders.history.quoteAccepted',
  'quote.declined': 'orders.history.quoteDeclined',
  'quote.edited': 'orders.history.quoteEdited',
  'quote.reopened': 'orders.history.quoteReopened',
  'quote.emailed': 'orders.history.quoteEmailed',
  'quote.accept_undone': 'orders.history.quoteAcceptUndone',
};

/** The row subtitle's noun phrase per kind ("SMS de retrait"). */
export const SHORT_LABEL_KEY: Record<string, string> = {
  'order.received': 'orders.history.short.received',
  'order.created': 'orders.history.short.created',
  'order.ready': 'orders.history.short.ready',
  'order.packed': 'orders.history.short.packed',
  'picklist.created': 'orders.history.short.picklist',
  'picklist.cancelled': 'orders.history.short.picklistCancelled',
  'package.created': 'orders.history.short.package',
  'package.edited': 'orders.history.short.packageEdited',
  'handover.delivered': 'orders.history.short.delivered',
  'handover.shipped': 'orders.history.short.shipped',
  'invoice.created': 'orders.history.short.invoice',
  'invoice.emailed': 'orders.history.short.invoiceEmailed',
  'invoice.amended': 'orders.history.short.invoiceAmended',
  'invoice.amend_failed': 'orders.history.short.invoiceAmendFailed',
  'payment.received': 'orders.history.short.payment',
  'order.edited': 'orders.history.short.edited',
  'order.cancelled': 'orders.history.short.cancelled',
  'order.cancel_failed': 'orders.history.short.cancelFailed',
  'order.void_failed': 'orders.history.short.voidFailed',
  'order.finished': 'orders.history.short.finished',
  'note.added': 'orders.history.short.note',
  'sms.sent': 'orders.history.short.sms',
  'payment_link.sent': 'orders.history.short.paymentLink',
  'payment_link.cancelled': 'orders.history.short.paymentLinkCancelled',
  'payment_link.updated': 'orders.history.short.paymentLinkUpdated',
  'terminal.started': 'orders.history.short.terminal',
  'prep.printed': 'orders.history.short.prepPrinted',
  'tracking.viewed': 'orders.history.short.trackingViewed',
  'zoho.edited': 'orders.history.short.zohoEdited',
  'document.emailed': 'orders.history.short.documentEmailed',
  'credit.applied': 'orders.history.short.creditApplied',
  'contact.edited': 'orders.history.short.contactEdited',
};

const text = (value: unknown) => (typeof value === 'string' && value ? value : '—');

const list = (value: unknown) => (Array.isArray(value) && value.length ? value.join(', ') : '—');

/** An order event's sentence: its i18n key and values; null for a kind this build does not know. */
export function orderEventLabel(
  event: Pick<OrderEvent, 'kind' | 'detail'>,
  currency: string,
): { key: string; params?: Record<string, unknown> } | null {
  const d = event.detail ?? {};
  switch (event.kind) {
    case 'order.received':
      if (d.source === 'shopify') return { key: 'orders.history.orderReceivedShopify', params: { reference: text(d.reference) } };
      if (d.source === 'quote') return { key: 'orders.history.orderReceivedQuote', params: { reference: text(d.reference) } };
      return { key: 'orders.history.orderReceived' };
    case 'package.edited':
      if (d.deleted) return { key: 'orders.history.packageDeleted', params: { package: text(d.package) } };
      return { key: 'orders.history.packageEdited', params: { package: text(d.package) } };
    case 'package.created':
    case 'handover.delivered':
    case 'handover.shipped':
      return { key: LABEL_KEY[event.kind], params: { package: text(d.package) } };
    case 'picklist.created':
    case 'picklist.cancelled':
      return { key: LABEL_KEY[event.kind], params: { picklist: text(d.picklist) } };
    case 'order.cancel_failed':
      return { key: LABEL_KEY[event.kind], params: { packages: list(d.packages), picklists: list(d.picklists) } };
    case 'order.void_failed':
      return { key: LABEL_KEY[event.kind], params: { order: text(d.order) } };
    case 'invoice.created':
    case 'invoice.emailed':
      return { key: LABEL_KEY[event.kind], params: { invoice: text(d.invoice) } };
    case 'invoice.amended':
    case 'invoice.amend_failed':
      return { key: LABEL_KEY[event.kind], params: { invoice: text(d.invoice_number) } };
    case 'document.emailed':
      return { key: LABEL_KEY[event.kind], params: { document: text(d.document) } };
    case 'credit.applied':
      return {
        key: LABEL_KEY[event.kind],
        params: { invoice: text(d.invoice), amount: typeof d.amount === 'number' ? formatMoney(d.amount, currency) : '—' },
      };
    case 'payment.received':
      return {
        key: LABEL_KEY[event.kind],
        params: { amount: typeof d.amount === 'number' ? formatMoney(d.amount, currency) : '—' },
      };
  }
  const key = LABEL_KEY[event.kind];
  return key ? { key } : null;
}

type Translate = (key: string, options?: Record<string, unknown>) => string;

/** The line under an order event's sentence ("8 unités · 192,00 € · retrait en boutique"); null when nothing adds to it.
 *  A phone or e-mail address is shown, never an SMS body (none is stored). */
export function orderEventDetail(event: Pick<OrderEvent, 'kind' | 'detail'>, currency: string, t: Translate): string | null {
  const d = event.detail ?? {};
  const num = (v: unknown) => (typeof v === 'number' ? v : null);
  const money = (v: unknown) => (typeof v === 'number' ? formatMoney(v, currency) : null);
  const units = num(d.units) === null ? null : t('orders.units', { count: d.units });
  const str = (v: unknown) => (typeof v === 'string' && v ? v : null);
  const join = (parts: (string | null)[]) => parts.filter(Boolean).join(' · ') || null;
  switch (event.kind) {
    case 'order.received':
      return join([units, money(d.total), d.pickup ? t('orders.history.sub.pickup') : null]);
    case 'picklist.created':
      return units;
    case 'package.created':
      return join([units, str(d.picklist) && t('orders.history.sub.fromPicklist', { picklist: d.picklist })]);
    case 'invoice.created':
      return join([money(d.total), num(d.credit_applied) ? t('orders.history.sub.credit', { amount: money(d.credit_applied) }) : null]);
    case 'payment.received':
      return money(d.paid) && money(d.total) ? t('orders.history.sub.paidOf', { paid: money(d.paid), total: money(d.total) }) : null;
    case 'order.edited':
      return money(d.total_from) && money(d.total_to)
        ? t('orders.history.sub.total', { from: money(d.total_from), to: money(d.total_to) })
        : null;
    case 'sms.sent':
    case 'invoice.emailed':
    case 'document.emailed':
      return str(d.to);
    case 'prep.printed':
      return str(d.picklist);
    case 'terminal.started':
    case 'payment_link.sent':
    case 'payment_link.cancelled':
    case 'payment_link.updated':
      return join([money(d.amount), str(d.document)]);
  }
  return null;
}
