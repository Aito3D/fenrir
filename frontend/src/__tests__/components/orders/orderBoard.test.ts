// The shop is in UTC-10: a date-only string must not slide to the day before.
process.env.TZ = 'Pacific/Tahiti';

import { describe, expect, it } from 'vitest';
import type { FinishedOrderRow, OrderBoardLine, OrderBoardResponse, OrderBoardRow, OrderPayment } from '../../../api/client';
import {
  followDays,
  isFollowup,
  lineTotal,
  ageTone,
  avgLeadDays,
  weeklyCounts,
  byBrand,
  byFinishedPayment,
  byPayment,
  bySearch,
  byStatus,
  countByPayment,
  countByStatus,
  finishedPayState,
  foldText,
  formatQty,
  isBoardReady,
  otherOpenOrders,
  paidPct,
  boxablePicklists,
  canPick,
  checkLines,
  scanCheck,
  editChanges,
  editPayload,
  editValid,
  parcelDiff,
  parcelLines,
  parcelWas,
  editTotal,
  startEdit,
  addOrRaise,
  nextStep,
  packableUnits,
  panelGroups,
  parseDay,
  pollMs,
  searchFinished,
  sortRows,
  totalValue,
  waitingPackages,
} from '../../../components/orders/orderBoard';

const line = (o: Partial<OrderBoardLine> = {}): OrderBoardLine => ({
  id: 'l1', item_id: 'A', name: 'Thing', sku: 'SKU-1', state: 'ready', quantity: 1, shipped: 0, cancelled: 0,
  remaining: 1, invoiced: 0, packed_waiting: 0, stock_available: 1, covered: 1, packable: 1, shortfall: 0, rate: 3400, floor: 0, covered_by_po: 0,
  po_numbers: [], ...o,
});

const row = (o: Partial<OrderBoardRow> = {}): OrderBoardRow => ({
  id: 'so1', number: 'SO-00001', customer: 'Atelier Moana', date: '2026-10-02', total: 100, currency: 'XPF',
  status: 'to_ship', age_days: 5, is_core: true, ready_ratio: 1, packed: 0, unbilled_units: 0, prep: null,
  units: { total: 1, shipped: 0, ready: 1, backordered: 0, to_order: 0 }, packages: [], lines: [line()],
  zoho_url: null, customer_id: '', payment: null, contact: null,
  facts: { channel: '', reference: '', shopify_order: '', quote_number: '', delivery_method: '', payment_terms: '', shopify_url: null, quote_url: null }, version: 'v1', estimable: true, ...o,
});

const board = (o: Partial<OrderBoardResponse> = {}, sync: Partial<OrderBoardResponse['sync']> = {}): OrderBoardResponse => ({
  rows: [], computed_at: '2026-11-05T19:42:00+00:00', stock_loaded_at: '2026-11-05T19:42:00+00:00',
  sync: { enabled: true, configured: true, running: false, pending: 0, last_error: null, last_error_at: null, last_success_at: null, ...sync },
  ...o,
});

describe('search', () => {
  it('finds an order by its contact, phone however typed, parcel and invoice number', () => {
    const found = row({
      contact: { name: 'Hina Teriitahi', email: 'hina@example.pf', phone: '+689 87.12.34.56', mobile: '' },
      packages: [{ id: 'p', shipment_id: '', number: 'PKG-00042', status: 'not_shipped', date: '2026-10-03' }],
      payment: { invoices: [{ number: 'FAC-2026-0099' }] } as OrderBoardRow['payment'],
    });
    for (const q of ['teriitahi', 'hina@example', '87 12 34', '87123456', 'pkg-00042', 'fac-2026-0099']) expect(bySearch([found, row({ id: 'other' })], q).map(r => r.id)).toEqual(['so1']);
    expect(bySearch([found], '9999')).toEqual([]);
  });

  const rows = [
    row({ id: 'a', number: 'SO-00412', customer: 'Lycée Polyvalent de Taravao' }),
    row({ id: 'b', number: 'SO-00418', customer: 'Fare Print', lines: [line({ name: 'eSUN PETG Blanc', sku: 'ES-PETG-WH' })] }),
  ];

  it('ignores case and accents', () => {
    expect(foldText('Lycée')).toBe('lycee');
    expect(bySearch(rows, 'LYCEE').map(r => r.id)).toEqual(['a']);
  });

  it('matches the order number, a line name and a line SKU', () => {
    expect(bySearch(rows, '00418').map(r => r.id)).toEqual(['b']);
    expect(bySearch(rows, 'petg blanc').map(r => r.id)).toEqual(['b']);
    expect(bySearch(rows, 'es-petg').map(r => r.id)).toEqual(['b']);
  });

  it('returns everything for an empty query', () => {
    expect(bySearch(rows, '  ')).toHaveLength(2);
  });

  it('survives rows with empty or missing text', () => {
    const odd = row({ customer: '', lines: [line({ sku: '', name: '' })] });
    // @ts-expect-error a null that slipped through from the server must not throw
    odd.customer = null;
    expect(bySearch([odd], 'x')).toEqual([]);
  });
});

describe('scopes', () => {
  const rows = [
    row({ id: 'core-ship', status: 'to_ship', is_core: true, customer: 'Alpha' }),
    row({ id: 'core-partial', status: 'partial', is_core: true, customer: 'Beta' }),
    row({ id: 'side-ship', status: 'to_ship', is_core: false, customer: 'Alpha Voiles' }),
  ];

  it('tiles follow the brand toggle only', () => {
    expect(countByStatus(byBrand(rows, true))).toEqual({ all: 2, to_ship: 1, partial: 1, incoming: 0, to_order: 0, finished: 0 });
    expect(countByStatus(byBrand(rows, false)).all).toBe(3);
  });

  it('chips follow the brand toggle and the search', () => {
    expect(countByStatus(bySearch(byBrand(rows, false), 'alpha'))).toMatchObject({ all: 2, to_ship: 2, partial: 0 });
  });

  it('To order also holds a partial order with units to buy and no PO (an X2D not in stock)', () => {
    const toBuy = { total: 19, shipped: 0, ready: 18, backordered: 0, to_order: 1 };
    const mixed = [...rows, row({ id: 'partial-x2d', status: 'partial', units: toBuy }), row({ id: 'buy', status: 'to_order' })];
    expect(byStatus(mixed, 'to_order').map(r => r.id)).toEqual(['partial-x2d', 'buy']);
    expect(byStatus(mixed, 'partial').map(r => r.id)).toEqual(['core-partial', 'partial-x2d']);
    expect(countByStatus(mixed)).toEqual({ all: 5, to_ship: 2, partial: 2, incoming: 0, to_order: 2, finished: 0 });
  });

  it('the list follows all three', () => {
    expect(byStatus(bySearch(byBrand(rows, true), 'alpha'), 'to_ship').map(r => r.id)).toEqual(['core-ship']);
    expect(byStatus(rows, 'all')).toHaveLength(3);
  });

  it('adds up values, counting an unknown value as 0', () => {
    expect(totalValue([row({ total: 100 }), row({ total: null }), row({ total: 50 })])).toBe(150);
  });
});

describe('sortRows', () => {
  const rows = [
    row({ id: 'fred', customer: 'Fred', age_days: 3, total: null, ready_ratio: 0.5 }),
    row({ id: 'dan', customer: 'Dan', age_days: 40, total: 10, ready_ratio: 1 }),
    row({ id: 'emile', customer: 'Émile', age_days: 12, total: 900, ready_ratio: 0 }),
  ];
  const ids = (key: Parameters<typeof sortRows>[1], flipped = false) => sortRows(rows, key, flipped, 'fr').map(r => r.id);

  it('age: oldest first', () => expect(ids('age')).toEqual(['dan', 'emile', 'fred']));
  it('value: highest first, unknown as 0', () => expect(ids('value')).toEqual(['emile', 'dan', 'fred']));
  it('customer: A to Z, locale-aware', () => expect(ids('customer')).toEqual(['dan', 'emile', 'fred']));
  it('% ready: highest first', () => expect(ids('ready')).toEqual(['dan', 'fred', 'emile']));
  it('flipped reverses', () => expect(ids('age', true)).toEqual(['fred', 'emile', 'dan']));
  it('age: same-day orders tie-break on order number, both directions', () => {
    const sameDay = [
      row({ id: 'b', number: 'SO-00276', age_days: 0 }),
      row({ id: 'a', number: 'SO-00274', age_days: 0 }),
      row({ id: 'c', number: 'SO-00275', age_days: 0 }),
    ];
    expect(sortRows(sameDay, 'age', false, 'fr').map(r => r.id)).toEqual(['a', 'c', 'b']);
    expect(sortRows(sameDay, 'age', true, 'fr').map(r => r.id)).toEqual(['b', 'c', 'a']);
  });
  it('does not reorder its input', () => {
    sortRows(rows, 'age', false, 'fr');
    expect(rows[0].id).toBe('fred');
  });
});

describe('readiness and polling', () => {
  it('is ready only with rows, a computed board and loaded stock', () => {
    expect(isBoardReady(undefined)).toBe(false);
    expect(isBoardReady(board({ computed_at: null }))).toBe(false);
    expect(isBoardReady(board({ stock_loaded_at: null }))).toBe(false);
    expect(isBoardReady(board())).toBe(true);
  });

  it('polls fast while syncing, pending or never computed, slowly otherwise', () => {
    expect(pollMs(undefined)).toBe(4000);
    expect(pollMs(board({}, { running: true }))).toBe(4000);
    expect(pollMs(board({}, { pending: 3 }))).toBe(4000);
    expect(pollMs(board({ computed_at: null }))).toBe(4000);
    expect(pollMs(board())).toBe(180000);
  });

  it('does not poll fast for a board that cannot arrive', () => {
    expect(pollMs(board({ computed_at: null }, { enabled: false }))).toBe(180000);
    expect(pollMs(board({ computed_at: null }, { configured: false }))).toBe(180000);
  });
});

describe('small formatters', () => {
  it('age tone: neutral to 20, warning to 45, danger above', () => {
    expect([20, 21, 45, 46].map(ageTone)).toEqual(['neutral', 'warning', 'warning', 'danger']);
  });

  it('quantities keep a fraction and drop float noise', () => {
    expect(formatQty(2)).toBe('2');
    expect(formatQty(2.5)).toBe('2.5');
    expect(formatQty(0.1 + 0.2)).toBe('0.3');
  });

  it('a date-only string stays on its calendar day in UTC-10', () => {
    expect(new Date('2026-09-12').getDate()).toBe(11); // the trap, proving the zone is applied
    expect(parseDay('2026-09-12').getDate()).toBe(12);
    expect(parseDay('2026-09-12').getMonth()).toBe(8);
  });
});

describe('panelGroups', () => {
  it('splits a partly shipped, partly packed order into its groups', () => {
    const heiva = row({
      lines: [
        line({ id: 'ams', name: 'AMS Lite', state: 'backorder', quantity: 6, shipped: 2, remaining: 4, shortfall: 2 }),
        line({ id: 'petg', name: 'PETG', state: 'shipped', quantity: 4, shipped: 4, remaining: 0 }),
        line({ id: 'asa', name: 'ASA', state: 'ready', quantity: 2, remaining: 2, packed_waiting: 2 }),
        line({ id: 'ship', name: 'Livraison', state: 'service', item_id: null, stock_available: null }),
      ],
    });
    const groups = panelGroups(heiva);
    expect(groups.map(g => [g.id, g.units])).toEqual([['todo', 4], ['packed', 2], ['shipped', 6], ['other', null]]);
    expect(groups[0].lines.map(l => [l.line.id, l.qty, l.ofQty])).toEqual([['ams', 4, 6]]);
    expect(groups[1].lines.map(l => [l.line.id, l.qty, l.ofQty])).toEqual([['asa', 2, null]]);
    expect(groups[2].lines.map(l => [l.line.id, l.qty, l.ofQty])).toEqual([['ams', 2, 6], ['petg', 4, null]]);
    expect(groups[3].lines.map(l => l.line.id)).toEqual(['ship']);
  });

  it('gives only To prepare when nothing is packed or shipped', () => {
    expect(panelGroups(row()).map(g => g.id)).toEqual(['todo']);
  });

  it('keeps a half-packed line in both To prepare and Packed', () => {
    const groups = panelGroups(row({ lines: [line({ quantity: 5, remaining: 5, packed_waiting: 2 })] }));
    expect(groups.map(g => [g.id, g.lines[0].qty, g.lines[0].ofQty])).toEqual([['todo', 3, 5], ['packed', 2, 5]]);
  });
});

const pay = (o: Partial<OrderPayment> = {}): OrderPayment => ({
  state: 'unpaid', pct: 0, paid: 0, invoice_paid: 0, retainer: 0, advance: 0, due: 0, overdue: 0, rest: 0, left: 0, next_due: null,
  invoices: [], ...o,
});

const payRows = [
  row({ id: 'a', payment: pay({ state: 'unpaid' }) }),
  row({ id: 'b', payment: pay({ state: 'partial', overdue: 50 }) }),
  row({ id: 'c', payment: pay({ state: 'paid' }) }),
  row({ id: 'd', payment: null }),
];
const ids = (rs: { id: string }[]) => rs.map(r => r.id);

describe('payment', () => {
  it('filters by state, and overdue by amount', () => {
    expect(ids(byPayment(payRows, 'partial'))).toEqual(['b']);
    expect(ids(byPayment(payRows, 'overdue'))).toEqual(['b']);
  });
  it('a row with no payment matches only "all"', () => {
    expect(ids(byPayment(payRows, 'all'))).toContain('d');
    for (const f of ['unpaid', 'partial', 'paid', 'overdue'] as const) expect(ids(byPayment(payRows, f))).not.toContain('d');
  });
  it('counts every chip', () => {
    expect(countByPayment(payRows)).toEqual({ all: 4, unpaid: 1, partial: 1, paid: 1, overdue: 1 });
  });
  it('paid share is floored and null without totals', () => {
    expect(paidPct([row({ total: 1000, payment: pay({ paid: 999 }) })])).toBe(99);
    expect(paidPct([])).toBeNull();
  });
  it('paid share has no floating-point drift', () => {
    const of100 = (paid: number) => [row({ total: 100, payment: pay({ paid }) })];
    expect(paidPct(of100(29))).toBe(29);
    expect(paidPct(of100(57))).toBe(57);
    expect(paidPct(of100(100))).toBe(100);
  });
  it('other open orders: same customer, not itself, never by an empty id', () => {
    const rs = [row({ id: '1', customer_id: 'C' }), row({ id: '2', customer_id: 'C' }), row({ id: '3', customer_id: 'X' }), row({ id: '4' }), row({ id: '5' })];
    expect(ids(otherOpenOrders(rs, rs[0]))).toEqual(['2']);
    expect(otherOpenOrders(rs, rs[3])).toEqual([]);
  });
  it('search finds a reference', () => {
    const rs = [row({ id: '1', facts: { ...row().facts, reference: 'PO-77' } }), row({ id: '2' })];
    expect(ids(bySearch(rs, 'po-77'))).toEqual(['1']);
  });
});

const fin = (o: Partial<FinishedOrderRow> = {}): FinishedOrderRow => ({
  id: 'f1', number: 'SO-00009', customer: 'Lycée Taaone', customer_id: 'c1', date: '2026-09-01', total: 100, currency: 'XPF',
  reference: 'REF-Été', units: { shipped: 1, total: 1 }, paid_flag: null, payment: null, is_core: null, zoho_url: null, ...o,
});

describe('finished', () => {
  it('uses the computed state when there is one, else the Zoho flag', () => {
    expect(finishedPayState(fin({ paid_flag: 'paid', payment: pay({ state: 'partial' }) }))).toBe('partial');
    expect(finishedPayState(fin({ paid_flag: 'paid' }))).toBe('paid');
    expect(finishedPayState(fin())).toBeNull();
  });
  it('searches number, customer and reference, ignoring accents', () => {
    const rs = [fin(), fin({ id: 'f2', number: 'SO-1', customer: 'Other', reference: '' })];
    expect(ids(searchFinished(rs, 'LYCEE'))).toEqual(['f1']);
    expect(ids(searchFinished(rs, 'ete'))).toEqual(['f1']);
    expect(ids(searchFinished(rs, 'so-1'))).toEqual(['f2']);
  });
  it('the overdue filter keeps only rows with a computed payment', () => {
    const rs = [fin({ id: 'x', payment: pay({ overdue: 5 }) }), fin({ id: 'y', paid_flag: 'partial' }), fin({ id: 'z', payment: pay() })];
    expect(ids(byFinishedPayment(rs, 'overdue'))).toEqual(['x']);
    expect(ids(byFinishedPayment(rs, 'partial'))).toEqual(['y']);
    expect(ids(byFinishedPayment(rs, 'all'))).toEqual(['x', 'y', 'z']);
  });
});

describe('parcel steps', () => {
  const pkg = (status: string) => ({ id: 'p1', shipment_id: '', number: 'PKG-1', status, date: '2026-10-03' });

  it('packableUnits adds the packable figure of every line', () => {
    const r = row({ lines: [line({ packable: 2 }), line({ id: 'l2', packable: 2.5 }), line({ id: 'l3', packable: 0.1 })] });
    expect(packableUnits(r)).toBe(4.6);
    expect(packableUnits(row({ lines: [line({ packable: 2 }), line({ id: 'l2', packable: 2.5 })] }))).toBe(4.5);
  });

  it('packableUnits treats a line without packable (older cached row) as 0', () => {
    const old = line({ id: 'l2' }) as Partial<ReturnType<typeof line>>;
    delete old.packable;
    expect(packableUnits(row({ lines: [line({ packable: 2 }), old as ReturnType<typeof line>] }))).toBe(2);
  });

  it('waitingPackages keeps the parcels not shipped yet', () => {
    const r = row({ packages: [pkg('not_shipped'), { ...pkg('shipped'), id: 'p2' }] });
    expect(waitingPackages(r).map(p => p.id)).toEqual(['p1']);
  });

  const pl = (id: string, status: string) => ({ id, number: id.toUpperCase(), status, date: '2026-11-06' });

  it('nextStep boxes the open picklist first, then picks, then hands over, then nothing', () => {
    const shelf = [line({ packable: 1 })];
    expect(nextStep(row({ lines: shelf, packages: [pkg('not_shipped')], picklists: [pl('pl1', 'completed'), pl('pl2', 'yet_to_start')] }))).toBe('pack-pl2');
    // Completed picklists with units left are not a row target: the row cannot tell which one holds them.
    expect(nextStep(row({ lines: shelf, picklists: [pl('pl1', 'completed'), pl('pl2', 'completed')], picked: 2 }))).toBe('pick');
    expect(nextStep(row({ lines: [line({ packable: 0 })], packages: [pkg('not_shipped')], picklists: [pl('pl1', 'completed')], picked: 2 }))).toBe('handover-p1');
    expect(nextStep(row({ lines: shelf, packages: [pkg('not_shipped')], picklists: [pl('pl1', 'completed')], picked: 0 }))).toBe('pick');
    expect(nextStep(row({ lines: shelf, packages: [pkg('not_shipped')] }))).toBe('pick'); // a board from before picklists
    expect(nextStep(row({ lines: [line({ packable: 0 })], packages: [pkg('not_shipped')] }))).toBe('handover-p1');
    expect(nextStep(row({ lines: [line({ packable: 0 })], packages: [pkg('shipped')] }))).toBeNull();
  });

  it('canPick needs the shelf and no open picklist; boxablePicklists follows the picked units', () => {
    const shelf = [line({ packable: 1 })];
    expect(canPick(row({ lines: shelf, picklists: [pl('pl1', 'completed')] }))).toBe(true);
    expect(canPick(row({ lines: shelf, picklists: [pl('pl1', 'in_progress')] }))).toBe(false);
    expect(canPick(row({ lines: [line({ packable: 0 })] }))).toBe(false);
    expect(boxablePicklists(row({ picklists: [pl('pl1', 'completed'), pl('pl2', 'on_hold')], picked: 0 })).map(p => p.id)).toEqual(['pl2']);
    expect(boxablePicklists(row({ picklists: [pl('pl1', 'completed')], picked: 1 })).map(p => p.id)).toEqual(['pl1']);
  });

  it('scanCheck adds one unit to the matching line, says full or unknown otherwise', () => {
    const lines = [{ id: 'a', name: 'Buse', codes: ['NOZ-04', '3760001'] }, { id: 'b', name: 'Corde', codes: ['ROPE'] }];
    const check = { kind: 'pack' as const, max: { a: 2, b: 1.5 }, qty: {} };
    const one = scanCheck(check, lines, ' noz-04 ');
    expect([one.hit, one.check.qty]).toEqual(['added', { a: 1 }]);
    const two = scanCheck(one.check, lines, '3760001');
    expect(two.check.qty).toEqual({ a: 2 });
    expect(scanCheck(two.check, lines, '3760001')).toMatchObject({ hit: 'full', name: 'Buse', check: two.check });
    expect(scanCheck(check, lines, 'ROPE').check.qty).toEqual({ b: 1 }); // a fraction left: never above the maximum
    expect(scanCheck({ ...check, qty: { b: 1 } }, lines, 'ROPE').check.qty).toEqual({ b: 1.5 });
    expect(scanCheck(check, lines, 'nope').hit).toBe('unknown');
    expect(scanCheck({ ...check, max: { b: 1 } }, lines, 'NOZ-04').hit).toBe('unknown'); // a line this check does not hold
  });

  it('checkLines sends the chosen units, never above the maximum, zeros dropped', () => {
    expect(checkLines({ max: { a: 2, b: 5, c: 1 }, qty: { a: 9, b: 0, c: 0.5 } })).toEqual([
      { line_id: 'a', quantity: 2 },
      { line_id: 'c', quantity: 0.5 },
    ]);
  });
});

describe('editing the order', () => {
  const item = { id: 'B', name: 'Buse 0,4', sku: 'NOZ-04', rate: 1500, stock_on_hand: 3, product_type: 'goods' };
  const lines = [
    line({ id: 'l1', quantity: 2, rate: 3400 }),
    line({ id: 'l2', name: 'AMS', quantity: 5, rate: 1000, state: 'backorder' }),
    line({ id: 'sv', name: 'Main d\'oeuvre', quantity: 1, rate: 2000, state: 'service' }),
    line({ id: 'cx', quantity: 4, rate: 9999, state: 'cancelled' }),
    line({ id: 'sh', quantity: 1, rate: 500, state: 'shipped' }),
  ];
  const r = row({ lines });

  it('startEdit opens every live line at its ordered quantity, nothing removed or added', () => {
    const e = startEdit(r);
    expect(e.version).toBe(r.version); // the save sends the version the edit opened on
    expect(e.qty).toEqual({ l1: 2, l2: 5 });
    expect(e.gone.size).toBe(0);
    expect(e.added).toEqual([]);
    expect(editChanges(r, e)).toEqual([]);
  });

  it('addOrRaise raises the live line of an item already on the order', () => {
    const e = addOrRaise(r, startEdit(r), { ...item, id: 'A' });
    expect(e.qty).toEqual({ l1: 3, l2: 5 });
    expect(e.added).toEqual([]);
  });

  it('addOrRaise brings back a removed line instead of adding a second one', () => {
    const e = addOrRaise(r, { ...startEdit(r), gone: new Set(['l1']) }, { ...item, id: 'A' });
    expect(e.gone.has('l1')).toBe(false);
    expect(e.added).toEqual([]);
  });

  it('addOrRaise adds a new item once, then raises it', () => {
    const once = addOrRaise(r, startEdit(r), item);
    expect(once.added).toEqual([{ item, quantity: 1 }]);
    const twice = addOrRaise(r, once, item);
    expect(twice.added).toEqual([{ item, quantity: 2 }]);
  });

  it('editChanges lists quantities, removals and additions in order', () => {
    const e = { version: 'v1', qty: { l1: 3, l2: 5 }, gone: new Set(['l2']), added: [{ item, quantity: 2 }], rate: {}, discount: {} };
    expect(editChanges(r, e).map(c => [c.kind, c.line?.id ?? c.item?.id, c.from, c.to])).toEqual([
      ['qty', 'l1', 2, 3],
      ['gone', 'l2', undefined, undefined],
      ['add', 'B', undefined, 2],
    ]);
  });

  it('a changed price or discount is a change and rides the payload; an untouched one does not', () => {
    const e = { ...startEdit(r), rate: { l1: 3000 }, discount: { l1: '10 %', l2: '' } };
    expect(editChanges(r, e).map(c => [c.kind, c.line?.id, c.from, c.to, c.text])).toEqual([
      ['price', 'l1', 3400, 3000, undefined],
      ['discount', 'l1', undefined, undefined, '10%'],
    ]);
    expect(editPayload(r, e)[0]).toEqual({ line_id: 'l1', quantity: 2, rate: 3000, discount: '10%' });
    expect(editPayload(r, e)[1]).toEqual({ line_id: 'l2', quantity: 5 });
    expect(editTotal(r, e)).toBeNull(); // a discounted line: the total is Books' to compute
    expect(editValid(r, e)).toBe(true);
    expect(editValid(r, { ...e, discount: { l1: '150%' } })).toBe(false);
  });

  it('editPayload sends the kept live lines and the added items, nothing else', () => {
    const e = { version: 'v1', qty: { l1: 3, l2: 5 }, gone: new Set(['l2']), added: [{ item, quantity: 1 }], rate: {}, discount: {} };
    expect(editPayload(r, e)).toEqual([{ line_id: 'l1', quantity: 3 }, { item_id: 'B', quantity: 1 }]);
  });

  it('editTotal sums the kept lines, services, shipped lines and added items; null when not estimable', () => {
    expect(editTotal(r, startEdit(r))).toBe(2 * 3400 + 5 * 1000 + 2000 + 500);
    const e = { version: 'v1', qty: { l1: 3, l2: 5 }, gone: new Set(['l2']), added: [{ item, quantity: 2 }], rate: {}, discount: {} };
    expect(editTotal(r, e)).toBe(3 * 3400 + 2000 + 500 + 2 * 1500);
    expect(editTotal(row({ lines, estimable: false }), e)).toBeNull();
  });

  it('a line edited down to 0 is a removal: reported as gone, left out of the payload and the total', () => {
    const e = { version: 'v1', qty: { l1: 0, l2: 5 }, gone: new Set<string>(), added: [], rate: {}, discount: {} };
    expect(editChanges(r, e).map(c => [c.kind, c.line?.id])).toEqual([['gone', 'l1']]);
    expect(editPayload(r, e)).toEqual([{ line_id: 'l2', quantity: 5 }]);
    expect(editTotal(r, e)).toBe(5 * 1000 + 2000 + 500);
  });
});

describe('parcel edit', () => {
  const p = { packageId: 'p1', number: 'PKG-1', picklist: 'PL-1', version: 'v1', was: { l1: 2, l3: 1 }, max: { l1: 3, l2: 4, l3: 1 }, qty: { l1: 1, l2: 2, l3: 0 } };

  it('parcelDiff sums the units now and before, what came from the shelf and what went back', () => {
    expect(parcelDiff(p)).toEqual({ added: 2, removed: 2, units: 3, wasUnits: 3 });
    expect(parcelDiff({ ...p, qty: { l1: 2, l2: 0, l3: 1 } })).toEqual({ added: 0, removed: 0, units: 3, wasUnits: 3 });
  });

  it('parcelLines keeps each line under its ceiling and drops zeros; parcelWas lists the parcel as opened', () => {
    expect(parcelLines({ ...p, qty: { l1: 9, l2: 2, l3: 0 } })).toEqual([{ line_id: 'l1', quantity: 3 }, { line_id: 'l2', quantity: 2 }]);
    expect(parcelWas(p)).toEqual([{ line_id: 'l1', quantity: 2 }, { line_id: 'l3', quantity: 1 }]);
  });
});

describe('stats strip', () => {
  it('weeklyCounts buckets by Monday-started weeks, empty weeks included, the week of today last', () => {
    // 2026-11-12 is a Thursday: its week starts Monday 2026-11-09.
    const weeks = weeklyCounts(['2026-11-09', '2026-11-12', '2026-11-08', '2026-11-02', '2026-09-21', '2026-09-20', '2026-11-16'], '2026-11-12');
    expect(weeks.map(w => w.start)).toEqual(['2026-09-21', '2026-09-28', '2026-10-05', '2026-10-12', '2026-10-19', '2026-10-26', '2026-11-02', '2026-11-09']);
    // Sunday the 8th belongs to the week before; the 20th of September and next Monday are outside.
    expect(weeks.map(w => w.n)).toEqual([1, 0, 0, 0, 0, 0, 2, 2]);
  });

  it('weeklyCounts on a Monday and on a Sunday keeps the same Monday rule', () => {
    expect(weeklyCounts([], '2026-11-09', 2).map(w => w.start)).toEqual(['2026-11-02', '2026-11-09']);
    expect(weeklyCounts([], '2026-11-15', 2).map(w => w.start)).toEqual(['2026-11-02', '2026-11-09']);
  });

  it('avgLeadDays averages order date to hand-over over the window; null without a hand-over date', () => {
    expect(avgLeadDays([], '2026-11-12')).toBeNull();
    expect(avgLeadDays([{ date: '2026-11-01', handed_over: null }, { date: '2026-11-01' }], '2026-11-12')).toBeNull();
    expect(avgLeadDays([
      { date: '2026-11-01', handed_over: '2026-11-04' },
      { date: '2026-10-01', handed_over: '2026-10-09' },
      { date: '2026-11-05', handed_over: '2026-11-05' },
      { date: '2026-01-01', handed_over: '2026-01-02' }, // handed over before the 90-day window
    ], '2026-11-12')).toEqual({ days: 3.7, n: 3 });
  });
});

describe('lineTotal', () => {
  const l = (discount: string) => ({ item: { id: 'A', name: 'A', sku: '', rate: 1000, stock_on_hand: null, product_type: 'goods' }, quantity: 2, discount });
  it('reads a percentage or an amount, spaces and a decimal comma allowed', () => {
    expect(lineTotal(l(''))).toBe(2000);
    expect(lineTotal(l('10 %'))).toBe(1800);
    expect(lineTotal(l('100%'))).toBe(0);
    expect(lineTotal(l('2,5'))).toBe(1997.5);
    expect(lineTotal(l('2000'))).toBe(0);
  });
  it('refuses over 100%, over the line total, negatives and words', () => {
    for (const d of ['100.5%', '2001', '-5', 'abc', '5%%', '%']) expect(lineTotal(l(d))).toBeNull();
  });
});

describe('follow-ups', () => {
  const r = (over: Partial<Pick<OrderBoardRow, 'unbilled_units' | 'contacted' | 'packed'>>) => ({ unbilled_units: 0, contacted: null, packed: 0, ...over });
  it('unbilled is handed over without an invoice; notCollected is told with a parcel still waiting', () => {
    expect(isFollowup(r({ unbilled_units: 2 }), 'unbilled')).toBe(true);
    expect(isFollowup(r({}), 'unbilled')).toBe(false);
    expect(isFollowup(r({ contacted: { at: '2026-11-10T00:00:00Z', by: 'a' }, packed: 1 }), 'notCollected')).toBe(true);
    expect(isFollowup(r({ contacted: { at: '2026-11-10T00:00:00Z', by: 'a' } }), 'notCollected')).toBe(false);
    expect(isFollowup(r({ packed: 3 }), 'notCollected')).toBe(false);
  });
  it('the longest wait counts whole days since the oldest pickup SMS', () => {
    const now = Date.parse('2026-11-18T12:00:00Z');
    expect(followDays([{ contacted: { at: '2026-11-15T13:00:00Z', by: '' } }, { contacted: { at: '2026-11-10T12:00:00Z', by: '' } }, { contacted: null }], now)).toBe(8);
    expect(followDays([{ contacted: null }], now)).toBe(0);
  });
});
