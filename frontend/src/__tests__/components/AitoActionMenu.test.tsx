import { describe, it, expect, vi } from 'vitest';
import { createRef } from 'react';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Archive, Trash2 } from 'lucide-react';
import { render } from '../utils';
import { ActionMenu } from '../../components/aito/ActionMenu';

function setup() {
  const onDone = vi.fn();
  const onTrash = vi.fn();
  const onClose = vi.fn();
  render(
    <ActionMenu
      label="More options"
      anchorRef={createRef()}
      placement="below"
      caption={<span>52 in production</span>}
      items={[
        { key: 'done', icon: Archive, label: 'Show done', trailing: '153', onSelect: onDone },
        { key: 'trash', icon: Trash2, label: 'Trash', onSelect: onTrash },
      ]}
      onClose={onClose}
    />,
  );
  return { onDone, onTrash, onClose };
}

describe('ActionMenu', () => {
  it('is a labelled menu that takes focus, with a caption', () => {
    setup();
    const menu = screen.getByRole('menu', { name: 'More options' });
    expect(menu).toHaveFocus();
    expect(screen.getByText('52 in production')).toBeInTheDocument();
    expect(screen.getAllByRole('menuitem')).toHaveLength(2);
    expect(screen.getByRole('menuitem', { name: /Show done/ })).toHaveTextContent('153');
  });

  it('arrow keys, Home and End move between the rows, wrapping', () => {
    setup();
    const menu = screen.getByRole('menu', { name: 'More options' });
    const [done, trash] = screen.getAllByRole('menuitem');
    fireEvent.keyDown(menu, { key: 'ArrowDown' });
    expect(done).toHaveFocus();
    fireEvent.keyDown(menu, { key: 'ArrowDown' });
    expect(trash).toHaveFocus();
    fireEvent.keyDown(menu, { key: 'ArrowDown' });
    expect(done).toHaveFocus();
    fireEvent.keyDown(menu, { key: 'ArrowUp' });
    expect(trash).toHaveFocus();
    fireEvent.keyDown(menu, { key: 'Home' });
    expect(done).toHaveFocus();
    fireEvent.keyDown(menu, { key: 'End' });
    expect(trash).toHaveFocus();
  });

  it('selecting an item runs it and closes', async () => {
    const user = userEvent.setup();
    const { onTrash, onClose } = setup();
    await user.click(screen.getByRole('menuitem', { name: 'Trash' }));
    expect(onTrash).toHaveBeenCalledOnce();
    expect(onClose).toHaveBeenCalledOnce();
  });

  // One close per mount: in the page the menu unmounts on its first close.
  it('closes on the scrim', async () => {
    const user = userEvent.setup();
    const { onClose } = setup();
    await user.click(screen.getByTestId('aito-action-menu-scrim'));
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
  });

  it('closes on Escape', async () => {
    const { onClose } = setup();
    fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
  });

  it('opens below its anchor, aligned to its right edge', () => {
    const anchor = document.createElement('button');
    anchor.getBoundingClientRect = () => ({ top: 60, bottom: 96, left: 330, right: 366, width: 36, height: 36, x: 330, y: 60, toJSON: () => ({}) });
    const ref = { current: anchor };
    render(<ActionMenu label="m" anchorRef={ref} placement="below" items={[]} onClose={() => {}} />);
    const menu = screen.getByRole('menu');
    expect(menu.style.top).toBe('102px');
    expect(menu.style.right).toBe(`${window.innerWidth - 366}px`);
  });

  it('renders a disabled item muted with its hint and ignores clicks on it', async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    const onClose = vi.fn();
    render(
      <ActionMenu
        label="More"
        anchorRef={createRef()}
        placement="below"
        onClose={onClose}
        items={[{ key: 'x', icon: Archive, label: 'Split', onSelect, disabled: true, hint: 'Invoiced' }]}
      />,
    );
    const item = screen.getByRole('menuitem', { name: /Split/ });
    expect(item).toHaveAttribute('aria-disabled', 'true');
    expect(item).toHaveTextContent('Invoiced');
    await user.click(item);
    expect(onSelect).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('draws a separator before an item that asks for one and reddens a danger item', () => {
    render(
      <ActionMenu
        label="More"
        anchorRef={createRef()}
        placement="below"
        onClose={vi.fn()}
        items={[
          { key: 'a', icon: Archive, label: 'A', onSelect: vi.fn() },
          { key: 'b', icon: Trash2, label: 'Trash', onSelect: vi.fn(), separatorBefore: true, danger: true },
        ]}
      />,
    );
    expect(screen.getAllByRole('separator')).toHaveLength(1);
    expect(screen.getByRole('menuitem', { name: 'Trash' }).className).toMatch(/text-red/);
  });
});
