# Add products to an order after its parcel is packed — design

Date: 2026-12-17. Status: draft, awaiting the user's approval.

## Intent

A customer comes to collect an order whose parcel is already packed (typically a printer) and, at the counter,
decides to add products (typically filament). Today the operator cannot add them on `/orders`: the "Modifier"
button only shows while the order has lines to prepare, and an order whose every line is packed has none. The
operator must be able to add the products straight into the same order, pack them in a second parcel, and the
quote, the order and, when there is one, the invoice must all follow, so the customer pays the difference before
leaving.

The user's rule: **the invoice must always match what the order holds.**

## Goals

- An order still on the board (parcel packed, not handed over) can be edited even when nothing is left to prepare.
- Added products land in "À préparer"; the operator packs a second parcel with the existing flow.
- The quote follows the order (already the case: `_mirror_on_quote`).
- When the order was **fully invoiced** before the edit, the added units are appended to its invoice at save time.
- "Reste à payer" shows the difference at once; payment uses the existing means (link, terminal, credit).

## Non-goals

- Reopening a finished order (all parcels handed over, off the board). The user confirmed the case is always
  "before the handover, after the printer's parcel is packed".
- A complementary invoice or credit note flow.
- Re-emailing the amended invoice automatically (the existing "email invoice" action stays available).

## Anti-goals

- The filament billed twice (once on the amended invoice, again when its parcel is handed over).
- An order saved with new lines while the operator believes the invoice followed when it did not.

## Constraints

- **French invoicing rules:** an issued (sent or paid) invoice should not be modified; the legal path is a
  complementary invoice or a credit note. **The user chose to amend the existing invoice anyway, "for now".**
  Keep the amend step in one place so it can be swapped for a complementary invoice later.
- Fenrir never updates a Zoho invoice today (`zoho_service` has create/get/email only): a new
  `update_invoice` call is needed.
- The added invoice lines must carry `salesorder_item_id`, so Books counts them in the order's
  `quantity_invoiced`; otherwise `units_to_invoice` sees them as unbilled and the handover of the filament parcel
  invoices them again. **Whether Books accepts new SO-linked lines on an existing invoice (draft, sent, paid) is
  unverified: probe it on Books before building step 3.** If it refuses, stop and come back to the user.
- Existing refusals stay: open picklist, payment in flight on the terminal, stale `version`, price change on an
  invoiced line, quantities below the floor (packed / picked / invoiced).
- Zoho credentials hit real accounts: tests stub Zoho; the probe is a deliberate, user-approved live call.

## Approaches

- **A. Amend the invoice when the edit is saved** — picked by the user. The invoice follows the order at every
  moment; the customer pays the difference at the counter right away.
- B. Amend at the handover of the new parcel. Fits the per-parcel invoicing, but the invoice is stale between
  the edit and the handover, against the user's rule.
- C. Void the invoice and issue a whole new one. Payments and applied credit would need re-applying: risky.

## Design

1. **Edit always reachable (frontend).** `OrderLinesPanel` shows the edit button and the edit rows even when the
   order has no "todo" group (today `edit` is dropped when `!hasTodo`). Packed lines show their quantity with
   the packed count as floor.
2. **Adding more of an item already on the order (my call: one line per item).** A packed-but-not-shipped
   line is already "ready", so live and editable upward with its packed count as floor (`_allocate`,
   `startEdit`): no backend change for raising it. What changes: picking an item that is already on the order in
   the item search raises that line's quantity instead of adding a second line (today refused `unknown_item`;
   a second line would also make the quote mirror "skipped" and break step 3). The extra units show as
   "to prepare".
3. **Invoice follows (backend).** After the order save in `edit_lines`, when the order was fully invoiced before
   the edit (every non-service line: `quantity_invoiced == quantity`) and has exactly one invoice
   (several: the latest by date), the added units are appended to that invoice: new lines for new items, a
   raised quantity on the line of a raised item, each with its `salesorder_item_id`. Like the quote mirror, the
   order is already saved, so this step never raises: the answer carries `_invoice: "updated" | "failed"`, the
   activity log records it (`order.invoice_amend` with the units), and a "failed" shows a "Facture pas à jour"
   warning with a "Réessayer" button. **Retry (my call):** its own action, offered only while the latest amend
   event for the order is "failed"; it appends the order's uninvoiced units of the lines that edit touched to the
   latest invoice (not "saving the same lines again", which cannot see the failed state once the order is
   partly invoiced).
   **Handover while the invoice is not up to date (my call): refused** (`invoice_stale`), with the retry offered
   in place; otherwise the handover would bill the added units on a second invoice and a later retry would bill
   them twice. A handover also writes to Books, so when Books is down it could not go through anyway.
   Order not invoiced, or only partly: nothing changes; the handover invoices as today.
4. **Payment.** A paid invoice becomes partially paid in Books; the payment block's "Reste à payer" shows the
   difference from the refreshed order. Nothing new to build if the block reads the invoice balance; check it.
5. **Handover of the second parcel.** No second invoice, because the units are already invoiced
   (`units_to_invoice` returns nothing for them). Covered by a test.

## Left to the builder

- Where the edit button sits when there is no "todo" group (packed band header is the obvious place).
- i18n wording for the warning and toasts, in all 16 locales.
- How a draft invoice counts in `quantity_invoiced` (to settle in the live probe): if Books does not count
  drafts, a draft invoice covering the whole order is treated as "fully invoiced" too.
- Tests: edit on an all-packed order; raise a packed line; invoice amended with SO-linked lines (stubbed Zoho);
  failed amend leaves the order saved and reports "failed"; retry amends; handover refused while stale; handover after amend creates no invoice.

## As built — live Books probe (2026-12-18)

Run on Books with a throwaway contact; every record deleted afterwards.

- `PUT /invoices/{id}` with the existing lines (their `line_item_id`) plus a new line carrying `salesorder_item_id`
  is accepted, and Books sets that SO line's `quantity_invoiced` at once. No double billing at handover.
- A **sent** (or paid) invoice is refused without a reason: "Saisissez les raisons de mise à jour d'une facture
  envoyée". Sending a top-level `"reason"` in the body makes it go through. Drafts need no reason.
- A **paid** invoice amended becomes `partially_paid`, balance = the added amount.
- A **draft** invoice counts in the SO's `quantity_invoiced` (so "fully invoiced" needs no special case).
- Side effect of the probe: invoice numbers FA-26-4919, 4920, 4921 were consumed and deleted (gap in the sequence).
