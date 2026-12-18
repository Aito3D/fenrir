import { describe, it, expect, vi, afterEach } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { RevenueServices } from '../../../components/revenue/RevenueServices';
import type { ServicesView } from '../../../components/revenue/lib/types';

const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
const direct = { filament: 0, energy: 0, wear: 0, depreciation: 0, items: 0 };
const payload = (o: Partial<ServicesView> = {}): ServicesView => ({
  month: '2026-11', from: '2026-11-01', to: '2026-11-30', running: false,
  revenue: 1000, charges: 1500, result: -500, per100: 150,
  prevRevenue: 800, prevCharges: 1500, prevResult: -700,
  paidHours: 10, hourlyCost: 120, prints: 4, overAllocated: false,
  unsold: { hours: 5, cost: 600 }, fixed: 100,
  services: [
    { key: 'Impression3D', name: 'Impression3D', revenue: 700, prevRevenue: 500, units: 7, customers: 3, items: [{ itemId: 'P', name: 'Impression3D - Prestation', revenue: 700, units: 7 }],
      topCustomers: [{ name: 'Coral Gardeners', revenue: 400 }], otherCustomers: 2, direct: { ...direct, filament: 200 }, hours: 1, labor: 120, left: 380 },
    { key: 'Modelisation3D', name: 'Modelisation3D', revenue: 300, prevRevenue: 300, units: 4, customers: 1, items: [{ itemId: 'M', name: 'Modelisation3D - Prestation', revenue: 300, units: 4 }],
      topCustomers: [{ name: 'VIPER', revenue: 300 }], otherCustomers: 0, direct, hours: 4, labor: 480, left: -180 },
  ],
  families: [
    { key: 'labor', amount: 1200, prevAmount: 1200, lines: [{ label: 'Simon', detail: '1800 F/h · 6 h', amount: 700, estimated: false }, { label: 'Paul', detail: '', amount: 500, estimated: false }] },
    { key: 'filament', amount: 200, prevAmount: 200, lines: [{ label: '', detail: '', amount: 200, estimated: false }] },
    { key: 'fixed', amount: 100, prevAmount: 100, lines: [{ label: 'Loyer', detail: '613 · 50 %', amount: 100, estimated: true }] },
  ],
  topCustomers: [{ name: 'Coral Gardeners', revenue: 400 }, { name: 'VIPER', revenue: 300 }],
  trend: [{ month: '2026-10', revenue: 800, charges: 1500 }, { month: '2026-11', revenue: 1000, charges: 1500 }],
  time: { minutesPerPrint: 15, items: [] },
  ...o,
});
const show = (p: ServicesView, month: string | null = '2026-11', onMonth = vi.fn()) => {
  const fetchMock = vi.fn(async () => json(p));
  vi.stubGlobal('fetch', fetchMock);
  render(<RevenueServices month={month} onMonth={onMonth} today="2026-12-17" version={0} canManage={false} />);
  return { fetchMock, onMonth };
};
const tile = (label: string) => screen.getByText(label).closest('div')!.parentElement!;

afterEach(() => vi.unstubAllGlobals());

describe('RevenueServices', () => {
  it('shows where the money comes from, where it goes and what is left', async () => {
    const { fetchMock } = show(payload());
    expect(await screen.findByText('Where the money comes from')).toBeInTheDocument();
    expect(String(fetchMock.mock.calls[0][0])).toContain('/api/v1/revenue/services?month=2026-11');
    expect(within(tile('Service revenue')).getByText('1.000 FCP')).toBeInTheDocument();
    expect(within(tile('Service charges')).getByText('1.500 FCP')).toBeInTheDocument();
    expect(within(tile('What is left')).getByText('−500 FCP')).toBeInTheDocument();
    expect(within(tile('For 100 F invoiced')).getByText('150 F spent')).toBeInTheDocument();
  });

  it('lists every service and every charge family, and opens a family on its lines', async () => {
    show(payload());
    const charges = await screen.findByRole('region', { name: 'Where the money goes' });
    const labor = within(charges).getByText('Labour').closest('details')!;
    expect(labor.open).toBe(false);
    fireEvent.click(within(labor).getByText('Labour'));
    expect(within(labor).getByText('Simon')).toBeInTheDocument();
    expect(within(labor).getByText('Paul')).toBeInTheDocument();
    expect(within(charges).getByText('Unknown material')).toBeInTheDocument();
    expect(within(charges).getByText('estimate')).toBeInTheDocument();
    const revenue = screen.getByRole('region', { name: 'Where the money comes from' });
    expect(within(revenue).getByText('Coral Gardeners')).toBeInTheDocument();
    expect(within(revenue).getByText('2 others')).toBeInTheDocument();
  });

  it('ranks the services by what is left, then the unsold time, the fixed costs and the result', async () => {
    show(payload());
    const table = await screen.findByRole('table', { name: 'What brings back the most' });
    const rows = within(table).getAllByRole('row').slice(1).map((r) => r.textContent ?? '');
    expect(within(table).getAllByRole('rowheader').map((h) => h.textContent)).toEqual(['Impression3D', 'Modelisation3D', 'Unsold time', 'Fixed costs', 'Result']);
    expect(rows[2]).toContain('600');
    expect(rows[4]).toContain('−500');
  });

  it('shows no customer when the caller may not see them', async () => {
    show(payload({ topCustomers: null, services: payload().services.map((s) => ({ ...s, topCustomers: null })) }));
    await screen.findByText('Where the money comes from');
    expect(screen.queryByText('Coral Gardeners')).toBeNull();
    expect(screen.queryByText('Largest customers')).toBeNull();
  });

  it('prints no percentage for a month without revenue', async () => {
    show(payload({ revenue: 0, result: -1500, per100: null, services: [] }));
    await screen.findByText('Where the money comes from');
    expect(document.body.textContent).not.toMatch(/NaN|Infinity/);
    expect(within(tile('For 100 F invoiced')).getByText('—')).toBeInTheDocument();
  });

  it('draws no bar for a service a credit note brought below zero', async () => {
    const services = payload().services.map((s, i) => (i === 1 ? { ...s, revenue: -300 } : s));
    show(payload({ services, revenue: 400 }));
    await screen.findByText('Where the money comes from');
    for (const el of document.querySelectorAll<HTMLElement>('[data-bar]')) expect(el.style.width).not.toMatch(/^-/);
  });

  it('says when the settings count more hours than were paid', async () => {
    show(payload({ overAllocated: true }));
    expect(await screen.findByText(/count more hours than were paid/)).toBeInTheDocument();
  });

  it('steps a month at a time, never before the costs began nor after the running month', async () => {
    const { onMonth } = show(payload({ month: '2026-07' }), '2026-07');
    const prev = await screen.findByRole('button', { name: 'Previous month' });
    expect(prev).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Next month' }));
    expect(onMonth).toHaveBeenCalledWith('2026-08');
  });

  it('cannot step past the running month', async () => {
    show(payload({ month: '2026-12', running: true }), null);
    expect(await screen.findByRole('button', { name: 'Next month' })).toBeDisabled();
  });
});

describe('RevenueServices · reload', () => {
  it('reads the month again when the time settings were saved', async () => {
    const fetchMock = vi.fn(async () => json(payload()));
    vi.stubGlobal('fetch', fetchMock);
    const props = { month: '2026-11', onMonth: vi.fn(), today: '2026-12-17', version: 0, canManage: true };
    const { rerender } = render(<RevenueServices {...props} reloadKey={0} />);
    await screen.findByText('Where the money comes from');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    rerender(<RevenueServices {...props} reloadKey={1} />);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it('offers the time settings to those who may change them', async () => {
    const onEditTime = vi.fn();
    vi.stubGlobal('fetch', vi.fn(async () => json(payload())));
    render(<RevenueServices month="2026-11" onMonth={vi.fn()} today="2026-12-17" version={0} canManage onEditTime={onEditTime} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Time' }));
    expect(onEditTime).toHaveBeenCalledWith(payload().time);
  });
});

describe('RevenueServices · review fixes', () => {
  it('compares what is left and each row with the month before', async () => {
    const families = payload().families.map((f) => (f.key === 'labor' ? { ...f, prevAmount: 600 } : f));
    show(payload({ families }));
    const charges = await screen.findByRole('region', { name: 'Where the money goes' });
    expect(within(within(charges).getByText('Labour').closest('details')!).getByText('+100 %')).toBeInTheDocument();
    const revenue = screen.getByRole('region', { name: 'Where the money comes from' });
    expect(within(within(revenue).getByText('Impression3D').closest('details')!).getByText('+40 %')).toBeInTheDocument();
    expect(within(tile('What is left')).getByText(/\+29 % vs the month before/)).toBeInTheDocument();
  });

  it('never shows one month under the label of another while the next one loads', async () => {
    let release: (r: Response) => void = () => {};
    const fetchMock = vi.fn().mockResolvedValueOnce(json(payload())).mockReturnValueOnce(new Promise<Response>((r) => { release = r; }));
    vi.stubGlobal('fetch', fetchMock);
    const props = { onMonth: vi.fn(), today: '2026-12-17', version: 0, canManage: false };
    const { rerender } = render(<RevenueServices {...props} month="2026-11" />);
    await screen.findByText('1.000 FCP');
    rerender(<RevenueServices {...props} month="2026-10" />);
    expect(screen.queryByText('1.000 FCP')).toBeNull();
    release(json(payload({ month: '2026-10', revenue: 800 })));
    expect(await screen.findByText('800 FCP')).toBeInTheDocument();
  });
});
