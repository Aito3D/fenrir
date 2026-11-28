import { describe, it, expect } from 'vitest';
import { http, HttpResponse } from 'msw';
import { render, screen } from '../../utils';
import { server } from '../../mocks/server';
import { EnergyWidget } from '../../../components/stats/EnergyWidget';

const populated = {
  bucket: 'day',
  total_kwh: 3.5,
  total_cost: 0.53,
  cost_per_kwh: 0.15,
  buckets: [
    { period: '2024-06-14', kwh: 1.5 },
    { period: '2024-06-15', kwh: 2.0 },
  ],
  plugs: [
    { plug_id: 1, plug_name: 'X1C Plug', printer_id: 1, total_kwh: 3.5, buckets: [] },
  ],
  warming_up: false,
};

describe('EnergyWidget', () => {
  it('renders totals from the energy history', async () => {
    server.use(
      http.get('/api/v1/smart-plugs/energy/history', () => HttpResponse.json(populated)),
    );
    render(<EnergyWidget dateFrom="2024-06-14" dateTo="2024-06-15" currency="€" totalPrints={7} />);

    expect(await screen.findByText('3.50 kWh')).toBeInTheDocument();
    expect(screen.getByText('€ 0.53')).toBeInTheDocument();
    // 3.5 kWh / 7 prints
    expect(screen.getByText('0.50 kWh')).toBeInTheDocument();
  });

  it('with no range, says it is the last 30 days and drops kWh per print', async () => {
    server.use(
      http.get('/api/v1/smart-plugs/energy/history', () => HttpResponse.json(populated)),
    );
    render(<EnergyWidget currency="€" totalPrints={7} />);

    expect(await screen.findByText('3.50 kWh')).toBeInTheDocument();
    expect(screen.getByText('Last 30 Days')).toBeInTheDocument();
    expect(screen.queryByText('Avg per print')).not.toBeInTheDocument();
  });

  it('drops kWh per print under a user filter: plug energy is the whole shop', async () => {
    server.use(
      http.get('/api/v1/smart-plugs/energy/history', () => HttpResponse.json(populated)),
    );
    render(<EnergyWidget dateFrom="2024-06-14" dateTo="2024-06-15" currency="€" totalPrints={7} createdById={3} />);

    expect(await screen.findByText('3.50 kWh')).toBeInTheDocument();
    expect(screen.queryByText('Avg per print')).not.toBeInTheDocument();
    expect(screen.queryByText('Last 30 Days')).not.toBeInTheDocument();
  });

  it('says so when the request fails, instead of "no smart plugs"', async () => {
    server.use(
      http.get('/api/v1/smart-plugs/energy/history', () => HttpResponse.json({}, { status: 500 })),
    );
    render(<EnergyWidget currency="€" totalPrints={0} />);

    expect(await screen.findByText('Error loading data')).toBeInTheDocument();
    expect(screen.queryByText('No smart plugs with energy monitoring configured')).not.toBeInTheDocument();
  });

  it('shows the no-plugs empty state', async () => {
    render(<EnergyWidget currency="€" totalPrints={0} />);
    expect(
      await screen.findByText('No smart plugs with energy monitoring configured'),
    ).toBeInTheDocument();
  });
});
