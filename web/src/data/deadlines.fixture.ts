import { addDays, berlinInstants } from '../utils/occasionStatus';
import type { OccasionOccurrence, OccasionSummary } from './types';

type Dated = Pick<OccasionSummary,
  'startDate' | 'endDate' | 'occurrences' | 'scheduleConfidence' | 'sourceStatus'>;

/**
 * Test fixtures only: gives an occasion the deadlines Python would export, so a
 * fixture can use dates relative to today. The site never computes them. The
 * shared clock fixture holds this to src/boringhannover/deadlines.py.
 */
export function withDeadlines<T extends Dated>(
  occasion: T,
): T & Pick<OccasionSummary, 'deadlines'> {
  return { ...occasion, deadlines: exportedDeadlines(occasion) };
}

function exportedDeadlines(occasion: Dated): OccasionSummary['deadlines'] {
  const { startDate, endDate, occurrences = [], scheduleConfidence, sourceStatus } = occasion;
  const midnightAfter = (date: string) => berlinInstants(addDays(date, 1), '00:00')[0];
  const endedAt = midnightAfter(endDate);
  const confirmed = scheduleConfidence === 'continuous' || scheduleConfidence === 'discrete'
    ? occurrences : [];

  const final = confirmed.filter(item => item.date === endDate).map(({ startTime, endTime }) =>
    endTime && (!startTime || endTime > startTime) ? berlinInstants(endDate, endTime).at(-1) : undefined);
  const closesAt = final.length && final.every(end => end !== undefined) ? Math.max(...final) : endedAt;

  const dated: OccasionOccurrence[] = sourceStatus === 'cancelled' || sourceStatus === 'postponed' ? []
    : confirmed.length ? confirmed
      : scheduleConfidence !== 'discrete' && startDate === endDate ? [{ date: endDate }] : [];
  const calendar: Record<string, number> = {};
  for (const { date, startTime, endTime } of dated) {
    if (dated.filter(item => item.date === date).length !== 1) continue;
    const starts = startTime ? berlinInstants(date, startTime) : [];
    const ends = endTime ? berlinInstants(date, endTime) : [];
    if (startTime && starts.length !== 1) continue;
    if (endTime && (starts.length !== 1 || ends.length !== 1 || ends[0] <= starts[0])) continue;
    calendar[date] = ends[0] ?? midnightAfter(date);
  }
  return { closesAt, endedAt, expiresAt: midnightAfter(addDays(endDate, 7)), calendar };
}
