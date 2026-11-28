import { describe, it, expect, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { render, screen, waitFor } from '../../utils';
import { server } from '../../mocks/server';
import { setAuthToken } from '../../../api/client';
import { useAuth } from '../../../contexts/AuthContext';
import { FilamentForecastWidget } from '../../../components/stats/FilamentForecastWidget';

// As in the app, where the route guards mount a page only once the user is known.
function AfterAuth() {
  return useAuth().loading ? null : <FilamentForecastWidget />;
}

afterEach(() => setAuthToken(null));

describe('FilamentForecastWidget', () => {
  it('reads the lead time without settings:read (no 403 on /settings/)', async () => {
    setAuthToken('test-token', 'session');
    const settingsCalls: string[] = [];
    server.use(
      http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('*/api/v1/auth/me', () =>
        HttpResponse.json({ id: 1, username: 'viewer', is_admin: false, permissions: ['inventory:forecast_read'] }),
      ),
      http.get('/api/v1/settings/', () => {
        settingsCalls.push('full');
        return HttpResponse.json({ detail: 'Forbidden' }, { status: 403 });
      }),
      http.get('/api/v1/settings/ui-preferences', () => {
        settingsCalls.push('ui');
        return HttpResponse.json({ forecast_global_lead_time_days: 7 });
      }),
      http.get('/api/v1/settings/spoolman', () => HttpResponse.json({ spoolman_enabled: 'false', spoolman_url: '' })),
      http.get('/api/v1/inventory/sku-settings', () => HttpResponse.json([])),
      http.get(/\/api\/v1\/inventory\/usage/, () => HttpResponse.json([])),
    );
    render(<AfterAuth />);

    await waitFor(() => expect(screen.getByText('No spools in inventory')).toBeInTheDocument());
    await waitFor(() => expect(settingsCalls).toContain('ui'));
    expect(settingsCalls).not.toContain('full');
  });
});
