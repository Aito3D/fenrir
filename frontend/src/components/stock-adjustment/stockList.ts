import type { OrderItemHit } from '../../api/client';
import { TONE } from '../orders/orderStatus';

/** The operator's list: pure rules and its copy in the browser. */

export interface StockLine {
  item: OrderItemHit;
  /** `delta`: a movement, sent as typed. `count`: a counted quantity, its movement follows the live stock. */
  mode: 'delta' | 'count';
  value: number;
  /** The stock on screen when the value was typed. */
  typedAt: number;
}

export const stockOf = (line: StockLine): number => line.item.stock_on_hand ?? 0;
const round = (n: number) => Math.round(n * 1e6) / 1e6;

export const deltaOf = (line: StockLine): number => (line.mode === 'delta' ? line.value : round(line.value - stockOf(line)));
export const countOf = (line: StockLine): number => (line.mode === 'count' ? line.value : round(stockOf(line) + line.value));

/** What no confirmed order holds; null when Books did not say. Display only: every sum stays on the stock on hand. */
export const availableOf = (line: StockLine): number | null => line.item.available ?? null;

/** A movement within the stock that takes units a confirmed order holds. */
export function takesReserved(line: StockLine): boolean {
  const free = availableOf(line);
  return line.mode === 'delta' && line.value < 0 && free !== null && countOf(line) >= 0 && -line.value > free;
}

/** A count made before the stock moved: the operator may want to count again. */
export const stockMoved = (line: StockLine): boolean => line.mode === 'count' && stockOf(line) !== line.typedAt;

export const formatDelta = (n: number): string => (n > 0 ? `+${n}` : n < 0 ? `−${-n}` : '0');

export const deltaTone = (n: number) => (n < 0 ? TONE.danger.text : n > 0 ? TONE.success.text : 'text-bambu-gray');

export function addItem(lines: StockLine[], item: OrderItemHit): StockLine[] {
  if (lines.some(l => l.item.id === item.id)) return lines;
  const stock = item.stock_on_hand ?? 0;
  return [{ item, mode: 'delta', value: stock >= 1 ? -1 : 0, typedAt: stock }, ...lines];
}

export const removeItem = (lines: StockLine[], id: string): StockLine[] => lines.filter(l => l.item.id !== id);

const edit = (lines: StockLine[], id: string, change: (line: StockLine) => StockLine) =>
  lines.map(l => (l.item.id === id ? change(l) : l));

function moved(line: StockLine, value: number): StockLine {
  const stock = stockOf(line);
  // `|| 0` turns a −0 into 0
  return { ...line, mode: 'delta', value: Math.max(value, Math.min(0, -Math.floor(stock))) || 0, typedAt: stock };
}

/** A number typed without a sign keeps the line's sign (phone keypads have no minus key), and adds on an empty shelf. */
export function setDelta(lines: StockLine[], id: string, raw: string): StockLine[] {
  const match = /^([+\-−]?)(\d{1,6})$/.exec(raw.trim());
  if (!match) return lines;
  const size = Number(match[2]);
  return edit(lines, id, l => moved(l, match[1] === '+' || (!match[1] && (deltaOf(l) > 0 || (deltaOf(l) === 0 && stockOf(l) <= 0))) ? size : -size));
}

export function setCount(lines: StockLine[], id: string, raw: string): StockLine[] {
  if (!/^\d{1,6}$/.test(raw.trim())) return lines;
  return edit(lines, id, l => ({ ...l, mode: 'count', value: Number(raw), typedAt: stockOf(l) }));
}

export const stepDelta = (lines: StockLine[], id: string, by: 1 | -1): StockLine[] =>
  edit(lines, id, l => moved(l, Math.round(deltaOf(l)) + by));

/** The most lines one adjustment takes. */
export const MAX_LINES = 100;

/** The list on the stock just read. */
export function withLiveStock(lines: StockLine[], items: OrderItemHit[]): StockLine[] {
  const live = new Map(items.map(i => [i.id, i]));
  return lines.map(l => ({ ...l, item: live.get(l.item.id) ?? l.item }));
}

export const storageKey = (userKey: string) => `fenrir.stockAdjustment.${userKey}`;

function isLine(x: unknown): x is StockLine {
  const l = x as StockLine | null;
  return !!l && typeof l === 'object' && (l.mode === 'delta' || l.mode === 'count') && Number.isInteger(l.value)
    && typeof l.typedAt === 'number' && typeof l.item?.id === 'string' && typeof l.item.name === 'string';
}

export function loadList(userKey: string): StockLine[] {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(storageKey(userKey)) ?? '[]');
    return Array.isArray(saved) ? saved.filter(isLine) : [];
  } catch {
    return [];
  }
}

export function saveList(userKey: string, lines: StockLine[]): void {
  try {
    localStorage.setItem(storageKey(userKey), JSON.stringify(lines));
  } catch {
    // storage full or blocked: the list still works until the page closes
  }
}

/** A send left without a known answer: closing the page during one must not make its list look unsent. */
const unsureKey = (userKey: string) => `${storageKey(userKey)}.unsure`;

export function loadUnsure(userKey: string): boolean {
  try {
    return localStorage.getItem(unsureKey(userKey)) !== null;
  } catch {
    return false;
  }
}

export function saveUnsure(userKey: string, unsure: boolean): void {
  try {
    if (unsure) localStorage.setItem(unsureKey(userKey), '1');
    else localStorage.removeItem(unsureKey(userKey));
  } catch {
    // storage blocked: the list is not kept either
  }
}
