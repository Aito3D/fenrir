/**
 * The timeline draws each lane's pending jobs chained end to end, so the order
 * it chains them in is a claim about what the scheduler will dispatch next.
 *
 * It used to chain by queue position alone, which meant turning
 * Shortest-Job-First on changed the scheduler and the pending list but left
 * the timeline drawing the pre-SJF queue forever (#3043).
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { QueueTimelineView, HOVER_CARD_DWELL_MS } from '../../components/QueueTimelineView';
import type { PrintQueueItem, Printer } from '../../api/client';
import { assignBarRows } from '../../utils/timelineRows';

const HOUR = 3600;

const printers = [{ id: 1, name: 'Workshop X1C', model: 'X1C' }] as unknown as Printer[];

// Something has to be running for a lane to forecast at all: an idle printer's
// ASAP queue has no committed anchor to chain from, so the view drops it.
const running = {
  id: 100,
  printer_id: 1,
  status: 'printing',
  position: 0,
  archive_name: 'Running now',
  print_time_seconds: HOUR,
  started_at: new Date(Date.now() - 30 * 60 * 1000).toISOString(),
} as unknown as PrintQueueItem;

const pending = (
  id: number,
  name: string,
  position: number,
  printTimeSeconds: number,
  over: Partial<PrintQueueItem> = {},
) =>
  ({
    id,
    printer_id: 1,
    status: 'pending',
    position,
    archive_name: name,
    print_time_seconds: printTimeSeconds,
    scheduled_time: null,
    manual_start: false,
    waiting_reason: null,
    ...over,
  }) as unknown as PrintQueueItem;

const queueItems = [
  running,
  pending(1, 'Long job', 1, 2 * HOUR),
  pending(2, 'Short job', 2, HOUR / 2),
  pending(3, 'Medium job', 3, HOUR),
];

function renderTimeline(sjfEnabled: boolean) {
  render(
    <QueueTimelineView
      queueItems={queueItems}
      printers={printers}
      printerStatuses={{ 1: { progress: 50, remaining_time: 30, state: 'RUNNING' } }}
      sjfEnabled={sjfEnabled}
      onItemClick={() => {}}
      t={(key: string) => key}
    />,
  );
}

/** Bar names, left to right. Bars are absolutely positioned, so the rendered
 *  offset is what the user reads -- not DOM order. The accessible name leads
 *  with the display name, which is cleaner to match on than the bar's own
 *  text (name and duration sit in adjacent divs with no separator). */
function barsLeftToRight(): string[] {
  return screen
    .getAllByRole('button')
    .filter(el => el.style.left.endsWith('%'))
    .sort((a, b) => parseFloat(a.style.left) - parseFloat(b.style.left))
    .map(el => (el.getAttribute('aria-label') ?? '').split(' \u00b7 ')[0]);
}

describe('QueueTimelineView job ordering', () => {
  it('chains by queue position when SJF is off', () => {
    renderTimeline(false);
    expect(barsLeftToRight()).toEqual(['Running now', 'Long job', 'Short job', 'Medium job']);
  });

  it('chains shortest-first when SJF is on', () => {
    renderTimeline(true);
    expect(barsLeftToRight()).toEqual(['Running now', 'Short job', 'Medium job', 'Long job']);
  });

  it('keeps a jumped item ahead of a shorter one', () => {
    // The starvation guard is part of the scheduler's order too, so the
    // timeline has to draw it or it lies about the long job that is finally
    // about to run.
    render(
      <QueueTimelineView
        queueItems={[
          running,
          pending(1, 'Short job', 1, HOUR / 2),
          pending(2, 'Long job', 2, 2 * HOUR, { been_jumped: true }),
        ]}
        printers={printers}
        printerStatuses={{ 1: { progress: 50, remaining_time: 30, state: 'RUNNING' } }}
        sjfEnabled
        onItemClick={() => {}}
        t={(key: string) => key}
      />,
    );
    // Position order would put the short job first, so this only passes if
    // been_jumped is actually consulted.
    expect(barsLeftToRight()).toEqual(['Running now', 'Long job', 'Short job']);
  });
});

describe('QueueTimelineView and the scheduler waiting reasons (#3074)', () => {
  /** The scheduler now puts a reason on a pinned item too, and the commonest
   *  one by far -- "Busy: <printer>" -- describes the very chain this view
   *  forecasts. Dropping every item that has a reason would empty the timeline
   *  for anyone whose queue is pinned to specific printers. */
  function renderWith(items: PrintQueueItem[]) {
    render(
      <QueueTimelineView
        queueItems={items}
        printers={printers}
        printerStatuses={{ 1: { progress: 50, remaining_time: 30, state: 'RUNNING' } }}
        sjfEnabled={false}
        onItemClick={() => {}}
        t={(key: string) => key}
      />,
    );
  }

  it('still forecasts an item that is only waiting its turn', () => {
    renderWith([
      running,
      pending(1, 'Long job', 1, 2 * HOUR, { waiting_reason: 'Busy: X1C-01' }),
      pending(2, 'Medium job', 2, HOUR, { waiting_reason: 'Busy: X1C-01' }),
    ]);
    expect(barsLeftToRight()).toEqual(['Running now', 'Long job', 'Medium job']);
  });

  it('still forecasts one held behind a drying cycle', () => {
    renderWith([running, pending(1, 'Long job', 1, 2 * HOUR, { waiting_reason: 'Busy: X1C-01 (drying)' })]);
    expect(barsLeftToRight()).toEqual(['Running now', 'Long job']);
  });

  it('drops one that is waiting for the user', () => {
    // These do not start on their own, so a bar would be a promise the queue
    // cannot keep.
    for (const reason of [
      'Waiting for plate confirmation: X1C-01',
      'Offline, no Auto On smart plug: X1C-01',
      'Waiting on Enclosure Door',
      'Waiting for filament: X1C-01 (needs PETG)',
    ]) {
      const { unmount } = render(
        <QueueTimelineView
          queueItems={[running, pending(1, 'Long job', 1, 2 * HOUR, { waiting_reason: reason })]}
          printers={printers}
          printerStatuses={{ 1: { progress: 50, remaining_time: 30, state: 'RUNNING' } }}
          sjfEnabled={false}
          onItemClick={() => {}}
          t={(key: string) => key}
        />,
      );
      expect(barsLeftToRight()).toEqual(['Running now']);
      unmount();
    }
  });
});

/**
 * Hovering a bar opens a card with what the bar truncates: the schedule, the
 * print settings and the PDM project / Aito client behind the job. A sweep
 * across lanes must not flash a card per bar, so it waits a short dwell.
 */
describe('QueueTimelineView hover card', () => {
  const linked = pending(7, 'Guide sangle v2', 1, 4 * HOUR, {
    filament_type: 'PA-CF',
    filament_used_grams: 64,
    bed_type: 'Engineering Plate',
    nozzle_diameter: 0.4,
    layer_height: 0.16,
    project_code: 'PRJ-0151',
    project_name: 'Sangles Hiva Oa',
    revision_item_name: 'Guide sangle',
    revision_number: 2,
    revision_status: 'valide',
    aito_task_id: 12,
    aito_task_title: 'Guides sangle ×4',
    aito_client_name: 'Hiva Oa Nautique',
    aito_due_date: '2026-10-19',
    aito_quantity: 4,
    aito_board_column: 'print',
  });

  function renderWithLinked(items: PrintQueueItem[] = [running, linked]) {
    render(
      <QueueTimelineView
        queueItems={items}
        printers={printers}
        printerStatuses={{ 1: { progress: 50, remaining_time: 30, state: 'RUNNING' } }}
        sjfEnabled={false}
        onItemClick={() => {}}
        t={(key: string) => key}
      />,
    );
  }

  const bar = (name: string) =>
    screen.getAllByRole('button').find(el => (el.getAttribute('aria-label') ?? '').startsWith(name))!;

  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('on touch, the first tap opens the card and the second one acts', () => {
    const onItemClick = vi.fn();
    render(
      <QueueTimelineView
        queueItems={[running, linked]}
        printers={printers}
        printerStatuses={{ 1: { progress: 50, remaining_time: 30, state: 'RUNNING' } }}
        sjfEnabled={false}
        onItemClick={onItemClick}
        t={(key: string) => key}
      />,
    );
    const tap = () => {
      fireEvent.pointerDown(bar('Guide sangle v2'), { pointerType: 'touch' });
      fireEvent.click(bar('Guide sangle v2'));
    };
    tap();
    expect(screen.getByTestId('queue-job-hover-card')).toBeInTheDocument();
    expect(onItemClick).not.toHaveBeenCalled();
    tap();
    expect(onItemClick).toHaveBeenCalledTimes(1);
  });

  it('opens after the dwell, not on entry', () => {
    renderWithLinked();
    fireEvent.mouseEnter(bar('Guide sangle v2'));
    expect(screen.queryByTestId('queue-job-hover-card')).toBeNull();
    act(() => {
      vi.advanceTimersByTime(HOVER_CARD_DWELL_MS);
    });
    const card = screen.getByTestId('queue-job-hover-card');
    expect(card).toHaveTextContent('Guide sangle v2');
    expect(card).toHaveTextContent('PRJ-0151');
    expect(card).toHaveTextContent('Sangles Hiva Oa');
    expect(card).toHaveTextContent('R2');
    expect(card).toHaveTextContent('projectsPdm.files.statusValide');
    expect(card).toHaveTextContent('Hiva Oa Nautique');
    expect(card).toHaveTextContent('Guides sangle ×4');
    expect(card).toHaveTextContent('aito.columns.print');
    expect(card).toHaveTextContent('PA-CF');
    expect(card).toHaveTextContent('64 g');
    expect(card).toHaveTextContent('Engineering Plate');
  });

  it('never opens for a bar the pointer only crossed', () => {
    renderWithLinked();
    fireEvent.mouseEnter(bar('Guide sangle v2'));
    act(() => {
      vi.advanceTimersByTime(HOVER_CARD_DWELL_MS / 2);
    });
    fireEvent.mouseLeave(bar('Guide sangle v2'));
    act(() => {
      vi.advanceTimersByTime(HOVER_CARD_DWELL_MS * 2);
    });
    expect(screen.queryByTestId('queue-job-hover-card')).toBeNull();
  });

  it('stays open while the pointer is inside the card, closes on Escape', () => {
    renderWithLinked();
    fireEvent.mouseEnter(bar('Guide sangle v2'));
    act(() => {
      vi.advanceTimersByTime(HOVER_CARD_DWELL_MS);
    });
    const card = screen.getByTestId('queue-job-hover-card');
    fireEvent.mouseLeave(bar('Guide sangle v2'));
    fireEvent.mouseEnter(card);
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(screen.getByTestId('queue-job-hover-card')).toBeInTheDocument();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByTestId('queue-job-hover-card')).toBeNull();
  });

  it('says so when the job has no project and no client task', () => {
    renderWithLinked([running, pending(8, 'Ball.gcode.3mf', 1, HOUR)]);
    fireEvent.mouseEnter(bar('Ball.gcode.3mf'));
    act(() => {
      vi.advanceTimersByTime(HOVER_CARD_DWELL_MS);
    });
    const card = screen.getByTestId('queue-job-hover-card');
    expect(card).toHaveTextContent('queue.timeline.card.noProject');
    expect(card).toHaveTextContent('queue.timeline.card.noTask');
  });

  it('shows the running job as printing with its progress', () => {
    renderWithLinked();
    fireEvent.mouseEnter(bar('Running now'));
    act(() => {
      vi.advanceTimersByTime(HOVER_CARD_DWELL_MS);
    });
    expect(screen.getByTestId('queue-job-hover-card')).toHaveTextContent('queue.timeline.card.printing · 50%');
  });
});

describe('QueueTimelineView "Any model" lanes', () => {
  const fleet = [
    { id: 1, name: 'X1C-01', model: 'X1C' },
    { id: 2, name: 'X1C-02', model: 'X1C' },
    { id: 3, name: 'A1-01', model: 'A1' },
  ] as unknown as Printer[];
  const anyX1C = pending(50, 'Any model job', 1, HOUR, {
    printer_id: null,
    target_model: 'X1C',
    waiting_reason: 'Busy: X1C-01 | Busy: X1C-02',
  });
  const printingOn = (id: number, printerId: number) =>
    ({ ...running, id, printer_id: printerId, archive_name: `Running ${id}` }) as unknown as PrintQueueItem;

  function renderFleet(items: PrintQueueItem[], statuses: Record<number, { remaining_time: number }>) {
    render(
      <QueueTimelineView
        queueItems={items}
        printers={fleet}
        printerStatuses={statuses}
        sjfEnabled={false}
        onItemClick={() => {}}
        t={(key: string) => key}
      />,
    );
  }
  const barNamed = (name: string) =>
    screen.queryAllByRole('button').find(el => (el.getAttribute('aria-label') ?? '').startsWith(`${name} ·`));

  it('chains off the first printer of that model to free up', () => {
    renderFleet([printingOn(101, 1), printingOn(102, 2), anyX1C], { 1: { remaining_time: 90 }, 2: { remaining_time: 30 } });
    const hourStart = new Date();
    hourStart.setMinutes(0, 0, 0);
    const expectedPct = ((Date.now() + 30 * 60_000 - hourStart.getTime()) / (24 * 3600_000)) * 100;
    const bar = barNamed('Any model job');
    expect(bar).toBeDefined();
    expect(parseFloat(bar!.style.left)).toBeCloseTo(expectedPct, 1);
  });

  it('stays off the timeline while only another model is busy', () => {
    renderFleet([printingOn(103, 3), anyX1C], { 3: { remaining_time: 30 } });
    expect(barNamed('Any model job')).toBeUndefined();
  });

  it('only chains off printers in the job\'s target location', () => {
    const located = fleet.map((p) => ({ ...p, location: p.id === 1 ? 'Shop' : 'Home' })) as unknown as Printer[];
    const shopJob = { ...anyX1C, target_location: 'Shop' } as PrintQueueItem;
    render(
      <QueueTimelineView
        queueItems={[printingOn(101, 1), printingOn(102, 2), shopJob]}
        printers={located}
        printerStatuses={{ 1: { remaining_time: 90 }, 2: { remaining_time: 30 } }}
        sjfEnabled={false}
        onItemClick={() => {}}
        t={(key: string) => key}
      />,
    );
    const hourStart = new Date();
    hourStart.setMinutes(0, 0, 0);
    // X1C-02 frees up first but is at Home; the Shop job waits on X1C-01 (90 min)
    const expectedPct = ((Date.now() + 90 * 60_000 - hourStart.getTime()) / (24 * 3600_000)) * 100;
    expect(parseFloat(barNamed('Any model job')!.style.left)).toBeCloseTo(expectedPct, 1);
  });
});

describe('QueueTimelineView short jobs and zoom (#3796)', () => {
  /** jsdom lays nothing out, so the track is given a width here: 480px for a
   *  24h window, about what the reporter's screenshot shows. */
  const TRACK_PX = 480;
  let clientWidth: PropertyDescriptor | undefined;

  beforeEach(() => {
    clientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth');
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get: () => TRACK_PX });
  });

  afterEach(() => {
    if (clientWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', clientWidth);
    // setup.ts stubs localStorage with bare vi.fn()s.
    vi.mocked(localStorage.getItem).mockReset();
    vi.mocked(localStorage.setItem).mockReset();
  });

  // Five-minute jobs back to back: each is 1.7px of a 24h window but drawn 32px.
  const shortJobs = [
    running,
    pending(1, 'Short A', 1, 5 * 60),
    pending(2, 'Short B', 2, 5 * 60),
    pending(3, 'Short C', 3, 5 * 60),
  ];

  function renderItems(items: PrintQueueItem[], remainingMinutes = 30) {
    return render(
      <QueueTimelineView
        queueItems={items}
        printers={printers}
        printerStatuses={{ 1: { progress: 50, remaining_time: remainingMinutes, state: 'RUNNING' } }}
        sjfEnabled={false}
        onItemClick={() => {}}
        t={(key: string, options?: Record<string, unknown>) => {
          if (key === 'queue.timeline.window.hours') return `${options?.count}h`;
          return options?.duration ? `${key}:${options.duration}` : key;
        }}
      />,
    );
  }

  /** [left px, right px, top] of each bar as drawn, keyed by name. */
  function drawnBars(): Record<string, { left: number; right: number; top: number }> {
    const out: Record<string, { left: number; right: number; top: number }> = {};
    for (const el of screen.getAllByRole('button').filter(b => b.style.left.endsWith('%'))) {
      const left = (parseFloat(el.style.left) / 100) * TRACK_PX;
      const pct = /max\(32px, ([\d.e-]+)%\)/.exec(el.style.width);
      const right = left + Math.max(32, pct ? (parseFloat(pct[1]) / 100) * TRACK_PX : 0);
      out[(el.getAttribute('aria-label') ?? '').split(' \u00b7 ')[0]] = { left, right, top: parseFloat(el.style.top) };
    }
    return out;
  }

  function overlapping(bars: Record<string, { left: number; right: number; top: number }>): string[][] {
    const names = Object.keys(bars);
    const hits: string[][] = [];
    for (const a of names) {
      for (const b of names) {
        const x = bars[a];
        const y = bars[b];
        if (a < b && x.top === y.top && x.left < y.right - 0.5 && y.left < x.right - 0.5) hits.push([a, b]);
      }
    }
    return hits;
  }

  it('draws no short job over another', () => {
    renderItems(shortJobs);
    const bars = drawnBars();
    expect(Object.keys(bars).sort()).toEqual(['Running now', 'Short A', 'Short B', 'Short C']);
    expect(overlapping(bars)).toEqual([]);
    // They had to move to rows of their own to get there.
    expect(new Set(Object.values(bars).map(b => b.top)).size).toBeGreaterThan(1);
  });

  it('keeps jobs that do not touch on one row', () => {
    // Each bar at least 2h, so 40px of the 480px day: wider than the minimum.
    renderItems([running, pending(1, 'Long job', 1, 2 * HOUR), pending(2, 'Longer job', 2, 3 * HOUR)], 180);
    expect(new Set(Object.values(drawnBars()).map(b => b.top))).toEqual(new Set([8]));
  });

  it('zooms in to a shorter window and remembers it', () => {
    const { unmount } = renderItems(shortJobs);
    expect(screen.getByRole('button', { name: '24h' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTitle('queue.timeline.window.back:12h')).toBeInTheDocument();
    const gap = (bars: ReturnType<typeof drawnBars>) => bars['Short C'].left - bars['Short A'].left;
    const wideGap = gap(drawnBars());

    fireEvent.click(screen.getByRole('button', { name: '2h' }));
    expect(screen.getByRole('button', { name: '2h' })).toHaveAttribute('aria-pressed', 'true');
    // The arrows step half the window.
    expect(screen.getByTitle('queue.timeline.window.forward:1h')).toBeInTheDocument();
    // Ten minutes between A and C now take 12 times the pixels.
    expect(gap(drawnBars())).toBeCloseTo(wideGap * 12, 3);
    expect(localStorage.setItem).toHaveBeenCalledWith('queue.timelineRangeHours', '2');
    unmount();

    vi.mocked(localStorage.getItem).mockImplementation(key => (key === 'queue.timelineRangeHours' ? '2' : null));
    renderItems(shortJobs);
    expect(screen.getByRole('button', { name: '2h' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('steps a zoomed window by half its width', () => {
    renderItems(shortJobs);
    fireEvent.click(screen.getByRole('button', { name: '2h' }));
    const before = parseFloat(screen.getByLabelText(/^Short A/).style.left);
    fireEvent.click(screen.getByTitle('queue.timeline.window.back:1h'));
    // One hour back in a two-hour window moves every bar half the track right.
    expect(parseFloat(screen.getByLabelText(/^Short A/).style.left)).toBeCloseTo(before + 50, 3);
  });

  it('starts a new zoom at now', () => {
    renderItems(shortJobs);
    // Twelve hours back at 24h; kept, it would show a 2h window ending 10h ago.
    fireEvent.click(screen.getByTitle('queue.timeline.window.back:12h'));
    fireEvent.click(screen.getByRole('button', { name: '2h' }));
    expect(screen.getByLabelText(/^Short A/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'queue.timeline.window.now' })).not.toBeInTheDocument();
  });
});

describe('assignBarRows', () => {
  it('stacks a bar that starts under the minimum width of the one before', () => {
    // 1% of 400px is 4px; the first bar is drawn 32px wide.
    expect(assignBarRows([{ leftPct: 0, widthPct: 1 }, { leftPct: 1, widthPct: 1 }], 400, 32)).toEqual([0, 1]);
  });

  it('reuses a row once the bar on it has ended as drawn', () => {
    expect(
      assignBarRows(
        [
          { leftPct: 0, widthPct: 1 },
          { leftPct: 1, widthPct: 1 },
          { leftPct: 8, widthPct: 1 },
        ],
        400,
        32,
      ),
    ).toEqual([0, 1, 0]);
  });

  it('keeps back-to-back bars wider than the minimum on one row', () => {
    expect(assignBarRows([{ leftPct: 0, widthPct: 25 }, { leftPct: 25, widthPct: 25 }], 400, 32)).toEqual([0, 0]);
  });

  it('leaves every bar on row 0 before the track is measured', () => {
    expect(assignBarRows([{ leftPct: 0, widthPct: 1 }, { leftPct: 1, widthPct: 1 }], 0, 32)).toEqual([0, 0]);
  });
});
