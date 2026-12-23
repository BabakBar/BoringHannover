import { addDays, berlinInstants } from '../utils/occasionStatus';
import type { OccasionOccurrence, SourceStatus } from './types';

/**
 * When an occasion closes, ends and expires, in Unix milliseconds. Python
 * computes these once at export (src/boringhannover/deadlines.py documents each
 * value); the build, the browser and nginx only compare a clock with them.
 */
export interface OccasionDeadlines {
  closesAt: number;
  endedAt: number;
  expiresAt: number;
  calendar: Record<string, number>;
}

interface Dated {
  startDate: string;
  endDate: string;
  occurrences?: OccasionOccurrence[];
  scheduleConfidence?: 'continuous' | 'discrete' | 'unknown';
  sourceStatus?: SourceStatus;
  deadlines?: OccasionDeadlines;
}

/**
 * TEMPORARY: deadlines for a snapshot published before the exporter wrote them,
 * so a frontend release does not have to wait for a scraper run. The shared
 * fixture holds it to the Python values. Once every published record carries
 * `deadlines`, delete the fallback and make the schema field required (#150).
 */
export function withDeadlines<T extends Dated>(occasion: T): T & { deadlines: OccasionDeadlines } {
  return { ...occasion, deadlines: occasion.deadlines ?? legacyDeadlines(occasion) };
}

function legacyDeadlines(occasion: Dated): OccasionDeadlines {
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
