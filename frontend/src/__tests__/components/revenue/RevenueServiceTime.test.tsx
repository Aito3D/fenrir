import { describe, it, expect, vi, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ToastProvider } from '../../../contexts/ToastContext';
import { RevenueServiceTime } from '../../../components/revenue/RevenueServiceTime';

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
const TIME = {
  minutesPerPrint: 15,
  items: [
    { itemId: 'M', name: 'Modelisation3D - Prestation', timed: true, hourlyBase: 4500 },
    { itemId: 'P', name: 'Impression3D - Prestation', timed: false, hourlyBase: null },
  ],
};
function setup(status = 200) {
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => json(status === 200 ? JSON.parse(String(init?.body)) : { detail: 'nope' }, status));
  vi.stubGlobal('fetch', fetchMock);
  const onSaved = vi.fn();
  render(<ToastProvider><RevenueServiceTime time={TIME} onSaved={onSaved} onClose={() => {}} /></ToastProvider>);
  return { fetchMock, onSaved };
}

afterEach(() => vi.unstubAllGlobals());

describe('RevenueServiceTime', () => {
  it('lists the print time and one row per service item', () => {
    setup();
    expect(screen.getByLabelText('Minutes of work per print started')).toHaveValue(15);
    expect(screen.getByRole('switch', { name: 'Sold by the hour · Modelisation3D - Prestation' })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByRole('switch', { name: 'Sold by the hour · Impression3D - Prestation' })).toHaveAttribute('aria-checked', 'false');
    expect(screen.getByLabelText('Hourly base (F) · Modelisation3D - Prestation')).toHaveValue(4500);
  });

  it('saves the edited settings and tells the view to reload', async () => {
    const { fetchMock, onSaved } = setup();
    fireEvent.change(screen.getByLabelText('Minutes of work per print started'), { target: { value: '20' } });
    fireEvent.change(screen.getByLabelText('Hourly base (F) · Modelisation3D - Prestation'), { target: { value: '5000' } });
    fireEvent.click(screen.getByRole('switch', { name: 'Sold by the hour · Impression3D - Prestation' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/v1/revenue/service-time');
    expect(init?.method).toBe('PUT');
    expect(JSON.parse(String(init?.body))).toEqual({
      minutesPerPrint: 20,
      items: { M: { timed: true, hourlyBase: 5000 }, P: { timed: true, hourlyBase: null } },
    });
  });

  it('keeps the form and says so when the save fails', async () => {
    const { onSaved } = setup(422);
    fireEvent.change(screen.getByLabelText('Minutes of work per print started'), { target: { value: '20' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText(/nope/)).toBeInTheDocument();
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByLabelText('Minutes of work per print started')).toHaveValue(20);
  });
});
