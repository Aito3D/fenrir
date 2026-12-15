# Ajustement de stock: design

Date: 2026-12-15. Status: approved by the user 2026-12-15.

## Intent

The shop corrects its Zoho Books stock from Fenrir instead of Loki. Two real situations, in the user's words:

- a reference runs low, so someone counts it and corrects the gap;
- the workshop needs some filament, so it is taken out of stock as « Mise en Production ».

The operator searches products, builds one list mixing brands and product types, notes what was counted or what was taken or added, then validates. Zoho gets a quantity adjustment, as Loki does.

Loki's page reads a whole brand from Zoho on each visit and works one brand at a time. Its history also shows why days must be grouped: of 64 days with a « Mise en Production », 23 have several, up to 9.

## Goals

- A « Ajustement de stock » page in the sidebar, seen and used only by permitted groups.
- 3D printing products only, searched from a local copy. Opening the page or searching never waits for Zoho.
- One adjustment per day and reason: a second validation edits the first.
- Works on phone and computer.

## Non-goals

- Browsing or filtering the whole catalogue (mockup B, not picked).
- Adjustment history, undo, or a draft shared between devices or people.
- Stock value adjustments, several warehouses, creating Zoho reasons.
- Deciding whether an invoiced but unshipped parcel is still on the shelf. Zoho has already deducted it; the user accepted this.

## Must never happen

- A movement sent twice, or lost while the page says it was sent.
- Lines already in today's adjustment dropped or altered, including those made by hand or by Loki.
- A list lost because a send failed.

## Approaches

**Grouping the day** (picked by the user: A)

- **A. Edit today's Zoho adjustment.** Stock is right at once, one document per day and reason. Needs Zoho to accept edits: proven, see below.
- **B. Delete and recreate it.** A failed recreation loses the day's movements.
- **C. Send everything in the evening.** Zoho stock is wrong all day.

**Page layout** (mockups shown; the user answered « parfait », read as the recommended A)

- **A. Search and list.** The page holds only the operator's list. Fast for a few references.
- **B. Shelf.** Every 3D product with brand and type filters. Better for counting a whole shelf, long on a phone.

**Product data** (builder-side call)

- **Reuse the Orders catalogue copy** (`order_board_docs`, kind `catalog`), swept in the background every 30 minutes. No new table, no extra sweep. Picked.
- A separate stock table: a second full sweep (about 22 calls) for the same rows.

## Proven on the live Zoho, 2026-12-15

A test adjustment was created, edited to add a second item, read back and deleted. Both stocks moved by one and came back.

- `POST /inventoryadjustments`, then `PUT /inventoryadjustments/{id}`. Existing lines are sent with their `line_item_id`, new lines without.
- Body: `date`, `reason`, `reason_id`, `adjustment_type: "quantity"`, `location_id`, and `line_items` with `item_id`, `quantity_adjusted`, `location_id`, `adjustment_account_id`. From Loki's notes: the account only lands when set on each line; a wrong id is silently replaced by a default.
- `GET /inventoryadjustments` with `sort_column=date&sort_order=D` lists the newest first.

A second test the same day proved the two remaining points: an existing line changes quantity in place (−1 to −2, same `line_item_id`), and a line left out of the PUT is removed and its stock restored.

## The page

Reference mockup: `.superpowers/brainstorm/36869-1797331483/content/ajustement-stock.html`, version A.

- **Header:** title and the age of the stock copy.
- **Search:** name, SKU or barcode, with the matching, typo tolerance and scanner handling of Orders. A picked product goes to the top of the list at −1. A product already in the list is not offered again.
- **Line:** colour swatch, name, SKU, stock, « Pris / ajouté » with − and +, « Compté », remove. The two fields are linked: filling one computes the other. The outlined one was typed and is the one sent.
- **Footer:** reason, whether the send adds to today's adjustment (with its number of items) or creates one, and the send button.
- **Recap before sending:** live stock is read again, then each product shows « 85 → 83 » and « −2 ». A counted line whose stock moved since it was typed is flagged (« stock passé de 10 à 9 depuis le comptage »), so the operator can recount. It is a warning, not a block.
- **After:** the result, and an empty list.

Whole numbers only. A taken quantity cannot exceed the stock shown; a count cannot be negative. Lines at 0 are not sent. The list survives a reload: it is kept in the browser, per user.

## Stock freshness

- Search reads the local copy only, unlike the Orders search, which asks Books for an unknown barcode. The 3D filter applies before the result limit.
- Opening the page asks in the background for a fresh sweep when the copy is older than 10 minutes, through the existing sweep and its call budget. The sweep limit is fixed at 30 minutes today and only runs inside an Orders sync pass: this request must work with a shorter limit, and when Orders sync is off. It can take a few minutes when the budget is short.
- Products in the list are re-read from Zoho when the page opens and when they are added (one call for up to a batch of items), and the lines update in place.
- After a send, the copy of the sent items is corrected at once.
- When Zoho is busy or unreachable, the page keeps working on the copy and says how old it is.

## Which products

The /revenue rule (`classify_revenue_item`): its 3D natures, its 3D brands, and the include/exclude decisions made there. Services and items without tracked stock are left out. The copy stores neither the brand, the tracked-stock flag nor a serial-tracking flag today: they must be added. Serial-tracked items cannot be adjusted by quantity alone: they are refused with a clear message.

## Sending

One send at a time for the whole server. For each line the browser sends the item and either a movement or a count, never a computed difference.

1. Re-read the live stock of every item. If it differs from the recap just confirmed, send nothing and show the new recap.
2. A movement stays as typed. A count becomes `count − live stock`; a difference of 0 is skipped.
3. If a movement would take the live stock below 0, nothing is sent and the lines concerned are shown.
4. Look in Zoho for today's adjustment (Tahiti date) with the same reason, quantity type and location, whoever made it. If there are several, take the most recent. Read its full lines right before writing, with nothing in between.
5. Found: send back all its lines and its other fields unchanged, with the new quantities added. An item already there is summed: −1 then −1 gives −2. Not found: create one.
6. Read the answer and check that every expected line is there.

No unit cost is sent, as in Loki: Zoho values an increase by its own rule.

Special cases:

- **Sum of 0** (−2 then +2): the line is removed. If it was the only line, today's adjustment is left alone and a separate one carries the new movement, so a document is never emptied.
- **More than 100 lines** (Loki's limit): the send goes to a new adjustment.
- **Zoho refuses the edit** (locked or under approval, for example): show Zoho's message and keep the list. Do not create a second adjustment silently.
- **No clear answer** (timeout, server error): read today's adjustment again. If the expected lines are there, it is a success. If they are clearly not, it is a failure and the list is kept. If neither can be established, say so, keep the list and tell the operator to check Zoho before sending again. Never retry the write automatically.

## Reasons

One per list, « Mise en Production » by default. The table is fixed in the code, like Loki's; the accounts are those of each reason's latest use in Zoho on 2026-12-15. Labels are Zoho data and are not translated.

| Reason | reason_id | Account |
|---|---|---|
| Mise en Production | 66407000008724542 | 66407000000072209, Achats stockés - Fournitures consommables |
| Réévaluation du stock | 66407000000030131 | 66407000000000509, Coût des marchandises vendues |
| Erreur de comptage STOCK | 66407000001701278 | 66407000000043003, Achat de Machandise (Importation) |
| Immobilisation (Actif fixe) | 66407000008724098 | 66407000003055313, Matériel de bureau et informatique |
| Utilisation EPV | 66407000008835654 | 66407000000072157, Fournitures d'entretien et petite équipement |

Location: 66407000000220117, SARL O'SEA. « Mise en Production » on a printer or a part also lands on the consumables account, which the filament gap in /revenue reads; the user chose this default.

## Permissions

`stock_adjust:read` opens the page; `stock_adjust:write` sends. As for Revenue: only Administrators have them by default, other groups get them in Settings, and API keys never do. A reader without the write permission can search and see stock but not send. Individuals are handled by putting them in a group that has the permission.

## Constraints

- Follow the registration checklist in CLAUDE.md (permissions, locales, sidebar order in `SettingsPage.test.tsx`). `pl` is gated too: 16 locales.
- Tests stub Zoho. Cover: movement against count when stock moved meanwhile, merge with an existing line, untouched foreign lines, sum of 0, below 0, unclear answer, two sends at once, Tahiti date, permissions.

## Left to the builder

File layout, endpoint names, how the sweep is woken, component reuse (`OrderItemSearch` or a sibling), exact wording.

## Calls made without asking

- Reasons limited to the five above; « Marchandises volées », « Stock annulé » and « Inventory Revaluation » are left out.
- A picked product starts at −1.
- Remaining risk accepted: if someone edits the same adjustment in Zoho or Loki in the second between Fenrir's read and its write, that edit can be overwritten.
- A count whose stock moved since it was typed is flagged, not blocked.
- Zoho shows the API connection's account as author, not the Fenrir operator. The operator is written to the server log only.
