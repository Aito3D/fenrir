import type { AitoProject } from '../../api/client';
import { canCreateInvoice } from './canCreateInvoice';
import { canMarkDone } from './canMarkDone';
import { offersQuoteAction } from './quoteOffers';
import { needsClientContact } from '../../utils/aitoBoard';

/** Whether the expanded card's footer renders any action, decided by the
 *  same predicates its three actions use to render themselves away:
 *  CreateInvoiceButton (canCreateInvoice) and QuoteStatusActions (the quote
 *  status offers), and ProjectDoneAction (canMarkDone) — all three behind
 *  AITO_UPDATE (the Done move is a column PATCH). */
export function footerHasAction(project: AitoProject, canUpdate: boolean): boolean {
  // Every other footer action answers 404 on a trashed card: Restore is the one it has.
  if (project.status === 'deleted') return canUpdate;
  if (!canUpdate) return false;
  return (
    canMarkDone(project) ||
    canCreateInvoice(project) ||
    offersQuoteAction(project.quote_status) ||
    (needsClientContact(project) && project.move_lock === null)
  );
}

/** The quiet caption an empty footer shows instead, most specific first:
 *  trashed, invoiced, done, read-only, then "nothing to do here". */
export function footerCaptionKey(project: AitoProject, canUpdate: boolean): string {
  if (project.status === 'deleted') return 'aito.hintTrashed';
  if (project.quote_invoiced) return 'aito.hintInvoiced';
  if (project.column === 'done') return 'aito.footerDone';
  if (!canUpdate) return 'aito.footerReadOnly';
  return 'aito.footerNoAction';
}
