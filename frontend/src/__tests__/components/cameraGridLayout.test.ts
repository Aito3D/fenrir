import { describe, it, expect } from 'vitest';
import { computeWallFit, isWallSmall, stabilizeEtaOrder } from '../../components/cameraGridLayout';

describe('computeWallFit', () => {
  it('returns null for degenerate inputs', () => {
    expect(computeWallFit({ count: 0, width: 1000, height: 800, gap: 8 })).toBeNull();
    expect(computeWallFit({ count: 5, width: 0, height: 800, gap: 8 })).toBeNull();
    expect(computeWallFit({ count: 5, width: 1000, height: 0, gap: 8 })).toBeNull();
  });

  it('a single tile fills whichever axis binds first', () => {
    // Wide box: height binds. heightCap = 500 * 16/9 = 888
    const fit = computeWallFit({ count: 1, width: 2000, height: 500, gap: 8 })!;
    expect(fit.cols).toBe(1);
    expect(fit.tileWidth).toBe(Math.floor(500 * (16 / 9)));
    // Tall box: width binds.
    const fit2 = computeWallFit({ count: 1, width: 600, height: 2000, gap: 8 })!;
    expect(fit2.cols).toBe(1);
    expect(fit2.tileWidth).toBe(600);
  });

  it('the kiosk screenshot case: 20 tiles on a 1990x1010 wall picks 5 columns, not 6', () => {
    // The breakpoint classes rendered 6 columns here, leaving ~260px of black
    // below the last row. Best-fit chooses 5: 4 rows of taller tiles that use
    // the height.
    const fit = computeWallFit({ count: 20, width: 1990, height: 1010, gap: 8 })!;
    expect(fit.cols).toBe(5);
    // width-limited at 5 cols: (1990 - 32) / 5
    expect(fit.tileWidth).toBe(Math.floor((1990 - 32) / 5));
    // And the resulting 4 rows genuinely fit the height.
    const rows = Math.ceil(20 / fit.cols);
    const totalH = rows * (fit.tileWidth * 9) / 16 + (rows - 1) * 8;
    expect(totalH).toBeLessThanOrEqual(1010);
  });

  it('never lets a row overflow the box vertically', () => {
    for (const count of [2, 3, 7, 11, 20, 33]) {
      const fit = computeWallFit({ count, width: 1280, height: 720, gap: 16 })!;
      const rows = Math.ceil(count / fit.cols);
      const totalH = rows * (fit.tileWidth * 9) / 16 + (rows - 1) * 16;
      expect(totalH).toBeLessThanOrEqual(720 + rows); // +rows: Math.floor rounding slack
    }
  });

  it('a spotlight (2x2 tile) consumes 4 slots and forces at least 2 columns', () => {
    const noSpot = computeWallFit({ count: 4, width: 1000, height: 5000, gap: 8 })!;
    expect(noSpot.cols).toBe(1); // tall box: single column is biggest
    const withSpot = computeWallFit({ count: 4, spotlights: 1, width: 1000, height: 5000, gap: 8 })!;
    expect(withSpot.cols).toBeGreaterThanOrEqual(2);
  });

  it('spotlights are clamped to count', () => {
    const fit = computeWallFit({ count: 2, spotlights: 9, width: 1600, height: 900, gap: 8 });
    expect(fit).not.toBeNull();
  });

  it('prefers fewer columns on a tile-width tie', () => {
    // Very tall box: every column count is width-limited only for cols where
    // rows fit; with abundant height, cols=1 always gives the widest tile.
    const fit = computeWallFit({ count: 3, width: 900, height: 100000, gap: 8 })!;
    expect(fit.cols).toBe(1);
  });
});

describe('stabilizeEtaOrder', () => {
  const p = (id: number, remainingTime: number) => ({ id, remainingTime });
  const ids = (list: { id: number }[]) => list.map(x => x.id);

  it('keeps the on-screen order while ETAs differ by less than 5 min', () => {
    expect(ids(stabilizeEtaOrder([p(2, 58), p(1, 60)], [1, 2]))).toEqual([1, 2]);
  });

  it('swaps once the later tile finishes 5 min sooner', () => {
    expect(ids(stabilizeEtaOrder([p(2, 55), p(1, 60)], [1, 2]))).toEqual([2, 1]);
  });

  it('puts a newcomer at its exact-ETA slot', () => {
    expect(ids(stabilizeEtaOrder([p(1, 10), p(3, 20), p(2, 30)], [1, 2]))).toEqual([1, 3, 2]);
  });

  it('drops printers that left the active tier', () => {
    expect(ids(stabilizeEtaOrder([p(2, 30)], [1, 2]))).toEqual([2]);
  });
});

describe('isWallSmall', () => {
  const base = { connected: true, state: 'IDLE', plateCleared: true, hasQueuedJobs: false };
  it('keeps full size only for tiles that need a look', () => {
    expect(isWallSmall({ ...base, state: 'RUNNING' })).toBe(false);
    expect(isWallSmall({ ...base, state: 'PAUSE' })).toBe(false);
    expect(isWallSmall({ ...base, state: 'FAILED' })).toBe(false);
    expect(isWallSmall({ ...base, state: 'FINISH' })).toBe(false); // pickup ready
  });
  it('shrinks idle, offline, maintenance and cleared finished tiles', () => {
    expect(isWallSmall(base)).toBe(true);
    expect(isWallSmall({ ...base, connected: false, state: 'RUNNING' })).toBe(true);
    expect(isWallSmall({ ...base, maintenance: true, state: 'RUNNING' })).toBe(true);
    expect(isWallSmall({ ...base, state: 'FINISH', hasQueuedJobs: true })).toBe(true);
  });
});

describe('computeWallFit with half-size tiles', () => {
  it('keeps one cell per tile when nothing is small', () => {
    expect(computeWallFit({ count: 20, width: 1990, height: 1010, gap: 8 })!.scale).toBe(1);
  });

  it('30 printers, 8 printing, on a 1920x1060 TV: printing tiles beat the all-same-size wall', () => {
    const uniform = computeWallFit({ count: 30, width: 1920, height: 1060, gap: 8 })!;
    const mixed = computeWallFit({ count: 30, small: 22, width: 1920, height: 1060, gap: 8 })!;
    expect(mixed.scale).toBe(2);
    // A printing tile spans 2 cells plus the gap between them.
    expect(mixed.tileWidth * 2 + 8).toBeGreaterThan(uniform.tileWidth);
    // Every cell row fits the height.
    const slots = 22 + 8 * 4;
    const rows = Math.ceil(slots / mixed.cols);
    expect(rows * (mixed.tileWidth * 9) / 16 + (rows - 1) * 8).toBeLessThanOrEqual(1060);
  });

  it('needs room for a 4x4 spotlight', () => {
    const fit = computeWallFit({ count: 6, spotlights: 1, small: 5, width: 1000, height: 50000, gap: 8 })!;
    expect(fit.cols).toBeGreaterThanOrEqual(4);
  });
});
