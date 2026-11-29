/** Statuses the status filter offers on a tab: the queue/timeline only hold
 *  active rows and History only finished ones, so other picks always show nothing. */
const ACTIVE_FILTER_STATUSES: readonly string[] = ['pending', 'slicing', 'slice_failed', 'printing', 'skipped'];
const HISTORY_FILTER_STATUSES: readonly string[] = ['completed', 'failed', 'skipped', 'cancelled'];
export function queueFilterStatuses(tab: string): readonly string[] {
  return tab === 'history' ? HISTORY_FILTER_STATUSES : ACTIVE_FILTER_STATUSES;
}

/** Whether any of the three queue filters is set. `-1` (unassigned) is a
 *  printer filter like any other id; only `null` means "all printers". */
export function hasActiveQueueFilter(filterPrinter: number | null, filterStatus: string, filterLocation: string): boolean {
  return filterPrinter !== null || filterStatus !== '' || filterLocation !== '';
}
