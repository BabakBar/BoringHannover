import type { APIRoute } from 'astro';
import { loadEventData, loadOccasionProgramme } from '../data/loader';
import { calendarAppointments } from '../utils/occasionCalendar';
import { addDays, berlinClock } from '../utils/occasionStatus';

export const prerender = true;

function berlinMidnight(date: string): number {
  const utc = new Date(`${date}T00:00:00Z`);
  // Berlin's modern DST transitions occur after midnight; UTC midnight is
  // still on the same local date and carries that midnight's offset.
  return utc.getTime() - berlinClock(utc).minutes * 60000;
}

const { occasions } = loadEventData();

// Former slugs come first, so a current occasion always wins its own slug.
export const GET: APIRoute = () => new Response(`export default ${JSON.stringify(Object.fromEntries([
  ...occasions.flatMap(({ formerSlug, slug }) => formerSlug ? [[formerSlug, { movedTo: slug }]] : []),
  ...occasions.map(occasion => [occasion.slug, {
    endedAt: berlinMidnight(addDays(occasion.endDate, 1)),
    expiresAt: berlinMidnight(addDays(occasion.endDate, 8)),
    calendar: Object.fromEntries(calendarAppointments(
      loadOccasionProgramme(occasion.programmePath)!.occasion, new Date(),
    ).map(appointment => [appointment.occurrence.date, appointment.expiresAt])),
  }]),
]))};`, { headers: { 'Content-Type': 'application/javascript' } });
