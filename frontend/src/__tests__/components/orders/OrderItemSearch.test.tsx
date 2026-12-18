/** The counter cart's search field takes a barcode scanned while another control has focus. */
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { OrderItemHit } from '../../../api/client';

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (k: string) => k }) }));
vi.mock('../../../api/client', async (orig) => {
  const mod = await orig<typeof import('../../../api/client')>();
  return { ...mod, api: { searchOrderItems: vi.fn() } };
});
import { api } from '../../../api/client';
import { OrderItemSearch } from '../../../components/orders/OrderItemSearch';

const hit: OrderItemHit = { id: 'B', name: 'Item B', sku: 'ABCD', rate: 100, stock_on_hand: 9, product_type: 'goods' };

function key(k: string, target: EventTarget) {
  const e = new KeyboardEvent('keydown', { key: k, bubbles: true, cancelable: true });
  target.dispatchEvent(e);
  return e;
}

describe('OrderItemSearch (inline)', () => {
  it('adds the scanned item when the scan lands on a focused button, and that button is not pressed', async () => {
    vi.mocked(api.searchOrderItems).mockResolvedValue({ items: [hit] } as never);
    const onAdd = vi.fn();
    const pressed = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <button onClick={pressed}>plus</button>
        <OrderItemSearch orderItemIds={new Set()} currency="XPF" disabled={false} onAdd={onAdd} inline />
      </QueryClientProvider>,
    );
    const plus = screen.getByText('plus');
    plus.focus();
    for (const ch of 'ABCD') key(ch, plus);
    const enter = key('Enter', plus);
    expect(enter.defaultPrevented).toBe(true); // a real Enter would click the focused button
    await waitFor(() => expect(onAdd).toHaveBeenCalledWith(hit));
    expect(api.searchOrderItems).toHaveBeenCalledWith('ABCD');
    expect(pressed).not.toHaveBeenCalled();
  });

  it('drops a second scan made before the first one answered, then unlocks the field', async () => {
    let answer!: (r: { items: OrderItemHit[] }) => void;
    vi.mocked(api.searchOrderItems).mockReset().mockReturnValue(new Promise(r => { answer = r; }) as never);
    const onAdd = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <button>plus</button>
        <OrderItemSearch orderItemIds={new Set()} currency="XPF" disabled={false} onAdd={onAdd} inline />
      </QueryClientProvider>,
    );
    const plus = screen.getByText('plus');
    plus.focus();
    for (const ch of 'ABCD') key(ch, plus);
    key('Enter', plus);
    const input = screen.getByRole('searchbox');
    await waitFor(() => expect(input).toHaveAttribute('readonly'));
    for (const ch of 'WXYZ') key(ch, plus);
    expect(key('Enter', plus).defaultPrevented).toBe(true); // still not a press of the focused button
    answer({ items: [hit] });
    await waitFor(() => expect(onAdd).toHaveBeenCalledWith(hit));
    expect(onAdd).toHaveBeenCalledTimes(1);
    expect(api.searchOrderItems).not.toHaveBeenCalledWith('WXYZ');
    expect(input).not.toHaveAttribute('readonly');
  });

  it('keeps the last results while the search is refined, and Enter waits for the new ones', async () => {
    let answer!: (r: { items: OrderItemHit[] }) => void;
    const other: OrderItemHit = { ...hit, id: 'C', name: 'Item C', sku: 'ABXY' };
    vi.mocked(api.searchOrderItems).mockReset().mockImplementation((q: string) =>
      (q === 'AB' ? Promise.resolve({ items: [other, hit] }) : new Promise(r => { answer = r; })) as never);
    const onAdd = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <OrderItemSearch orderItemIds={new Set()} currency="XPF" disabled={false} onAdd={onAdd} />
      </QueryClientProvider>,
    );
    const input = screen.getByRole('searchbox');
    fireEvent.change(input, { target: { value: 'AB' } });
    await screen.findByText('ABXY');
    fireEvent.change(input, { target: { value: 'ABCD' } });
    await waitFor(() => expect(api.searchOrderItems).toHaveBeenCalledWith('ABCD'));
    expect(screen.getByText('ABXY')).toBeInTheDocument(); // the old list stays up meanwhile
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onAdd).not.toHaveBeenCalled(); // not the top of the old list
    answer({ items: [hit] });
    await waitFor(() => expect(onAdd).toHaveBeenCalledWith(hit));
    expect(onAdd).toHaveBeenCalledTimes(1);
  });
});
