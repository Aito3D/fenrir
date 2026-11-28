import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { CSSProperties } from 'react';
import { Link, useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { api, ApiError } from '../api/client';
import { TrackingInvoice } from '../components/aito/TrackingInvoice';
import { TrackingPayment } from '../components/aito/TrackingPayment';
import { TrackingLanguageSelect } from '../components/aito/TrackingLanguageSelect';
import { PanelReveal, TrackingPanel } from '../components/aito/TrackingPanel';
import { TrackingPaymentMethods } from '../components/aito/TrackingPaymentMethods';
import { TrackingRail } from '../components/aito/TrackingRail';
import { TrackingShopPanel } from '../components/aito/TrackingShopPanel';
import { CardSkeleton, Footer, Logo } from '../components/aito/trackingShell';
import { useI18nSettleDeadline, useTrackingLanguage } from '../hooks/useTrackingLanguage';
import { useTrackingPanel } from '../hooks/useTrackingPanel';
import { OrderTrackPage } from './OrderTrackPage';
import { prefersReducedMotion } from '../utils/motion';
import { CARD, FOCUS, PAGE, PRESS, delayAt } from '../utils/trackingShell';
import { TRACK_MOTION, etaCopy, statusCopy, trackStageIndex, trackStateDelay, trackingStage, updatedAt } from '../utils/aitoTracking';
import type { AitoColumnId } from '../api/client';

// Above this many parts, fold to the first six behind a "Voir les n pièces"
// button — a 60-character name and a 10+ item list must still hold (§7b).
const PARTS_FOLD = 8;
const PARTS_SHOWN = 6;

// A request accepted but never answered — a stalled mobile connection —
// must not leave the skeleton spinning forever: abort after this long and
// fall into the same retryable error state a network failure already shows.
// Same deadline as the /t entry page's identical call (its CHECK_TIMEOUT_MS).
const TRACK_TIMEOUT_MS = 10_000;

/** The client's public tracking page: standalone, no app chrome, always
 *  dark (Midnight Blue + cyan) whatever the operator's theme, in the
 *  client's language. The current state is the hero; the brand is a small
 *  logo and a footer. A 404 (expired or unknown link, §2) gets its own
 *  dedicated page — never a stack trace, a raw API message or the login
 *  screen; any other failure offers a "Réessayer" button instead. */
export function AitoTrackPage() {
  const { token = '' } = useParams<{ token: string }>();
  const { t, lng, ready } = useTrackingLanguage();
  const [showAllParts, setShowAllParts] = useState(false);
  // "Réessayer" in flight. Tracked here, not read off the query: a refetch
  // of an errored query with no data drops back to `pending` (TanStack v5),
  // which would swap the error for the skeleton and back — a flash where
  // the client needs to see the button they pressed doing something.
  const [retrying, setRetrying] = useState(false);
  const query = useQuery({
    queryKey: ['aito-track', token],
    // Composes the deadline with TanStack's own abort signal (unmount,
    // refetch superseded) so both cancellation paths still work: whichever
    // fires first aborts the request, and the timer is always cleared so a
    // late abort can never fire after the request has already settled.
    queryFn: async ({ signal }) => {
      const controller = new AbortController();
      const onAbort = () => controller.abort();
      signal.addEventListener('abort', onAbort);
      const timeout = window.setTimeout(() => controller.abort(), TRACK_TIMEOUT_MS);
      try {
        return await api.getAitoTracking(token, controller.signal);
      } finally {
        window.clearTimeout(timeout);
        signal.removeEventListener('abort', onAbort);
      }
    },
    enabled: token !== '',
    retry: false,
    staleTime: 30_000,
  });

  const data = query.data;
  // The first paint waits for the language bundle (every locale, English
  // included, is a lazy chunk; English loads on demand at the deadline) so the choreography never plays
  // in English and then flips. Later language switches keep the content
  // mounted — react-i18next re-renders it in place when the chunk lands.
  const everReady = useRef(false);
  if (ready) everReady.current = true;
  // A stalled locale chunk (the flaky mobile link TRACK_TIMEOUT_MS already
  // guards against) must not hide data that has already landed forever:
  // once this fires, `settled` goes true even if `ready` never does, and it
  // never un-settles — same one-way latch as `everReady` itself.
  const i18nTimedOut = useI18nSettleDeadline();
  const settled = everReady.current || i18nTimedOut;
  // The choreography plays on the FIRST data only. React Query refetches on
  // window focus once the 30 s stale time has passed; replaying the rail on
  // every tab switch would be the over-animation this page must avoid. A
  // refetch that changes nothing keeps the same object (structural sharing),
  // so the classes stay and the finished animations simply do not replay.
  const firstData = useRef<typeof data>(undefined);
  if (data && settled && firstData.current === undefined) firstData.current = data;
  const entrance = data !== undefined && data === firstData.current;
  // The story's next chapter: a refetch (window focus, past the stale time)
  // that brings a LATER stage — the client left the tab open and their
  // order advanced. The rail replays its walk from the node that was
  // current, and the state card rises again; the parts and the footer did
  // not change and stay still. Same render-time ref gate as `firstData`, so
  // React's double render in dev sees the same answer twice. A column that
  // went BACK (a step re-opened) simply re-renders: nothing to celebrate.
  // Compared on the STAGE, not the raw column: a shipping order advances
  // when its waybill is typed, with the card not moving at all.
  const stage = data ? trackingStage(data) : undefined;
  const lastStage = useRef<AitoColumnId | undefined>(undefined);
  const advanceRef = useRef<{ from: number; seq: number } | null>(null);
  if (stage && settled) {
    if (lastStage.current === undefined) lastStage.current = stage;
    else if (lastStage.current !== stage) {
      const from = trackStageIndex(lastStage.current);
      const to = trackStageIndex(stage);
      advanceRef.current = to > from ? { from, seq: (advanceRef.current?.seq ?? 0) + 1 } : null;
      lastStage.current = stage;
    }
  }
  const advance = entrance ? null : advanceRef.current;
  // The payment's own chapter: a refetch that flips the invoice or the
  // online payment — the client pays in the OSB tab and comes back (window
  // focus refetches), or the operator marks an invoice paid while the tab
  // is open. The block below the parts is keyed on this, so it remounts and
  // rises again, the paid row pops its dot, and the block's height tweens
  // from the bordered card to the quiet row so the footer glides instead of
  // jumping. Same render-time ref gate as `advance`, for the same reasons:
  // a refetch that changes nothing keeps the same key and nothing replays.
  // The old block's height is read here, at render, because the ref still
  // points at the OLD element until React commits the remount.
  const payKey = data ? (data.invoice ?? data.payment?.state ?? null) : null;
  const lastPayKey = useRef<typeof payKey | undefined>(undefined);
  const flipSeq = useRef(0);
  const flipFrom = useRef<number | null>(null);
  const payWrap = useRef<HTMLDivElement>(null);
  if (data && settled) {
    if (lastPayKey.current === undefined) lastPayKey.current = payKey;
    else if (lastPayKey.current !== payKey) {
      lastPayKey.current = payKey;
      flipSeq.current += 1;
      flipFrom.current = prefersReducedMotion() ? null : (payWrap.current?.offsetHeight ?? null);
    }
  }
  const flip = flipSeq.current;
  const flipped = !entrance && flip > 0;
  useLayoutEffect(() => {
    const wrap = payWrap.current;
    const from = flipFrom.current;
    flipFrom.current = null;
    if (!wrap || from === null) return;
    const to = wrap.offsetHeight;
    if (to === from) return;
    wrap.style.overflow = 'hidden';
    wrap.style.height = `${from}px`;
    void wrap.offsetWidth;
    wrap.style.height = `${to}px`;
    const clear = () => {
      wrap.style.height = '';
      wrap.style.overflow = '';
      wrap.removeEventListener('transitionend', onEnd);
    };
    // Only the wrapper's own height: a child's colour transition bubbles a
    // transitionend too, and must not cut the tween short.
    const onEnd = (e: TransitionEvent) => {
      if (e.target === wrap && e.propertyName === 'height') clear();
    };
    wrap.addEventListener('transitionend', onEnd);
    return clear;
  }, [flip]);
  const copy = data ? statusCopy(data, t, lng) : null;
  const eta = data ? etaCopy(data, t, lng) : null;
  const preOrder = data?.column === 'devis' || data?.column === 'waiting';
  const finished = stage === 'done';
  // The current node's index on the rail — the same board order TrackingRail
  // lays out, without building its labelled stage list just to count it.
  const current = stage ? trackStageIndex(stage) : 0;
  // Where the rail's choreography starts: node 0 on the first data, the old
  // current node on an advance, nowhere otherwise.
  const origin = entrance ? 0 : advance?.from;
  const moving = origin !== undefined;
  const stateAt = trackStateDelay(current, origin ?? 0);
  // The parts list, and the two cascades that share it: the first-load one
  // (after the state card, 50 ms steps, capped at 7) and, for a list that was
  // folded, the parts the button reveals (40 ms steps). A revealed part rises
  // even after a refetch — that is an interaction, not the entrance.
  const tasks = data?.tasks ?? [];
  const foldable = tasks.length > PARTS_FOLD;
  const folded = foldable && !showAllParts;
  const shownParts = folded ? tasks.slice(0, PARTS_SHOWN) : tasks;
  const revealed = (i: number) => foldable && i >= PARTS_SHOWN;
  const partStyle = (i: number): CSSProperties | undefined => {
    if (revealed(i)) return delayAt(Math.min(i - PARTS_SHOWN, 7) * TRACK_MOTION.reveal);
    if (entrance) return delayAt(stateAt + TRACK_MOTION.parts + Math.min(i, 7) * TRACK_MOTION.partStep);
    return undefined;
  };
  const aito404 = query.error instanceof ApiError && query.error.status === 404;
  // Sales orders share this link shape (`/t/<code>`) and the cards' pool of codes: a code no card has is asked
  // as an order before it is called invalid. The answer lands under the key the order page reads.
  const order = useQuery({
    queryKey: ['order-track', token],
    queryFn: ({ signal }) => api.getOrderTracking(token, signal),
    enabled: aito404,
    retry: false,
    staleTime: 30_000,
  });
  const is404 = aito404 && order.error instanceof ApiError && order.error.status === 404;
  // Found, or failed some other way: the order page shows it, or its own retry.
  const isOrder = aito404 && !order.isPending && !is404;
  // Past the route's rate limit: say "wait", as the code-entry page does —
  // "cannot load, try again" would only send the client straight back into it.
  const is429 = query.error instanceof ApiError && query.error.status === 429;
  const showContent = data !== undefined && copy !== null && settled;
  const showError = (query.isError || retrying) && !aito404 && data === undefined;
  // Everything else is still waiting: the data, the locale, or — after a 404 — the sales-order lookup and the
  // invalid-link page behind it. Derived, not listed, so no in-between state leaves the card body empty.
  const showSkeleton = !showContent && !showError;
  // An unpaid online payment with no link has nothing to show (TrackingPayment renders null): no empty block.
  const hasPayBlock = !!data && (data.invoice !== null || data.payment?.state === 'paid' || !!data.payment?.url);
  // The two side panels: payment terms to the right (only while there is
  // something to pay), the shop to the left. One at a time; the card glides
  // the other way so card and panel stay centred (index.css .track-stage).
  const panel = useTrackingPanel();
  // Something left to pay — the only case the panel has anything to say.
  // Same ranking as the card below: an invoice, when there is one, decides;
  // with no invoice the online link speaks.
  const hasTerms = showContent && (data.invoice !== null ? data.invoice !== 'paid' : data.payment?.state === 'unpaid' && !!data.payment.url);
  const payTrigger = { open: panel.open === 'pay', controls: 'track-panel-pay', toggle: (from: HTMLElement) => panel.toggle('pay', from) };
  const shopTrigger = { open: panel.open === 'shop', controls: 'track-panel-shop', toggle: (from: HTMLElement) => panel.toggle('shop', from) };
  // A refetch (e.g. the operator marking the invoice paid while the client
  // is away) can flip hasTerms false while the payment panel is still open:
  // its trigger unmounts along with it, so close() must drive the panel
  // shut itself rather than wait for a button that is no longer there.
  useEffect(() => {
    if (!hasTerms && panel.open === 'pay') panel.close();
    // panel.open and panel.close are the only fields read here; depending
    // on the whole `panel` object (a fresh literal every render) would
    // re-run this every render for no reason.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasTerms, panel.open, panel.close]);
  const retry = () => {
    setRetrying(true);
    void query.refetch().finally(() => setRetrying(false));
  };

  if (isOrder) return <OrderTrackPage />;
  if (is404 && settled) {
    return (
      <div className={PAGE}>
        <div className={CARD}>
          <TrackingLanguageSelect />
          {/* The same fade-and-rise contract as every other state of the
              page: the skeleton must never be swapped for this in one frame. */}
          <header className="animate-track-fade text-center" data-testid="track-invalid">
            <Logo className="mb-[20px]" />
            <h1 className="animate-rise text-[23px] font-semibold tracking-tight" style={delayAt(TRACK_MOTION.invalidTitle)}>
              {t('aito.track.invalidTitle')}
            </h1>
            <p className="animate-rise mt-[8px] text-[15px] text-aito-muted" style={delayAt(TRACK_MOTION.invalidBody)}>
              {t('aito.track.invalidBody')}
            </p>
            {/* A code printed on the quote outlives any one link: the way
                back in is to type it. */}
            <Link
              to="/t"
              style={delayAt(TRACK_MOTION.invalidLink)}
              className={`animate-rise mt-[20px] inline-flex min-h-[44px] items-center justify-center rounded-[8px] border border-aito-cyan/35 px-[24px] text-[14px] font-semibold text-aito-cyan hover:bg-aito-cyan/10 ${PRESS} ${FOCUS}`}
            >
              {t('aito.track.invalidEnterCode')}
            </Link>
          </header>
          <Footer at={TRACK_MOTION.footerAlone} />
        </div>
      </div>
    );
  }

  return (
    <div className={PAGE}>
      <div className="track-stage" data-open={panel.open ?? undefined} data-testid="track-stage">
        {/* Phones: the panel is a sheet and this dims the card behind it.
            Wide screens never show it. A tap on it closes the sheet. */}
        <div className="track-scrim" data-testid="track-scrim" onClick={panel.close} aria-hidden="true" />
        <div className={`${CARD} track-card`} inert={panel.modal}>
          <TrackingLanguageSelect />
          <header className="text-center">
            <Logo className="mb-[20px]" />
            <h1 className="text-[23px] font-semibold tracking-tight">{t('aito.track.title')}</h1>
            {data?.reference && settled && (
              <p className="mt-[8px] text-[13.5px] text-aito-muted">{t('aito.track.reference', { ref: data.reference })}</p>
            )}
          </header>
          <main>
            {showSkeleton && <CardSkeleton />}
            {showError && (
              /* The message and its button fade in as one block — the button
                 popping beside a fading line read as two objects. Keyed on the
                 failure, so a retry that fails again re-delivers the same
                 words with a fade instead of leaving them frozen — the client
                 must see that their tap was heard. */
              <div key={query.errorUpdatedAt} className="animate-track-fade mt-[32px] text-center" data-testid="track-error-block">
                <p className="text-[15px] text-aito-muted" data-testid="track-error">
                  {t(is429 ? 'aito.track.codeTooMany' : 'aito.track.error')}
                </p>
                <button
                  type="button"
                  disabled={retrying}
                  onClick={retry}
                  className={`mt-[16px] inline-flex min-h-[44px] items-center justify-center rounded-[8px] border border-aito-cyan/35 px-[24px] text-[14px] font-semibold text-aito-cyan transition-[color,background-color,transform,opacity] duration-150 hover:bg-aito-cyan/10 active:scale-[0.97] disabled:opacity-60 ${FOCUS}`}
                >
                  {t(retrying ? 'aito.track.retrying' : 'aito.track.retry')}
                </button>
              </div>
            )}
            {showContent && (
              <div className={entrance ? 'animate-track-fade' : undefined} data-testid="track-content" data-entrance={entrance || undefined}>
                <div className="mt-[32px]">
                  <TrackingRail column={stage!} shipped={data.shipping !== null} animateFrom={origin} />
                </div>
                {/* Keyed on the advance, so the card remounts and rises again
                    for each new stage — the classes alone would not replay. */}
                <section
                  key={advance?.seq ?? 0}
                  data-testid="track-state"
                  className={`relative mt-[32px] rounded-[12px] border px-[16px] py-[16px] transition-colors duration-150 sm:min-h-[132px] sm:px-[24px] sm:py-[16px] ${
                    preOrder ? 'border-aito-line bg-white/[.025]' : 'border-aito-cyan/35 bg-aito-cyan/10'
                  } ${moving ? 'animate-rise' : ''} ${moving && finished ? 'animate-track-halo' : ''}`}
                  style={moving ? ({ ...delayAt(stateAt), '--track-halo-delay': `${stateAt + TRACK_MOTION.halo}ms` } as CSSProperties) : undefined}
                >
                  <h2 className="text-[19px] font-semibold tracking-tight">{copy.title}</h2>
                  <p className="mt-[8px] text-[15px] text-aito-muted">{copy.sub}</p>
                  {eta && eta.kind !== 'none' && (
                    <div className="mt-[12px] border-t border-aito-line/60 pt-[12px]">
                      <p className="text-[12px] uppercase tracking-[.08em] text-aito-muted">{t('aito.track.eta')}</p>
                      <p className={eta.kind === 'date' ? 'mt-[4px] text-[17px] font-semibold text-aito-cyan' : 'mt-[4px] text-[15px] text-aito-ink'}>
                        {eta.text}
                      </p>
                    </div>
                  )}
                  <p className="mt-[8px] text-[13px] text-aito-muted/80">{t('aito.track.updated', { when: updatedAt(data.updated_at, t, lng) })}</p>
                </section>
                {/* Right under the state, above the parts: the pay button is the one action on the page and must
                    not sit below the fold behind a long parts list on a phone. */}
                {hasPayBlock && (
                  <div
                    key={flip}
                    ref={payWrap}
                    data-testid="track-payment-block"
                    className={`track-flip-wrap mt-[16px] ${entrance || flipped ? 'animate-rise' : ''}`}
                    style={entrance ? delayAt(stateAt + TRACK_MOTION.invoice) : undefined}
                  >
                    {/* The invoice, when there is one, is the truer story; the
                        online payment link speaks only before it exists. */}
                    {data.invoice ? (
                      <TrackingInvoice state={data.invoice} terms={payTrigger} flipped={flipped} balance={data.balance ?? null} payUrl={data.invoice_pay_url} />
                    ) : (
                      <TrackingPayment payment={data.payment!} accepted={data.accepted} terms={payTrigger} flipped={flipped} balance={data.balance ?? null} />
                    )}
                  </div>
                )}
                <section className="mt-[24px]">
                  <h3
                    className={`mb-[16px] text-[12px] font-semibold uppercase tracking-[.08em] text-aito-muted ${entrance ? 'animate-rise' : ''}`}
                    style={entrance ? delayAt(stateAt + TRACK_MOTION.parts - TRACK_MOTION.partStep) : undefined}
                  >
                    {t('aito.track.tasksHeading')}
                  </h3>
                  <ul className="divide-y divide-aito-line/60 text-[15px]">
                    {shownParts.map((task, i) => (
                      <li
                        key={i}
                        className={`flex items-start justify-between gap-[12px] py-[12px] ${revealed(i) || entrance ? 'animate-rise' : ''}`}
                        style={partStyle(i)}
                      >
                        <span className="min-w-0">{task.title}</span>
                        {task.quantity !== null && (
                          <span className="min-w-[28px] shrink-0 text-right tabular-nums text-aito-muted">×{task.quantity}</span>
                        )}
                      </li>
                    ))}
                  </ul>
                  {folded && (
                    <button
                      type="button"
                      onClick={() => setShowAllParts(true)}
                      className={`mt-[12px] inline-flex min-h-[44px] items-center rounded-[8px] text-[13.5px] font-semibold text-aito-cyan hover:text-aito-cyan/80 ${PRESS} ${FOCUS}`}
                    >
                      {t('aito.track.showAllParts', { n: tasks.length })}
                    </button>
                  )}
                </section>
              </div>
            )}
          </main>
          {showContent && <Footer at={entrance ? stateAt + TRACK_MOTION.footer : 0} shop={shopTrigger} />}
          {showError && <Footer at={TRACK_MOTION.footerAlone} />}
        </div>
        {showContent && (
          <>
            {hasTerms && (
              <TrackingPanel
                id="track-panel-pay"
                testId="track-panel-pay"
                side="right"
                open={panel.open === 'pay'}
                title={t('aito.track.panel.paymentTitle')}
                subtitle={data.reference ? t('aito.track.reference', { ref: data.reference }) : undefined}
                titleRef={panel.titleRef('pay')}
                onClose={panel.close}
              >
                <PanelReveal i={0} className="-mx-[16px]">
                  <TrackingPaymentMethods open={panel.open === 'pay'} reference={data.reference} onFindShop={(from) => panel.show('shop', from)} />
                </PanelReveal>
              </TrackingPanel>
            )}
            <TrackingShopPanel open={panel.open === 'shop'} onClose={panel.close} titleRef={panel.titleRef('shop')} hours={data?.shop_hours} />
          </>
        )}
      </div>
    </div>
  );
}
