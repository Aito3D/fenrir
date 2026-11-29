import { ACTION_CELL, type ActionVariant } from './quoteActionGroup';
import { DOC_ICON_BUTTON_CLS, LINK_ICON_CLS } from './linkActionHelpers';
import { Loader2, Printer } from 'lucide-react';
import { usePrintBlob } from './usePrintBlob';

/** Fetch a PDF and put it in front of the printer.
 *
 *  Extracted from QuotePrintButton when the Invoice card needed the same
 *  behaviour; the printing itself now lives in `usePrintBlob`, shared again
 *  with the shipping label. What is left here is the PDF-shaped button: the
 *  endpoint, the label, and the filename the fallback download gets.
 *
 *  Renders icon-only, as one cell of the Quote/Invoice action group — see
 *  `quoteActionGroup.ts` for why that row carries no visible labels. `label`
 *  is still required: it supplies aria-label and the tooltip.
 */
export function PdfPrintButton({
  fetchPdf,
  label,
  /** Toast shown when the fetch fails. Passed in rather than hardcoded: the
   *  existing string names the quote specifically, and telling someone their
   *  QUOTE could not be fetched when they clicked Print on an invoice sends
   *  them to look at the wrong document. */
  failureMessage,
  filename,
  variant = 'cell',
}: {
  fetchPdf: () => Promise<Blob>;
  label: string;
  /** The fallback download's name without `.pdf` (the document number). */
  filename: string;
  failureMessage: string;
  variant?: ActionVariant;
}) {
  // A blob URL is not "download.pdf" on its own — the browser has no path to
  // read a name from — so the fallback anchor needs one supplied. The
  // document number, cleaned like PdfDownloadButton's: not the translated
  // label, which strips to nothing in ja/zh.
  const downloadFilename = `${filename.trim().replace(/[\\/:*?"<>|\s]+/g, '-').replace(/^-+|-+$/g, '') || 'document'}.pdf`;

  const { print, busy } = usePrintBlob({ failureMessage, downloadFilename });

  const icon = variant === 'icon' ? LINK_ICON_CLS : 'w-3.5 h-3.5';
  return (
    <button
      type="button"
      onClick={() => print(fetchPdf)}
      disabled={busy}
      aria-label={label}
      title={label}
      className={variant === 'icon' ? DOC_ICON_BUTTON_CLS : ACTION_CELL}
    >
      {busy ? <Loader2 className={`${icon} animate-spin`} /> : <Printer className={icon} />}
    </button>
  );
}
