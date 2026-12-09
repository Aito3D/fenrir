import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { RevenueStock } from '../../../components/revenue/RevenueStock';
import type { ResultResponse } from '../../../components/revenue/lib/types';

const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
const payload = (o: Partial<ResultResponse> = {}): ResultResponse => ({
  fixedMonthly: 0,
  charges: { labor: 0, fixed: 0, fixedEstimated: 0, fixedGoods: 0, depreciation: 0 },
  months: [],
  costsSince: null,
  breakEven: null,
  filamentGap: null,
  stock: [{ day: '2026-11-08', cost: 800_000, sale: 1_300_000, noCost: 0 }, { day: '2026-12-08', cost: 950_000, sale: 1_500_000, noCost: 1 }],
  stockDetail: {
    day: '2026-12-08',
    byBrand: [{ name: 'SUNLU', items: 2, units: 60, cost: 700_000, sale: 1_100_000 }, { name: '', items: 1, units: 5, cost: 250_000, sale: 400_000 }],
    byNature: [{ name: 'Filaments', items: 3, units: 65, cost: 900_000, sale: 1_400_000 }],
    top: [{ name: 'SUNLU PA12-CF', units: 55, cost: 238_645, sale: 604_725 }],
    noCost: [{ name: 'Bambu Lab TPU 95A', units: 4 }],
  },
  ...o,
});
const show = (p: ResultResponse) => {
  vi.stubGlobal('fetch', vi.fn(async () => json(p)));
  render(<RevenueStock version={0} />);
};

afterEach(() => vi.unstubAllGlobals());

describe('RevenueStock', () => {
  it('shows the stock at cost and at sale price with its change over the history', async () => {
    show(payload());
    expect(await screen.findByText('+150.000 FCP since 08/11/2026')).toBeInTheDocument();
    expect(screen.getByText('950.000 FCP')).toBeInTheDocument();
    expect(screen.getByText('1.500.000 FCP')).toBeInTheDocument();
    expect(screen.getByText('Margin held in stock: 550.000 FCP')).toBeInTheDocument();
    expect(screen.getByRole('img', { name: 'Stock at cost over time' })).toBeInTheDocument();
  });

  it('details the stock by brand and type, its largest lines and the items without a cost', async () => {
    show(payload());
    expect(await screen.findByText('Detail of the stock on 08/12/2026')).toBeInTheDocument();
    const brands = within(screen.getByTestId('stock-by-brand'));
    expect(brands.getByText('SUNLU')).toBeInTheDocument();
    expect(brands.getByText('Not set')).toBeInTheDocument();
    expect(brands.getByText('700.000 FCP')).toBeInTheDocument();
    expect(within(screen.getByTestId('stock-by-nature')).getByText('Filaments')).toBeInTheDocument();
    const row = within(screen.getByRole('table', { name: 'Largest lines' })).getByText('SUNLU PA12-CF').closest('tr')!;
    expect(within(row).getByText('238.645 FCP')).toBeInTheDocument();
    expect(screen.getByText('In stock with no known cost, not counted: 1')).toBeInTheDocument();
    expect(screen.getByText('Bambu Lab TPU 95A · 4')).toBeInTheDocument();
  });

  it('says when no stock value was read yet', async () => {
    show(payload({ stock: [], stockDetail: null }));
    expect(await screen.findByText('The stock value appears after the next read of the Zoho items.')).toBeInTheDocument();
  });
});
