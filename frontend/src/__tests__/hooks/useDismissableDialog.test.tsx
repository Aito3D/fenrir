import { useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { useDismissableDialog } from '../../hooks/useDismissableDialog';

function Dialog({ label, onClose, busy = false, children }: { label: string; onClose: () => void; busy?: boolean; children?: React.ReactNode }) {
  const { dialogRef } = useDismissableDialog(onClose, { busy });
  return (
    <div ref={dialogRef} role="dialog" aria-label={label} tabIndex={-1}>
      <button type="button">{label} first</button>
      <button type="button">{label} last</button>
      {children}
    </div>
  );
}

/** The card panel (itself a useDismissableDialog, listening on window) with
 *  a payment/merge-style dialog stacked on top. */
function Panel({ onPanelClose, onInnerClose, innerBusy = false }: {
  onPanelClose: () => void;
  onInnerClose: () => void;
  innerBusy?: boolean;
}) {
  const [inner, setInner] = useState(true);
  return (
    <Dialog label="panel" onClose={onPanelClose}>
      {inner && (
        <Dialog
          label="inner"
          busy={innerBusy}
          onClose={() => {
            onInnerClose();
            setInner(false);
          }}
        />
      )}
    </Dialog>
  );
}

describe('useDismissableDialog stack', () => {
  it('Escape in a nested dialog closes only that dialog, even with focus on body', () => {
    const onPanelClose = vi.fn();
    const onInnerClose = vi.fn();
    render(<Panel onPanelClose={onPanelClose} onInnerClose={onInnerClose} />);
    (document.activeElement as HTMLElement).blur(); // a confirm that disabled itself
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(onInnerClose).toHaveBeenCalledTimes(1);
    expect(onPanelClose).not.toHaveBeenCalled();
    // The panel is top again: the next Escape is its.
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(onPanelClose).toHaveBeenCalledTimes(1);
  });

  it('busy blocks Escape', () => {
    const onPanelClose = vi.fn();
    const onInnerClose = vi.fn();
    render(<Panel onPanelClose={onPanelClose} onInnerClose={onInnerClose} innerBusy />);
    fireEvent.keyDown(screen.getByRole('dialog', { name: 'inner' }), { key: 'Escape' });
    expect(onInnerClose).not.toHaveBeenCalled();
    expect(onPanelClose).not.toHaveBeenCalled();
  });

  it('wraps Tab inside the top dialog and hands focus back to the opener on close', () => {
    const opener = document.createElement('button');
    document.body.appendChild(opener);
    opener.focus();
    const { unmount } = render(<Dialog label="solo" onClose={() => {}} />);
    const last = screen.getByRole('button', { name: 'solo last' });
    last.focus();
    fireEvent.keyDown(last, { key: 'Tab' });
    expect(screen.getByRole('button', { name: 'solo first' })).toHaveFocus();
    fireEvent.keyDown(document.activeElement as HTMLElement, { key: 'Tab', shiftKey: true });
    expect(last).toHaveFocus();
    unmount();
    expect(opener).toHaveFocus();
    opener.remove();
  });
});
