const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/** onKeyDown for an aria-modal dialog: keeps Tab / Shift+Tab cycling inside `container`. */
export function trapTabKey(
  e: { key: string; shiftKey: boolean; target: EventTarget; preventDefault: () => void },
  container: HTMLElement | null,
) {
  // React bubbles keydown out of portals: a nested dialog rendered elsewhere in the DOM keeps its own Tab.
  if (e.key !== 'Tab' || !container || !container.contains(e.target as Node)) return;
  const items = Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
    (el) => !el.closest('[aria-hidden="true"]'),
  );
  if (items.length === 0) {
    e.preventDefault();
    container.focus();
    return;
  }
  const first = items[0];
  const last = items[items.length - 1];
  const active = document.activeElement;
  // Focus on the container itself (tabIndex -1) counts as "before first"
  if (e.shiftKey && (active === first || active === container)) {
    e.preventDefault();
    last.focus();
  } else if (!e.shiftKey && active === last) {
    e.preventDefault();
    first.focus();
  }
}
