import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { render } from '../utils';
import { api, ApiError, type OrderItemHit } from '../../api/client';
import { StockAdjustmentPage } from '../../pages/StockAdjustmentPage';
import { saveList } from '../../components/stock-adjustment/stockList';

let granted = new Set<string>();
vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return {
    ...actual,
    useAuth: () => ({ user: { id: 7, username: 'op' }, authEnabled: true, loading: false, hasPermission: (p: string) => granted.has(p) }),
  };
});

const REASONS = [{ id: 'prod', label: 'Mise en Production' }, { id: 'epv', label: 'Utilisation EPV' }];
const item = (id: string, stock: number): OrderItemHit =>
  ({ id, name: `eSUN ${id}`, sku: `SKU-${id}`, rate: 100, stock_on_hand: stock, available: stock, product_type: 'goods', filament: true });
const line = (id: string, stock: number, over = {}) => ({ item: item(id, stock), mode: 'delta' as const, value: -1, typedAt: stock, ...over });

const spies = () => ({
  info: vi.spyOn(api, 'getStockAdjustment').mockResolvedValue({ loaded_at: new Date().toISOString(), reasons: REASONS }),
  search: vi.spyOn(api, 'searchStockItems').mockResolvedValue({ items: [item('A', 10), item('B', 5)] }),
  live: vi.spyOn(api, 'getLiveStockItems').mockImplementation(async (ids) => ({ items: ids.map(i => item(i, 10)) })),
  today: vi.spyOn(api, 'getTodaysStockAdjustment').mockResolvedValue({ adjustment: null }),
  send: vi.spyOn(api, 'sendStockAdjustment').mockResolvedValue({ adjustment_id: 'd1', created: true, sent: 1, skipped: 0 }),
});
let s: ReturnType<typeof spies>;

beforeEach(() => {
  localStorage.clear();
  granted = new Set(['stock_adjust:read', 'stock_adjust:write']);
  s = spies();
});
afterEach(() => vi.restoreAllMocks());

const delta = (id: string) => screen.getByLabelText(`Taken or added: eSUN ${id}`) as HTMLInputElement;
const counted = (id: string) => screen.getByLabelText(`Counted: eSUN ${id}`) as HTMLInputElement;
const review = () => screen.getByRole('button', { name: /^Review/ });
async function openRecap() {
  await waitFor(() => expect(review()).toBeEnabled());
  fireEvent.click(review());
  const dialog = await screen.findByRole('dialog');
  await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Send to Zoho' })).toBeEnabled());
  return dialog;
}

describe('StockAdjustmentPage', () => {
  it('adds a searched product at −1 and does not offer it again', async () => {
    render(<StockAdjustmentPage />);
    const field = screen.getByRole('searchbox');
    fireEvent.change(field, { target: { value: 'esun' } });
    fireEvent.click(await screen.findByRole('button', { name: /SKU-A/ }, { timeout: 3000 }));
    expect(delta('A').value).toBe('−1');
    expect(field).toHaveValue('');
    await waitFor(() => expect(s.live).toHaveBeenCalledWith(['A']));
    fireEvent.change(field, { target: { value: 'esun' } });
    expect(await screen.findByRole('button', { name: /SKU-B/ }, { timeout: 3000 })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /SKU-A/ })).toBeNull();
  });

  it('links the two fields and marks the typed one', async () => {
    saveList('7', [line('A', 10)]);
    render(<StockAdjustmentPage />);
    fireEvent.change(counted('A'), { target: { value: '7' } });
    expect(delta('A').value).toBe('−3');
    expect(counted('A')).toHaveAttribute('data-typed', 'true');
    expect(delta('A')).toHaveAttribute('data-typed', 'false');
    fireEvent.click(screen.getByRole('button', { name: 'Add one: eSUN A' }));
    expect(counted('A').value).toBe('8');
    expect(delta('A')).toHaveAttribute('data-typed', 'true');
  });

  it('re-reads a saved list once on opening and marks a vanished product', async () => {
    saveList('7', [line('A', 10), line('B', 5)]);
    s.live.mockResolvedValue({ items: [item('A', 9)] });
    render(<StockAdjustmentPage />);
    await waitFor(() => expect(counted('A').value).toBe('8'));
    expect(s.live).toHaveBeenCalledTimes(1);
    expect(s.live).toHaveBeenCalledWith(['A', 'B']);
    expect(await screen.findByText('No longer available in Zoho')).toBeInTheDocument();
    expect(review()).toBeDisabled();
  });

  it('blocks a movement larger than the stock Zoho has now', async () => {
    saveList('7', [line('A', 10, { value: -5 })]);
    s.live.mockResolvedValue({ items: [item('A', 3)] });
    render(<StockAdjustmentPage />);
    expect(await screen.findByText('More than the stock')).toBeInTheDocument();
    expect(delta('A').value).toBe('−5'); // never rewritten behind the operator
    expect(review()).toBeDisabled();
  });

  it('says where the list goes, and nothing while it does not know', async () => {
    let answer!: (v: { adjustment: { id: string; items: number } | null }) => void;
    s.today.mockReturnValueOnce(new Promise(r => { answer = r; }));
    render(<StockAdjustmentPage />);
    await waitFor(() => expect(s.today).toHaveBeenCalledWith('prod'));
    expect(screen.getByTestId('stock-target')).toBeEmptyDOMElement();
    await act(async () => answer({ adjustment: { id: 'd1', items: 3 } }));
    await waitFor(() => expect(screen.getByTestId('stock-target')).toHaveTextContent("Adds to today's adjustment (products: 3)"));
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'epv' } });
    await waitFor(() => expect(screen.getByTestId('stock-target')).toHaveTextContent('Creates a new adjustment'));
    expect(s.today).toHaveBeenLastCalledWith('epv');
  });

  it('warns in the recap when the stock moved since a count, and still sends', async () => {
    saveList('7', [line('A', 10, { mode: 'count', value: 8 }), line('Z', 10, { value: 0 })]);
    render(<StockAdjustmentPage />);
    await waitFor(() => expect(s.live).toHaveBeenCalledTimes(1));
    s.live.mockImplementation(async (ids) => ({ items: ids.map(i => item(i, 9)) }));
    const dialog = await openRecap();
    expect(within(dialog).getByText('9 → 8')).toBeInTheDocument();
    expect(within(dialog).getByText('Stock went from 10 to 9 since the count')).toBeInTheDocument();
    expect(within(dialog).queryByText('eSUN Z')).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send to Zoho' }));
    await waitFor(() => expect(s.send).toHaveBeenCalledWith({
      reason_id: 'prod', lines: [{ item_id: 'A', mode: 'count', value: 8, expected_stock: 9 }],
    }));
    await waitFor(() => expect(screen.queryByLabelText('Counted: eSUN A')).toBeNull());
    expect(await screen.findByText(/Sent to Zoho: Mise en Production/)).toBeInTheDocument();
    expect(localStorage.getItem('fenrir.stockAdjustment.7')).toBe('[]');
  });

  it('refreshes the recap when the stock changed under it, and keeps the list', async () => {
    saveList('7', [line('A', 10)]);
    s.send.mockRejectedValue(new ApiError('x', 409, 'stock_changed', { items: [{ id: 'A', stock: 6 }] }));
    render(<StockAdjustmentPage />);
    const dialog = await openRecap();
    s.live.mockImplementation(async (ids) => ({ items: ids.map(i => item(i, 6)) }));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send to Zoho' }));
    expect(await within(dialog).findByText('6 → 5')).toBeInTheDocument();
    expect(within(dialog).getByRole('alert')).toHaveTextContent('The stock changed in Zoho');
    expect(delta('A')).toBeInTheDocument();
  });

  it.each([
    ['the server cannot tell', new ApiError('x', 409, 'unclear')],
    ['the connection drops', new TypeError('Failed to fetch')],
    ['a proxy answers', new ApiError('Bad gateway', 502)],
  ])('keeps the list and asks to check Zoho when %s', async (_name, error) => {
    saveList('7', [line('A', 10)]);
    s.send.mockRejectedValue(error);
    render(<StockAdjustmentPage />);
    const dialog = await openRecap();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send to Zoho' }));
    await waitFor(() => expect(within(dialog).getByRole('alert')).toHaveTextContent('check it there before sending again'));
    expect(delta('A')).toBeInTheDocument();
  });

  it('sends once on a double tap and locks the list meanwhile', async () => {
    saveList('7', [line('A', 10)]);
    s.send.mockReturnValue(new Promise(() => {}));
    render(<StockAdjustmentPage />);
    const dialog = await openRecap();
    const button = within(dialog).getByRole('button', { name: 'Send to Zoho' });
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(button).toBeDisabled());
    expect(s.send).toHaveBeenCalledTimes(1);
    expect(delta('A')).toBeDisabled();
  });

  it('a reader sees the stock but has nothing to send with', async () => {
    granted = new Set(['stock_adjust:read']);
    saveList('7', [line('A', 10)]);
    render(<StockAdjustmentPage />);
    await waitFor(() => expect(s.live).toHaveBeenCalled());
    expect(screen.queryByRole('button', { name: /^Review/ })).toBeNull();
  });
});
