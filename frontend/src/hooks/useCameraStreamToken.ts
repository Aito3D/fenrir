import { useEffect, useRef } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  api,
  setStreamToken,
  getStreamToken,
  setMediaToken,
  getMediaToken,
  withStreamToken,
  MEDIA_COOKIE_MARK,
} from '../api/client';
import { useAuth } from '../contexts/AuthContext';

/**
 * True when `src` resolves (against the current page) to this origin and its
 * path lives under /api/v1/. User-editable content (e.g. notes rendered
 * through DOMPurify) can contain <img src="https://attacker/api/v1/..."> —
 * this gate keeps the viewer's camera/media token from ever being appended
 * to a URL that isn't actually our backend.
 */
function isSameOriginApiV1Src(src: string): boolean {
  try {
    const url = new URL(src, window.location.href);
    return url.origin === window.location.origin && url.pathname.startsWith('/api/v1/');
  } catch {
    return false;
  }
}

/** True for the three live-camera routes, which take the camera stream token.
 *  Everything else under /api/v1/ that a browser loads as an element src is
 *  media and takes the media token (#3025). Cross-origin srcs are never
 *  camera URLs, regardless of path. */
export function isCameraUrl(src: string): boolean {
  return isSameOriginApiV1Src(src) && src.includes('/camera/');
}

/** True for a media URL that authenticates by the media cookie (no token). */
function isCookieMediaUrl(src: string): boolean {
  return new RegExp(`[?&]${MEDIA_COOKIE_MARK}(&|$)`).test(src);
}

/**
 * Walks the DOM and updates every <img>/<video> pointing at /api/v1/ so its
 * src carries the right token: the camera token for live-camera URLs, the
 * media token for everything else. Either may be null -- a user without
 * camera:view has no camera token, and their thumbnails must still be
 * rewritten. Exported for unit testing; called from useStreamTokenSync when a
 * token arrives after first render.
 */
export function rewriteMediaSrcWithToken(
  root: ParentNode,
  mediaToken: string | null,
  cameraToken: string | null
): number {
  let updated = 0;
  root
    .querySelectorAll<HTMLImageElement | HTMLVideoElement>(
      'img[src*="/api/v1/"], video[src*="/api/v1/"]'
    )
    .forEach((el) => {
      const src = el.getAttribute('src') || '';
      if (!isSameOriginApiV1Src(src)) return;
      const token = isCameraUrl(src) ? cameraToken : mediaToken;
      if (!token) return;
      if (isCookieMediaUrl(src)) {
        // Authenticated by the cookie a fresh mint just renewed: leave the URL
        // alone (it is the cache key) and only retry an image that failed.
        // Once per element: a thumbnail that is simply missing (404) must not
        // be re-requested on every token refresh.
        if (el instanceof HTMLImageElement && el.complete && el.naturalWidth === 0 && !el.dataset.ckRetried) {
          el.dataset.ckRetried = '1';
          el.src = src;
          updated += 1;
        }
        return;
      }
      const tokenParam = `token=${encodeURIComponent(token)}`;
      if (src.includes(tokenParam)) return;
      const withoutToken = src.replace(/([?&])token=[^&]*(&|$)/, (_m, pre, post) =>
        post === '&' ? pre : pre === '?' ? '' : ''
      );
      const sep = withoutToken.includes('?') ? '&' : '?';
      el.src = `${withoutToken}${sep}${tokenParam}`;
      updated += 1;
    });
  return updated;
}

/**
 * Fetches and caches the query-param tokens <img>/<video> src URLs need, and
 * publishes them through setMediaToken() / setStreamToken() so the URL
 * generators in client.ts pick them up automatically.
 *
 * Two tokens, fetched independently (#3025):
 *
 *   media  — every signed-in user gets one. Thumbnails, plate previews,
 *            timelapses, cover images and link icons ride on it.
 *   camera — only users with camera:view or camera:view_own, because that
 *            is what minting one costs (#3854: the stream then checks the
 *            print). Asking for it unconditionally would 403 on every page
 *            load for everyone else.
 *
 * Also listens for global image/video load errors on token-protected URLs and
 * refreshes the matching token (e.g. after a backend restart drops them).
 *
 * Mount this hook once near the app root. Components that need token-protected
 * URLs can import withMediaToken / withStreamToken directly.
 */
export function useStreamTokenSync() {
  const { authEnabled, user, loading: authLoading, hasPermission } = useAuth();
  const queryClient = useQueryClient();
  const refreshingRef = useRef(false);

  // Key the tokens by user id so a login/logout invalidates the cache
  // automatically — otherwise a failed anonymous fetch on the login page
  // would be cached and never retried after sign-in.
  //
  // Race-aware gate (same shape as ColorCatalogProvider): wait for
  // ``checkAuthStatus`` to finish before deciding whether to fetch.
  // The previous form ``authEnabled ? !!user : true`` evaluated to
  // ``true`` on first render because ``authEnabled`` defaults to false,
  // firing a 401 POST on the login page before AuthContext had a chance
  // to settle on ``authEnabled=true, user=null``.
  const signedIn = !authLoading && (!authEnabled || user !== null);

  const { data: mediaData } = useQuery({
    queryKey: ['media-token', user?.id ?? null],
    queryFn: () => api.getMediaToken(),
    enabled: signedIn,
    staleTime: 50 * 60 * 1000, // refresh at 50 min (tokens expire at 60)
    refetchInterval: 50 * 60 * 1000,
  });

  // Only ask for a camera token when the user may actually have one. When auth
  // is disabled hasPermission() is vacuously true, which is correct — the mint
  // endpoint is open then too.
  const canViewCamera = !authEnabled || hasPermission('camera:view') || hasPermission('camera:view_own');
  // camera:view_own only (#3854): a camera URL also fails, with a good token,
  // when the printer is not running their print.
  const ownCameraOnly = authEnabled && !hasPermission('camera:view') && hasPermission('camera:view_own');

  const { data: cameraData } = useQuery({
    queryKey: ['camera-stream-token', user?.id ?? null],
    queryFn: () => api.getCameraStreamToken(),
    enabled: signedIn && canViewCamera,
    staleTime: 50 * 60 * 1000,
    refetchInterval: 50 * 60 * 1000,
  });

  const mediaTokenValue = mediaData?.token ?? null;
  const cameraTokenValue = cameraData?.token ?? null;

  useEffect(() => {
    setMediaToken(mediaTokenValue);
    setStreamToken(cameraTokenValue);

    // Images/videos that rendered before a token arrived have src URLs
    // without ?token=…; update them in place so they reload with auth.
    if (mediaTokenValue || cameraTokenValue) {
      rewriteMediaSrcWithToken(document, mediaTokenValue, cameraTokenValue);
    }

    return () => {
      setMediaToken(null);
      setStreamToken(null);
    };
  }, [mediaTokenValue, cameraTokenValue]);

  // Listen for image/video load errors on token-protected URLs.
  // When the backend restarts, in-memory tokens are lost and all
  // thumbnail/stream requests return 401. This handler detects that and
  // forces a refresh of whichever token the failing URL used, so images
  // recover without a page reload.
  useEffect(() => {
    if (!authEnabled) return;

    const handleError = (event: Event) => {
      const el = event.target;
      if (!(el instanceof HTMLImageElement || el instanceof HTMLVideoElement)) return;

      const src = el.src || '';
      if (!isSameOriginApiV1Src(src)) return;
      const camera = isCameraUrl(src);
      const token = camera ? getStreamToken() : getMediaToken();
      const usedOurCredential =
        src.includes(`token=${encodeURIComponent(token ?? '')}`) || (isCookieMediaUrl(src) && !el.dataset.ckRetried);
      if (!token || !usedOurCredential) return;

      // This image/video used one of our tokens and failed — likely invalid
      if (refreshingRef.current) return;
      refreshingRef.current = true;
      // Reset after a delay so future errors can trigger another refresh
      setTimeout(() => {
        refreshingRef.current = false;
      }, 5000);

      const refresh = () =>
        queryClient.invalidateQueries({
          queryKey: camera ? ['camera-stream-token'] : ['media-token'],
        });
      const printer = camera && ownCameraOnly ? /\/printers\/(\d+)\/camera\//.exec(src) : null;
      if (printer) {
        // Refused because the print is not theirs (403), not because the
        // token died: a new token would be refused the same way.
        api
          .getCameraAccess(Number(printer[1]))
          .then(({ allowed }) => {
            if (allowed) refresh();
          })
          .catch(() => {});
        return;
      }
      refresh();
    };

    // Use capture phase to catch errors before they're swallowed
    document.addEventListener('error', handleError, true);
    return () => document.removeEventListener('error', handleError, true);
  }, [authEnabled, ownCameraOnly, queryClient]);
}

/**
 * Hook for components that need to wrap camera URLs with the stream token.
 * Returns a withToken function that appends ?token=xxx when auth is enabled.
 */
export function useCameraStreamToken() {
  return { withToken: withStreamToken };
}
