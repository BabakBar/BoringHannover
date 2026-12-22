import type { OccasionOccurrence, OccasionSummary } from '../data/types';

// Labels follow the #59 temporal contract: they read only confirmed facts and
// take the clock as an argument, so the build and the browser share one helper.
export type OccasionSchedule = Pick<
  OccasionSummary,
  'startDate' | 'endDate' | 'occurrences' | 'scheduleConfidence' | 'sourceStatus'
> & { deadlines: Pick<OccasionSummary['deadlines'], 'closesAt' | 'endedAt'> };

/** The fields of an occasion that a browser script needs, for a data attribute. */
export function occasionSchedule(occasion: OccasionSummary): OccasionSchedule {
  const { startDate, endDate, occurrences, scheduleConfidence, sourceStatus } = occasion;
  const { closesAt, endedAt } = occasion.deadlines;
  return {
    startDate, endDate, occurrences, scheduleConfidence, sourceStatus,
    deadlines: { closesAt, endedAt },
  };
}

type OccasionLabelKey =
  | 'cancelled'
  | 'postponed'
  | 'rescheduled'
  | 'ended'
  | 'on_now'
  | 'last_day'
  | 'final_weekend'
  | 'today'
  | 'tomorrow'
  | 'in_days'
  | 'upcoming'
  | 'running'
  | 'check_dates';

export interface OccasionLabel {
  key: OccasionLabelKey;
  text: string;
}

/** Inclusive today..today+30 Berlin horizon, matching OCCASION_LOOKAHEAD_DAYS. */
export const OCCASION_HORIZON_DAYS = 30;

const LABEL_TEXT: Record<Exclude<OccasionLabelKey, 'in_days'>, string> = {
  cancelled: 'Cancelled',
  postponed: 'Postponed',
  rescheduled: 'Rescheduled',
  ended: 'Ended',
  on_now: 'On now',
  last_day: 'Last day',
  final_weekend: 'Final weekend',
  today: 'Today',
  tomorrow: 'Tomorrow',
  upcoming: 'Coming soon',
  running: 'Running',
  check_dates: 'Check dates',
};

const berlinFormat = new Intl.DateTimeFormat('en-CA', {
  timeZone: 'Europe/Berlin',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
});

/** Berlin calendar date (YYYY-MM-DD) and minutes since local midnight. */
export function berlinClock(now: Date): { date: string; minutes: number } {
  const parts = Object.fromEntries(
    berlinFormat.formatToParts(now).map((part) => [part.type, part.value]),
  );
  return {
    date: `${parts.year}-${parts.month}-${parts.day}`,
    minutes: Number(parts.hour) * 60 + Number(parts.minute),
  };
}

/**
 * Every instant a Berlin wall time names, earliest first: none in the spring
 * gap, two in the repeated autumn hour, otherwise one.
 */
export function berlinInstants(date: string, time: string): number[] {
  if (time === '24:00') return berlinInstants(addDays(date, 1), '00:00');
  const wall = Date.parse(`${date}T${time}:00Z`);
  return [120, 60].map(offset => wall - offset * 60_000).filter(instant => {
    const clock = berlinClock(new Date(instant));
    return clock.date === date && clock.minutes === minutesOf(time);
  });
}

function label(key: Exclude<OccasionLabelKey, 'in_days'>): OccasionLabel {
  return { key, text: LABEL_TEXT[key] };
}

function dayNumber(isoDate: string): number {
  const [year, month, day] = isoDate.split('-').map(Number);
  return Date.UTC(year, month - 1, day) / 86_400_000;
}

export function addDays(isoDate: string, days: number): string {
  return new Date((dayNumber(isoDate) + days) * 86_400_000)
    .toISOString()
    .slice(0, 10);
}

function minutesOf(time: string): number {
  const [hour, minute] = time.split(':').map(Number);
  return hour * 60 + minute;
}

function sourceStatusLabel(schedule: OccasionSchedule): OccasionLabel | null {
  const status = schedule.sourceStatus;
  return status && status !== 'scheduled' ? label(status) : null;
}

/** A Saturday or Sunday of a multi-day occasion that began before it and ends within it. */
function isFinalWeekend(schedule: OccasionSchedule, today: string): boolean {
  const day = dayNumber(today);
  const weekday = new Date(day * 86_400_000).getUTCDay();
  if (weekday !== 6 && weekday !== 0) return false;
  const saturday = weekday === 6 ? day : day - 1;
  return (
    dayNumber(schedule.startDate) < saturday &&
    dayNumber(schedule.endDate) <= saturday + 1
  );
}

/** Confirmed occurrences, only for a parsed schedule (the schema agrees). */
function confirmedOccurrences(schedule: OccasionSchedule) {
  const parsed =
    schedule.scheduleConfidence === 'continuous' ||
    schedule.scheduleConfidence === 'discrete';
  return parsed ? schedule.occurrences ?? [] : [];
}

/**
 * Whether an appointment on Berlin's current date is over by its listed end.
 * An end at or before the start (20:00–02:00) does not say which day it means.
 */
function isOver({ startTime, endTime }: OccasionOccurrence, minutes: number): boolean {
  return !!endTime && (!startTime || endTime > startTime) && minutes >= minutesOf(endTime);
}

/** Occurrences not yet over at Berlin `today` and `minutes`. */
function remainingOccurrences(
  schedule: OccasionSchedule,
  today: string,
  minutes: number,
) {
  return confirmedOccurrences(schedule).filter(
    (occurrence) =>
      occurrence.date > today ||
      (occurrence.date === today && !isOver(occurrence, minutes)),
  );
}

/**
 * Whether the occasion is over at `now`, read from its deadline alone. A source
 * status (Rescheduled, Cancelled) wins the label but never keeps an
 * occasion's actions or onward links alive past its end.
 */
export function occasionHasEnded(
  schedule: OccasionSchedule,
  now: Date,
): boolean {
  return now.getTime() >= schedule.deadlines.closesAt;
}

/**
 * Whether the occasion still has dates ahead at `now`: not ended, and a
 * sparse list cut at the export horizon has a date left.
 */
export function occasionIsCurrent(
  schedule: OccasionSchedule,
  now: Date,
): boolean {
  if (occasionHasEnded(schedule, now)) return false;
  const { date, minutes } = berlinClock(now);
  return !(
    schedule.scheduleConfidence === 'discrete' &&
    confirmedOccurrences(schedule).length > 0 &&
    remainingOccurrences(schedule, date, minutes).length === 0
  );
}

/**
 * The next confirmed appointment at `now`. A continuous schedule confirms
 * every date of its envelope, so it is today once started, or tomorrow when
 * today's listed hours are over. A sparse schedule has only its listed dates,
 * and an unparsed or legacy one only its start date. Null when the facts
 * confirm none: ended, listed dates all past, or an unparsed run under way.
 */
export function nextAppointment(
  schedule: OccasionSchedule,
  now: Date,
): OccasionOccurrence | null {
  if (occasionHasEnded(schedule, now)) return null;
  const { date: today, minutes } = berlinClock(now);
  const remaining = remainingOccurrences(schedule, today, minutes);
  if (schedule.scheduleConfidence === 'discrete') return remaining[0] ?? null;
  if (schedule.scheduleConfidence !== 'continuous') {
    return today <= schedule.startDate ? { date: schedule.startDate } : null;
  }
  const closedToday = confirmedOccurrences(schedule).some(
    (occurrence) => occurrence.date === today && !remaining.includes(occurrence),
  );
  const date =
    today < schedule.startDate
      ? schedule.startDate
      : closedToday
        ? addDays(today, 1)
        : today;
  return remaining.find((occurrence) => occurrence.date === date) ?? { date };
}

/** An actual opening on a chosen date, even if it is not the next one. */
export function appointmentOn(
  schedule: OccasionSchedule,
  date: string,
  now: Date,
): OccasionOccurrence | null {
  const { date: today, minutes } = berlinClock(now);
  if (
    date < today || date < schedule.startDate || date > schedule.endDate ||
    schedule.sourceStatus === 'cancelled' || schedule.sourceStatus === 'postponed'
  ) return null;

  const occurrence = confirmedOccurrences(schedule).find(item => item.date === date);
  if (occurrence) {
    return date === today && isOver(occurrence, minutes) ? null : occurrence;
  }
  const knownDate = schedule.scheduleConfidence === 'continuous' ||
    (schedule.scheduleConfidence !== 'discrete' && schedule.startDate === schedule.endDate);
  return knownDate ? { date } : null;
}

/**
 * Build-time label for no-JS HTML. A static page can be served for days, so
 * it never uses the hour or relative days: only source status and whether the
 * occasion has started or ended.
 */
export function staticOccasionLabel(
  schedule: OccasionSchedule,
  now: Date,
): OccasionLabel {
  const status = sourceStatusLabel(schedule);
  if (status) return status;
  if (now.getTime() >= schedule.deadlines.endedAt) return label('ended');
  if (berlinClock(now).date < schedule.startDate) return label('upcoming');
  return label('running');
}

/**
 * Browser label at `now`. Explicit source status wins. Countdowns need a
 * confirmed occurrence inside the horizon, On now needs confirmed start and
 * end times, and a date envelope alone only says Running.
 */
export function occasionLabel(
  schedule: OccasionSchedule,
  now: Date,
): OccasionLabel {
  const status = sourceStatusLabel(schedule);
  if (status) return status;

  if (occasionHasEnded(schedule, now)) return label('ended');
  const { date: today, minutes } = berlinClock(now);

  // Occurrences count only for a parsed schedule; the schema enforces this
  // too, so a stray list cannot turn into On now.
  const occurrences = confirmedOccurrences(schedule);
  const next = remainingOccurrences(schedule, today, minutes)[0];
  if (!next) {
    // The list was cut at the export horizon and this page is older than
    // the next dates: a sparse schedule cannot claim it is running.
    if (occurrences.length && schedule.scheduleConfidence === 'discrete') {
      return label('check_dates');
    }
    return label(today < schedule.startDate ? 'upcoming' : 'running');
  }

  if (next.date === today) {
    if (
      next.startTime &&
      next.endTime &&
      minutes >= minutesOf(next.startTime) &&
      minutes < minutesOf(next.endTime)
    ) {
      return label('on_now');
    }
    if (schedule.startDate < schedule.endDate && today === schedule.endDate) {
      return label('last_day');
    }
    return label(isFinalWeekend(schedule, today) ? 'final_weekend' : 'today');
  }

  const days = dayNumber(next.date) - dayNumber(today);
  if (days === 1) return label('tomorrow');
  if (days <= OCCASION_HORIZON_DAYS) {
    return { key: 'in_days', text: `In ${days} days` };
  }
  return label('upcoming');
}
