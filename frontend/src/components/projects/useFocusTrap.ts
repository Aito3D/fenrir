import { useEffect, useState } from 'react';
import type { RefObject } from 'react';

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

// Open traps, innermost last: only the top one handles Tab (a dialog opened over another).
const stack: object[] = [];

/** A modal's focus: Tab and Shift+Tab cycle inside `ref`, and on unmount focus goes back to the
 *  element that had it when the dialog first rendered (its opener), if that is still on the page.
 *  Moving focus in on mount stays with `useIsolatedEscape`. */
export function useFocusTrap(ref: RefObject<HTMLElement | null>) {
  // Read during the first render, before the dialog's own autoFocus takes the focus.
  const [opener] = useState(() => (document.activeElement instanceof HTMLElement ? document.activeElement : null));
  useEffect(() => {
    const id = {};
    stack.push(id);
    const onKey = (e: KeyboardEvent) => {
      const node = ref.current;
      if (e.key !== 'Tab' || !node || stack[stack.length - 1] !== id) return;
      const items = Array.from(node.querySelectorAll<HTMLElement>(FOCUSABLE)).filter((el) => !el.closest('[inert]'));
      const active = document.activeElement;
      if (items.length === 0) {
        e.preventDefault();
        node.focus();
      } else if (e.shiftKey && (active === items[0] || !items.includes(active as HTMLElement))) {
        e.preventDefault();
        items[items.length - 1].focus();
      } else if (!e.shiftKey && (active === items[items.length - 1] || !items.includes(active as HTMLElement))) {
        e.preventDefault();
        items[0].focus();
      }
    };
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('keydown', onKey);
      stack.splice(stack.indexOf(id), 1);
      if (opener?.isConnected) opener.focus();
    };
  }, [ref, opener]);
}
