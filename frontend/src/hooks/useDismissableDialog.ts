import { useEffect, useRef, useState } from 'react';
import type { RefObject } from 'react';

export interface UseDismissableDialogOptions {
  /** The exit-animation duration in ms (e.g. `.animate-drawer-out`). Omit for
   *  dialogs with no exit animation: `requestClose` then calls `onClose`
   *  synchronously and `closing` never becomes true. When given, `requestClose`
   *  instead flips `closing` to true immediately (so callers can swap in their
   *  exit classes that same render) and defers the actual `onClose` a beat
   *  past the animation — `setTimeout` rather than `animationend`, because
   *  that event never fires when reduced motion (or jsdom) replaces the
   *  animation, and a dialog that cannot close is worse than one that skips
   *  its exit. */
  animationMs?: number;
  /** Overrides what Escape does. Receives `requestClose` so it can still
   *  trigger the normal close path conditionally. Defaults to calling
   *  `requestClose()` unconditionally — the right behavior for a dialog where
   *  Escape only ever means "close". Sites where Escape sometimes means
   *  something else first (e.g. stepping back out of a sub-form) supply this
   *  instead of forcing that distinction into the shared hook. */
  onEscape?: (requestClose: () => void) => void;
  /** A request in flight: Escape does nothing until it settles (pass the same
   *  flag to the backdrop, see AitoDialogShell's `busy`). */
  busy?: boolean;
}

export interface UseDismissableDialogResult {
  /** True once a close has been requested and the exit animation is playing.
   *  Always false when `animationMs` is omitted. */
  closing: boolean;
  /** Starts the close: with `animationMs`, flips `closing` and defers `onClose`
   *  past the animation; without it, calls `onClose` immediately. */
  requestClose: () => void;
  /** Attach to the dialog's outermost focusable element (`role="dialog"`,
   *  `tabIndex={-1}`). */
  dialogRef: RefObject<HTMLDivElement | null>;
}

interface OpenDialog {
  dialogRef: RefObject<HTMLDivElement | null>;
  onEscape: () => void;
}

/** Every mounted dialog, innermost last. One window listener serves them all
 *  and hands Escape (and the Tab wrap) to the top one only, so a dialog
 *  stacked over the panel closes alone, even when focus has fallen to body
 *  (a confirm button that disabled itself) and no React handler inside it
 *  sees the key. A React handler inside the top dialog that stops
 *  propagation (a combobox closing its list) still keeps the key, since
 *  React's root listener runs before window's. */
const openDialogs: OpenDialog[] = [];

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function onWindowKey(e: KeyboardEvent) {
  const top = openDialogs[openDialogs.length - 1];
  if (!top) return;
  if (e.key === 'Escape') {
    top.onEscape();
    return;
  }
  const root = top.dialogRef.current;
  if (e.key !== 'Tab' || !root) return;
  const items = Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE));
  const active = document.activeElement;
  const first = items[0] ?? root;
  const last = items[items.length - 1] ?? root;
  // Focus dropped to body (a button disabled itself): pull it back in. Focus
  // elsewhere (a portaled popup) is left to the browser.
  if (!active || active === document.body) {
    e.preventDefault();
    first.focus();
  } else if (e.shiftKey && (active === first || active === root)) {
    e.preventDefault();
    last.focus();
  } else if (!e.shiftKey && active === last) {
    e.preventDefault();
    first.focus();
  }
}

/** How many dialogs are open (the card panel counts as one). */
export function openDialogCount(): number {
  return openDialogs.length;
}

/** The Escape/focus/close-animation triad every Aito drawer and panel needs:
 *  Escape (top dialog only, see `openDialogs`), taking focus on mount and
 *  handing it back to the opener on unmount, a Tab wrap, and (optionally)
 *  deferring the unmount past an exit animation. Shared by NewProjectDrawer,
 *  ImportQuoteDrawer and ProjectDetailPanel, which used to hand-roll this
 *  three times and had quietly drifted from each other.
 *
 *  Focus-on-mount is always the GUARDED variant —
 *  `contains(document.activeElement)` — never unconditional: something inside
 *  the dialog (a search input's own `autoFocus`, for instance) may already
 *  have claimed focus during the same commit, and stealing it back means the
 *  user's first keystroke goes nowhere. This is deliberately the same
 *  guard on every site even where nothing currently races it — the point is
 *  that a future field gaining `autoFocus` cannot silently reintroduce the
 *  bug on a site that had reverted to the unguarded version.
 *
 *  `onClose` rides in a ref rather than an effect dependency: it is a fresh
 *  closure on every parent render, and depending on it would re-register the
 *  window listener (and re-run the focus effect) on every render instead of
 *  once on mount. */
export function useDismissableDialog(
  onClose: () => void,
  { animationMs, onEscape, busy = false }: UseDismissableDialogOptions = {},
): UseDismissableDialogResult {
  const dialogRef = useRef<HTMLDivElement>(null);
  const [closing, setClosing] = useState(false);

  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  const requestClose = () => {
    if (animationMs) setClosing(true);
    else onCloseRef.current();
  };
  const requestCloseRef = useRef(requestClose);
  requestCloseRef.current = requestClose;

  const onEscapeRef = useRef(onEscape);
  onEscapeRef.current = onEscape;
  const busyRef = useRef(busy);
  busyRef.current = busy;

  // Deferred unmount: the exit animation owns the close, this just makes sure
  // `onClose` still fires once it has had time to play.
  useEffect(() => {
    if (!closing || !animationMs) return;
    const id = window.setTimeout(() => onCloseRef.current(), animationMs);
    return () => window.clearTimeout(id);
  }, [closing, animationMs]);

  useEffect(() => {
    const opener = document.activeElement;
    const node = dialogRef.current;
    if (!node?.contains(document.activeElement)) node?.focus();
    const entry: OpenDialog = {
      dialogRef,
      onEscape: () => {
        if (busyRef.current) return;
        if (onEscapeRef.current) onEscapeRef.current(() => requestCloseRef.current());
        else requestCloseRef.current();
      },
    };
    // Children's effects run before their parent's: a dialog mounted in the
    // same commit as one nested inside it slots in below that one.
    const below = openDialogs.findIndex((d) => !!d.dialogRef.current && !!node?.contains(d.dialogRef.current));
    if (below === -1) openDialogs.push(entry);
    else openDialogs.splice(below, 0, entry);
    if (openDialogs.length === 1) window.addEventListener('keydown', onWindowKey);
    return () => {
      openDialogs.splice(openDialogs.indexOf(entry), 1);
      if (openDialogs.length === 0) window.removeEventListener('keydown', onWindowKey);
      // Hand focus back to whatever opened us, unless it has already moved on
      // (a dialog opened in our place took it).
      const now = document.activeElement;
      const lost = !now || now === document.body || !!node?.contains(now);
      if (lost && opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
    // Mount-once: freshness comes from the refs above, not from re-running this.
  }, []);

  return { closing, requestClose, dialogRef };
}
