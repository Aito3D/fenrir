import { Component, Suspense, lazy, type ComponentType, type ReactNode, type ErrorInfo } from 'react';
import { createBrowserRouter, createRoutesFromElements, RouterProvider, Route, Navigate, useLocation } from 'react-router-dom';
import type { Location } from 'react-router-dom';
import { Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Layout } from './components/Layout';
import { useWebSocket } from './hooks/useWebSocket';
import { usePrintProgressTitle } from './hooks/usePrintProgressTitle';
import { useStreamTokenSync } from './hooks/useCameraStreamToken';
import { ThemeProvider } from './contexts/ThemeContext';
import { ToastProvider } from './contexts/ToastContext';
import { SliceJobTrackerProvider } from './contexts/SliceJobTrackerContext';
import { AuthProvider, useAuth } from './contexts/AuthContext';
import { ColorCatalogProvider } from './contexts/ColorCatalogContext';
import { FullscreenProvider } from './contexts/FullscreenContext';
import { TrackingErrorBoundary } from './components/aito/trackingShell';
import { AuthRetrying } from './components/AuthRetrying';
import { preloadRoute, prefetchRoutesOnHover, type RoutePreloadTable } from './utils/routePreload';

// After a redeploy the previous build's hashed chunk files no longer exist,
// so a lazy route's dynamic import rejects. One forced reload picks up the
// new index.html; the sessionStorage guard prevents a reload loop when the
// failure has a different cause.
const CHUNK_RELOAD_KEY = 'fenrir-chunk-reload';
function lazyWithReload(load: () => Promise<{ default: ComponentType }>) {
  return lazy(() =>
    load().then(
      (module) => {
        sessionStorage.removeItem(CHUNK_RELOAD_KEY);
        return module;
      },
      (error) => {
        if (sessionStorage.getItem(CHUNK_RELOAD_KEY)) {
          throw error;
        }
        sessionStorage.setItem(CHUNK_RELOAD_KEY, '1');
        window.location.reload();
        return new Promise<{ default: ComponentType }>(() => {});
      },
    )
  );
}

const loadPrintersPage = () => import('./pages/PrintersPage').then(m => ({ default: m.PrintersPage }));
const PrintersPage = lazyWithReload(loadPrintersPage);
const loadArchivesPage = () => import('./pages/ArchivesPage').then(m => ({ default: m.ArchivesPage }));
const ArchivesPage = lazyWithReload(loadArchivesPage);
const loadQueuePage = () => import('./pages/QueuePage').then(m => ({ default: m.QueuePage }));
const QueuePage = lazyWithReload(loadQueuePage);
const loadStatsPage = () => import('./pages/StatsPage').then(m => ({ default: m.StatsPage }));
const StatsPage = lazyWithReload(loadStatsPage);
const loadSettingsPage = () => import('./pages/SettingsPage').then(m => ({ default: m.SettingsPage }));
const SettingsPage = lazyWithReload(loadSettingsPage);
const ProfilesPage = lazyWithReload(() => import('./pages/ProfilesPage').then(m => ({ default: m.ProfilesPage })));
const FilamentProfilesPage = lazyWithReload(() => import('./pages/FilamentProfilesPage').then(m => ({ default: m.FilamentProfilesPage })));
const MaintenancePage = lazyWithReload(() => import('./pages/MaintenancePage').then(m => ({ default: m.MaintenancePage })));
const FinancePage = lazyWithReload(() => import('./pages/FinancePage').then(m => ({ default: m.FinancePage })));
const loadCalculatorPage = () => import('./pages/CalculatorPage').then(m => ({ default: m.CalculatorPage }));
const CalculatorPage = lazyWithReload(loadCalculatorPage);
const CalculatorQuotePage = lazyWithReload(() => import('./pages/CalculatorQuotePage').then(m => ({ default: m.CalculatorQuotePage })));
const loadProjectListPage = () => import('./pages/ProjectListPage').then(m => ({ default: m.ProjectListPage }));
const ProjectListPage = lazyWithReload(loadProjectListPage);
const loadAitoPage = () => import('./pages/AitoPage').then(m => ({ default: m.AitoPage }));
const AitoPage = lazyWithReload(loadAitoPage);
const loadOrderBoardPage = () => import('./pages/OrderBoardPage').then(m => ({ default: m.OrderBoardPage }));
const OrderBoardPage = lazyWithReload(loadOrderBoardPage);
const loadRevenuePage = () => import('./pages/RevenuePage').then(m => ({ default: m.RevenuePage }));
const RevenuePage = lazyWithReload(loadRevenuePage);
const loadStockAdjustmentPage = () => import('./pages/StockAdjustmentPage').then(m => ({ default: m.StockAdjustmentPage }));
const StockAdjustmentPage = lazyWithReload(loadStockAdjustmentPage);
// Design bench for the Done celebration, dev-only in the literal sense: the
// ternary is what keeps it out of production, not the route guard below.
// `import.meta.env.DEV` is replaced by `false` at build time, so the whole
// dynamic import folds away and no chunk is emitted — guarding only the route
// would still have left the import reachable and the chunk on disk.
const AitoFxDemoPage = import.meta.env.DEV
  ? lazyWithReload(() => import('./pages/AitoFxDemoPage'))
  : () => null;
const loadProjectDetailPage = () => import('./pages/ProjectDetailPage').then(m => ({ default: m.ProjectDetailPage }));
const ProjectDetailPage = lazyWithReload(loadProjectDetailPage);
const loadFileManagerPage = () => import('./pages/FileManagerPage').then(m => ({ default: m.FileManagerPage }));
const FileManagerPage = lazyWithReload(loadFileManagerPage);
const LibraryTrashPage = lazyWithReload(() => import('./pages/LibraryTrashPage').then(m => ({ default: m.LibraryTrashPage })));
const CameraPage = lazyWithReload(() => import('./pages/CameraPage').then(m => ({ default: m.CameraPage })));
const StreamOverlayPage = lazyWithReload(() => import('./pages/StreamOverlayPage').then(m => ({ default: m.StreamOverlayPage })));
const ExternalLinkPage = lazyWithReload(() => import('./pages/ExternalLinkPage').then(m => ({ default: m.ExternalLinkPage })));
const loadAitoTrackPage = () => import('./pages/AitoTrackPage').then(m => ({ default: m.AitoTrackPage }));
const AitoTrackPage = lazyWithReload(loadAitoTrackPage);
const loadOrderTrackPage = () => import('./pages/OrderTrackPage').then(m => ({ default: m.OrderTrackPage }));
const OrderTrackPage = lazyWithReload(loadOrderTrackPage);

// The route chunk starts downloading at t=0, beside the auth bootstrap, instead
// of after it (utils/routePreload.ts). Same loaders as the lazy routes above,
// so React.lazy finds the import already resolved. Literal paths before the
// parameterised ones, like the router itself.
const ROUTE_PRELOADS: RoutePreloadTable = [
  [/^\/?$/, loadPrintersPage],
  [/^\/archives(\/|$)/, loadArchivesPage],
  [/^\/queue(\/|$)/, loadQueuePage],
  [/^\/stats(\/|$)/, loadStatsPage],
  [/^\/settings(\/|$)/, loadSettingsPage],
  [/^\/calculator(\/|$)/, loadCalculatorPage],
  [/^\/projects\/[^/]+$/, loadProjectDetailPage],
  [/^\/projects\/?$/, loadProjectListPage],
  [/^\/aito(\/|$)/, loadAitoPage],
  [/^\/orders\/?$/, loadOrderBoardPage],
  [/^\/revenue\/?$/, loadRevenuePage],
  [/^\/stock-adjustment\/?$/, loadStockAdjustmentPage],
  [/^\/files\/?$/, loadFileManagerPage],
  [/^\/t\/o\/[^/]+$/, loadOrderTrackPage],
  [/^\/(t|track)\/[^/]+$/, loadAitoTrackPage],
];
if (typeof window !== 'undefined') {
  preloadRoute(window.location.pathname, ROUTE_PRELOADS);
  prefetchRoutesOnHover(ROUTE_PRELOADS);
}
const AitoTrackEntryPage = lazyWithReload(() => import('./pages/AitoTrackEntryPage').then(m => ({ default: m.AitoTrackEntryPage })));
const GroupEditPage = lazyWithReload(() => import('./pages/GroupEditPage').then(m => ({ default: m.GroupEditPage })));
const PrinterLocationsPage = lazyWithReload(() => import('./pages/PrinterLocationsPage').then(m => ({ default: m.PrinterLocationsPage })));
const InventoryPage = lazyWithReload(() => import('./pages/InventoryPage'));
const ModelSourcesPage = lazyWithReload(() => import('./pages/ModelSourcesPage').then(m => ({ default: m.ModelSourcesPage })));
const SystemInfoPage = lazyWithReload(() => import('./pages/SystemInfoPage').then(m => ({ default: m.SystemInfoPage })));
const ConnectSlicerPage = lazyWithReload(() => import('./pages/ConnectSlicerPage').then(m => ({ default: m.ConnectSlicerPage })));
const LoginPage = lazyWithReload(() => import('./pages/LoginPage').then(m => ({ default: m.LoginPage })));
const ConnectAuthorizePage = lazyWithReload(() => import('./pages/ConnectAuthorizePage').then(m => ({ default: m.ConnectAuthorizePage })));
const SetupPage = lazyWithReload(() => import('./pages/SetupPage').then(m => ({ default: m.SetupPage })));
const NotificationsPage = lazyWithReload(() => import('./pages/NotificationsPage').then(m => ({ default: m.NotificationsPage })));
const GCodeViewerPage = lazyWithReload(() => import('./pages/GCodeViewerPage').then(m => ({ default: m.GCodeViewerPage })));
const SpoolBuddyLayout = lazyWithReload(() => import('./components/spoolbuddy/SpoolBuddyLayout').then(m => ({ default: m.SpoolBuddyLayout })));
const SpoolBuddyDashboard = lazyWithReload(() => import('./pages/spoolbuddy/SpoolBuddyDashboard').then(m => ({ default: m.SpoolBuddyDashboard })));
const SpoolBuddyAmsPage = lazyWithReload(() => import('./pages/spoolbuddy/SpoolBuddyAmsPage').then(m => ({ default: m.SpoolBuddyAmsPage })));
const SpoolBuddySettingsPage = lazyWithReload(() => import('./pages/spoolbuddy/SpoolBuddySettingsPage').then(m => ({ default: m.SpoolBuddySettingsPage })));
const SpoolBuddyWriteTagPage = lazyWithReload(() => import('./pages/spoolbuddy/SpoolBuddyWriteTagPage').then(m => ({ default: m.SpoolBuddyWriteTagPage })));
const SpoolBuddyInventoryPage = lazyWithReload(() => import('./pages/spoolbuddy/SpoolBuddyInventoryPage').then(m => ({ default: m.SpoolBuddyInventoryPage })));
// The error boundary is a class component and cannot call useTranslation.
function CrashText({ textKey }: { textKey: string }) {
  const { t } = useTranslation();
  return <>{t(textKey)}</>;
}

class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null; errorInfo: ErrorInfo | null }> {
  state = { error: null as Error | null, errorInfo: null as ErrorInfo | null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, errorInfo: ErrorInfo) {
    this.setState({ errorInfo });
    console.error('React crash:', error, errorInfo);
  }

  render() {
    if (this.state.error) {
      return (
        <div style={{ padding: 24, color: '#ef4444', backgroundColor: '#18181b', minHeight: '100vh', fontFamily: 'monospace' }}>
          <h1 style={{ fontSize: 20, marginBottom: 12 }}><CrashText textKey="app.uiCrash" /></h1>
          <pre style={{ whiteSpace: 'pre-wrap', fontSize: 14 }}>{this.state.error.message}</pre>
          <pre style={{ whiteSpace: 'pre-wrap', fontSize: 12, color: '#a1a1aa', marginTop: 12 }}>
            {this.state.error.stack}
          </pre>
          <button
            onClick={() => { this.setState({ error: null, errorInfo: null }); }}
            style={{ marginTop: 16, padding: '8px 16px', backgroundColor: '#3b82f6', color: '#fff', border: 'none', borderRadius: 8, cursor: 'pointer' }}
          >
            <CrashText textKey="common.retry" />
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 1000 * 60,
      retry: 1,
    },
  },
});

// Full-viewport route-guard loading state — a centered spinner instead of a
// bare "Loading..." so the pre-auth/permission gate resolves less jarringly.
function RouteLoading() {
  return (
    <div className="min-h-screen flex items-center justify-center bg-bambu-dark animate-fade-in">
      <Loader2 className="w-7 h-7 text-bambu-green animate-spin" />
    </div>
  );
}

function StreamTokenSync() {
  useStreamTokenSync();
  return null;
}

function WebSocketProvider({ children }: { children: React.ReactNode }) {
  useWebSocket();
  usePrintProgressTitle();
  return <>{children}</>;
}

/** Where the login page sends the user back to, carried in the URL itself
 *  (`/login?next=…`) as well as in router state. The state is what the login
 *  page used to rely on, and it is lost to a reload of the login page, the
 *  OIDC provider round-trip and a PWA relaunch — a pasted `/aito?card=352`
 *  then landed on the bare board. The URL survives all three. A bare `/`
 *  stays `/login`, which is also the login page's own fallback. */
function loginPath(location: Location): string {
  const target = `${location.pathname}${location.search}${location.hash}`;
  return target === '/' ? '/login' : `/login?next=${encodeURIComponent(target)}`;
}

export function ProtectedRoute({ children }: { children: React.ReactNode }) {
  const { authEnabled, loading, user, authUnconfirmed } = useAuth();
  const location = useLocation();

  if (loading) {
    return <RouteLoading />;
  }

  // A stored sign-in the server couldn't check yet: wait here, so a kiosk
  // isn't left on a login page it can't use (#3360).
  if (authUnconfirmed) {
    return <AuthRetrying />;
  }

  if (authEnabled && !user) {
    return <Navigate to={loginPath(location)} replace state={{ from: location }} />;
  }

  return <>{children}</>;
}

export function PermissionRoute({ permission, children }: { permission: string | string[]; children: React.ReactNode }) {
  // Permission-gated route: any user with the given permission can enter, not
  // just admins. Individual components below this guard apply their own
  // per-action permission checks. Used for pages where delegation is supported
  // (e.g. settings:read grants read-only access to Settings; specific tabs
  // require their own permissions like users:read, groups:update, etc.).
  const { authEnabled, loading, user, hasPermission, authUnconfirmed } = useAuth();
  const location = useLocation();

  if (loading) {
    return <RouteLoading />;
  }

  if (authUnconfirmed) {
    return <AuthRetrying />;
  }

  // Auth disabled → open access (backward compatibility)
  if (!authEnabled) {
    return <>{children}</>;
  }

  if (!user) {
    return <Navigate to={loginPath(location)} replace state={{ from: location }} />;
  }

  // A list lets in anyone holding at least one of the permissions.
  const required = (Array.isArray(permission) ? permission : [permission]) as Parameters<typeof hasPermission>[0][];
  if (!required.some((p) => hasPermission(p))) {
    return <Navigate to="/" replace />;
  }

  return <>{children}</>;
}

function SetupRoute({ children }: { children: React.ReactNode }) {
  const { authEnabled, loading } = useAuth();

  if (loading) {
    return <RouteLoading />;
  }

  // If auth is already enabled, redirect to login
  // Otherwise, allow access to setup page (even if setup was completed before)
  // This allows users to enable auth later if they skipped it during initial setup
  if (authEnabled) {
    return <Navigate to="/login" replace />;
  }

  return <>{children}</>;
}

// Data router (createBrowserRouter) instead of the declarative <BrowserRouter>:
// React Router only wires the `viewTransition` option (page crossfades) through
// the data-router state machine — under <BrowserRouter> the prop is silently
// ignored. The route tree is unchanged; providers stay above <RouterProvider>
// so route elements keep their contexts.
const router = createBrowserRouter(
  createRoutesFromElements(
    <>
      {/* Setup page - only accessible if auth not enabled */}
      <Route path="/setup" element={<SetupRoute><SetupPage /></SetupRoute>} />

      {/* Login page */}
      <Route path="/login" element={<LoginPage />} />

      {/* "Sign in with Fenrir" for connected apps: standalone, no layout,
          so it also fits inside the sidebar iframe of the app asking. */}
      <Route path="/connect/authorize" element={<ProtectedRoute><ConnectAuthorizePage /></ProtectedRoute>} />

      {/* Design bench for the Done celebration. Dev-only and deliberately
          OUTSIDE ProtectedRoute: it renders fixture cards and talks to no
          endpoint, so requiring a session would only mean logging in again on
          whichever port the worktree's Vite happens to have taken. */}
      {import.meta.env.DEV && <Route path="/aito/fx" element={<AitoFxDemoPage />} />}

      {/* Camera page - standalone, no layout, no WebSocket (doesn't need real-time updates) */}
      <Route path="/camera/:printerId" element={<CameraPage />} />

      {/* Stream overlay page - standalone for OBS/streaming embeds, no auth required */}
      <Route path="/overlay/:printerId" element={<StreamOverlayPage />} />
      {/* Aito client tracking page — public, the token in the URL is the credential, no auth, no layout.
          `/t/` is what the backend emits (short, for QR codes and quote PDFs); `/track/` stays so the
          links already sent in quotes and SMS keep opening. */}
      <Route path="/t" element={<TrackingErrorBoundary><AitoTrackEntryPage /></TrackingErrorBoundary>} />
      <Route path="/track" element={<TrackingErrorBoundary><AitoTrackEntryPage /></TrackingErrorBoundary>} />
      <Route path="/t/:token" element={<TrackingErrorBoundary><AitoTrackPage /></TrackingErrorBoundary>} />
      <Route path="/track/:token" element={<TrackingErrorBoundary><AitoTrackPage /></TrackingErrorBoundary>} />
      {/* A sales order (Order Board) uses `/t/<code>` too: the page above falls back to it. This path stays
          for the order links already sent and for the code-entry page. */}
      <Route path="/t/o/:token" element={<TrackingErrorBoundary><OrderTrackPage /></TrackingErrorBoundary>} />

      {/* Printable client-facing quote — standalone (light, print-first, no app chrome) */}
      <Route
        path="/calculator/quote"
        element={
          <ProtectedRoute>
            <PermissionRoute permission="calculator:read">
              <CalculatorQuotePage />
            </PermissionRoute>
          </ProtectedRoute>
        }
      />

      {/* SpoolBuddy kiosk UI */}
      <Route element={<ProtectedRoute><WebSocketProvider><SpoolBuddyLayout /></WebSocketProvider></ProtectedRoute>}>
        <Route path="spoolbuddy" element={<SpoolBuddyDashboard />} />
        <Route path="spoolbuddy/ams" element={<SpoolBuddyAmsPage />} />
        <Route path="spoolbuddy/write-tag" element={<SpoolBuddyWriteTagPage />} />
        <Route path="spoolbuddy/inventory" element={<SpoolBuddyInventoryPage />} />
        <Route path="spoolbuddy/settings" element={<SpoolBuddySettingsPage />} />
        {/* Calibration moved into the settings page; old bookmarks land there. */}
        <Route path="spoolbuddy/calibration" element={<Navigate to="/spoolbuddy/settings" replace />} />
      </Route>

      {/* Main app with WebSocket for real-time updates */}
      <Route element={<ProtectedRoute><WebSocketProvider><Layout /></WebSocketProvider></ProtectedRoute>}>
        <Route index element={<PrintersPage />} />
        <Route path="archives" element={<ArchivesPage />} />
        {/* An archive opens over the list (archive redesign P4). */}
        <Route path="archives/:id" element={<ArchivesPage />} />
        <Route path="queue" element={<QueuePage />} />
        {/* Slicer Pipelines (#1425) — Pipelines tab lives on the
            Print Queue page (Queue + History + Timeline +
            Pipelines). Old standalone URL redirects. */}
        <Route path="pipelines/runs" element={<Navigate to="/queue?tab=pipelines" replace />} />
        <Route path="stats" element={<StatsPage />} />
        <Route path="profiles" element={<ProfilesPage />} />
        <Route path="filament-profiles" element={<FilamentProfilesPage />} />
        <Route path="finance" element={<PermissionRoute permission="cost_centers:read_own"><FinancePage /></PermissionRoute>} />
        <Route path="maintenance" element={<MaintenancePage />} />
        <Route path="calculator" element={<PermissionRoute permission="calculator:read"><CalculatorPage /></PermissionRoute>} />
        <Route path="projects" element={<ProjectListPage />} />
        <Route path="projects/:id" element={<ProjectDetailPage />} />
        <Route path="aito" element={<PermissionRoute permission="aito:read"><AitoPage /></PermissionRoute>} />
        <Route path="orders" element={<PermissionRoute permission="orders:read"><OrderBoardPage /></PermissionRoute>} />
        <Route path="revenue" element={<PermissionRoute permission="revenue:read"><RevenuePage /></PermissionRoute>} />
        <Route path="stock-adjustment" element={<PermissionRoute permission="stock_adjust:read"><StockAdjustmentPage /></PermissionRoute>} />
        <Route path="inventory" element={<InventoryPage />} />
        <Route path="files" element={<FileManagerPage />} />
        <Route path="files/trash" element={<LibraryTrashPage />} />
        <Route path="model-sources" element={<PermissionRoute permission={['makerworld:view', 'manyfold:view']}><ModelSourcesPage /></PermissionRoute>} />
        {/* The page was MakerWorld-only until Manyfold joined it (#1471); old links and bookmarks still land on that tab. */}
        <Route path="makerworld" element={<Navigate to="/model-sources?tab=makerworld" replace />} />
        <Route path="settings" element={<PermissionRoute permission="settings:read"><SettingsPage /></PermissionRoute>} />
        <Route path="groups/new" element={<PermissionRoute permission="groups:create"><GroupEditPage /></PermissionRoute>} />
        <Route path="groups/:id/edit" element={<PermissionRoute permission="groups:update"><GroupEditPage /></PermissionRoute>} />
        <Route path="printer-locations" element={<PermissionRoute permission="printers:read"><PrinterLocationsPage /></PermissionRoute>} />
        <Route path="users" element={<Navigate to="/settings?tab=users" replace />} />
        <Route path="groups" element={<Navigate to="/settings?tab=users" replace />} />
        <Route path="system" element={<SystemInfoPage />} />
        {/* Any signed-in user: what to enter in the slicer, without Settings access (#3602). */}
        <Route path="connect-slicer" element={<ConnectSlicerPage />} />
        <Route path="notifications" element={<NotificationsPage />} />
        <Route path="gcode-viewer" element={<GCodeViewerPage />} />
        <Route path="external/:id" element={<ExternalLinkPage />} />
        <Route path="camera-tokens" element={<Navigate to="/settings?tab=camera#card-camera-tokens" replace />} />
      </Route>
    </>,
  ),
);

function App() {
  return (
    <ErrorBoundary>
      <ToastProvider>
        <QueryClientProvider client={queryClient}>
          <AuthProvider>
            {/* ThemeProvider sits inside AuthProvider so its initial
                ``api.getSettings()`` fetch can wait for AuthContext to
                resolve — otherwise it fires unconditionally on every
                login page load and returns 401. ErrorBoundary uses
                inline styles, so a missing theme on a crash screen is
                not a regression. */}
            <ThemeProvider>
            <ColorCatalogProvider>
            <SliceJobTrackerProvider>
            <FullscreenProvider>
            <StreamTokenSync />
            <Suspense fallback={<RouteLoading />}>
              <RouterProvider router={router} />
            </Suspense>
            </FullscreenProvider>
            </SliceJobTrackerProvider>
            </ColorCatalogProvider>
            </ThemeProvider>
          </AuthProvider>
        </QueryClientProvider>
      </ToastProvider>
    </ErrorBoundary>
  );
}

export default App;
