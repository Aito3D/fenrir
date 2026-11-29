/**
 * The order the scheduler will actually dispatch pending queue items in.
 *
 * The backend decides this in SQL (`print_scheduler.check_queue`):
 *
 *     ORDER BY been_jumped DESC,
 *              print_time_seconds ASC NULLS LAST,
 *              position, id
 *
 * with the first two keys only when Shortest-Job-First is on. It is one order
 * across the whole queue, not one per printer (#3200): a job pinned to a
 * printer and an "Any <model>" job both want that printer, and the one higher
 * in this order gets it. Every UI surface that claims to show queue order has
 * to reproduce it, and each one that reproduced it privately drifted: the
 * timeline sorted by `position` alone and so ignored Shortest-Job-First
 * entirely (#3043).
 */

interface OrderableQueueItem {
  printer_id?: number | null;
  target_model?: string | null;
  been_jumped?: boolean;
  print_time_seconds?: number | null;
  position: number;
  id?: number;
}

/**
 * Which swimlane an item is drawn in on the timeline: a named printer, a
 * printer model, or neither. Display only -- lanes do not decide dispatch
 * order, which is global (#3200).
 *
 * Returned as a string rather than a number because the group is a name, not
 * a magnitude. The flat list used to fold `target_model` down to
 * `-charCodeAt(0)`, which gave `X1C` and `X2D` (and `P1S` and `P1P`) the same
 * key and interleaved two lanes into one.
 */
export function queueLaneKey(item: OrderableQueueItem): string {
  if (item.printer_id != null) return `printer:${item.printer_id}`;
  if (item.target_model) return `model:${item.target_model}`;
  return 'unassigned';
}

/**
 * Order two pending items the way the scheduler takes them, whichever printer
 * or model each is queued for.
 *
 * @param sjfEnabled the `queue_shortest_first` setting. When off, the
 *                   scheduler orders by position alone and so does this.
 */
export function compareQueueOrder(
  a: OrderableQueueItem,
  b: OrderableQueueItem,
  sjfEnabled: boolean,
): number {
  if (sjfEnabled) {
    // Starvation guard: an item something else was allowed to jump ahead of
    // goes first next time, whatever the print times say.
    const aJumped = a.been_jumped ? 1 : 0;
    const bJumped = b.been_jumped ? 1 : 0;
    if (aJumped !== bJumped) return bJumped - aJumped;

    // Shortest first, and an item whose duration we don't know yet sorts last
    // rather than winning by looking like a zero-second print (NULLS LAST).
    const aTime = a.print_time_seconds ?? Infinity;
    const bTime = b.print_time_seconds ?? Infinity;
    if (aTime !== bTime) return aTime - bTime;
  }

  if (a.position !== b.position) return a.position - b.position;
  return (a.id ?? 0) - (b.id ?? 0);
}

interface DraggableQueueItem {
  id: number;
  batch_id?: number | null;
}

/**
 * The pending list after dropping `movingIds` (in list order) on the row at
 * `overIndex`, or null when the drop is not a move. Dragging down lands the
 * block after the target, up before it. A target inside another batch anchors
 * on that batch's edge so the block never splits it.
 */
export function reorderForDrop<T extends DraggableQueueItem>(items: T[], movingIds: number[], overIndex: number): T[] | null {
  const target = items[overIndex];
  if (!target || movingIds.length === 0 || movingIds.includes(target.id)) return null;
  const movingDown = items.findIndex((i) => i.id === movingIds[0]) < overIndex;
  let anchor = target;
  if (target.batch_id != null) {
    const kids = items.filter((i) => i.batch_id === target.batch_id);
    anchor = movingDown ? kids[kids.length - 1] : kids[0];
  }
  const remaining = items.filter((i) => !movingIds.includes(i.id));
  const at = remaining.findIndex((i) => i.id === anchor.id);
  if (at === -1) return null;
  const insertAt = movingDown ? at + 1 : at;
  const moving = movingIds.map((id) => items.find((i) => i.id === id)).filter((x): x is T => !!x);
  return [...remaining.slice(0, insertAt), ...moving, ...remaining.slice(insertAt)];
}
