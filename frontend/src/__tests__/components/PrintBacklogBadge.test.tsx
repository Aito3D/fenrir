import { describe, it, expect } from 'vitest';
import { screen } from '@testing-library/react';
import { render } from '../utils';
import { PrintBacklogBadge } from '../../components/aito/PrintBacklogBadge';

describe('PrintBacklogBadge', () => {
  it('renders nothing at zero minutes', () => {
    render(<PrintBacklogBadge minutes={0} printerCount={2} dailyHours={[8]} />);
    expect(screen.queryByTestId('aito-print-backlog')).not.toBeInTheDocument();
  });
  it('shows hours and days with the formula in the tooltip', () => {
    render(<PrintBacklogBadge minutes={2280} printerCount={3} dailyHours={[8]} />);
    const badge = screen.getByTestId('aito-print-backlog');
    expect(badge).toHaveTextContent('38 h to print');
    expect(badge).toHaveTextContent('≈ 1.6 d on 3 printers');
    expect(badge).toHaveAttribute('title', expect.stringContaining('38 h ÷ (3 × 8 h)'));
  });
  it('uses the singular for one printer', () => {
    render(<PrintBacklogBadge minutes={480} printerCount={1} dailyHours={[8]} />);
    expect(screen.getByTestId('aito-print-backlog')).toHaveTextContent('≈ 1 d on 1 printer');
  });
  it('shows hours only when the printer count is unknown, with no fabricated capacity', () => {
    render(<PrintBacklogBadge minutes={2280} dailyHours={[8]} />);
    const badge = screen.getByTestId('aito-print-backlog');
    expect(badge).toHaveTextContent('38 h to print');
    expect(badge).not.toHaveTextContent('≈');
    expect(badge.getAttribute('title')).not.toContain('÷');
  });
  it('formats the per-printer hours to one decimal when the mean is not integral', () => {
    render(<PrintBacklogBadge minutes={2280} printerCount={2} dailyHours={[8, 9]} />);
    const badge = screen.getByTestId('aito-print-backlog');
    expect(badge).toHaveAttribute('title', expect.stringContaining('38 h ÷ (2 × 8.5 h)'));
  });
  it('formats the figures in the UI language', async () => {
    const { default: i18n } = await import('../../i18n');
    await i18n.changeLanguage('fr');
    try {
      render(<PrintBacklogBadge minutes={2280} printerCount={2} dailyHours={[8, 9]} />);
      const badge = screen.getByTestId('aito-print-backlog');
      expect(badge).toHaveAttribute('title', expect.stringContaining('38 h ÷ (2 × 8,5 h) ≈ 2,2 j'));
    } finally {
      await i18n.changeLanguage('en');
    }
  });
  it('shows "< 0.1" instead of a rounded-to-zero days figure for tiny backlogs', () => {
    render(<PrintBacklogBadge minutes={20} printerCount={3} dailyHours={[8]} />);
    expect(screen.getByTestId('aito-print-backlog')).toHaveTextContent('≈ < 0.1 d on 3 printers');
  });
});

describe('PrintBacklogBadge motion', () => {
  it('rises in as a whole and ticks only its figures when they change', () => {
    // The pill mounts with the backlog, so it gets the small rise once; the
    // figures inside ride a span keyed on the hours, so a change remounts
    // that span (replaying the value-tick) without re-rising the pill — the
    // same treatment the in-production count beside it already gets.
    const { rerender } = render(<PrintBacklogBadge minutes={2280} printerCount={3} dailyHours={[8]} />);
    const badge = screen.getByTestId('aito-print-backlog');
    expect(badge.className).toContain('animate-rise-sm');
    const before = badge.querySelector('.animate-value-tick');
    expect(before).not.toBeNull();
    rerender(<PrintBacklogBadge minutes={2400} printerCount={3} dailyHours={[8]} />);
    expect(screen.getByTestId('aito-print-backlog')).toBe(badge);
    expect(badge.querySelector('.animate-value-tick')).not.toBe(before);
  });
});

/** Below 1700px of header width the sentence gives way to the two figures
 *  alone — "38 h ≈ 1.6 d" — so the laptop header keeps to one row. Both
 *  forms are rendered and the container query picks one; the tooltip still
 *  carries the whole formula either way. */
describe('PrintBacklogBadge short form', () => {
  it('renders the figures-only form for narrow headers alongside the sentence', () => {
    render(<PrintBacklogBadge minutes={2280} printerCount={3} dailyHours={[8]} />);
    const short = screen.getByTestId('aito-print-backlog-short');
    expect(short).toHaveTextContent('38 h ≈ 1.6 d');
    expect(short).toHaveClass('hidden', '@max-[1950px]:inline');
    expect(screen.getByText('38 h to print').parentElement).toHaveClass('@max-[1950px]:hidden');
  });
  it('has no short form without a printer count: the hours alone are already short', () => {
    render(<PrintBacklogBadge minutes={2280} dailyHours={[8]} />);
    expect(screen.queryByTestId('aito-print-backlog-short')).not.toBeInTheDocument();
    expect(screen.getByText('38 h to print').parentElement).not.toHaveClass('@max-[1950px]:hidden');
  });
});
