import { useEffect, useState } from 'react';
import { describe, it, expect, afterEach, beforeEach, beforeAll, afterAll, vi } from 'vitest';
import i18n, { LOCALE_LOADERS } from '../../i18n';
import { fireEvent, screen, within, waitFor, render as rtlRender } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { delay, http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AitoTrackPage } from '../../pages/AitoTrackPage';
import { resetI18nDeadlineForTests, useI18nSettleDeadline } from '../../hooks/useTrackingLanguage';
import { renderHook, act } from '@testing-library/react';
import { I18N_ENGLISH_EXTRA_MS, I18N_SETTLE_TIMEOUT_MS } from '../../utils/trackingShell';
import type { AitoTracking } from '../../api/client';

// `ready` (react-i18next's bundle-loaded flag) is only ever false for a real
// instant in this suite — copied from AitoTrackEntryPage.test.tsx's same
// override, which explains why: the fr chunk this file forces via
// `beforeAll` below is fully loaded before any test runs. Pin it to exercise
// the "locale chunk never settles" case (T-018) deterministically.
let readyOverride: boolean | null = null;
const readyOverrideListeners = new Set<() => void>();
function setReadyOverride(value: boolean | null) {
  readyOverride = value;
  readyOverrideListeners.forEach((listener) => listener());
}
vi.mock('../../hooks/useTrackingLanguage', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../hooks/useTrackingLanguage')>();
  return {
    ...actual,
    useTrackingLanguage: (...args: Parameters<typeof actual.useTrackingLanguage>) => {
      const real = actual.useTrackingLanguage(...args);
      const [, forceRender] = useState(0);
      useEffect(() => {
        const listener = () => forceRender((n) => n + 1);
        readyOverrideListeners.add(listener);
        return () => {
          readyOverrideListeners.delete(listener);
        };
      }, []);
      return readyOverride === null ? real : { ...real, ready: readyOverride };
    },
  };
});

// Copied from StreamOverlayPage.test.tsx's renderOverlayPage: a standalone
// page needs no ThemeProvider/AuthProvider/ToastProvider — it's public and
// has no app chrome — just the router and a fresh QueryClient per render.
function renderAt(token: string) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });

  const utils = rtlRender(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[`/t/${token}`]}>
        <Routes>
          <Route path="/t/:token" element={<AitoTrackPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...utils, queryClient };
}

const FIXTURE: AitoTracking = {
  column: 'print',
  tasks: [{ title: 'Support GoPro', quantity: null }, { title: 'Pièce 2', quantity: 2 }],
  // Deliberately absurd year: this fixture is the FUTURE-due-date case.
  // `etaCopy` flips a passed date to "estimation updating" — the case
  // 'shows the missing-date and passed-date wordings...' covers with its own
  // 2000-01-01 — so a plausible near date here is a time bomb. This one was
  // 2026-09-20 and broke CI at midnight on the 21st, on a commit that had
  // nothing to do with it. A date here must outlive the repo, not the sprint.
  due_date: '2099-09-20', shipping: null, done_at: null,
  invoice: null, payment: null, reference: 'EST-000142', updated_at: '2026-09-03T21:05:00', accepted: false,
};

function mockTrack(body: AitoTracking | null) {
  server.use(
    // A code no card has is asked as a sales order next: unknown there too, unless a test says otherwise.
    http.get('/api/v1/order-board/track/:token', () => HttpResponse.json({ detail: 'Lien introuvable' }, { status: 404 })),
    http.get('/api/v1/aito/track/:token', () =>
      body ? HttpResponse.json(body) : HttpResponse.json({ detail: 'Lien introuvable' }, { status: 404 }),
    ),
  );
}

// The page speaks the app's i18n; the assertions below are French, the
// shop's language, so pin it for the file (jsdom's navigator is en-US).
beforeAll(() => i18n.changeLanguage('fr'));
afterAll(() => i18n.changeLanguage('en'));
afterEach(() => {
  setReadyOverride(null);
  resetI18nDeadlineForTests();
});

describe('AitoTrackPage', () => {
  const originalTitle = document.title;
  afterEach(async () => {
    document.title = originalTitle;
    await i18n.changeLanguage('fr');
  });

  it('renders the logo, reference, rail, hero state with the date and update line, and the parts', async () => {
    mockTrack(FIXTURE);
    renderAt('tok');
    expect(await screen.findByRole('heading', { level: 2, name: 'En fabrication' })).toBeInTheDocument();
    expect(screen.getByText('Nous préparons actuellement vos pièces.')).toBeInTheDocument();
    expect(screen.getByRole('img', { name: 'Aito3D' })).toBeInTheDocument();
    expect(screen.getByText('Devis n° EST-000142')).toBeInTheDocument();
    const state = screen.getByTestId('track-state');
    expect(within(state).getByText('Disponibilité estimée')).toBeInTheDocument();
    expect(within(state).getByText('20 septembre 2099')).toBeInTheDocument();
    expect(within(state).getByText(/^Mis à jour le 3 septembre à \d{2}:\d{2}$/)).toBeInTheDocument();
    expect(screen.getByText('Support GoPro')).toBeInTheDocument();
    expect(screen.getByText('Pièce 2')).toBeInTheDocument();
    expect(screen.getByText('×2')).toBeInTheDocument();
    expect(screen.getByTestId('track-stage-print')).toHaveAttribute('aria-current', 'step');
    expect(screen.getByTestId('track-stage-devis')).toHaveAttribute('data-state', 'done');
    expect(screen.getByTestId('track-stage-finish')).toHaveAttribute('data-state', 'todo');
    expect(screen.getByTestId('track-stage-done')).toHaveTextContent('Récupérée');
    expect(screen.getByText('Étape 5 sur 7')).toBeInTheDocument();
    expect(screen.getByTestId('track-stage-scan')).toHaveTextContent('Scan 3D');
    expect(document.title).toBe('Suivi de commande · Aito 3D');
    expect(document.documentElement.lang).toBe('fr');
    expect(document.title).toBe('Suivi de commande · Aito 3D');
    // Contact lives in the footer only — once on the card, not under the
    // logo. (The shop panel beside the card repeats it as a contact row.)
    const card = screen.getByTestId('track-footer').closest('.track-card')!;
    expect(within(card as HTMLElement).getAllByText(/contact@aito3d\.fr/)).toHaveLength(1);
    expect(screen.queryByTestId('track-invoice')).not.toBeInTheDocument();
  });

  it('omits the reference line and the date when absent', async () => {
    mockTrack({ ...FIXTURE, column: 'devis', reference: null, due_date: null });
    renderAt('noref');
    expect(await screen.findByRole('heading', { level: 2, name: 'Devis en préparation' })).toBeInTheDocument();
    expect(screen.queryByText(/Devis n°/)).not.toBeInTheDocument();
    expect(screen.queryByText('Disponibilité estimée')).not.toBeInTheDocument();
  });

  it('shows the to-be-shipped and picked-up variants, naming the last stage accordingly', async () => {
    // A shipping order in Done WITHOUT a waybill has not left yet as far as
    // the client can tell: the rail stays on "Prête" and the card promises
    // the shipment rather than claiming it.
    mockTrack({ ...FIXTURE, column: 'done', due_date: null, shipping: { island: 'Rangiroa', service: 'Livraison Avion Tuamotu', lta: null } });
    const { unmount } = renderAt('a');
    expect(await screen.findByRole('heading', { level: 2, name: 'Votre commande va être expédiée' })).toBeInTheDocument();
    expect(screen.getByTestId('track-stage-done')).toHaveTextContent('Expédiée');
    expect(screen.getByTestId('track-stage-done')).toHaveAttribute('data-state', 'todo');
    expect(screen.getByTestId('track-stage-finish')).toHaveAttribute('aria-current', 'step');
    expect(screen.getByText('Étape 6 sur 7')).toBeInTheDocument();
    expect(screen.getByText("Vers Rangiroa par Livraison Avion Tuamotu. Le n° LTA s'affichera ici dès le dépôt.")).toBeInTheDocument();
    expect(screen.queryByText(/N° LTA \d/)).not.toBeInTheDocument();
    unmount();
    mockTrack({ ...FIXTURE, column: 'done', due_date: null, done_at: '2026-09-01T18:20:00' });
    renderAt('b');
    expect(await screen.findByRole('heading', { level: 2, name: 'Récupérée' })).toBeInTheDocument();
    expect(screen.getByText(/Le 1 septembre 2026/)).toBeInTheDocument();
  });

  it('a ready order with a shipment never tells the client to collect it from the shop', async () => {
    mockTrack({ ...FIXTURE, column: 'finish', due_date: null, shipping: { island: 'Rangiroa', service: 'Livraison Avion Tuamotu', lta: null } });
    renderAt('ready-ship');
    expect(await screen.findByRole('heading', { level: 2, name: 'Votre commande va être expédiée' })).toBeInTheDocument();
    expect(screen.queryByText(/récupérer au magasin/)).not.toBeInTheDocument();
  });

  // The waybill number is the one thing the client needs at the Air Tahiti
  // freight counter — and typing it is what makes the order "shipped": the
  // rail reaches its last node even while the card still sits in Finish.
  it('the LTA number makes the order shipped and is quoted verbatim, whichever column the card is in', async () => {
    const shipping = { island: 'Rangiroa', service: 'Livraison Avion Tuamotu', lta: '123-4567 8901' };
    mockTrack({ ...FIXTURE, column: 'finish', due_date: null, shipping });
    const { unmount } = renderAt('a');
    expect(await screen.findByRole('heading', { level: 2, name: 'Expédiée' })).toBeInTheDocument();
    expect(screen.getByText('Vers Rangiroa par Livraison Avion Tuamotu. N° LTA 123-4567 8901.')).toBeInTheDocument();
    expect(screen.getByTestId('track-stage-done')).toHaveAttribute('aria-current', 'step');
    expect(screen.getByText('Étape 7 sur 7')).toBeInTheDocument();
    expect(screen.getByTestId('track-check')).toHaveClass('animate-track-check');
    expect(screen.getByTestId('track-state')).toHaveClass('animate-track-halo');
    unmount();
    mockTrack({ ...FIXTURE, column: 'done', due_date: null, shipping });
    renderAt('b');
    expect(await screen.findByRole('heading', { level: 2, name: 'Expédiée' })).toBeInTheDocument();
    expect(screen.getByTestId('track-stage-done')).toHaveAttribute('aria-current', 'step');
  });

  it('shows the invoice card without any amount when the server sends none, with terms behind its button', async () => {
    for (const [invoice, text, hasTerms] of [
      ['paid', 'Facture réglée', false],
      ['unpaid', 'Facture à régler', true],
      ['overdue', 'Facture en retard', true],
    ] as const) {
      mockTrack({ ...FIXTURE, invoice });
      const { unmount } = renderAt(`inv-${invoice}`);
      const box = await screen.findByTestId('track-invoice');
      expect(box).toHaveAttribute('data-state', invoice);
      expect(box).toHaveTextContent(text);
      // No `balance` in the payload, no amount: the card itself carries no
      // digit (the payment panel with the IBAN and RIB lives outside it).
      expect(box.textContent).not.toMatch(/\d/);
      const toggle = within(box).queryByRole('button', { name: 'Voir les modalités' });
      expect(!!toggle).toBe(hasTerms);
      // The panel is mounted next to the card whenever there is something
      // to pay; closed means out of the accessibility tree and the tab
      // order, not absent.
      const panel = screen.queryByTestId('track-panel-pay');
      expect(!!panel).toBe(hasTerms);
      if (toggle && panel) {
        const terms = within(panel).getByTestId('track-payment-methods');
        expect(within(terms).getByText('FR76 1746 9000 3120 6624 2000 041')).toBeInTheDocument();
        // The quote number is the transfer reference, a row of its own.
        expect(within(terms).getByText('Motif du virement')).toBeInTheDocument();
        expect(within(terms).getByText('EST-000142')).toBeInTheDocument();
        expect(panel).toHaveAttribute('aria-hidden', 'true');
        expect(panel).toHaveAttribute('inert');
        expect(terms).not.toHaveClass('animate-rise');
        expect(toggle).toHaveAttribute('aria-expanded', 'false');
        expect(toggle).toHaveAttribute('aria-controls', panel.id);
        await userEvent.click(toggle);
        expect(panel).toHaveAttribute('aria-hidden', 'false');
        expect(panel).not.toHaveAttribute('inert');
        expect(terms).toHaveClass('animate-rise');
        expect(toggle).toHaveAttribute('aria-expanded', 'true');
        await userEvent.click(toggle);
        expect(panel).toHaveAttribute('aria-hidden', 'true');
        expect(terms).not.toHaveClass('animate-rise');
      }
      unmount();
    }
  });

  it('renders the invalid-link line on a 404, never a login screen', async () => {
    mockTrack(null);
    renderAt('gone');
    expect(await screen.findByRole('heading', { level: 1, name: "Ce lien de suivi n'est plus valide" })).toBeInTheDocument();
    expect(screen.queryByText(/Vos pièces/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/password|mot de passe/i)).not.toBeInTheDocument();
  });

  it('keeps the skeleton up while an unknown code is asked as a sales order, never an empty card', async () => {
    let answer: (() => void) | undefined;
    server.use(
      http.get('/api/v1/aito/track/:token', () => HttpResponse.json({ detail: 'Lien introuvable' }, { status: 404 })),
      http.get('/api/v1/order-board/track/:token', () =>
        new Promise<Response>((resolve) => {
          answer = () => resolve(HttpResponse.json({ detail: 'Lien introuvable' }, { status: 404 }));
        }),
      ),
    );
    const { container } = renderAt('gone');
    await waitFor(() => expect(answer).toBeDefined());
    expect(container.querySelector('main [aria-hidden="true"]')).not.toBeNull(); // CardSkeleton
    answer!();
    expect(await screen.findByTestId('track-invalid')).toBeInTheDocument();
  });

  it('puts the payment card above the parts, and renders no empty block for an unpaid payment without a link', async () => {
    mockTrack({ ...FIXTURE, accepted: true, payment: { state: 'unpaid', url: 'https://pay.example/x', deposit: false } });
    const first = renderAt('tok');
    const block = await screen.findByTestId('track-payment-block');
    const parts = screen.getByText('Vos pièces');
    expect(block.compareDocumentPosition(parts) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    first.unmount();

    mockTrack({ ...FIXTURE, accepted: true, payment: { state: 'unpaid', url: null, deposit: false } });
    renderAt('tok2');
    await screen.findByText('Vos pièces');
    expect(screen.queryByTestId('track-payment-block')).not.toBeInTheDocument();
  });

  it('on a phone, an open panel is a modal sheet: the card goes inert behind it', async () => {
    const original = window.matchMedia;
    window.matchMedia = ((query: string) => ({
      matches: query === '(max-width: 1119px)',
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    })) as typeof window.matchMedia;
    try {
      mockTrack(FIXTURE);
      renderAt('tok');
      const card = (await screen.findByTestId('track-footer')).closest('.track-card')!;
      expect(card).not.toHaveAttribute('inert');
      fireEvent.click(screen.getByRole('button', { name: /Nous trouver|Où nous trouver/ }));
      await waitFor(() => expect(card).toHaveAttribute('inert'));
      expect(screen.getByTestId('track-panel-shop')).toHaveAttribute('aria-modal', 'true');
    } finally {
      window.matchMedia = original;
    }
  });

  it('shows the missing-date and passed-date wordings instead of a stale or fake date', async () => {
    mockTrack({ ...FIXTURE, column: 'scan', due_date: null });
    const { unmount } = renderAt('soon');
    expect(await screen.findByText('Nous vous communiquerons une date dès que possible.')).toBeInTheDocument();
    unmount();
    mockTrack({ ...FIXTURE, column: 'print', due_date: '2000-01-01' });
    renderAt('late');
    expect(await screen.findByText('Estimation en cours de mise à jour')).toBeInTheDocument();
    expect(screen.queryByText(/2000/)).not.toBeInTheDocument();
  });

  it('collapses a long parts list behind a button', async () => {
    const tasks = Array.from({ length: 11 }, (_, i) => ({ title: `Pièce ${i + 1}`, quantity: null }));
    mockTrack({ ...FIXTURE, tasks });
    renderAt('many');
    await screen.findByText('Pièce 1');
    expect(screen.queryByText('Pièce 7')).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Voir les 11 pièces' }));
    expect(screen.getByText('Pièce 11')).toBeInTheDocument();
  });

  it('does not fold a parts list at or under the fold threshold', async () => {
    const tasks = Array.from({ length: 7 }, (_, i) => ({ title: `Pièce ${i + 1}`, quantity: null }));
    mockTrack({ ...FIXTURE, tasks });
    renderAt('seven');
    await screen.findByText('Pièce 1');
    expect(screen.getByText('Pièce 7')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Voir les .* pièces/ })).not.toBeInTheDocument();
  });

  it('offers a retry on a server error and a dedicated page on 404', async () => {
    let calls = 0;
    server.use(http.get('/api/v1/aito/track/:token', () => (++calls === 1 ? HttpResponse.error() : HttpResponse.json(FIXTURE))));
    renderAt('flaky');
    expect(await screen.findByText('Impossible de charger le suivi pour le moment.')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Réessayer' }));
    expect(await screen.findByRole('heading', { level: 2, name: 'En fabrication' })).toBeInTheDocument();

    mockTrack(null);
    const { unmount } = renderAt('gone');
    expect(await screen.findByRole('heading', { level: 1, name: "Ce lien de suivi n'est plus valide" })).toBeInTheDocument();
    expect(screen.getByText(/nous vous enverrons un nouveau lien/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Réessayer' })).not.toBeInTheDocument();
    unmount();
  });

  it('tells a throttled client to wait rather than to try again at once', async () => {
    mockTrack(null);
    server.use(http.get('/api/v1/aito/track/:token', () => HttpResponse.json({ detail: 'Trop de tentatives' }, { status: 429 })));
    renderAt('throttled');
    expect(await screen.findByText('Trop de tentatives. Patientez une minute.')).toBeInTheDocument();
    expect(screen.queryByText('Impossible de charger le suivi pour le moment.')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Réessayer' })).toBeInTheDocument();
  });

  it('shows the retry being heard, and re-delivers the message when it fails again', async () => {
    let calls = 0;
    server.use(
      http.get('/api/v1/aito/track/:token', async () => {
        calls += 1;
        await delay(300); // long enough for the in-flight state to be observed
        return HttpResponse.error();
      }),
    );
    renderAt('down');
    const first = await screen.findByTestId('track-error');
    // The message and its button fade in as ONE block: the class is on the
    // wrapper, and the button is inside it, not popping in beside it.
    const block = screen.getByTestId('track-error-block');
    expect(block).toHaveClass('animate-track-fade');
    expect(first).not.toHaveClass('animate-track-fade');
    const retry = screen.getByRole('button', { name: 'Réessayer' });
    expect(block).toContainElement(retry);
    expect(retry).toBeEnabled();
    await userEvent.click(retry);
    // While the retry is in flight the message stays put (no skeleton
    // flash) and the button is out of action and says so.
    const busy = await screen.findByRole('button', { name: 'Nouvel essai…' });
    expect(busy).toBeDisabled();
    expect(busy).toHaveClass('disabled:opacity-60');
    expect(screen.getByTestId('track-error')).toBe(first);
    expect(document.querySelector('.motion-safe\\:animate-pulse')).toBeNull();
    // The second failure remounts the message (keyed on the failure), so the
    // same words fade in again rather than sitting frozen.
    const again = await screen.findByRole('button', { name: 'Réessayer' });
    expect(again).toBeEnabled();
    expect(calls).toBe(2);
    expect(screen.getByTestId('track-error')).not.toBe(first);
    expect(screen.getByTestId('track-error-block')).not.toBe(block);
    expect(screen.getByTestId('track-error-block')).toHaveClass('animate-track-fade');
  });

  // T-086: a client on a flaky connection whose request is accepted but
  // never answered used to leave the skeleton pulsing forever — no error
  // text, no Réessayer, nothing but a reload. The query now aborts after
  // the same 10 s deadline AitoTrackEntryPage's identical check already
  // uses, landing on the existing retryable error branch.
  it('aborts a hung request after the deadline and lands on the retryable error state', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let calls = 0;
      server.use(
        http.get('/api/v1/aito/track/:token', async () => {
          calls += 1;
          await delay('infinite');
          return HttpResponse.json(FIXTURE);
        }),
      );
      renderAt('hung');
      // Comfortably inside the deadline: still the skeleton, no error yet.
      await vi.advanceTimersByTimeAsync(9_000);
      expect(screen.queryByTestId('track-error')).not.toBeInTheDocument();
      expect(document.querySelector('.motion-safe\\:animate-pulse')).not.toBeNull();
      // Cross the deadline: the abort fires and the catch takes over.
      await vi.advanceTimersByTimeAsync(1_001);
      await waitFor(() => expect(screen.getByTestId('track-error')).toBeInTheDocument());
      expect(screen.getByRole('button', { name: 'Réessayer' })).toBeInTheDocument();
      expect(calls).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  // T-018: the i18n `ready` flag guarding `settled` has the same failure
  // mode as the hung request above — a stalled locale chunk that never
  // errors — but no deadline used to exist for it, so it hid data that had
  // already landed in the query cache behind a skeleton forever. It now
  // gets the same 10 s deadline as the request itself.
  it('settles past the i18n deadline even if the locale chunk never becomes ready, revealing data already in hand', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      setReadyOverride(false);
      mockTrack(FIXTURE);
      renderAt('stalled-i18n');
      // The tracking data lands almost immediately, but `ready` never does:
      // still the skeleton, not the content, well inside the deadline.
      await vi.advanceTimersByTimeAsync(9_000);
      expect(screen.queryByTestId('track-content')).not.toBeInTheDocument();
      // CardSkeleton's two blocks are the only elements sharing this exact
      // class (the rail's own pulsing dot, present once content renders,
      // does not), so it stays a reliable "skeleton is up" probe even after
      // the content (which also pulses) has appeared.
      expect(document.querySelector('.bg-aito-line\\/60')).not.toBeNull();
      // Cross the deadline: `settled` flips true on its own even though
      // `ready` is still pinned false, and the already-landed data appears
      // — no error, no Réessayer, because the request itself succeeded.
      await vi.advanceTimersByTimeAsync(1_001);
      await waitFor(() => expect(screen.getByTestId('track-content')).toBeInTheDocument());
      expect(screen.getByRole('heading', { level: 2, name: 'En fabrication' })).toBeInTheDocument();
      expect(screen.queryByTestId('track-error')).not.toBeInTheDocument();
      expect(document.querySelector('.bg-aito-line\\/60')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  // T-057: a deadline already settled on /t must not restart on /t/<code>.
  it('shows the order at once when the deadline already settled earlier in the page session', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const entry = renderHook(() => useI18nSettleDeadline());
      await act(async () => {
        await vi.advanceTimersByTimeAsync(I18N_SETTLE_TIMEOUT_MS + 1);
      });
      entry.unmount();
      setReadyOverride(false);
      mockTrack(FIXTURE);
      renderAt('after-entry');
      await vi.advanceTimersByTimeAsync(1_000);
      await waitFor(() => expect(screen.getByTestId('track-content')).toBeInTheDocument());
    } finally {
      vi.useRealTimers();
    }
  });

  it('clears the deadline timer on a normal success, so no stray abort follows it', async () => {
    // Timer-count assertions are unreliable here (React's own scheduler can
    // leave unrelated timers pending), so pin the exact 10 s deadline timer
    // instead: it must be armed on the request and cleared once it settles.
    const setSpy = vi.spyOn(window, 'setTimeout');
    const clearSpy = vi.spyOn(window, 'clearTimeout');
    mockTrack(FIXTURE);
    renderAt('fast');
    await screen.findByRole('heading', { level: 2, name: 'En fabrication' });
    const call = setSpy.mock.calls.find(([, ms]) => ms === 10_000);
    expect(call).toBeDefined();
    const timerId = setSpy.mock.results[setSpy.mock.calls.indexOf(call!)].value;
    expect(clearSpy.mock.calls.some(([id]) => id === timerId)).toBe(true);
    setSpy.mockRestore();
    clearSpy.mockRestore();
  });

  // T-110: the deadline timer is only one of the two cancellation sources
  // the queryFn composes (see the comment above it in AitoTrackPage.tsx) —
  // TanStack's own signal, which fires when the last observer unmounts, is
  // the other. Prove it actually reaches the network request, not just the
  // page's own controller.
  it('aborts the in-flight request when the page unmounts, via TanStack\'s own signal', async () => {
    let requestSignal: AbortSignal | undefined;
    server.use(
      http.get('/api/v1/aito/track/:token', async ({ request }) => {
        requestSignal = request.signal;
        await delay('infinite');
        return HttpResponse.json(FIXTURE);
      }),
    );
    const { unmount } = renderAt('unmount-me');
    await waitFor(() => expect(requestSignal).toBeDefined());
    expect(requestSignal!.aborted).toBe(false);
    unmount();
    await waitFor(() => expect(requestSignal!.aborted).toBe(true));
  });

  // T-110: the other cancellation source — a refetch superseding a request
  // still in flight — must also abort the superseded request's signal, not
  // just leave it to resolve into a discarded update.
  it('aborts the superseded request\'s signal when a later refetch replaces it', async () => {
    let calls = 0;
    let secondRequestSignal: AbortSignal | undefined;
    server.use(
      http.get('/api/v1/aito/track/:token', async ({ request }) => {
        calls += 1;
        if (calls === 2) {
          secondRequestSignal = request.signal;
          await delay('infinite');
        }
        return HttpResponse.json(FIXTURE);
      }),
    );
    const { queryClient } = renderAt('supersede');
    // The first fetch (on mount) resolves normally, giving the query data —
    // `cancelRefetch` (the default) only cancels an in-flight fetch once
    // there is already data to fall back on (see query-core's `fetch`).
    await screen.findByRole('heading', { level: 2, name: 'En fabrication' });
    // The second fetch hangs; capture its request signal before superseding it.
    const second = queryClient.refetchQueries({ queryKey: ['aito-track', 'supersede'] });
    await waitFor(() => expect(secondRequestSignal).toBeDefined());
    expect(secondRequestSignal!.aborted).toBe(false);
    // A third refetch, triggered while the second is still hung, supersedes
    // it — the second request's signal must abort.
    const third = queryClient.refetchQueries({ queryKey: ['aito-track', 'supersede'] });
    await waitFor(() => expect(secondRequestSignal!.aborted).toBe(true));
    await Promise.all([second, third]);
  });

  it('exposes the timeline to assistive tech and lists the steps on demand', async () => {
    mockTrack(FIXTURE);
    renderAt('a11y');
    await screen.findByRole('heading', { level: 2, name: 'En fabrication' });
    expect(screen.getByText('Étape 5 sur 7 — Fabrication')).toBeInTheDocument(); // visually hidden
    // Closed: the list is mounted (for the collapse) but hidden from AT.
    expect(screen.queryByRole('list', { name: 'Détail des étapes' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Voir les étapes' }));
    const list = screen.getByRole('list', { name: 'Détail des étapes' });
    expect(within(list).getAllByRole('listitem')).toHaveLength(7);
    expect(within(list).getAllByRole('listitem')[0]).toHaveClass('animate-rise');
    // The label follows the state: it now offers to close.
    const hide = screen.getByRole('button', { name: 'Masquer les étapes' });
    expect(hide).toHaveAttribute('aria-expanded', 'true');
    await userEvent.click(hide);
    expect(screen.queryByRole('list', { name: 'Détail des étapes' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Voir les étapes' })).toHaveAttribute('aria-expanded', 'false');
  });
});

describe('AitoTrackPage first-load choreography', () => {
  it('plays the entrance on the first data only, timed from the current node', async () => {
    mockTrack(FIXTURE); // column print → rail index 4
    renderAt('motion');
    await screen.findByRole('heading', { level: 2, name: 'En fabrication' });
    expect(screen.getByTestId('track-content')).toHaveClass('animate-track-fade');
    const state = screen.getByTestId('track-state');
    expect(state).toHaveClass('animate-rise');
    expect(state.style.animationDelay).toBe(`${80 + 4 * 90 + 260}ms`);
    expect(state).not.toHaveClass('animate-track-halo');
    // Done marks pop, the current node lands, todo nodes stay still.
    expect(screen.getByTestId('track-stage-devis').querySelector('.animate-track-pop')).not.toBeNull();
    expect(screen.getByTestId('track-stage-print').querySelector('.animate-track-land')).not.toBeNull();
    expect(screen.getByTestId('track-stage-finish').querySelector('[class*="animate-track"]')).toBeNull();
    // The parts cascade after the state card.
    const first = screen.getByText('Support GoPro').closest('li')!;
    expect(first).toHaveClass('animate-rise');
    expect(first.style.animationDelay).toBe(`${80 + 4 * 90 + 260 + 250}ms`);
  });

  it('draws the last check and fires the halo once the order is over', async () => {
    mockTrack({ ...FIXTURE, column: 'done', done_at: '2026-09-01T08:00:00' });
    renderAt('over');
    await screen.findByRole('heading', { level: 2, name: 'Récupérée' });
    expect(screen.getByTestId('track-check')).toHaveClass('animate-track-check');
    const state = screen.getByTestId('track-state');
    expect(state).toHaveClass('animate-track-halo');
    expect(state.style.getPropertyValue('--track-halo-delay')).toBe(`${80 + 6 * 90 + 260 + 280}ms`);
  });

  it('walks only the new ground when a refetch brings a later stage', async () => {
    let column: AitoTracking['column'] = 'print';
    server.use(http.get('/api/v1/aito/track/:token', () => HttpResponse.json({ ...FIXTURE, column })));
    const { queryClient } = renderAt('adv');
    await screen.findByRole('heading', { level: 2, name: 'En fabrication' });
    // The order advances while the tab is open: print (4) → finish (5).
    column = 'finish';
    await queryClient.refetchQueries({ queryKey: ['aito-track', 'adv'] });
    await screen.findByRole('heading', { level: 2, name: 'Votre commande est prête' });
    // Not the first entrance any more…
    expect(screen.getByTestId('track-content')).not.toHaveAttribute('data-entrance');
    // …but the rail replays from the old current node: it pops as done, the
    // new current lands one beat later, everything before stays still.
    expect(screen.getByTestId('track-stage-print').querySelector('.animate-track-pop')).not.toBeNull();
    expect(screen.getByTestId('track-stage-finish').querySelector('.animate-track-land')).not.toBeNull();
    expect(screen.getByTestId('track-stage-model').querySelector('[class*="animate-track"]')).toBeNull();
    expect(screen.getByTestId('track-stage-devis').querySelector('[class*="animate-track"]')).toBeNull();
    // The state card rises on the advance clock: origin 4, current 5.
    const state = screen.getByTestId('track-state');
    expect(state).toHaveClass('animate-rise');
    expect(state.style.animationDelay).toBe(`${80 + 1 * 90 + 260}ms`);
    // The parts did not change and do not move again.
    expect(screen.getByText('Support GoPro').closest('li')).not.toHaveClass('animate-rise');
    // A step re-opened: the column goes back, nothing is celebrated.
    column = 'model';
    await queryClient.refetchQueries({ queryKey: ['aito-track', 'adv'] });
    await screen.findByRole('heading', { level: 2, name: 'En fabrication' });
    expect(screen.getByTestId('track-state')).not.toHaveClass('animate-rise');
    expect(screen.getByTestId('track-stage-model').querySelector('[class*="animate-track"]')).toBeNull();
  });

  it('a waybill arriving while the page is open walks the rail from Prête to Expédiée and fires the halo', async () => {
    let lta: string | null = null;
    server.use(
      http.get('/api/v1/aito/track/:token', () =>
        HttpResponse.json({ ...FIXTURE, column: 'finish', due_date: null, shipping: { island: 'Rangiroa', service: 'Livraison Avion Tuamotu', lta } }),
      ),
    );
    const { queryClient } = renderAt('lta-adv');
    await screen.findByRole('heading', { level: 2, name: 'Votre commande va être expédiée' });
    // The operator types the LTA on the shipping card; the column does not move.
    lta = '123-4567 8901';
    await queryClient.refetchQueries({ queryKey: ['aito-track', 'lta-adv'] });
    await screen.findByRole('heading', { level: 2, name: 'Expédiée' });
    expect(screen.getByTestId('track-stage-finish').querySelector('.animate-track-pop')).not.toBeNull();
    expect(screen.getByTestId('track-stage-done').querySelector('.animate-track-land')).not.toBeNull();
    expect(screen.getByTestId('track-stage-print').querySelector('[class*="animate-track"]')).toBeNull();
    const state = screen.getByTestId('track-state');
    expect(state).toHaveClass('animate-rise');
    expect(state).toHaveClass('animate-track-halo');
    expect(state.style.getPropertyValue('--track-halo-delay')).toBe(`${80 + 1 * 90 + 260 + 280}ms`);
    expect(screen.getByTestId('track-check')).toHaveClass('animate-track-check');
  });

  it('fires the halo when the advance lands on done', async () => {
    let column: AitoTracking['column'] = 'finish';
    server.use(http.get('/api/v1/aito/track/:token', () => HttpResponse.json({ ...FIXTURE, column, due_date: null })));
    const { queryClient } = renderAt('over-adv');
    await screen.findByRole('heading', { level: 2, name: 'Votre commande est prête' });
    column = 'done';
    await queryClient.refetchQueries({ queryKey: ['aito-track', 'over-adv'] });
    await screen.findByRole('heading', { level: 2, name: 'Terminée' });
    const state = screen.getByTestId('track-state');
    expect(state).toHaveClass('animate-track-halo');
    expect(state.style.getPropertyValue('--track-halo-delay')).toBe(`${80 + 1 * 90 + 260 + 280}ms`);
    expect(screen.getByTestId('track-check')).toHaveClass('animate-track-check');
  });

  it('fades and rises the invalid-link page in like every other state', async () => {
    mockTrack(null);
    renderAt('gone-motion');
    const title = await screen.findByRole('heading', { level: 1, name: "Ce lien de suivi n'est plus valide" });
    expect(screen.getByTestId('track-invalid')).toHaveClass('animate-track-fade');
    expect(title).toHaveClass('animate-rise');
    expect(title.style.animationDelay).toBe('0ms');
    expect(screen.getByText(/nous vous enverrons un nouveau lien/).style.animationDelay).toBe('60ms');
    const link = screen.getByRole('link', { name: 'Saisir un code de suivi' });
    expect(link).toHaveClass('animate-rise');
    expect(link.style.animationDelay).toBe('120ms');
  });

  it('rises only the newly revealed parts when the fold opens', async () => {
    const tasks = Array.from({ length: 11 }, (_, i) => ({ title: `Pièce ${i + 1}`, quantity: null }));
    mockTrack({ ...FIXTURE, tasks });
    renderAt('reveal');
    await screen.findByText('Pièce 1');
    await userEvent.click(screen.getByRole('button', { name: 'Voir les 11 pièces' }));
    const seventh = screen.getByText('Pièce 7').closest('li')!;
    expect(seventh).toHaveClass('animate-rise');
    expect(seventh.style.animationDelay).toBe('0ms');
    expect(screen.getByText('Pièce 9').closest('li')!.style.animationDelay).toBe('80ms');
  });
});

describe('AitoTrackPage language', () => {
  it('offers every app language in the pill and re-renders in place on a switch', async () => {
    mockTrack(FIXTURE);
    renderAt('lang');
    await screen.findByRole('heading', { level: 2, name: 'En fabrication' });
    const select = screen.getByTestId('track-language') as HTMLSelectElement;
    expect(select.value).toBe('fr');
    expect(select.options.length).toBe(16);
    expect(screen.getByRole('option', { name: 'Deutsch' })).toBeInTheDocument();
    await userEvent.selectOptions(select, 'en');
    expect(await screen.findByRole('heading', { level: 2, name: 'In production' })).toBeInTheDocument();
    expect(screen.getByText('Quote no. EST-000142')).toBeInTheDocument();
    expect(screen.getByTestId('track-stage-done')).toHaveTextContent('Collected');
    expect(screen.getByText('September 20, 2099')).toBeInTheDocument();
    expect(document.title).toBe('Order tracking · Aito 3D');
    // Same nodes, no replay: the entrance classes are still the first ones.
    expect(screen.getByTestId('track-content')).toHaveAttribute('data-entrance', 'true');
  });

  it('falls back to French when the browser asks for nothing the app ships', async () => {
    await i18n.changeLanguage('en');
    // changeLanguage above is cached by the detector as a remembered choice
    // (under Node 22's jsdom the write reaches the localStorage mock; under
    // Node 25 it does not, which is why this only ever failed on CI). A
    // first visit has no remembered choice, and that is the case under test.
    window.localStorage.removeItem('bambutrack_language');
    const languages = Object.getOwnPropertyDescriptor(Navigator.prototype, 'languages');
    Object.defineProperty(navigator, 'languages', { configurable: true, value: ['ty', 'pt-PT'] });
    try {
      mockTrack(FIXTURE);
      renderAt('tahiti');
      expect(await screen.findByRole('heading', { level: 2, name: 'En fabrication' })).toBeInTheDocument();
    } finally {
      if (languages) Object.defineProperty(Navigator.prototype, 'languages', languages);
      delete (navigator as unknown as Record<string, unknown>).languages;
    }
  });

  it('translates the expired-link page too', async () => {
    mockTrack(null);
    renderAt('gone');
    expect(await screen.findByText("Ce lien de suivi n'est plus valide")).toBeInTheDocument();
    await userEvent.selectOptions(screen.getByTestId('track-language'), 'es');
    expect(await screen.findByText('Este enlace de seguimiento ya no es válido')).toBeInTheDocument();
  });
});

describe('AitoTrackPage — online payment', () => {
  // The preceding language describe leaves i18n on whatever language its
  // last test selected — pin it back to French here too.
  beforeEach(() => i18n.changeLanguage('fr'));

  it('unpaid: a "Projet non réglé" card with a Pay online link in a new tab', async () => {
    mockTrack({ ...FIXTURE, column: 'devis', accepted: true, payment: { state: 'unpaid', url: 'https://secure.osb.pf/pay/abc', deposit: false } });
    renderAt('tok');
    const card = await screen.findByTestId('track-payment');
    expect(card).toHaveAttribute('data-state', 'unpaid');
    expect(within(card).getByText('Projet non réglé')).toBeInTheDocument();
    const pay = within(card).getByRole('link', { name: 'Payer en ligne' });
    expect(pay).toHaveAttribute('href', 'https://secure.osb.pf/pay/abc');
    expect(pay).toHaveAttribute('target', '_blank');
    expect(pay).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('unpaid: the terms toggle reveals the same payment-methods panel, with the quote number', async () => {
    mockTrack({ ...FIXTURE, column: 'devis', payment: { state: 'unpaid', url: 'https://secure.osb.pf/pay/abc', deposit: false } });
    renderAt('tok');
    const card = await screen.findByTestId('track-payment');
    const side = screen.getByTestId('track-panel-pay');
    const panel = within(side).getByTestId('track-payment-methods');
    expect(side).toHaveAttribute('aria-hidden', 'true');
    await userEvent.click(within(card).getByRole('button', { name: 'Voir les modalités' }));
    expect(side).toHaveAttribute('aria-hidden', 'false');
    expect(panel).toHaveClass('animate-rise');
    expect(within(panel).getByText('Motif du virement')).toBeInTheDocument();
    expect(within(panel).getByText('EST-000142')).toBeInTheDocument();
    // One method at a time: each app's tag sits behind its own tab.
    await userEvent.click(within(panel).getByRole('tab', { name: 'Deblock' }));
    expect(within(panel).getByText('@paul3482')).toBeInTheDocument();
    await userEvent.click(within(panel).getByRole('tab', { name: 'Revolut' }));
    expect(within(panel).getByText('@paulteloe')).toBeInTheDocument();
  });

  it('paid: the quiet paid line, worded for a deposit when it was one', async () => {
    mockTrack({ ...FIXTURE, payment: { state: 'paid', url: 'https://secure.osb.pf/pay/abc', deposit: true } });
    renderAt('tok');
    const card = await screen.findByTestId('track-payment');
    expect(card).toHaveAttribute('data-state', 'paid');
    expect(within(card).getByText('Acompte reçu')).toBeInTheDocument();
    expect(within(card).queryByText('Paiement reçu')).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Payer en ligne' })).not.toBeInTheDocument();
  });

  it('paid: the plain paid-in-full wording when it was not a deposit', async () => {
    mockTrack({ ...FIXTURE, payment: { state: 'paid', url: 'https://secure.osb.pf/pay/abc', deposit: false } });
    renderAt('tok');
    const card = await screen.findByTestId('track-payment');
    expect(card).toHaveAttribute('data-state', 'paid');
    expect(within(card).getByText('Paiement reçu')).toBeInTheDocument();
    expect(within(card).queryByText('Acompte reçu')).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Payer en ligne' })).not.toBeInTheDocument();
  });

  it('unpaid: the deposit sub-line when it was a deposit invoice', async () => {
    mockTrack({ ...FIXTURE, column: 'devis', accepted: true, payment: { state: 'unpaid', url: 'https://secure.osb.pf/pay/abc', deposit: true } });
    renderAt('tok');
    const card = await screen.findByTestId('track-payment');
    expect(card).toHaveAttribute('data-state', 'unpaid');
    expect(
      within(card).getByText('Un acompte confirme votre commande — réglez en ligne, par virement ou en boutique.'),
    ).toBeInTheDocument();
    expect(within(card).queryByText('Réglez en ligne, par virement ou en boutique.')).not.toBeInTheDocument();
  });

  it('an invoice outranks the payment link', async () => {
    mockTrack({ ...FIXTURE, invoice: 'unpaid', payment: { state: 'unpaid', url: 'https://secure.osb.pf/pay/abc', deposit: false } });
    renderAt('tok');
    expect(await screen.findByTestId('track-invoice')).toBeInTheDocument();
    expect(screen.queryByTestId('track-payment')).not.toBeInTheDocument();
  });

  it('an unpaid invoice with an open link carries the pay button beside the terms button', async () => {
    mockTrack({ ...FIXTURE, invoice: 'overdue', invoice_pay_url: 'https://secure.osb.pf/pay/inv' });
    renderAt('tok');
    const box = await screen.findByTestId('track-invoice');
    const pay = within(box).getByRole('link', { name: 'Payer en ligne' });
    expect(pay).toHaveAttribute('href', 'https://secure.osb.pf/pay/inv');
    expect(pay).toHaveAttribute('target', '_blank');
    expect(pay).toHaveAttribute('rel', 'noopener noreferrer');
    expect(within(box).getByRole('button')).toHaveAttribute('aria-expanded', 'false');
  });

  it('no pay button on an invoice without a link, nor on a paid one', async () => {
    mockTrack({ ...FIXTURE, invoice: 'unpaid', invoice_pay_url: null });
    const { unmount } = renderAt('tok');
    expect(within(await screen.findByTestId('track-invoice')).queryByRole('link')).toBeNull();
    unmount();
    mockTrack({ ...FIXTURE, invoice: 'paid', invoice_pay_url: 'https://secure.osb.pf/pay/inv' });
    renderAt('tok2');
    expect(within(await screen.findByTestId('track-invoice')).queryByRole('link')).toBeNull();
  });

  it('unpaid before acceptance: the card asks the client to validate the quote by paying', async () => {
    mockTrack({ ...FIXTURE, column: 'waiting', payment: { state: 'unpaid', url: 'https://secure.osb.pf/pay/abc', deposit: false } });
    renderAt('tok');
    const card = await screen.findByTestId('track-payment');
    expect(card).toHaveAttribute('data-state', 'unpaid');
    expect(within(card).getByText('Validez votre devis')).toBeInTheDocument();
    expect(within(card).getByText('Le règlement en ligne vaut acceptation du devis.')).toBeInTheDocument();
    expect(within(card).queryByText('Projet non réglé')).not.toBeInTheDocument();
    expect(within(card).getByRole('link', { name: 'Payer en ligne' })).toHaveAttribute('href', 'https://secure.osb.pf/pay/abc');
    expect(within(card).getByRole('button', { name: 'Voir les modalités' })).toBeInTheDocument();
    // The state card still says "waiting for your approval" — the link is the answer.
    expect(screen.getByRole('heading', { level: 2, name: 'En attente de votre accord' })).toBeInTheDocument();
  });

  it('unpaid deposit before acceptance: the deposit validates the quote', async () => {
    // A sent quote sits in Accord: the backend only ships a pending link once
    // the quote has left Devis (2026-09-23), so the state card above the pay
    // button is the ordinary "waiting for your approval" one.
    mockTrack({ ...FIXTURE, column: 'waiting', payment: { state: 'unpaid', url: 'https://secure.osb.pf/pay/abc', deposit: true } });
    renderAt('tok');
    const card = await screen.findByTestId('track-payment');
    expect(within(card).getByText('Validez votre devis')).toBeInTheDocument();
    expect(within(card).getByText('Un acompte valide votre devis et lance la fabrication.')).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 2, name: 'En attente de votre accord' })).toBeInTheDocument();
  });

  it('accepted in the Accord column: "Devis validé" above the paid line', async () => {
    mockTrack({ ...FIXTURE, column: 'waiting', accepted: true, payment: { state: 'paid', url: null, deposit: true } });
    renderAt('tok');
    expect(await screen.findByRole('heading', { level: 2, name: 'Devis validé' })).toBeInTheDocument();
    expect(screen.getByText('Nous planifions la fabrication.')).toBeInTheDocument();
    expect(within(screen.getByTestId('track-payment')).getByText('Acompte reçu')).toBeInTheDocument();
  });

  it('unpaid with no link yet renders nothing', async () => {
    mockTrack({ ...FIXTURE, column: 'devis', payment: { state: 'unpaid', url: null, deposit: false } });
    renderAt('tok');
    await screen.findByRole('heading', { level: 2, name: 'Devis en préparation' });
    expect(screen.queryByTestId('track-payment')).not.toBeInTheDocument();
  });

  // The client pays in the OSB tab and comes back; window focus refetches
  // and the unpaid card becomes the paid row. That arrival is a moment: the
  // block rises again and the dot pops. A refetch that changes nothing, or
  // that changes something else, must not replay it.
  it('a refetch that flips the payment to paid rises the block again and pops the dot; one that changes nothing does not', async () => {
    let payment: AitoTracking['payment'] = { state: 'unpaid', url: 'https://secure.osb.pf/pay/abc', deposit: false };
    let column: AitoTracking['column'] = 'devis';
    server.use(http.get('/api/v1/aito/track/:token', () => HttpResponse.json({ ...FIXTURE, column, accepted: true, payment })));
    const { queryClient } = renderAt('flip');
    const card = await screen.findByTestId('track-payment');
    expect(card).toHaveAttribute('data-state', 'unpaid');
    // The entrance: the block rises on the first-load clock, no dot pop.
    const first = screen.getByTestId('track-payment-block');
    expect(first).toHaveClass('animate-rise');
    expect(first.style.animationDelay).not.toBe('');
    expect(screen.queryByTestId('track-payment-dot-pop')).toBeNull();
    // A refetch that changes nothing: same block, still the entrance classes,
    // nothing new to play.
    await queryClient.refetchQueries({ queryKey: ['aito-track', 'flip'] });
    expect(screen.getByTestId('track-payment-block')).toBe(first);
    expect(screen.queryByTestId('track-payment-dot-pop')).toBeNull();
    // A refetch that changes something ELSE (the order advances): the block
    // does not move — it was not the thing that changed.
    column = 'waiting';
    await queryClient.refetchQueries({ queryKey: ['aito-track', 'flip'] });
    await screen.findByRole('heading', { level: 2, name: 'Devis validé' });
    expect(screen.getByTestId('track-payment-block')).toBe(first);
    expect(screen.getByTestId('track-payment-block')).not.toHaveClass('animate-rise');
    // The flip: the client paid and came back.
    payment = { state: 'paid', url: 'https://secure.osb.pf/pay/abc', deposit: false };
    await queryClient.refetchQueries({ queryKey: ['aito-track', 'flip'] });
    await waitFor(() => expect(screen.getByTestId('track-payment')).toHaveAttribute('data-state', 'paid'));
    const block = screen.getByTestId('track-payment-block');
    expect(block).not.toBe(first);
    expect(block).toHaveClass('animate-rise');
    // On its own clock, not the first-load one: no inline delay.
    expect(block.style.animationDelay).toBe('');
    const dot = screen.getByTestId('track-payment-dot-pop');
    expect(dot).toHaveClass('animate-track-pop');
    expect(dot.style.animationDelay).toBe('80ms');
    // And a later refetch that changes nothing keeps the same block: the
    // finished animation does not replay.
    await queryClient.refetchQueries({ queryKey: ['aito-track', 'flip'] });
    expect(screen.getByTestId('track-payment-block')).toBe(block);
  });

  // jsdom lays nothing out: offsetHeight is 0, so the tween's `to === from`
  // guard returns early. Fake heights: the old block is 100px, the remount 40px.
  async function flipWithHeights(token: string) {
    let payment: AitoTracking['payment'] = { state: 'unpaid', url: 'https://secure.osb.pf/pay/abc', deposit: false };
    server.use(http.get('/api/v1/aito/track/:token', () => HttpResponse.json({ ...FIXTURE, column: 'devis', accepted: true, payment })));
    const { queryClient } = renderAt(token);
    await screen.findByTestId('track-payment');
    const old = screen.getByTestId('track-payment-block');
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
      return this === old ? 100 : 40;
    });
    payment = { state: 'paid', url: 'https://secure.osb.pf/pay/abc', deposit: false };
    await queryClient.refetchQueries({ queryKey: ['aito-track', token] });
    await waitFor(() => expect(screen.getByTestId('track-payment')).toHaveAttribute('data-state', 'paid'));
    return screen.getByTestId('track-payment-block');
  }

  describe('height tween', () => {
    afterEach(() => vi.restoreAllMocks());

    it('pins the old height while the flip tweens and clears only on the wrapper\'s own height transitionend', async () => {
      const block = await flipWithHeights('tween');
      // Re-read: the effect set 100px then 40px; the final inline height is the new one.
      expect(block.style.overflow).toBe('hidden');
      expect(block.style.height).toBe('40px');
      // A child's colour transition bubbling up must not cut the tween short.
      fireEvent(block, new Event('transitionend'));
      const colour = Object.assign(new Event('transitionend', { bubbles: true }), { propertyName: 'color' });
      fireEvent(block, colour);
      expect(block.style.overflow).toBe('hidden');
      expect(block.style.height).toBe('40px');
      const child = block.firstElementChild as HTMLElement;
      fireEvent(child, Object.assign(new Event('transitionend', { bubbles: true }), { propertyName: 'height' }));
      expect(block.style.height).toBe('40px');
      fireEvent(block, Object.assign(new Event('transitionend'), { propertyName: 'height' }));
      expect(block.style.height).toBe('');
      expect(block.style.overflow).toBe('');
    });

    it('does not tween under prefers-reduced-motion', async () => {
      const mm = vi.spyOn(window, 'matchMedia').mockImplementation(
        (q: string) => ({ matches: true, media: q, addEventListener: vi.fn(), removeEventListener: vi.fn() }) as unknown as MediaQueryList,
      );
      const block = await flipWithHeights('tween-reduced');
      expect(block.style.overflow).toBe('');
      expect(block.style.height).toBe('');
      mm.mockRestore();
    });
  });

  it('an invoice flipping to paid pops the paid row\'s dot too', async () => {
    let invoice: AitoTracking['invoice'] = 'unpaid';
    server.use(http.get('/api/v1/aito/track/:token', () => HttpResponse.json({ ...FIXTURE, column: 'finish', invoice })));
    const { queryClient } = renderAt('inv-flip');
    await screen.findByTestId('track-invoice');
    expect(screen.queryByTestId('track-invoice-dot-pop')).toBeNull();
    invoice = 'paid';
    await queryClient.refetchQueries({ queryKey: ['aito-track', 'inv-flip'] });
    await waitFor(() => expect(screen.getByTestId('track-invoice')).toHaveAttribute('data-state', 'paid'));
    expect(screen.getByTestId('track-payment-block')).toHaveClass('animate-rise');
    expect(screen.getByTestId('track-invoice-dot-pop')).toHaveClass('animate-track-pop');
  });
});

describe('AitoTrackPage — side panels', () => {
  beforeEach(() => i18n.changeLanguage('fr'));

  const UNPAID: AitoTracking = { ...FIXTURE, column: 'finish', invoice: 'unpaid' };
  const stage = () => screen.getByTestId('track-stage');
  const payPanel = () => screen.getByTestId('track-panel-pay');
  const shopPanel = () => screen.getByTestId('track-panel-shop');
  const termsButton = () => screen.getByRole('button', { name: 'Voir les modalités' });
  const shopButton = () => screen.getByRole('button', { name: 'Où nous trouver' });

  it('the terms button opens the payment panel, moves focus to its title, and the stage records which side is open', async () => {
    mockTrack(UNPAID);
    renderAt('tok');
    await screen.findByTestId('track-invoice');
    expect(stage()).not.toHaveAttribute('data-open');
    await userEvent.click(termsButton());
    expect(stage()).toHaveAttribute('data-open', 'pay');
    expect(payPanel()).toHaveAttribute('data-state', 'open');
    expect(payPanel()).toHaveAttribute('data-side', 'right');
    expect(within(payPanel()).getByRole('heading', { level: 2, name: 'Modalités de paiement' })).toHaveFocus();
    expect(within(payPanel()).getByText('Devis n° EST-000142')).toBeInTheDocument();
  });

  it('closes from its close button, and from Escape, handing focus back to the button that opened it', async () => {
    mockTrack(UNPAID);
    renderAt('tok');
    await screen.findByTestId('track-invoice');
    await userEvent.click(termsButton());
    await userEvent.click(within(payPanel()).getByRole('button', { name: 'Fermer' }));
    expect(stage()).not.toHaveAttribute('data-open');
    expect(payPanel()).toHaveAttribute('aria-hidden', 'true');
    expect(termsButton()).toHaveFocus();

    await userEvent.click(termsButton());
    expect(stage()).toHaveAttribute('data-open', 'pay');
    await userEvent.keyboard('{Escape}');
    expect(stage()).not.toHaveAttribute('data-open');
    expect(termsButton()).toHaveFocus();
  });

  it('the footer button opens the shop panel on the left: map, address, contact rows and directions', async () => {
    mockTrack({ ...UNPAID, shop_hours: 'Lun-Ven 8h-17h' });
    renderAt('tok');
    await screen.findByTestId('track-invoice');
    // The map is a third-party frame: not fetched until someone asks for it.
    const map = within(shopPanel()).getByTitle("Plan d'accès au magasin");
    expect(map).not.toHaveAttribute('src');
    // The map is a keyless embed, but the page URL carries the tracking code:
    // never send it to google.com as a Referer.
    expect(map).toHaveAttribute('referrerpolicy', 'no-referrer');
    expect(shopButton()).toHaveAttribute('aria-expanded', 'false');
    await userEvent.click(shopButton());
    expect(stage()).toHaveAttribute('data-open', 'shop');
    expect(shopPanel()).toHaveAttribute('data-side', 'left');
    expect(shopPanel()).toHaveAttribute('aria-hidden', 'false');
    expect(shopButton()).toHaveAttribute('aria-expanded', 'true');
    expect(within(shopPanel()).getByRole('heading', { level: 2, name: 'Nous trouver' })).toHaveFocus();
    expect(map).toHaveAttribute('src', expect.stringMatching(/^https:\/\/www\.google\.com\/maps\?q=.*output=embed/));
    expect(map.getAttribute('src')).toContain('hl=fr');
    expect(within(shopPanel()).getByText("20 Route de l'eau Royale")).toBeInTheDocument();
    expect(within(shopPanel()).getByText('Arue – Tahiti, Polynésie française')).toBeInTheDocument();
    expect(within(shopPanel()).getByTestId('track-shop-hours')).toHaveTextContent('Horaires Lun-Ven 8h-17h');
    expect(within(shopPanel()).getByRole('link', { name: /Téléphone/ })).toHaveAttribute('href', 'tel:+68989253210');
    expect(within(shopPanel()).getByRole('link', { name: /E-mail/ })).toHaveAttribute('href', 'mailto:contact@aito3d.fr');
    expect(within(shopPanel()).getByRole('link', { name: /Site/ })).toHaveAttribute('href', 'https://aito3d.fr');
    expect(within(shopPanel()).getByRole('link', { name: /Réseaux/ })).toHaveTextContent('@aito3d');
    const directions = within(shopPanel()).getByRole('link', { name: 'Itinéraire' });
    expect(directions).toHaveAttribute('href', expect.stringMatching(/^https:\/\/www\.google\.com\/maps\/dir\/\?api=1&destination=/));
    expect(directions).toHaveAttribute('target', '_blank');
    expect(within(shopPanel()).getByRole('link', { name: 'Appeler' })).toHaveAttribute('href', 'tel:+68989253210');
  });

  it('only one panel at a time: opening the other swaps sides in one move', async () => {
    mockTrack(UNPAID);
    renderAt('tok');
    await screen.findByTestId('track-invoice');
    await userEvent.click(termsButton());
    await userEvent.click(shopButton());
    expect(stage()).toHaveAttribute('data-open', 'shop');
    expect(payPanel()).toHaveAttribute('aria-hidden', 'true');
    expect(termsButton()).toHaveAttribute('aria-expanded', 'false');
    expect(shopPanel()).toHaveAttribute('aria-hidden', 'false');
    // The shop tab of the payment panel hands off to the shop panel too.
    await userEvent.click(termsButton());
    expect(stage()).toHaveAttribute('data-open', 'pay');
    expect(shopPanel()).toHaveAttribute('aria-hidden', 'true');
    await userEvent.click(within(payPanel()).getByRole('tab', { name: 'Magasin' }));
    await userEvent.click(within(payPanel()).getByRole('button', { name: 'Voir où nous trouver' }));
    expect(stage()).toHaveAttribute('data-open', 'shop');
    expect(payPanel()).toHaveAttribute('aria-hidden', 'true');
    expect(within(shopPanel()).getByRole('heading', { level: 2, name: 'Nous trouver' })).toHaveFocus();
    // Closing from there returns to the footer button, the shop panel's own trigger.
    await userEvent.keyboard('{Escape}');
    expect(shopButton()).toHaveFocus();
  });

  it('the scrim (phones: the sheet backdrop) closes whichever panel is open', async () => {
    mockTrack(UNPAID);
    renderAt('tok');
    await screen.findByTestId('track-invoice');
    await userEvent.click(shopButton());
    await userEvent.click(screen.getByTestId('track-scrim'));
    expect(stage()).not.toHaveAttribute('data-open');
    expect(shopPanel()).toHaveAttribute('aria-hidden', 'true');
  });

  it('a paid order still offers the shop panel, but no payment panel', async () => {
    mockTrack({ ...FIXTURE, invoice: 'paid' });
    renderAt('tok');
    await screen.findByTestId('track-invoice');
    expect(screen.queryByTestId('track-panel-pay')).not.toBeInTheDocument();
    expect(shopPanel()).toBeInTheDocument();
    expect(shopButton()).toBeInTheDocument();
  });

  // T-025: the operator marking the invoice paid while the client has the
  // pay panel open (and has left the tab) must not leave the stage stuck
  // shifted with a scrim over an unmounted panel and no way back but Escape.
  it('a refetch that clears the invoice while the pay panel is open closes the panel instead of leaving the stage stuck open', async () => {
    let invoice: AitoTracking['invoice'] = 'unpaid';
    server.use(http.get('/api/v1/aito/track/:token', () => HttpResponse.json({ ...UNPAID, invoice })));
    const { queryClient } = renderAt('cleared');
    await screen.findByTestId('track-invoice');
    await userEvent.click(termsButton());
    expect(stage()).toHaveAttribute('data-open', 'pay');
    expect(payPanel()).toHaveAttribute('data-state', 'open');
    // The operator marks it paid elsewhere; the client's tab refetches.
    invoice = 'paid';
    await queryClient.refetchQueries({ queryKey: ['aito-track', 'cleared'] });
    await waitFor(() => expect(screen.queryByTestId('track-panel-pay')).not.toBeInTheDocument());
    expect(stage()).not.toHaveAttribute('data-open');
  });

  it('the map\'s loading line stays mounted and dissolves once the frame has loaded', async () => {
    mockTrack(UNPAID);
    renderAt('map');
    await screen.findByTestId('track-invoice');
    const map = screen.getByTestId('track-map');
    const placeholder = within(map).getByText('Chargement du plan…');
    expect(placeholder).toHaveClass('track-map-placeholder');
    expect(map).not.toHaveAttribute('data-ready');
    // The frame is only requested once the panel opens.
    const frame = within(shopPanel()).getByTitle("Plan d'accès au magasin") as HTMLIFrameElement;
    expect(frame).not.toHaveAttribute('src');
    await userEvent.click(shopButton());
    await waitFor(() => expect(frame).toHaveAttribute('src'));
    fireEvent.load(frame);
    expect(map).toHaveAttribute('data-ready', 'true');
    // Still there, under the tiles: the stylesheet fades it, React never
    // removes it.
    expect(within(map).getByText('Chargement du plan…')).toBe(placeholder);
  });
});


describe('AitoTrackPage — amounts owed (2026-10-13)', () => {
  beforeEach(() => i18n.changeLanguage('fr'));

  const UNPAID = { state: 'unpaid', url: 'https://secure.osb.pf/pay/abc', deposit: false } as const;
  const PARTLY = { currency: 'XPF', total: 30000, paid: 21000, due: 9000, paid_pct: 70 };
  // formatMoney groups with a thin space and joins the unit with a no-break
  // space — compare on plain spaces.
  const plain = (el: HTMLElement) => (el.textContent ?? '').replace(/\s/g, ' ');
  const row = (box: HTMLElement, label: string) => {
    const dt = within(box).getByText(label);
    return `${plain(dt)} = ${plain(dt.nextElementSibling as HTMLElement)}`;
  };

  it('a partly paid quote names the deposit share, shows what is left and the total, then the pay button', async () => {
    mockTrack({ ...FIXTURE, accepted: true, payment: UNPAID, balance: PARTLY });
    renderAt('tok');
    const card = await screen.findByTestId('track-payment');
    expect(within(card).getByText('Acompte de 70 % reçu')).toBeInTheDocument();
    expect(within(card).getByText('Réglez le reste en ligne, par virement ou en boutique.')).toBeInTheDocument();
    expect(within(card).queryByText('Projet non réglé')).not.toBeInTheDocument();
    const bar = within(card).getByRole('progressbar', { name: '70 % déjà payé' });
    expect(bar).toHaveAttribute('aria-valuenow', '70');
    const amounts = within(card).getByTestId('track-balance');
    expect(row(amounts, 'Acompte payé (70 %)')).toBe('Acompte payé (70 %) = 21 000 FCFP');
    expect(row(amounts, 'Reste à payer')).toBe('Reste à payer = 9 000 FCFP');
    expect(row(amounts, 'Montant total du projet')).toBe('Montant total du projet = 30 000 FCFP');
    // The figures come before the action, in reading order.
    const pay = within(card).getByRole('link', { name: 'Payer en ligne' });
    expect(amounts.compareDocumentPosition(pay) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('nothing paid yet: today\'s wording plus the one amount to pay, no bar and no total line', async () => {
    mockTrack({ ...FIXTURE, accepted: true, payment: UNPAID, balance: { ...PARTLY, paid: 0, due: 30000, paid_pct: 0 } });
    renderAt('tok');
    const card = await screen.findByTestId('track-payment');
    expect(within(card).getByText('Projet non réglé')).toBeInTheDocument();
    const amounts = within(card).getByTestId('track-balance');
    expect(row(amounts, 'Montant à régler')).toBe('Montant à régler = 30 000 FCFP');
    expect(within(card).queryByRole('progressbar')).not.toBeInTheDocument();
    expect(within(amounts).queryByText('Montant total du projet')).not.toBeInTheDocument();
  });

  it('a deposit link with nothing paid yet: the deposit to pay against the project total', async () => {
    mockTrack({ ...FIXTURE, accepted: true, payment: { ...UNPAID, deposit: true }, balance: { ...PARTLY, paid: 0, paid_pct: 0 } });
    renderAt('tok');
    const card = await screen.findByTestId('track-payment');
    expect(within(card).getByText('Un acompte confirme votre commande — réglez en ligne, par virement ou en boutique.')).toBeInTheDocument();
    const amounts = within(card).getByTestId('track-balance');
    expect(row(amounts, 'Acompte à régler')).toBe('Acompte à régler = 9 000 FCFP');
    expect(row(amounts, 'Montant total du projet')).toBe('Montant total du projet = 30 000 FCFP');
    expect(within(card).queryByRole('progressbar')).not.toBeInTheDocument();
  });

  it('a partly paid invoice keeps its title, names the deposit already settled, and shows the amounts', async () => {
    for (const [invoice, sub] of [
      ['unpaid', "Acompte de 70 % déjà réglé — le solde est à régler avant le retrait ou l'expédition."],
      ['overdue', 'Acompte de 70 % déjà réglé — le solde est en retard, contactez-nous si vous avez déjà payé.'],
    ] as const) {
      mockTrack({ ...FIXTURE, invoice, payment: UNPAID, balance: PARTLY });
      const { unmount } = renderAt(`inv-${invoice}`);
      const box = await screen.findByTestId('track-invoice');
      expect(within(box).getByText(invoice === 'unpaid' ? 'Facture à régler' : 'Facture en retard')).toBeInTheDocument();
      expect(within(box).getByText(sub)).toBeInTheDocument();
      expect(row(within(box).getByTestId('track-balance'), 'Reste à payer')).toBe('Reste à payer = 9 000 FCFP');
      expect(screen.queryByTestId('track-payment')).not.toBeInTheDocument();
      unmount();
    }
  });

  it('a settled card never shows amounts, even if a balance came along', async () => {
    mockTrack({ ...FIXTURE, invoice: 'paid', balance: PARTLY });
    const { unmount } = renderAt('inv-paid');
    expect(await screen.findByTestId('track-invoice')).toHaveAttribute('data-state', 'paid');
    expect(screen.queryByTestId('track-balance')).not.toBeInTheDocument();
    unmount();
    mockTrack({ ...FIXTURE, payment: { ...UNPAID, state: 'paid' }, balance: PARTLY });
    renderAt('pay-paid');
    expect(await screen.findByTestId('track-payment')).toHaveAttribute('data-state', 'paid');
    expect(screen.queryByTestId('track-balance')).not.toBeInTheDocument();
  });
  // T-039: English is lazy now, so a locale that stalls past the deadline
  // used to leave raw 'aito.track.*' keys. Simulate the stall by dropping the
  // loaded fr bundle; English must stand in, and a bundle arriving later wins.
  it('renders English, not raw keys, when the locale stalls past the deadline', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const frBundle = i18n.getResourceBundle('fr', 'translation');
    try {
      i18n.removeResourceBundle('fr', 'translation');
      setReadyOverride(false);
      mockTrack(FIXTURE);
      renderAt('stalled-en');
      await vi.advanceTimersByTimeAsync(10_001);
      await waitFor(() => expect(screen.getByTestId('track-content')).toBeInTheDocument());
      expect(document.body.textContent).not.toContain('aito.track.');
      // T-051: the stalled locale landing afterwards still wins over the English stand-in.
      await act(async () => {
        await i18n.reloadResources('fr');
      });
      await waitFor(() => expect(screen.getByText('En fabrication')).toBeInTheDocument());
    } finally {
      vi.useRealTimers();
      setReadyOverride(null);
      i18n.options.fallbackLng = false;
      i18n.addResourceBundle('fr', 'translation', frBundle, true, true);
    }
  });

  // T-055: the order page's gate, not just the entry page's, must stop
  // waiting on English after I18N_ENGLISH_EXTRA_MS.
  it('renders after the English extra limit when English stalls too, then switches to English when it lands', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const frBundle = i18n.getResourceBundle('fr', 'translation');
    const enBundle = (await LOCALE_LOADERS.en()).default;
    let release: (v: { default: object }) => void = () => {};
    vi.spyOn(LOCALE_LOADERS, 'en').mockReturnValue(new Promise((r) => (release = r)));
    try {
      i18n.removeResourceBundle('fr', 'translation');
      setReadyOverride(false);
      mockTrack(FIXTURE);
      renderAt('stalled-both');
      await vi.advanceTimersByTimeAsync(I18N_SETTLE_TIMEOUT_MS + 1);
      expect(screen.queryByTestId('track-content')).toBeNull();
      await vi.advanceTimersByTimeAsync(I18N_ENGLISH_EXTRA_MS);
      await waitFor(() => expect(screen.getByTestId('track-content')).toBeInTheDocument());
      expect(document.body.textContent).toContain('aito.track.');
      await act(async () => {
        release({ default: enBundle });
      });
      await waitFor(() => expect(screen.getByText('In production')).toBeInTheDocument());
    } finally {
      vi.useRealTimers();
      setReadyOverride(null);
      i18n.options.fallbackLng = false;
      i18n.addResourceBundle('fr', 'translation', frBundle, true, true);
    }
  });

});
