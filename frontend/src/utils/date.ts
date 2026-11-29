/**
 * Date utilities for handling UTC timestamps from the backend.
 *
 * The backend stores all timestamps in UTC without timezone indicators.
 * These utilities ensure dates are properly interpreted as UTC and
 * displayed in the user's local timezone.
 */

export type TimeFormat = 'system' | '12h' | '24h';
export type DateFormat = 'system' | 'us' | 'eu' | 'iso';

/**
 * Get the date input placeholder based on format setting.
 */
export function getDatePlaceholder(dateFormat: DateFormat = 'system'): string {
  const resolved = dateFormat === 'system' ? detectSystemDateFormat() : dateFormat;
  switch (resolved) {
    case 'us': return 'MM/DD/YYYY';
    case 'eu': return 'DD/MM/YYYY';
    case 'iso': return 'YYYY-MM-DD';
    default: return resolved satisfies never;
  }
}

/**
 * Get the time input placeholder based on format setting.
 */
export function getTimePlaceholder(timeFormat: TimeFormat = 'system'): string {
  switch (timeFormat) {
    case '12h':
      return 'HH:MM AM/PM';
    case '24h':
      return 'HH:MM';
    case 'system':
    default: {
      // Try to detect system format
      const testDate = new Date(2000, 0, 1, 14, 30);
      const formatted = testDate.toLocaleTimeString();
      if (formatted.includes('PM') || formatted.includes('AM')) return 'HH:MM AM/PM';
      return 'HH:MM';
    }
  }
}

/**
 * Format a Date object to a date string based on format setting.
 */
export function formatDateInput(date: Date, dateFormat: DateFormat = 'system'): string {
  const day = String(date.getDate()).padStart(2, '0');
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const year = date.getFullYear();

  switch (dateFormat) {
    case 'us':
      return `${month}/${day}/${year}`;
    case 'eu':
      return `${day}/${month}/${year}`;
    case 'iso':
      return `${year}-${month}-${day}`;
    case 'system':
    default:
      return date.toLocaleDateString();
  }
}

/**
 * Format a Date object to a time string based on format setting.
 */
export function formatTimeInput(date: Date, timeFormat: TimeFormat = 'system'): string {
  const hours24 = date.getHours();
  const minutes = String(date.getMinutes()).padStart(2, '0');

  switch (timeFormat) {
    case '12h': {
      const hours12 = hours24 % 12 || 12;
      const ampm = hours24 < 12 ? 'AM' : 'PM';
      return `${hours12}:${minutes} ${ampm}`;
    }
    case '24h':
      return `${String(hours24).padStart(2, '0')}:${minutes}`;
    case 'system':
    default:
      return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }
}

/**
 * Split a date string by common separators (/, ., -).
 */
function splitDateParts(value: string): string[] | null {
  for (const sep of ['/', '.', '-']) {
    const parts = value.split(sep);
    if (parts.length === 3) return parts;
  }
  return null;
}

function detectSystemDateFormat(): 'us' | 'eu' | 'iso' {
  const formatted = new Date(2000, 11, 31).toLocaleDateString();
  if (formatted.startsWith('12')) return 'us';
  if (formatted.startsWith('31')) return 'eu';
  return 'iso';
}

/**
 * Parse a date string based on format setting.
 * Returns null if parsing fails.
 * Supports common separators: / . -
 */
export function parseDateInput(value: string, dateFormat: DateFormat = 'system'): Date | null {
  if (!value) return null;

  const parts = splitDateParts(value);
  if (!parts) return null;

  const resolved = dateFormat === 'system' ? detectSystemDateFormat() : dateFormat;
  let day: number, month: number, year: number;

  switch (resolved) {
    case 'us':
      month = parseInt(parts[0], 10);
      day = parseInt(parts[1], 10);
      year = parseInt(parts[2], 10);
      break;
    case 'eu':
      day = parseInt(parts[0], 10);
      month = parseInt(parts[1], 10);
      year = parseInt(parts[2], 10);
      break;
    case 'iso':
      year = parseInt(parts[0], 10);
      month = parseInt(parts[1], 10);
      day = parseInt(parts[2], 10);
      break;
  }

  if (isNaN(day) || isNaN(month) || isNaN(year)) return null;
  if (month < 1 || month > 12) return null;
  if (day < 1 || day > 31) return null;
  if (year < 1900 || year > 2100) return null;

  return new Date(year, month - 1, day);
}

/**
 * Parse a time string. Handles both 12h (with AM/PM) and 24h formats.
 * Returns { hours, minutes } or null if parsing fails.
 */
export function parseTimeInput(value: string): { hours: number; minutes: number } | null {
  if (!value) return null;

  const trimmed = value.trim();

  const match = trimmed.match(/^(\d{1,2}):(\d{2})\s*(AM|PM)?$/i);
  if (!match) return null;

  let hours = parseInt(match[1], 10);
  const minutes = parseInt(match[2], 10);
  const ampm = match[3]?.toUpperCase();

  if (ampm === 'PM' && hours < 12) hours += 12;
  if (ampm === 'AM' && hours === 12) hours = 0;

  if (hours < 0 || hours > 23) return null;
  if (minutes < 0 || minutes > 59) return null;

  return { hours, minutes };
}

/**
 * Convert a Date object to datetime-local input value (ISO format).
 */
export function toDateTimeLocalValue(date: Date): string {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  const hours = String(date.getHours()).padStart(2, '0');
  const minutes = String(date.getMinutes()).padStart(2, '0');
  return `${year}-${month}-${day}T${hours}:${minutes}`;
}

/**
 * Apply time format setting to Intl.DateTimeFormatOptions.
 * This modifies the options object in place and returns it.
 */
export function applyTimeFormat(
  options: Intl.DateTimeFormatOptions,
  timeFormat: TimeFormat = 'system'
): Intl.DateTimeFormatOptions {
  if (timeFormat === '12h') {
    options.hour12 = true;
  } else if (timeFormat === '24h') {
    options.hour12 = false;
  }
  // 'system' leaves hour12 undefined, letting the browser decide
  return options;
}

/**
 * Parse a date string from the backend as UTC.
 * Handles ISO 8601 strings with or without timezone indicators.
 *
 * @param dateStr - Date string from backend (e.g., "2026-01-09T12:03:36.288768")
 * @returns Date object in local timezone
 */
export function parseUTCDate(dateStr: string | null | undefined): Date | null {
  if (!dateStr) return null;

  // If the string already has a timezone indicator, parse as-is
  if (dateStr.endsWith('Z') || /[+-]\d{2}:\d{2}$/.test(dateStr)) {
    return new Date(dateStr);
  }

  // Otherwise, append 'Z' to interpret as UTC
  return new Date(dateStr + 'Z');
}

/**
 * Strict variant of `parseUTCDate`: never returns a truthy Invalid Date.
 *
 * `parseUTCDate` appends a 'Z' and hands back whatever `new Date` makes of
 * it — for junk input that is an Invalid Date object, not null, and an
 * Invalid Date is truthy, so it sails straight past every `=== null` /
 * `!date` guard downstream. Use this wherever a caller needs to actually
 * branch on "was this parseable" rather than just format-or-fall-back.
 */
export function parseUTCDateStrict(dateStr: string | null | undefined): Date | null {
  const date = parseUTCDate(dateStr);
  return date && !Number.isNaN(date.getTime()) ? date : null;
}

/**
 * Format a UTC date string to a localized date/time string.
 *
 * @param dateStr - Date string from backend
 * @param options - Intl.DateTimeFormat options (defaults to showing date and time)
 * @returns Formatted date string in user's locale and timezone
 */
export function formatDate(
  dateStr: string | null | undefined,
  options?: Intl.DateTimeFormatOptions
): string {
  const date = parseUTCDate(dateStr);
  if (!date) return '';

  const defaultOptions: Intl.DateTimeFormatOptions = {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  };

  return date.toLocaleString(undefined, options ?? defaultOptions);
}

/**
 * Format a UTC date string to a localized date-only string.
 *
 * @param dateStr - Date string from backend
 * @param options - Intl.DateTimeFormat options
 * @returns Formatted date string in user's locale and timezone
 */
export function formatDateOnly(
  dateStr: string | null | undefined,
  options?: Intl.DateTimeFormatOptions
): string {
  const date = parseUTCDate(dateStr);
  if (!date) return '';

  const defaultOptions: Intl.DateTimeFormatOptions = {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  };

  return date.toLocaleDateString(undefined, options ?? defaultOptions);
}

/**
 * Format a UTC date string to a localized date/time string with time format support.
 *
 * @param dateStr - Date string from backend
 * @param timeFormat - Time format setting ('system', '12h', '24h')
 * @param options - Intl.DateTimeFormat options (defaults to showing date and time)
 * @returns Formatted date string in user's locale and timezone
 */
export function formatDateTime(
  dateStr: string | null | undefined,
  timeFormat: TimeFormat = 'system',
  options?: Intl.DateTimeFormatOptions
): string {
  const date = parseUTCDate(dateStr);
  if (!date) return '';

  const defaultOptions: Intl.DateTimeFormatOptions = {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  };

  const finalOptions = applyTimeFormat(options ?? defaultOptions, timeFormat);
  return date.toLocaleString(undefined, finalOptions);
}

/**
 * Format a Date object to a localized time string with time format support.
 *
 * @param date - Date object
 * @param timeFormat - Time format setting ('system', '12h', '24h')
 * @param options - Additional Intl.DateTimeFormat options
 * @returns Formatted time string
 */
export function formatTimeOnly(
  date: Date,
  timeFormat: TimeFormat = 'system',
  options?: Intl.DateTimeFormatOptions
): string {
  const defaultOptions: Intl.DateTimeFormatOptions = {
    hour: '2-digit',
    minute: '2-digit',
  };

  const finalOptions = applyTimeFormat({ ...defaultOptions, ...options }, timeFormat);
  return date.toLocaleTimeString([], finalOptions);
}

/** Time of day, prefixed with the short weekday when `date` is not on the same local day as `now`. */
export function formatTimeWithDay(date: Date, timeFormat: TimeFormat = 'system', now: Date = new Date()): string {
  const time = formatTimeOnly(date, timeFormat);
  return date.toDateString() === now.toDateString()
    ? time
    : `${date.toLocaleDateString([], { weekday: 'short' })} ${time}`;
}

/**
 * Calculate and format an ETA based on remaining minutes from now.
 *
 * @param remainingMinutes - Minutes until completion
 * @param timeFormat - Time format setting ('system', '12h', '24h')
 * @param t - Optional i18n translation function
 * @param baseTime - Instant to count from, in epoch ms. Defaults to the current
 *   clock. Callers that render an ETA for something not yet started must pass a
 *   value that changes over time, or the string freezes at first render: it is
 *   only recomputed when the component re-renders, which does not happen while
 *   the underlying data is unchanged (#2740).
 * @returns Formatted ETA string (e.g., "3:45 PM", "Tomorrow 9:30 AM", "Wed 2:00 PM")
 */
export function formatETA(
  remainingMinutes: number,
  timeFormat: TimeFormat = 'system',
  t?: (key: string) => string,
  baseTime?: number
): string {
  const now = baseTime != null ? new Date(baseTime) : new Date();
  const eta = new Date(now.getTime() + remainingMinutes * 60 * 1000);

  const today = new Date(now);
  today.setHours(0, 0, 0, 0);
  const etaDay = new Date(eta);
  etaDay.setHours(0, 0, 0, 0);

  const timeOptions = applyTimeFormat({ hour: '2-digit', minute: '2-digit' }, timeFormat);
  const timeStr = eta.toLocaleTimeString([], timeOptions);
  const dayDiff = Math.floor((etaDay.getTime() - today.getTime()) / 86400000);

  if (dayDiff === 0) return timeStr;
  if (dayDiff === 1) return `${t?.('common.tomorrow') ?? 'Tomorrow'} ${timeStr}`;
  return `${eta.toLocaleDateString([], { weekday: 'short' })} ${timeStr}`;
}

/**
 * Format a duration in seconds to a human-readable string, with null handling.
 *
 * @param seconds - Duration in seconds, or null/undefined
 * @returns Formatted string (e.g., "2h 30m", "45m") or "--" if no value
 */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || seconds < 0) return '--';

  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);

  return hours > 0 ? `${hours}h ${minutes}m` : `${minutes}m`;
}

/**
 * NOTE ON TWO PARALLEL FAMILIES: `formatDuration`/`formatDate` above and
 * `formatDurationOrDash`/`formatDateTimeOrDash` below look similar but are
 * deliberately NOT the same function and must not be merged.
 *
 *  - Placeholder string: `formatDuration`/`formatDate` return '--' / '' for
 *    a missing/unparseable value; the "OrDash" pair returns an em dash '—'
 *    (U+2014), matching how the tables that use them render every other
 *    empty cell.
 *  - Zero handling: `formatDuration(0)` is "0m" (zero is a valid duration).
 *    `formatDurationOrDash(0)` treats 0 the same as missing and returns the
 *    em dash, because the tables that use it show 0/undefined durations as
 *    "not yet known" rather than "took no time".
 *  - Options: `formatDate` accepts an `Intl.DateTimeFormatOptions` override
 *    and defaults to a specific year/month/day/hour/minute shape.
 *    `formatDateTimeOrDash` always calls the un-optioned `toLocaleString()`
 *    (whatever the browser's default datetime format is) and takes no
 *    options argument.
 *
 * If you're tempted to collapse these into one implementation, check every
 * call site's zero/placeholder behavior first — that's exactly the
 * distinction this comment exists to protect.
 */

/**
 * Format a duration in seconds to a human-readable string, em-dash
 * placeholder variant: any falsy/zero/negative value renders as '—'
 * rather than "0m". See the note above for how this differs from
 * `formatDuration`.
 *
 * @param seconds - Duration in seconds, or null
 * @returns Formatted string (e.g., "2h 30m", "45m") or '—' if no value
 */
export function formatDurationOrDash(seconds: number | null): string {
  if (!seconds || seconds <= 0) return '—';
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

/**
 * Format a UTC date string via the browser's default `toLocaleString()`,
 * em-dash placeholder variant. See the note above for how this differs
 * from `formatDate`.
 *
 * @param isoString - Date string from backend, or null
 * @returns Localized date/time string, or '—' if no value / unparseable
 */
export function formatDateTimeOrDash(isoString: string | null): string {
  if (!isoString) return '—';
  const d = parseUTCDate(isoString);
  return d ? d.toLocaleString() : '—';
}

type TranslateFunction = (key: string, options?: Record<string, unknown>) => string;

/**
 * Format a date string as a human-readable relative time expression.
 *
 * @param dateStr - UTC date string, or null
 * @param timeFormat - Time format preference ('12h', '24h', or 'system')
 * @param t - Optional translation function for i18n support
 * @returns Relative string (e.g., "5m ago", "in 2h", "3d ago") or formatted date if older than 7 days
 */
export function formatRelativeTime(
  dateStr: string | null,
  timeFormat: TimeFormat = 'system',
  t?: TranslateFunction
): string {
  if (!dateStr) return t?.('time.unknown') ?? '-';

  const date = parseUTCDate(dateStr);
  if (!date) return t?.('time.unknown') ?? '-';

  const now = new Date();
  const diffMs = date.getTime() - now.getTime();
  const isPast = diffMs < 0;
  const absDiffMs = Math.abs(diffMs);

  const minutes = Math.floor(absDiffMs / 60000);
  const hours = Math.floor(absDiffMs / 3600000);
  const days = Math.floor(absDiffMs / 86400000);

  // Less than 1 minute
  if (minutes < 1) {
    return isPast
      ? t?.('time.justNow') ?? 'Just now'
      : t?.('time.now') ?? 'Now';
  }

  // Less than 1 hour
  if (hours < 1) {
    return isPast
      ? t?.('time.minsAgo', { count: minutes }) ?? `${minutes}m ago`
      : t?.('time.inMins', { count: minutes }) ?? `in ${minutes}m`;
  }

  // Less than 1 day
  if (days < 1) {
    return isPast
      ? t?.('time.hoursAgo', { count: hours }) ?? `${hours}h ago`
      : t?.('time.inHours', { count: hours }) ?? `in ${hours}h`;
  }

  // Less than 7 days
  if (days < 7) {
    return isPast
      ? t?.('time.daysAgo', { count: days }) ?? `${days}d ago`
      : t?.('time.inDays', { count: days }) ?? `in ${days}d`;
  }

  // Older than 7 days
  return formatDateTime(dateStr, timeFormat);
}

/**
 * Whole calendar days between a stamp and today, using local midnights, so
 * 23:59 yesterday is 1 day even ten minutes later. Future stamps clamp to 0.
 * Null for a missing or unparseable stamp — `parseUTCDate` hands back an
 * Invalid Date for junk, which is truthy, so the NaN check is load-bearing.
 *
 * The number behind `formatElapsedTime`'s words, exported so a surface that
 * needs the digits ("12 d") and a surface that needs the phrase ("12 days
 * ago") can never disagree about the count.
 */
export function elapsedDays(dateStr: string | null): number | null {
  // parseUTCDateStrict is also what fixed formatElapsedTime for junk stamps:
  // before it existed, a bare `if (!date)` never fired against an Invalid
  // Date (it's truthy), so NaN flowed through every branch to the years
  // fallback and the UI showed "NaN years ago". Deliberately replaced with
  // the unknown-time fallback instead — see the pinned test in date.test.ts.
  const date = parseUTCDateStrict(dateStr);
  if (!date) return null;

  const todayMidnight = parseLocalDateKey(localDateKey(new Date()));
  const dateMidnight = parseLocalDateKey(localDateKey(date));
  return Math.max(0, Math.round((todayMidnight.getTime() - dateMidnight.getTime()) / 86400000));
}

/**
 * Day-granularity elapsed time: "Today", "Yesterday", "10 days ago",
 * scaling to months/years. Never falls back to an absolute date —
 * callers wanting exact timestamps should put them in a tooltip.
 */
export function formatElapsedTime(dateStr: string | null, t?: TranslateFunction): string {
  const days = elapsedDays(dateStr);
  if (days === null) return t?.('time.unknown') ?? '-';

  if (days === 0) return t?.('time.today') ?? 'Today';
  if (days === 1) return t?.('time.yesterday') ?? 'Yesterday';
  if (days < 60) return t?.('time.daysElapsed', { count: days }) ?? `${days} days ago`;
  if (days < 730) {
    const months = Math.floor(days / 30);
    return t?.('time.monthsElapsed', { count: months }) ?? `${months} months ago`;
  }
  const years = Math.floor(days / 365);
  return t?.('time.yearsElapsed', { count: years }) ?? `${years} years ago`;
}

/**
 * Format seconds as MM:SS for media/video player display.
 *
 * @param seconds - Total seconds
 * @returns Formatted string (e.g., "2:05", "0:30")
 */
export function formatMediaTime(seconds: number): string {
  const mins = Math.floor(seconds / 60);
  const secs = Math.floor(seconds % 60);
  return `${mins}:${secs.toString().padStart(2, '0')}`;
}

/**
 * Format elapsed seconds as a zero-padded mm:ss counter.
 *
 * @param seconds - Total elapsed seconds
 * @returns Formatted string (e.g., "02:05", "00:30")
 */
export function formatUptime(seconds: number): string {
  const mm = String(Math.floor(seconds / 60)).padStart(2, '0');
  const ss = String(Math.floor(seconds % 60)).padStart(2, '0');
  return `${mm}:${ss}`;
}

/**
 * Format a duration given in hours to a human-readable string.
 *
 * @param hours - Duration in hours (e.g., 2.5)
 * @returns Formatted string (e.g., "2h 30m", "45m", "3h")
 */
export function formatDurationFromHours(hours: number): string {
  if (hours < 1) return `${Math.round(hours * 60)}m`;
  const h = Math.floor(hours);
  const m = Math.round((hours - h) * 60);
  return m > 0 ? `${h}h ${m}m` : `${h}h`;
}

/**
 * Build a YYYY-MM-DD key for a date, evaluated in the user's local timezone.
 *
 * The naive `iso.split('T')[0]` shortcut gives the UTC date, which buckets
 * an evening print in a negative-UTC-offset region (e.g. CDT) onto the
 * following day. Stats / heatmap bucketing is a presentation concern and
 * the browser knows the user's tz, so we format with the local getters
 * here. Use `toLocaleDateString` for *displaying* a date — this helper is
 * for *keying* buckets, where the value needs to be a stable comparable
 * string regardless of locale conventions.
 */
export function localDateKey(input: string | Date): string {
  const date = typeof input === 'string' ? parseUTCDate(input) : input;
  if (!date) return '';
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, '0');
  const d = String(date.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

/**
 * Inverse of `localDateKey`: parse a "YYYY-MM-DD" key as local midnight.
 *
 * `new Date("YYYY-MM-DD")` would parse as UTC midnight and shift the day in
 * negative-UTC-offset regions, so the components are passed explicitly.
 */
export function parseLocalDateKey(key: string): Date {
  const [y, m, d] = key.slice(0, 10).split('-').map(Number);
  return new Date(y, m - 1, d);
}

/**
 * `count` WORKING days after `from`, as a `localDateKey`. Saturdays and
 * Sundays are not counted and are never the answer: Friday + 2 is Tuesday,
 * not Sunday.
 *
 * The workshop's own closures (holidays, a week off) are not modelled — this
 * is a suggested starting point for a human to adjust, not a scheduling
 * engine. Counting forward one day at a time rather than by arithmetic on
 * week numbers keeps it correct across DST changes, where a day is not
 * always 24 hours.
 */
export function addWorkingDays(from: Date, count: number): string {
  const date = new Date(from.getFullYear(), from.getMonth(), from.getDate());
  let left = count;
  while (left > 0) {
    date.setDate(date.getDate() + 1);
    const day = date.getDay();
    if (day !== 0 && day !== 6) left -= 1;
  }
  return localDateKey(date);
}

/** Which weekday a locale starts its week on, as `Date#getDay()` numbers
 *  (0 = Sunday). The browser's own week data is asked first — that is what
 *  makes a French operator see Monday first and an American one Sunday
 *  without a table of our own — and a runtime without it (jsdom, an old
 *  Safari) falls back to Sunday for English and Monday for everything else,
 *  which is the right answer for every language the app ships. */
export function weekStartFor(lang: string): number {
  try {
    const locale = new Intl.Locale(lang) as Intl.Locale & {
      getWeekInfo?: () => { firstDay?: number };
      weekInfo?: { firstDay?: number };
    };
    const info = locale.getWeekInfo?.() ?? locale.weekInfo;
    // Intl counts 1 = Monday … 7 = Sunday; getDay() counts 0 = Sunday.
    if (info?.firstDay) return info.firstDay % 7;
  } catch {
    /* an unknown tag — fall through to the language rule */
  }
  return lang.startsWith('en') ? 0 : 1;
}
