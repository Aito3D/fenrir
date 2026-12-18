import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { OrderItemHit } from '../../../api/client';
import {
  addItem, availableOf, countOf, deltaOf, loadList, removeItem, saveList, setCount, setDelta, stepDelta, stockMoved, takesReserved, withLiveStock,
  type StockLine,
} from '../../../components/stock-adjustment/stockList';

const item = (stock: number, id = 'A'): OrderItemHit => ({ id, name: `eSUN ${id}`, sku: id, rate: 0, stock_on_hand: stock, product_type: 'goods' });
const line = ({ stock, value = -1, mode = 'delta' }: { stock: number; value?: number; mode?: StockLine['mode'] }): StockLine =>
  ({ item: item(stock), mode, value, typedAt: stock });

describe('stockList', () => {
  it('adds on top at −1, at 0 when there is no stock, and once', () => {
    const one = addItem([line({ stock: 4 })], item(10, 'B'));
    expect(one.map(l => [l.item.id, l.mode, l.value])).toEqual([['B', 'delta', -1], ['A', 'delta', -1]]);
    expect(addItem([], item(0))[0].value).toBe(0);
    expect(addItem(one, item(10, 'B'))).toBe(one);
    expect(removeItem(one, 'B').map(l => l.item.id)).toEqual(['A']);
  });

  it('links the two fields', () => {
    const counted = setCount([line({ stock: 10 })], 'A', '8')[0];
    expect([counted.mode, deltaOf(counted), countOf(counted)]).toEqual(['count', -2, 8]);
    const taken = setDelta([counted], 'A', '-3')[0];
    expect([taken.mode, deltaOf(taken), countOf(taken)]).toEqual(['delta', -3, 7]);
    expect(deltaOf(stepDelta([counted], 'A', -1)[0])).toBe(-3); // steps from what is shown
  });

  it('a number without a sign keeps the sign of the line: phone keypads have no minus', () => {
    const d = (value: number, raw: string, stock = 10) => setDelta([line({ stock, value })], 'A', raw)[0].value;
    expect(d(-1, '3')).toBe(-3);
    expect(d(1, '3')).toBe(3);
    expect(d(0, '3')).toBe(-3);
    expect(d(-1, '+3')).toBe(3);
    expect(d(1, '−3')).toBe(-3);
    expect(d(1, '-3')).toBe(-3);
  });

  it('never takes more than the stock, and ignores what is not a whole number', () => {
    expect(setDelta([line({ stock: 2 })], 'A', '-5')[0].value).toBe(-2);
    expect(stepDelta([line({ stock: 1 })], 'A', -1)[0].value).toBe(-1);
    for (const raw of ['', 'abc', '1.5', '-']) expect(setDelta([line({ stock: 5 })], 'A', raw)[0].value).toBe(-1);
    for (const raw of ['', '-3', '1.5']) expect(setCount([line({ stock: 5 })], 'A', raw)[0].mode).toBe('delta');
  });

  it('keeps a movement and recomputes a count when the stock moves', () => {
    const lines = [line({ stock: 10, value: -2 }), { ...line({ stock: 10, value: 8, mode: 'count' }), item: item(10, 'B') }];
    const now = withLiveStock(lines, [item(9), item(9, 'B')]);
    expect(now.map(deltaOf)).toEqual([-2, -1]);
    expect(now.map(stockMoved)).toEqual([false, true]);
    expect(withLiveStock(lines, [item(9)]).map(l => l.item.stock_on_hand)).toEqual([9, 10]);
    expect(stockMoved(setCount(now, 'B', '7')[1])).toBe(false); // recounted
  });
});

describe('the saved list', () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => vi.restoreAllMocks());

  it('comes back for the same user only', () => {
    saveList('u1', [line({ stock: 5 })]);
    expect(loadList('u1')).toEqual([line({ stock: 5 })]);
    expect(loadList('u2')).toEqual([]);
    expect(localStorage.getItem('fenrir.stockAdjustment.u1')).not.toBeNull();
  });

  it('survives a damaged entry and a blocked storage', () => {
    const store: Record<string, string> = { 'fenrir.stockAdjustment.u1': '{oops' };
    vi.spyOn(localStorage, 'getItem').mockImplementation(k => store[k] ?? null);
    expect(loadList('u1')).toEqual([]);
    const good = line({ stock: 5 });
    store['fenrir.stockAdjustment.u1'] = JSON.stringify([good, null, { ...good, value: 'x' }, { ...good, item: {} }, { ...good, mode: 'z' }]);
    expect(loadList('u1')).toEqual([good]);
    vi.spyOn(localStorage, 'getItem').mockImplementation(() => { throw new Error('blocked'); });
    vi.spyOn(localStorage, 'setItem').mockImplementation(() => { throw new Error('full'); });
    expect(loadList('u1')).toEqual([]);
    expect(() => saveList('u1', [good])).not.toThrow();
  });

  it('reads a bare number as an addition on an empty shelf', () => {
    const lines = addItem([], item(0));
    expect(setDelta(setDelta(lines, 'A', '5'), 'A', '50')[0].value).toBe(50);
  });
});

describe('availableOf / takesReserved', () => {
  const held = (available: number | undefined, value: number, mode: StockLine['mode'] = 'delta'): StockLine =>
    ({ item: { ...item(5), available }, mode, value, typedAt: 5 });

  it('is null when Books did not say, and then never warns', () => {
    expect(availableOf(held(undefined, -5))).toBeNull();
    expect(takesReserved(held(undefined, -5))).toBe(false);
  });

  it('warns past the available quantity, not within it', () => {
    expect(availableOf(held(3, -1))).toBe(3);
    expect(takesReserved(held(3, -3))).toBe(false);
    expect(takesReserved(held(3, -4))).toBe(true);
    expect(takesReserved(held(0, -1))).toBe(true);
  });

  it('leaves over-the-stock, additions and counts alone', () => {
    expect(takesReserved(held(3, -6))).toBe(false);
    expect(takesReserved(held(0, 2))).toBe(false);
    expect(takesReserved(held(3, 1, 'count'))).toBe(false);
  });
});
