import { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { TrendingUp } from 'lucide-react';
import { bearerAuthHeaders } from '../api/client';
import { useAuth } from '../contexts/AuthContext';
import { useToast } from '../contexts/ToastContext';
import { Empty, Split } from '../components/aito/stats/primitives';
import { RevenueSegmented } from '../components/revenue/RevenueSegmented';
import { RevenueSyncBanner } from '../components/revenue/RevenueSyncBanner';
import { RevenueFinding, RevenueHero } from '../components/revenue/RevenueHero';
import { RevenuePace } from '../components/revenue/RevenuePace';
import { RevenueCash } from '../components/revenue/RevenueCash';
import { RevenueChart } from '../components/revenue/RevenueChart';
import { RevenueTable } from '../components/revenue/RevenueTable';
import { RevenueJournal } from '../components/revenue/RevenueJournal';
import { RevenueServices } from '../components/revenue/RevenueServices';
import { RevenueServiceTime } from '../components/revenue/RevenueServiceTime';
import { RevenueMovers } from '../components/revenue/RevenueMovers';
import { RevenueCustomers } from '../components/revenue/RevenueCustomers';
import { RevenueAnalysis } from '../components/revenue/RevenueAnalysis';
import { RevenueYoy } from '../components/revenue/RevenueYoy';
import { RevenueCalendar } from '../components/revenue/RevenueCalendar';
import { RevenueMenu } from '../components/revenue/RevenueMenu';
import { RevenueReview } from '../components/revenue/RevenueReview';
import { RevenueResult } from '../components/revenue/RevenueResult';
import { RevenueStock } from '../components/revenue/RevenueStock';
import { RevenueBridge } from '../components/revenue/RevenueBridge';
import { RevenueCohorts } from '../components/revenue/RevenueCohorts';
import { RevenueCharges } from '../components/revenue/RevenueCharges';
import { RevenueTargets } from '../components/revenue/RevenueTargets';
import { RevenueControls as ControlsRow } from '../components/revenue/RevenueControls';
import { RevenueChip, RevenueProductSearch } from '../components/revenue/RevenueProductSearch';
import { useRevenueResource } from '../components/revenue/useRevenueResource';
import { drillDown, shiftWindow, stepGranularity, summaryText } from '../components/revenue/lib/analysis';
import { addToBasket } from '../components/revenue/lib/basket';
import { orgToday, REVENUE_HISTORY_START } from '../components/revenue/lib/dates';
import { filterByKind } from '../components/revenue/lib/products';
import { SEGMENT_LABEL, type StackDimension } from '../components/revenue/lib/chart';
import { toCsv } from '../components/revenue/lib/csv';
import { formatFcp, formatPct } from '../components/revenue/lib/format';
import { controlsFromSearch, controlsToSearch } from '../components/revenue/lib/url';
import { focusRingCls } from '../components/formStyles';
import {
  createSeriesLoader,
  csvFileName,
  dashboardReady,
  failureMessage,
  filterQuery,
  isCustomerSegment,
  isRevenueKind,
  pollActive,
  readJsonBody,
  REVENUE_POLL,
  REVENUE_STORAGE_KEYS,
  REVENUE_VIEWS,
  restoreStoredControls,
  segmentPanelId,
  segmentTabId,
  seriesQuery,
  shouldFetchProducts,
  startSeriesPoller,
  storedRangeValue,
  toggleInSet,
  type RangeChoice,
  type RevenueView,
} from '../components/revenue/lib/dashboard';
import type { ChecksResponse, CustomerSegment, ProductsResponse, RevenueGranularity, RevenueKind, RevenueProduct, RevenueResponse, ServicesView, TaxMode } from '../components/revenue/lib/types';

export interface RevenueControls {
  granularity: RevenueGranularity;
  taxMode: TaxMode;
  stack: StackDimension;
  range: RangeChoice;
  kind: RevenueKind | null;
  segment: CustomerSegment | null;
  view: RevenueView;
  brands: ReadonlySet<string>;
  basket: RevenueProduct[];
  /** The « Services » view's month (yyyy-MM); null is the running month. */
  servicesMonth: string | null;
}

export interface RevenueCan {
  export: boolean;
  scope: boolean;
  targets: boolean;
  notes: boolean;
  sync: boolean;
  customers: boolean;
  margin: boolean;
}

type Zoom = Pick<RevenueControls, 'granularity' | 'range'>;

const VIEW_KEYS: Record<RevenueView, string> = { evolution: 'evolution', clients: 'clients', produits: 'products', saison: 'seasonality', journal: 'journal', services: 'services' };

/**
 * Restored before the first render and the first request. A URL that names a view is that view: it leaves the
 * defaults out, so filling them from this browser's localStorage would show a link's reader another view.
 */
function initialControls(): RevenueControls {
  const url = controlsFromSearch(window.location.search);
  let stored: ReturnType<typeof restoreStoredControls> = {};
  try {
    if (Object.keys(url).length === 0) stored = restoreStoredControls((k) => localStorage.getItem(k));
  } catch {
    // Storage unavailable (private window): the defaults stand.
  }
  return {
    granularity: url.granularity ?? stored.granularity ?? 'month',
    taxMode: url.taxMode ?? stored.taxMode ?? 'ht',
    stack: url.stack ?? stored.stack ?? 'nature',
    range: url.range ?? (stored.preset ? { preset: stored.preset } : { preset: 'default' }),
    kind: url.kind ?? stored.kind ?? null,
    segment: url.segment ?? stored.segment ?? null,
    view: url.view ?? stored.view ?? 'evolution',
    brands: new Set(url.brands ?? []),
    basket: [],
    servicesMonth: url.servicesMonth ?? null,
  };
}

function persist(key: string, value: string | null) {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch {
    // Storage unavailable: the choice lasts for this visit only.
  }
}

export function RevenuePage() {
  const { t } = useTranslation();
  const { hasPermission } = useAuth();
  const { showToast } = useToast();
  const can: RevenueCan = {
    export: hasPermission('revenue:export'),
    scope: hasPermission('revenue:manage_scope'),
    targets: hasPermission('revenue:manage_targets'),
    notes: hasPermission('revenue:manage_notes'),
    sync: hasPermission('revenue:sync'),
    customers: hasPermission('revenue:view_customers'),
    margin: hasPermission('revenue:view_margin'),
  };

  const [controls, setControlsState] = useState(initialControls);
  // The Services view's time settings, while their panel is open.
  const [serviceTime, setServiceTime] = useState<ServicesView['time'] | null>(null);
  const [servicesReload, setServicesReload] = useState(0);
  // A chart drill-down: a window for this visit only (never stored, never on the URL), with the levels « Retour » pops.
  const [zoom, setZoom] = useState<Zoom | null>(null);
  const [drillStack, setDrillStack] = useState<Zoom[]>([]);
  const setControls = (patch: Partial<RevenueControls>) => {
    setControlsState((c) => ({ ...c, ...patch }));
    if (patch.granularity || patch.range) {
      setZoom(null);
      setDrillStack([]);
    }
    if (patch.granularity) persist(REVENUE_STORAGE_KEYS.granularity, patch.granularity);
    if (patch.taxMode) persist(REVENUE_STORAGE_KEYS.taxMode, patch.taxMode);
    // « Produit » needs a basket, which is never persisted.
    if (patch.stack && patch.stack !== 'item') persist(REVENUE_STORAGE_KEYS.stack, patch.stack);
    if (patch.range) persist(REVENUE_STORAGE_KEYS.range, storedRangeValue(patch.range));
    if ('kind' in patch) persist(REVENUE_STORAGE_KEYS.kind, patch.kind ?? null);
    if ('segment' in patch) persist(REVENUE_STORAGE_KEYS.segment, patch.segment ?? null);
    if (patch.view) persist(REVENUE_STORAGE_KEYS.view, patch.view === 'evolution' ? null : patch.view);
  };
  // What the page may use: a view or segment stored by a user with more rights (shared terminal) falls back.
  const active: RevenueControls = {
    ...controls,
    ...zoom,
    view: (controls.view === 'clients' && !can.customers) || (controls.view === 'services' && !can.margin) ? 'evolution' : controls.view,
    segment: can.customers ? controls.segment : null,
  };
  const { view } = active;
  const basketIds = active.basket.map((b) => b.itemId);
  // Basket ids from a linked URL, resolved against the products list once it loads.
  const [pendingItems, setPendingItems] = useState(() => controlsFromSearch(window.location.search).items ?? null);

  const [loader] = useState(() => createSeriesLoader(bearerAuthHeaders));
  const [data, setData] = useState<RevenueResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  const [rebuildBusy, setRebuildBusy] = useState(false);
  const [reviewOpen, setReviewOpen] = useState(false);
  const [targetsOpen, setTargetsOpen] = useState(false);
  const [chargesOpen, setChargesOpen] = useState(false);
  const chargesOpener = useRef<HTMLElement | null>(null);
  // Where focus goes back when a panel closes: the pill or ⋯ that opened it.
  const reviewOpener = useRef<HTMLElement | null>(null);
  const targetsOpener = useRef<HTMLElement | null>(null);
  const menuTrigger = useRef<HTMLButtonElement>(null);
  // The opener may be gone (classifying the last item removes the pill): ⋯ is always there.
  const focusOpener = (opener: HTMLElement | null) => (opener?.isConnected ? opener : menuTrigger.current)?.focus();
  // Read when the next poll is armed; a ref so a new payload never restarts the poller.
  const syncActive = useRef(false);

  const url = seriesQuery({
    granularity: active.granularity,
    range: active.range,
    basketIds,
    brands: active.brands,
    kind: active.kind,
    segment: active.segment,
  });

  // Load, then poll: 4 s while the back-fill runs, 60 s idle, nothing while the tab is hidden.
  useEffect(() => {
    const poller = startSeriesPoller({
      load: async () => {
        try {
          const r = await loader.load(url);
          if (r.status === 'stale') return;
          if (r.status === 'data') {
            syncActive.current = pollActive(r.payload.sync, r.payload.itemsSyncedAt);
            setData(r.payload);
          }
          setError(null);
        } catch (e) {
          setError(e instanceof Error ? e.message : String(e));
        }
        setLoading(false);
      },
      isActive: () => syncActive.current,
      isHidden: () => document.visibilityState === 'hidden',
      onVisibility: (h) => {
        document.addEventListener('visibilitychange', h);
        return () => document.removeEventListener('visibilitychange', h);
      },
      poll: REVENUE_POLL,
    });
    return () => poller.stop();
  }, [loader, url, tick]);

  // The controls live on the URL too, so a view can be bookmarked or sent.
  const search = controlsToSearch({
    granularity: controls.granularity,
    taxMode: active.taxMode,
    stack: active.stack,
    range: controls.range,
    kind: active.kind,
    segment: active.segment,
    view: active.view,
    brands: active.brands,
    items: pendingItems ?? basketIds,
    servicesMonth: controls.servicesMonth,
  });
  useEffect(() => {
    if (search !== window.location.search) window.history.replaceState(window.history.state, '', `${window.location.pathname}${search}${window.location.hash}`);
  }, [search]);

  // The products list behind the search box: on mount, then when the cached days or the review decisions move.
  const fetchedDays = data?.sync.fetchedDays;
  const reviewCount = data?.reviewCount;
  const [productsVersion, setProductsVersion] = useState(0);
  const products = useRevenueResource<ProductsResponse>('/api/v1/revenue/products', productsVersion);
  const productList = products.data?.products ?? null;
  const kindProducts = useMemo(() => filterByKind(productList, active.kind), [productList, active.kind]);
  const productsLoaded = useRef(false);
  productsLoaded.current = productList !== null;
  const productsDeps = useRef<{ fetchedDays: number | undefined; reviewCount: number | undefined } | null>(null);
  useEffect(() => {
    const prev = productsDeps.current;
    productsDeps.current = { fetchedDays, reviewCount };
    // The mount fetch is the resource's own first load.
    if (prev && shouldFetchProducts(prev, productsDeps.current, productsLoaded.current)) setProductsVersion((v) => v + 1);
  }, [fetchedDays, reviewCount]);
  useEffect(() => {
    if (products.error) showToast(t('revenue.search.unavailable', { error: products.error }), 'error');
  }, [products.error, showToast, t]);
  useEffect(() => {
    if (!productList || !pendingItems) return;
    const wanted = new Set(pendingItems);
    const linked = productList.filter((x) => wanted.has(x.itemId));
    setPendingItems(null);
    if (linked.length > 0) setControlsState((c) => ({ ...c, basket: linked }));
  }, [productList, pendingItems]);

  const addProducts = (added: RevenueProduct[]) => {
    const { basket, switchToItemStack } = addToBasket(controls.basket, added);
    // The first product added switches the chart to the per-product split.
    setControls(switchToItemStack ? { basket, stack: 'item' } : { basket });
  };

  const today = orgToday();
  // Every view but « Évolution » shows one period (the window's last), so it steps one; the window itself
  // steps a whole month when a month is picked.
  const periodView = view !== 'evolution';
  // Stepped from the window asked for, not the reply on screen: a second press before the reply lands moves on, and
  // a reply of another granularity (a switch still loading) is never stepped.
  const base = data && data.granularity === active.granularity ? (active.range.preset === 'custom' ? active.range : data) : null;
  const stepBy = base && data ? (periodView ? data.granularity : stepGranularity(base.from, base.to, data.granularity, today)) : null;
  const windowAt = (delta: number) => (base && stepBy ? shiftWindow(base.from, base.to, stepBy, delta, REVENUE_HISTORY_START, today) : null);
  const shift = (delta: number) => {
    const w = windowAt(delta);
    // Stepping out of a drill-down keeps its granularity: the window shown is the one stepped.
    if (w) setControls({ range: { preset: 'custom', ...w }, granularity: active.granularity });
  };
  const drill = (index: number) => {
    const d = data && drillDown(data.buckets[index], data.granularity);
    if (!d) return;
    setDrillStack((st) => [...st, { granularity: active.granularity, range: active.range }]);
    setZoom({ granularity: d.granularity, range: { preset: 'custom', from: d.from, to: d.to } });
  };
  const drillBack = () => {
    const top = drillStack[drillStack.length - 1];
    if (!top) return;
    setDrillStack(drillStack.slice(0, -1));
    // The bottom of the stack is the stored window itself.
    setZoom(drillStack.length > 1 ? top : null);
  };

  const refresh = () => {
    loader.reset();
    setTick((n) => n + 1);
    // A product list that failed is only asked again when the cache moves: « Réessayer » asks now.
    if (products.error) products.reload();
  };

  // The fixed costs follow the books: opening the page re-reads the running month from Zoho (the server does it at
  // most every 15 minutes) and reloads only if an amount moved. When Zoho cannot be read the last read stays in use
  // and the page says so: its figures are then older than the books.
  const canManageCharges = can.margin && can.targets;
  const reload = useRef(refresh);
  reload.current = refresh;
  useEffect(() => {
    if (!canManageCharges) return;
    void fetch('/api/v1/revenue/fixed-accounts/refresh?scope=current', { method: 'POST', headers: bearerAuthHeaders() })
      .then(async (res) => {
        const body = await readJsonBody(res);
        if (res.status === 502) showToast(failureMessage(res.status, body), 'error');
        else if (res.ok && (body as { changed?: boolean } | null)?.changed) reload.current();
      })
      .catch(() => {});
  }, [canManageCharges, showToast]);

  const postSync = async () => {
    const res = await fetch('/api/v1/revenue/sync', { method: 'POST', headers: bearerAuthHeaders() });
    if (!res.ok) throw new Error(failureMessage(res.status, await readJsonBody(res)));
  };
  const rebuild = async () => {
    setRebuildBusy(true);
    try {
      const res = await fetch('/api/v1/revenue/sync?full=1', { method: 'POST', headers: bearerAuthHeaders() });
      // 504: the request gave up but the rebuild keeps running server-side, so a retry would wipe it again.
      if (res.status === 503) showToast(t('revenue.sync.rebuildRefused'), 'error');
      else if (!res.ok && res.status !== 504) showToast(failureMessage(res.status, await readJsonBody(res)), 'error');
      else {
        showToast(t('revenue.sync.rebuildStarted'), 'success');
        refresh();
      }
    } catch (e) {
      showToast(e instanceof Error ? e.message : String(e), 'error');
    } finally {
      setRebuildBusy(false);
    }
  };
  const syncRecent = async () => {
    setRebuildBusy(true);
    try {
      const res = await fetch('/api/v1/revenue/sync?recent=1', { method: 'POST', headers: bearerAuthHeaders() });
      if (!res.ok) throw new Error(failureMessage(res.status, await readJsonBody(res)));
      showToast(t('revenue.sync.syncRecentDone'), 'success');
    } catch (e) {
      showToast(e instanceof Error ? e.message : String(e), 'error');
    } finally {
      setRebuildBusy(false);
    }
    refresh();
  };
  const retry = async () => {
    try {
      await postSync();
    } catch (e) {
      showToast(e instanceof Error ? e.message : String(e), 'error');
    }
    refresh();
  };

  const checks = useRevenueResource<ChecksResponse>('/api/v1/revenue/checks', data);
  const mismatches = checks.data?.checks.filter((c) => !c.ok).length ?? 0;
  const refetchMonth = async (month: string, label: string) => {
    try {
      const res = await fetch(`/api/v1/revenue/checks/${month}/refetch`, { method: 'POST', headers: bearerAuthHeaders() });
      if (!res.ok) throw new Error(failureMessage(res.status, await readJsonBody(res)));
      showToast(t('revenue.sync.monthReloading', { month: label }), 'success');
      refresh();
    } catch (e) {
      showToast(e instanceof Error ? e.message : String(e), 'error');
    }
  };

  const { itemsPending, ready } = dashboardReady(data);

  const exportCsv = () => {
    if (!data) return;
    const href = URL.createObjectURL(new Blob([toCsv(data.buckets)], { type: 'text/csv;charset=utf-8' }));
    const a = document.createElement('a');
    a.href = href;
    // Named from the payload being exported, not the live controls (which may already hold the next query).
    a.download = csvFileName(data.granularity, windowFrom, data.to, data.items?.length ?? 0, (data.brands?.length ?? 0) > 0,
      isRevenueKind(data.kind) ? data.kind : null, isCustomerSegment(data.segment) ? data.segment : null);
    a.click();
    setTimeout(() => URL.revokeObjectURL(href), 0);
  };
  // The summary is pasted in French messages whatever the UI language, so its filter note is French too.
  // From the payload it describes, not the live controls: a filter whose load failed or is still running is not on it.
  const plural = (n: number, word: string) => (n > 0 ? `${n} ${word}${n > 1 ? 's' : ''}` : null);
  const filterNote = [
    data?.kind ? (data.kind === 'goods' ? 'Biens' : 'Services') : null,
    isCustomerSegment(data?.segment) ? SEGMENT_LABEL[data.segment] : null,
    plural(data?.brands?.length ?? 0, 'marque'),
    plural(data?.items?.length ?? 0, 'produit'),
  ].filter(Boolean).join(', ');
  const copySummary = async () => {
    if (!data) return;
    try {
      await navigator.clipboard.writeText(summaryText(data.buckets, active.taxMode, { money: formatFcp, pct: formatPct }, filterNote));
      showToast(t('revenue.menu.copied'), 'success');
    } catch {
      showToast(t('revenue.menu.clipboardUnavailable'), 'error');
    }
  };
  // The targets editor prints each month's actual HT only when the page shows the unfiltered book by month.
  const unfiltered = !!data && !data.items && !data.brands && !data.kind && !data.segment;
  const actualByMonth =
    data && data.granularity === 'month' && unfiltered
      ? Object.fromEntries(data.buckets.map((b) => [b.key, b.ht]))
      : null;
  // The menu puts focus back on ⋯ before it runs a pick, so the focused element is the opener there.
  const toggleReview = (opener = document.activeElement as HTMLElement | null) => {
    if (!reviewOpen) reviewOpener.current = opener;
    setReviewOpen(!reviewOpen);
  };
  const toggleTargets = () => {
    if (!targetsOpen) targetsOpener.current = document.activeElement as HTMLElement | null;
    setTargetsOpen(!targetsOpen);
  };
  const toggleCharges = () => {
    if (!chargesOpen) chargesOpener.current = document.activeElement as HTMLElement | null;
    setChargesOpen(!chargesOpen);
  };
  const lastBucket = data?.buckets[data.buckets.length - 1];
  const period = lastBucket && { from: lastBucket.start, to: lastBucket.end > today ? today : lastBucket.end };
  // What the control row names: the one period those views show, else the window.
  // The first column holds its whole bucket, whatever day the range was typed from: the window is named from there.
  const firstStart = data?.buckets[0]?.start;
  const windowFrom = firstStart ? (firstStart < REVENUE_HISTORY_START ? REVENUE_HISTORY_START : firstStart) : (data?.from ?? '');
  const shown = (periodView && period) || { from: windowFrom, to: data?.to ?? '' };
  const filterParams = filterQuery(basketIds, active.brands, active.kind, active.segment);
  const views = REVENUE_VIEWS.filter((v) => (v.id !== 'clients' || can.customers) && (v.id !== 'services' || can.margin)).map((v) => ({ id: v.id, label: t(`revenue.views.${VIEW_KEYS[v.id]}`) }));

  return (
    <div className="space-y-4 p-4 pb-24 md:p-8">
      <div className="relative z-30 mb-6 flex flex-wrap items-center justify-between gap-x-6 gap-y-3 animate-rise-lg vt-page-title">
        <div className="min-w-0">
          <h1 className="flex items-center gap-3 text-2xl font-bold text-white max-md:hidden">
            <TrendingUp className="h-7 w-7 text-bambu-green" />
            {t('revenue.title')}
          </h1>
          {data && <RevenueSyncBanner sync={data.sync} canSync={can.sync} onRetry={retry} mismatches={mismatches} />}
        </div>
        <div className="flex flex-wrap items-center gap-3">
          {(reviewCount ?? 0) > 0 && (
            <button type="button" aria-pressed={reviewOpen} onClick={(e) => toggleReview(e.currentTarget)}
              className={`btn-press animate-pop-in hidden items-center rounded-full border border-amber-500/40 bg-amber-500/10 px-3 py-1 text-xs font-medium text-amber-700 dark:text-amber-400 hover:bg-amber-500/20 sm:inline-flex ${focusRingCls}`}>
              {t('revenue.review.pill', { n: reviewCount })}
            </button>
          )}
          <RevenueSegmented
            label={t('revenue.amounts')}
            value={controls.taxMode}
            onChange={(taxMode) => setControls({ taxMode })}
            options={[
              { id: 'ht', label: t('revenue.ht') },
              { id: 'ttc', label: t('revenue.ttc') },
            ]}
          />
          <div data-slot="revenue-menu">
            <RevenueMenu canExport={can.export} canSync={can.sync} ready={ready} rebuildBusy={rebuildBusy} reviewCount={reviewCount ?? 0}
              targetsOpen={targetsOpen} onTargets={toggleTargets} chargesOpen={chargesOpen} onCharges={can.margin ? toggleCharges : undefined} onReview={() => toggleReview()} onCopy={() => void copySummary()} onExport={exportCsv}
              onRebuild={() => void rebuild()} onSyncRecent={() => void syncRecent()} triggerRef={menuTrigger} />
          </div>
        </div>
      </div>

      <div data-slot="revenue-controls">
        <ControlsRow
          granularity={active.granularity}
          onGranularity={(granularity) => setControls({ granularity })}
          range={active.range}
          onRange={(range) => setControls({ range })}
          from={shown.from}
          to={shown.to}
          today={today}
          canPrev={windowAt(-1) !== null}
          canNext={windowAt(1) !== null}
          onShift={shift}
          kind={active.kind}
          onKind={(kind) => setControls({ kind })}
          segment={active.segment}
          onSegment={(segment) => setControls({ segment })}
          showSegment={can.customers}
          viewOnly={view === 'services'}
          aside={<RevenueSegmented tabs idPrefix="revenue-view" label={t('revenue.views.label')} value={view} onChange={(v) => setControls({ view: v })} options={views} />}
        >
          <RevenueProductSearch
            products={kindProducts}
            basket={active.basket}
            onAdd={addProducts}
            onRemove={(id) => setControls({ basket: controls.basket.filter((b) => b.itemId !== id) })}
            onClear={() => setControls({ basket: [] })}
            brands={active.brands}
            onToggleBrand={(key) => setControls({ brands: toggleInSet(controls.brands, key) })}
            onClearBrands={() => setControls({ brands: new Set() })}
            extraChips={
              active.kind || active.segment ? (
                <>
                  {active.kind && (
                    <RevenueChip label={t('revenue.filters.type')} value={t(`revenue.filters.${active.kind}`)}
                      removeLabel={t('revenue.filters.removeFilter', { value: t(`revenue.filters.${active.kind}`) })} onRemove={() => setControls({ kind: null })} />
                  )}
                  {active.segment && (
                    <RevenueChip label={t('revenue.filters.customers')} value={t(`revenue.filters.segments.${active.segment}`)}
                      removeLabel={t('revenue.filters.removeFilter', { value: t(`revenue.filters.segments.${active.segment}`) })} onRemove={() => setControls({ segment: null })} />
                  )}
                </>
              ) : null
            }
            // A stored segment this user may not see is not theirs to erase.
            onClearExtra={() => setControls(can.customers ? { kind: null, segment: null } : { kind: null })}
          />
        </ControlsRow>
      </div>

      {error && (
        <div role="alert" className="rounded-lg bg-red-500/10 px-3 py-2 text-sm text-red-400">
          {error}{' '}
          <button type="button" onClick={refresh} className={`ml-2 underline underline-offset-2 ${focusRingCls}`}>
            {t('revenue.sync.retry')}
          </button>
        </div>
      )}

      {reviewOpen && !itemsPending && (
        <RevenueReview canManage={can.scope} onChanged={refresh} onClose={() => setReviewOpen(false)} returnFocus={() => focusOpener(reviewOpener.current)} />
      )}
      {targetsOpen && (
        <RevenueTargets canManage={can.targets} onChanged={refresh} today={today} actualByMonth={actualByMonth}
          onClose={() => setTargetsOpen(false)} returnFocus={() => focusOpener(targetsOpener.current)} />
      )}
      {serviceTime && view === 'services' && can.margin && (
        <RevenueServiceTime key={JSON.stringify(serviceTime)} time={serviceTime} onClose={() => setServiceTime(null)}
          onSaved={() => { setServiceTime(null); setServicesReload((n) => n + 1); }} />
      )}
      {chargesOpen && can.margin && (
        <RevenueCharges canManage={can.targets} version={data} onChanged={refresh}
          onClose={() => setChargesOpen(false)} returnFocus={() => focusOpener(chargesOpener.current)} />
      )}

      {!ready ? (
        <Empty>
          {itemsPending ? t('revenue.state.itemsPending') : loading ? t('revenue.state.loading') : t('revenue.state.history')}
          {!loading && <span className="mt-1 block text-xs">{itemsPending ? t('revenue.state.itemsPendingHint') : t('revenue.state.historyHint')}</span>}
        </Empty>
      ) : (
        <section
          key={view}
          role="tabpanel"
          id={segmentPanelId('revenue-view', view)}
          aria-labelledby={segmentTabId('revenue-view', view)}
          data-slot={`revenue-view-${view}`} className="grid gap-3 animate-rise-sm">
          {view === 'evolution' && data && (
            <>
              <RevenueFinding payload={data} taxMode={active.taxMode} />
              <Split stretch>
                <RevenueHero payload={data} taxMode={active.taxMode} canMargin={can.margin} onSetTarget={can.targets && unfiltered && !targetsOpen ? toggleTargets : undefined} />
                {lastBucket && (
                  <RevenuePace monthKey={(lastBucket.end > today ? today : lastBucket.end).slice(0, 7)} filterParams={filterParams} taxMode={active.taxMode} version={data} />
                )}
              </Split>
              <RevenueChart payload={data} controls={active} can={can} onStack={(stack) => setControls({ stack })}
                onDrill={data.granularity !== 'day' ? drill : undefined} drillDepth={drillStack.length} onBack={drillBack} today={today} />
              {/* Whole-business figures: a filtered page would show numbers that ignore its filter. */}
              {unfiltered && can.margin && <RevenueResult version={data} />}
              {unfiltered && can.margin && <RevenueStock version={data} />}
              {(() => {
                const table = (
                  <RevenueTable buckets={data.buckets} granularity={data.granularity} taxMode={active.taxMode} canMargin={can.margin} filterParams={filterParams} version={data}
                  checks={actualByMonth ? checks.data?.checks : undefined} onRefetch={can.sync ? (m, l) => void refetchMonth(m, l) : undefined} />
                );
                const movers = (
                  <RevenueMovers granularity={data.granularity} bucketKey={lastBucket?.key ?? null} bucketLabel={lastBucket?.label ?? ''} filterParams={filterParams} version={data} today={today} />
                );
                // Unfiltered: one two-column block, so the tall cash panel leaves no hole beside the shorter order book.
                return unfiltered ? <RevenueCash version={data} below={table} aside={movers} /> : <Split>{table}{movers}</Split>;
              })()}
            </>
          )}
          {view === 'clients' && can.customers && data && lastBucket && period && (
            <>
              {/* Retention inside the period reads one level finer (a quarter by month, a month by day). */}
              <RevenueCustomers from={period.from} to={period.to} granularity={drillDown(lastBucket, data.granularity)?.granularity ?? data.granularity} filterParams={filterParams} taxMode={active.taxMode}
                segment={active.segment} onSegment={(segment) => setControls({ segment })} version={data} />
              {/* Whole-history figures: they ignore the page's filters and period. */}
              {unfiltered && <RevenueCohorts version={data} />}
            </>
          )}
          {view === 'produits' && period && (
            <>
              <RevenueBridge from={period.from} to={period.to} filterParams={filterParams} version={data} />
              <RevenueAnalysis from={period.from} to={period.to} filterParams={filterParams} version={data} />
            </>
          )}
          {view === 'journal' && data && lastBucket && <RevenueJournal bucket={lastBucket} buckets={data.buckets} granularity={data.granularity} today={today} filterParams={filterParams} version={data} taxMode={active.taxMode} canMargin={can.margin} />}
          {view === 'services' && can.margin && (
            <RevenueServices month={controls.servicesMonth} onMonth={(servicesMonth) => setControls({ servicesMonth })} today={today} version={data} reloadKey={servicesReload} canManage={can.targets} onEditTime={setServiceTime} />
          )}
          {view === 'saison' && data && (
            <>
              <RevenueYoy filterParams={filterParams} taxMode={active.taxMode} version={data} />
              <RevenueCalendar filterParams={filterParams} taxMode={active.taxMode} version={data} year={Number((period?.to ?? today).slice(0, 4))} />
            </>
          )}
        </section>
      )}
    </div>
  );
}
