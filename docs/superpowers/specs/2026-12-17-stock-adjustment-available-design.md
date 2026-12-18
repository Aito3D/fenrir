# Stock adjustment: show what is free, not only what is on hand

## Why

The page shows Zoho's stock on hand ("5 in stock"). Units set aside for confirmed orders are still on hand, so the
figure overstates what can be taken, for instance for a "Mise en Production" of a printer. The operator wants to see
what is really free.

## Goal

Wherever the page shows a product's stock, show the available quantity first, with the stock on hand beside it:
"3 available · 5 in stock". Available is Books' `available_for_sale` (on hand minus what confirmed orders committed),
shown as 0 when negative. It already reaches the page: `item_hit()` puts it in `available` on both the search and the
live read, and `OrderItemHit.available` exists in `client.ts`.

## Non-goals

- The count does not change: the operator counts everything physically there, set-aside units included, and the
  difference is computed against the stock on hand.
- Nothing sent to Zoho changes: `expected_stock`, the `stock_changed` and `below_zero` checks stay on stock on hand.
- No backend change, no MCP change (the `Aito3D/MCP` stock tools keep showing stock on hand).

## Anti-goal

A wrong difference written to Zoho. This is why available is display only.

## Approaches

1. **Zoho's available figure, display only (picked).** Smallest change, no effect on what is written.
2. Zoho's available figure everywhere, count included. Rejected: a confirmed order whose goods are still on the shelf
   would produce a false count difference, sent to Zoho.
3. On hand minus only what a picklist or a parcel holds. Rejected: does not remove orders confirmed but not yet
   prepared, depends on every set-aside going through a picklist, more code.

## Design

Frontend only.

- **Search results** (`OrderItemSearch` with `stockOnly`): "3 available · 5 in stock". Green when available > 0,
  as today for stock. When `available` is missing (Books did not send it), fall back to today's "5 in stock".
- **List row** (`StockLineRow`): the Stock column shows the stock on hand as today, with the available quantity under
  it when it differs ("3 available"). Same on the phone line.
- **Warning** (builder's call, not requested): a movement that takes more than the available quantity, but not more
  than the stock, shows "Takes from a confirmed order" on the row in amber. It does not block sending. The existing
  "More than the stock" stays blocking.
- **i18n**: the available label reuses `orders.edit.availableN`; one new key, `stockAdjustment.takesReserved`, in all
  16 locales.
- **Tests**: one Vitest case for the row (available shown when it differs, warning does not block), one for the search
  label and its fallback.

## Left to the builder

Exact layout of the two figures in the row, and wording of the translations.
