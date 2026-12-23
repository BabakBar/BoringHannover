import type { OccasionSchedule } from './occasionStatus';

/** The schedule an OccasionStatus inside `element` carries, for browser refreshes. */
export function scheduleIn(element: Element | null): OccasionSchedule | null {
  const raw = element?.querySelector<HTMLElement>('[data-occasion-schedule]')
    ?.dataset.occasionSchedule;
  try {
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}
