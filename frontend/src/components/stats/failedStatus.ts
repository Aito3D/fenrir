/** A run the backend counts as a failure: failed, or aborted (stopped by the printer, not by the user). */
export function isFailedStatus(status: string | null | undefined): boolean {
  return status === 'failed' || status === 'aborted';
}
