# Revenue: the « Services » screen

Date: 2026-12-17. Mockup the user approved:
`.superpowers/brainstorm/6000-1797570137/content/services-balance.html` (gitignored, main checkout).

## Intent

The owner wants one screen on `/revenue` that answers, for the services only: where does the money come from, where
does it go, what weighs most, and which service brings back the most. Today the charges sit in a settings panel
(⋯ → Charges) and the result is one line per month; nothing puts every detailed charge beside every detailed revenue.

## Goals

- Every charge the services bear, detailed down to its source line (person, Zoho account, asset, material).
- Every service revenue, detailed by service and then by customer.
- Both sides on one scale (% of the month's service revenue), so a charge line and a revenue line compare directly.
- A per-service ranking that includes labour, allocated by time spent (user decision, below).

## Non-goals

- Goods. Discounts (account 707001). Per-order or per-customer profitability. Real time tracking.
- New Zoho calls: the screen reads only what the page already caches.
- A history of the settings: today's values apply to every month, as the fixed-account shares already do.

## Anti-goals

- A margin that looks precise and is wrong. Whatever cannot be attached to a service stays on its own visible line;
  nothing is spread silently.

## Approaches considered (labour per service)

- A. Labour stays unallocated. Nothing to type, but modelling and scan show a 100 % margin. Rejected: the ranking lies.
- B. Fixed percentages typed per person and per service. Simple, but it is the owner's guess, not the month's activity.
- **C. Computed from the month's activity. Picked by the user**: « ça reflète avec des % le temps passé sur chaque
  service ». For printing, which has no recorded human time, the user picked « a time per print started » over
  « everything left goes to printing ».

## The screen

A fifth view on `/revenue`, « Services », beside Saisonnalité (`RevenueView` in `RevenuePage.tsx`). Needs
`revenue:view_margin`; hidden without it. It ignores the page's goods/services, brand, segment and product filters.

One month at a time, with a previous/next stepper, the running month by default, never before `COSTS_START`
(2026-07). The month is mirrored in the URL like the other controls. Deltas compare with the month before.

Top to bottom, as in the mockup:

1. **Four figures**: revenue (HT after discount), charges, what is left (and margin %), « pour 100 F facturés, X F
   dépensés » with the largest charge family named.
2. **La balance**: two stacked horizontal bars on one scale (the larger of the two totals). Revenue by service,
   charges by family. The shortfall, or the surplus, is the hatched end of the shorter bar.
3. **Two columns of expandable rows**, each row: label, amount, % of revenue, a bar.
   - « D'où vient l'argent »: one row per service; open, its units sold, customer count, the 5 largest customers and
     « n autres ». Customer names need `revenue:view_customers`; without it only the counts show.
   - « Où part l'argent »: one row per family; open, its lines:
     - Main d'œuvre: one line per person (rate, worked days, cost).
     - Frais fixes: one line per Zoho account with a non-zero services part (code, share, amount). The running
       month's estimate is its own line, marked « ≈ ».
     - Amortissement: one line per selected asset. When no asset is selected the family is « Usure machines » from
       the print log, one line per printer.
     - Filament: one line per material. Énergie: one line per printer.
4. **« Ce qui nous revient le plus »**: a table, one row per service: revenue, direct costs, labour (hours and
   cost), what is left, %. Then « Temps non vendu » and « Frais fixes » as their own rows, then the result. Sorted
   by what is left. Beside it: revenue and charges over the last 6 months (from `COSTS_START`) and the month's 5
   largest service customers.

Below 768 px the columns stack; nothing else changes.

## Rules

- **Which lines**: the page's own services figure, so the totals agree: items in scope (`classify_revenue_item`)
  whose sales account is the services account. *My call.*
- **Service** of a line: `service_nature()` (`scope.py`) of its item, so « Usinage - Vente » and « Usinage -
  Prestation » are one row. A service item with no nature (the Starlink supports, « Prestation "AITO 3D" ») is its
  own row, keyed by item id, named by its item. An open row lists its items when it has more than one, then its
  customers. *My call; the mockup's grouped « Supports Starlink » row was only a sketch.*
- **Credit notes** lower their service's revenue and carry no units, as elsewhere on the page. A service at or
  below zero keeps its row, draws no bar and ranks last.
- **An item's own Zoho cost** (`quantity × unit_cost`, the `items` part of the page's costs) is a direct cost of its
  own service and a sixth family, « Coût d'achat », shown only when it is not zero. As in `series.py`, a line with
  its own cost takes no share of the print costs. *My call: it keeps the result equal to `/result`'s services part.*
- **Direct costs**: filament, energy and wear go to « Impression3D ». **Depreciation follows each asset** (user
  decision 2026-12-17): printers to Impression3D, computers half Impression3D and half Modelisation3D, the 3D
  scanner to Scan3D. Zoho types the scanner « Ordinateur » (« Scan 3D SERMOON »), so the destination is per asset,
  not per type: each asset has one or more services, shared equally. Defaults: type « Machine 3D » → Impression3D;
  a name containing « scan » → Scan3D; any other asset → Impression3D + Modelisation3D. Edited in ⋯ → Charges →
  Amortissement (a « Sert à » multi-select per row), saved in the `revenue_depreciation` row beside the selection
  as `{"services": {"<asset id>": ["<service>", ...]}}`. A service with no sale in the month still shows its
  depreciation, as a row with no revenue.
- **Fixed costs** are the services part of each account (`amount × percent × (1 − goodsShare)`), never allocated to
  a service.
- **Labour by time** (the user's choice):
  - Paid hours and cost of the month come from the labour list, as `labor_by_day` counts them. The hour costs the
    month's cost ÷ the month's paid hours (one blended rate; nobody records who did what). *My call.*
  - A service's hours = the sum over its timed items of `max(units sold, amount ÷ the item's hourly base)`. User,
    2026-12-17: a unit is an hour, more or less; the base is 4 500 F an hour, and sometimes 2 hours are invoiced as
    one unit at 9 000 F. *My call for the formula*: the larger of the two, so a 9 000 F unit counts 2 h and a
    discounted hour still counts 1 h. The setting is per item (Zoho item id): timed or not, and its hourly base,
    which defaults to the item's Zoho rate (4 500 modelling, 3 500 scan); without a base, units alone count.
    Timed by default: the three « Prestation » items of Modelisation3D, Scan3D and Usinage. « Usinage - Vente »
    sells parts and is not timed.
  - Impression3D's hours = closed print-log runs started in the month × « minutes par impression » (default 15,
    editable). Its sold units add nothing.
  - « Temps non vendu » = paid hours − allocated hours, at the same hourly cost.
  - If the allocated hours exceed the paid hours, every service is scaled down to fit, « temps non vendu » is 0 and
    the table says the settings count more hours than were paid.
- **The running month** counts every charge up to now, exactly as `/result` does (labour, fixed costs,
  depreciation), so an account line shows its amount to date, not the full month.
- **Deltas** sit on the four figures and on each revenue and family row. The running month compares with the same
  number of days of the month before (the page's `comparison_range` rule); a closed month with the full month. *My call.*
- A month with no service revenue shows its charges and « — » for every percentage.

## Settings

One `settings` row, `revenue_service_time`: `{"minutesPerPrint": 15, "items": {"<item id>": {"timed": true, "hourlyBase": 4500}}}`. Edited
from a « Temps » button on the ranking table: one number for the print time, one per service item sold in the last 12
months. Saving takes `view_margin` + `manage_targets`, like the other charges.

## Backend

- A pure builder in `backend/app/services/revenue/` taking the month's service lines, the production costs, the
  labour list, the fixed-account view, the selected assets, the run count and the settings; returns the whole
  screen as one document. No route logic in it.
- `GET /api/v1/revenue/services?month=YYYY-MM` (`view_margin`): `{month, revenue, charges, result, services: [...],
  families: [...], ranking: [...], unsold: {hours, cost}, trend: [...], topCustomers: [...], time: {...}}`. Names
  are the builder's to settle. ETag and once-a-minute rebuild as `/result`.
- `PUT /api/v1/revenue/service-time`: saves the settings row. List the body in
  `test_not_null_update_schemas.py` (`NOT_A_ROW_UPDATE`).
- `read_production_costs` gives costs per day and part, not per material or printer: the builder needs those two
  breakdowns from the same runs. Extend what it returns rather than reading the print log twice.

## Frontend

- `components/revenue/RevenueServices.tsx` and whatever small pieces it needs; `useRevenueResource` for the read;
  existing `styles.ts`, `RevenueClosablePanel`, `CalcInput`. Bars are plain divs as in the mockup, no new chart code.
- Colours: one hue family for revenue, one for charges, the app's danger colour for a shortfall. Must read in light
  and dark.
- i18n: every string in all 16 locales.

## Tests

- Unit, on the builder: allocation by units and by prints, an item's own cost, a credit note, the 9 000 F unit and the discounted hour, depreciation per asset (defaults and an equal split), the blended rate, unsold time, the scale-down when
  over-allocated, a service without nature, a month without revenue, wear vs depreciation.
- Route: permissions (`view_margin`, customer names without `view_customers`), month bounds, PUT validation.
- Frontend: the view renders its four blocks from a fixture, rows expand, the view is hidden without the margin right.

## Left to the builder

Response field names, component split, exact colours, the stepper's look, the wording of the over-allocation notice.

## Known limits (to print in `docs/revenue.md`)

- The time rule is an estimate: one blended hourly cost, a flat time per print, hours read from units and amounts.
- Starlink supports are printed products sold on the services account: their print time and filament sit under
  Impression3D, so their own row looks better than it is.
- Shares, selection and time settings have no history.
