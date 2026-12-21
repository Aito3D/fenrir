import type { ComponentType } from 'react';
import { Grid, Grid2x2, LayoutGrid } from 'lucide-react';

export type GridLayout = 'compact' | 'default' | 'large';

/** Backend hard cap on grid-stream printer count (camera.py grid-stream route: "Maximum 30 printers per grid stream"). */
export const GRID_STREAM_MAX_PRINTERS = 30;

export const GRID_LAYOUT_COLS: Record<GridLayout, string> = {
  compact: 'grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 2xl:grid-cols-6',
  default: 'grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-5',
  large:   'grid-cols-1 sm:grid-cols-1 lg:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4',
};

/**
 * 2×2 spotlight span per layout — must only kick in at breakpoints where the
 * layout above has ≥2 columns: a 2-column span on a 1-column grid makes CSS
 * grid add an implicit column and squeezes every other tile. Compact has 2
 * columns at base, default from `sm`, large only from `lg`.
 */
export const SPOTLIGHT_SPAN_CLASS: Record<GridLayout, string> = {
  compact: 'col-span-2 row-span-2',
  default: 'sm:col-span-2 sm:row-span-2',
  large: 'lg:col-span-2 lg:row-span-2',
};

export const GRID_LAYOUT_ICONS: Record<GridLayout, ComponentType<{ className?: string }>> = {
  compact: Grid,
  default: Grid2x2,
  large: LayoutGrid,
};

/** Blink cycle length — must match the grid-border-blink duration in index.css. */
export const GRID_BLINK_PERIOD_MS = 2500;

/**
 * Card highlight class per printer state — the at-a-distance signal on the
 * camera wall. Steady border = all good; blinking border = operator action
 * needed (yellow paused, blue pickup ready, red failed). Green — steady or
 * glowing — always means printing; finished uses blue-400 to match the
 * status legend dots on PrintersPage.
 *
 * Blink branches must not carry `!border-*` classes: the `!important`
 * declaration would beat the CSS border-color animation.
 */
export function gridCardHighlightClass(opts: {
  connected: boolean;
  maintenance?: boolean;
  state: string | null;
  plateCleared: boolean;
  hasQueuedJobs: boolean;
}): string {
  if (opts.maintenance) return '!border-amber-400/50';
  if (!opts.connected) return '!border-transparent';
  if (opts.state === 'RUNNING') {
    return '!border-bambu-green !shadow-[0_0_10px_1px_color-mix(in_srgb,var(--accent)_35%,transparent)]';
  }
  if (opts.state === 'PAUSE') return 'animate-grid-border-blink';
  // Finished: print ready for pickup. `hasQueuedJobs && plateCleared` means the
  // queue flow already confirmed the plate was cleared — nothing left to fetch.
  // (plateCleared alone is unusable here: it defaults to true for non-queue users.)
  if (opts.state === 'FINISH' && !(opts.hasQueuedJobs && opts.plateCleared)) {
    return 'animate-grid-border-blink [--blink-color:rgb(96_165_250)] !shadow-[0_0_12px_2px_rgb(96_165_250/0.3)]';
  }
  if (opts.state === 'FAILED') return 'animate-grid-border-blink [--blink-color:rgb(248_113_113)]';
  return '!border-transparent';
}

/**
 * Inline style syncing a blinking card to a shared epoch clock, so every
 * blinking tile on the wall pulses in phase no matter when it mounted.
 * The negative delay makes phase = (epoch time mod period) — mount time and
 * re-renders cancel out of the equation.
 */
export function gridBlinkSyncStyle(
  highlightClass: string,
  now: number = Date.now(),
): { animationDelay: string } | undefined {
  if (!highlightClass.includes('animate-grid-border-blink')) return undefined;
  return { animationDelay: `-${now % GRID_BLINK_PERIOD_MS}ms` };
}

/** 16:9 — every wall tile is `aspect-video`. */
const TILE_ASPECT = 16 / 9;

export interface WallFit {
  cols: number;
  /** Column width in px; the grid centers columns of exactly this width. */
  tileWidth: number;
  /**
   * Grid cells per tile side: 1 = every tile is one cell; 2 = idle tiles are
   * one cell and the rest span 2×2 (spotlights 4×4), see WALL_SPAN_CLASS.
   */
  scale: 1 | 2;
}

/** Span of a fullscreen-wall tile, indexed by its size, when the fit's scale is 2. */
export const WALL_SPAN_CLASS = {
  small: '',
  normal: 'col-span-2 row-span-2',
  spotlight: 'col-span-4 row-span-4',
} as const;

/**
 * Whether a tile is shown half-size on the fullscreen wall: nothing on it
 * needs a look (offline, maintenance, idle, a finished plate already
 * cleared). Printing, paused, failed and pickup-ready tiles keep full size.
 */
export function isWallSmall(opts: {
  connected: boolean;
  maintenance?: boolean;
  state: string | null;
  plateCleared: boolean;
  hasQueuedJobs: boolean;
}): boolean {
  if (!opts.connected || opts.maintenance) return true;
  if (opts.state === 'RUNNING' || opts.state === 'PAUSE' || opts.state === 'FAILED') return false;
  // Same pickup-ready test as gridCardHighlightClass's blinking blue border.
  if (opts.state === 'FINISH' && !(opts.hasQueuedJobs && opts.plateCleared)) return false;
  return true;
}

/**
 * Best-fit column count for the fullscreen wall: pick the layout that renders
 * the LARGEST tiles that still fit every row inside the viewport, instead of
 * the breakpoint column classes (which size tiles by width alone and can
 * leave a third of a kiosk display black below the last row).
 *
 * For each candidate column count the tile width is capped by both axes —
 * `(width - gaps) / cols` horizontally and `(height - gaps) / rows * 16/9`
 * vertically — and the candidate maximizing that cap wins. Ties prefer fewer
 * columns (wider tiles over emptier last rows).
 *
 * Spotlighted tiles span 2×2, so each consumes 4 grid slots and forces at
 * least 2 columns. Row math treats those slots as if they were laid out
 * contiguously — close enough for sizing, exact when there are none.
 *
 * `small` tiles (not spotlighted, see isWallSmall) switch the wall to a
 * half-size cell grid: they take one cell, every other tile 2×2, a
 * spotlight 4×4. Without any, the grid keeps one cell per tile.
 */
export function computeWallFit(opts: {
  count: number;
  spotlights?: number;
  small?: number;
  width: number;
  height: number;
  gap: number;
}): WallFit | null {
  const { count, width, height, gap } = opts;
  const spotlights = Math.min(opts.spotlights ?? 0, count);
  const small = Math.min(opts.small ?? 0, count - spotlights);
  if (count <= 0 || width <= 0 || height <= 0) return null;

  const scale: 1 | 2 = small > 0 ? 2 : 1;
  const normal = count - spotlights - small;
  const slots = small + normal * scale * scale + spotlights * 4 * scale * scale;
  const minCols = spotlights > 0 ? 2 * scale : normal > 0 ? scale : 1;
  let best: WallFit | null = null;
  for (let cols = minCols; cols <= slots; cols++) {
    const rows = Math.ceil(slots / cols);
    const widthCap = (width - gap * (cols - 1)) / cols;
    const heightCap = ((height - gap * (rows - 1)) / rows) * TILE_ASPECT;
    const tileWidth = Math.floor(Math.min(widthCap, heightCap));
    if (tileWidth <= 0) continue;
    if (!best || tileWidth > best.tileWidth) best = { cols, tileWidth, scale };
  }
  return best;
}

/** Minutes two prints' ETAs must differ before their wall tiles swap places. */
export const ETA_SWAP_THRESHOLD_MIN = 5;

/**
 * Hysteresis for the wall's active-print order: ETAs tick every update, so a
 * plain sort makes tiles with close finish times trade places every few
 * seconds. Start from the order on screen (`prevIds`) and swap neighbours only
 * when the later one finishes at least `threshold` minutes sooner. Newcomers
 * enter at their exact-ETA slot. `sorted` must be ETA-ascending.
 */
export function stabilizeEtaOrder<T extends { id: number; remainingTime: number | null }>(
  sorted: T[],
  prevIds: readonly number[],
  threshold = ETA_SWAP_THRESHOLD_MIN,
): T[] {
  const eta = (p: T) => p.remainingTime ?? 0;
  const prevPos = new Map(prevIds.map((id, i) => [id, i]));
  const out = sorted.filter(p => prevPos.has(p.id)).sort((a, b) => prevPos.get(a.id)! - prevPos.get(b.id)!);
  for (const p of sorted) {
    if (prevPos.has(p.id)) continue;
    const at = out.findIndex(q => eta(q) > eta(p));
    out.splice(at === -1 ? out.length : at, 0, p);
  }
  // Each swap fixes a strict inversion of the true ETA order, so this ends.
  for (let swapped = true; swapped; ) {
    swapped = false;
    for (let i = 0; i + 1 < out.length; i++) {
      if (eta(out[i + 1]) <= eta(out[i]) - threshold) {
        [out[i], out[i + 1]] = [out[i + 1], out[i]];
        swapped = true;
      }
    }
  }
  return out;
}
