import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy } from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import { copyTextToClipboard } from '../../utils/clipboard';

/** A contact detail that copies itself.
 *
 *  It used to be a `tel:` / `mailto:` link, which on a desktop workshop machine
 *  is a way to hand the number to whatever application once claimed the
 *  protocol — usually nothing, sometimes something unwanted. What the value is
 *  actually FOR is pasting: into a phone, into a mail client that is already
 *  open, into the shop's own paperwork. So the click copies, and does only
 *  that.
 *
 *  `copyTextToClipboard`, not `navigator.clipboard` directly: Fenrir is
 *  normally reached over plain HTTP on a LAN address, where the async clipboard
 *  API does not exist and the helper's textarea fallback is the only path that
 *  works.
 *
 *  The acknowledgement is a check mark for 1.5s — the same dwell the panel's
 *  description `SaveIndicator` uses, so the two transient confirmations
 *  behave alike. A copy that fails leaves the icon alone rather than raising a
 *  toast, which is what `PrinterInfoModal` does with the same helper: the check
 *  mark IS the claim that it worked, so withholding it is the honest report.
 *
 *  Its own module because both the panel header and `ShippingCard` (the
 *  shipment's recipient phone) render it, and the panel imports ShippingCard —
 *  living in the panel made that a circular import. */
export function CopyableValue({
  value,
  display,
  label,
  icon: Icon,
}: {
  value: string;
  /** What to render (and announce) instead of `value` — e.g. the dotted
   *  `(+689) 87.75.56.69` reading of a phone. The copy still delivers `value`:
   *  the pretty form is for eyes, the canonical form is for pasting. */
  display?: string;
  label: string;
  /** A leading glyph — `Phone` / `Mail` in the header — purely decorative
   *  (the accessible name is still the label+value pair below), so it needs
   *  no `aria-hidden` of its own beyond what lucide's icons already carry. */
  icon?: LucideIcon;
}) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const shown = display ?? value;

  useEffect(() => {
    if (!copied) return;
    const id = setTimeout(() => setCopied(false), 1500);
    return () => clearTimeout(id);
  }, [copied]);

  return (
    <button
      type="button"
      // The value alone is the name a screen reader would read; this says what
      // pressing it does, which is the part that is not obvious.
      aria-label={`${label}: ${shown} — ${t('common.copy')}`}
      title={copied ? t('common.copied') : t('common.copy')}
      onClick={async () => {
        if (await copyTextToClipboard(value)) setCopied(true);
      }}
      className="group inline-flex items-center gap-1.5 max-w-full min-w-0 rounded-md text-bambu-gray-light hover:text-bambu-green transition-colors motion-reduce:transition-none focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-bambu-green/40"
    >
      {Icon && <Icon className="w-3.5 h-3.5 flex-shrink-0" />}
      <span className="truncate">{shown}</span>
      {copied ? (
        <Check className="w-3.5 h-3.5 flex-shrink-0 text-bambu-green animate-tick-in" />
      ) : (
        // Hinted rather than announced: the row is a definition list of facts,
        // and a permanent icon on two of them would read as two buttons in a
        // list of text. It surfaces when the pointer is on the value it
        // belongs to.
        <Copy className="w-3.5 h-3.5 flex-shrink-0 opacity-0 group-hover:opacity-60 group-focus-visible:opacity-60 transition-opacity" />
      )}
    </button>
  );
}
