import { z } from 'zod';
import { withDeadlines } from './deadlines';

// Unknown object keys are intentionally accepted and stripped by z.object().
// #29 validates the fields consumed by this UI; #30 owns the versioned contract
// and whether additive exporter fields should be retained or rejected.
const optionalText = z.string().nullish();
const count = z.number().int().nonnegative();
export const movieSchema = z.object({
  title: z.string(),
  year: z.number().int().nullish(),
  time: z.string(),
  venue: optionalText.describe(
    'Canonical cinema name. Absent only in exports created before 2026-08.',
  ),
  duration: optionalText,
  language: optionalText,
  subtitles: optionalText,
  rating: optionalText,
  genre: optionalText,
  url: optionalText,
});
export const movieDaySchema = z.object({
  day: z.string(),
  date: z.string(),
  movies: z.array(movieSchema),
});
export const concertSchema = z.object({
  title: z.string(),
  date: z.string(),
  dateISO: z.iso.date().nullish(),
  day: z.string(),
  time: optionalText,
  timeConfidence: z.enum(['confirmed', 'fallback']).nullish(),
  endTime: optionalText,
  venue: z.string(),
  url: optionalText,
  eventType: optionalText,
  radarCategory: optionalText,
  genre: optionalText,
  programmeCategory: optionalText,
  description: optionalText,
  imageUrl: optionalText,
  sourceName: optionalText,
  status: optionalText,
});
export const occasionStatusSchema = z.enum([
  'upcoming',
  'happening_now',
  'final_weekend',
  'ended',
]);
// #59 schedule evidence. All optional: snapshots exported before it still
// parse, and this consumer must ship before a scrape publishes these values.
const localTime = z.string().regex(/^([01]\d|2[0-3]):[0-5]\d$/);
export const occasionOccurrenceSchema = z.object({
  date: z.iso.date(),
  startTime: localTime.optional(),
  endTime: z.union([localTime, z.literal('24:00')]).optional(),
});
export const scheduleConfidenceSchema = z.enum([
  'continuous',
  'discrete',
  'unknown',
]);
export const sourceStatusSchema = z.enum([
  'scheduled',
  'cancelled',
  'postponed',
  'rescheduled',
]);
// #54 detail-sheet facts, present only when the source states them.
export const occasionPlaceSchema = z.object({
  venue: z.string().optional(),
  street: z.string().min(1),
  postalCode: z.string().regex(/^\d{5}$/),
  locality: z.string().min(1),
  municipality: z.string().optional(),
});
export const occasionAdmissionSchema = z.object({
  label: z.string().optional(),
  price: z.union([z.literal('free'), z.string().regex(/^€\d+(\.\d{2})?$/)]),
  isFrom: z.boolean().optional(),
}).refine(item => !(item.isFrom && item.price === 'free'), {
  message: 'A minimum price cannot establish free entry',
});
// Computed at export; withDeadlines fills it for an older snapshot.
export const occasionDeadlinesSchema = z.object({
  closesAt: z.number().int(),
  endedAt: z.number().int(),
  expiresAt: z.number().int(),
  calendar: z.record(z.iso.date(), z.number().int()),
}).refine(({ closesAt, endedAt, expiresAt }) => closesAt <= endedAt && endedAt < expiresAt, {
  message: 'deadlines are out of order',
});
export const occasionSummarySchema = z.object({
  id: z.string().min(1),
  slug: z.string().regex(/^[a-z0-9-]+$/),
  // The URL an earlier release published; nginx redirects it to the slug.
  formerSlug: z.string().regex(/^[a-z0-9-]+$/).optional(),
  name: z.string(),
  kind: z.string(),
  startDate: z.iso.date(),
  endDate: z.iso.date(),
  location: z.string(),
  description: z.string(),
  // No imageUrl: occasions publish no third-party photos (#60). Old snapshots
  // still carry one; z.object() strips it so no page can use it.
  sourceUrl: z.string(),
  status: occasionStatusSchema,
  programmeCount: count,
  locationCount: count,
  programmePath: z.string().regex(/^occasions\/[a-z0-9-]+\.json$/),
  preview: z.array(concertSchema),
  occurrences: z.array(occasionOccurrenceSchema).optional(),
  scheduleConfidence: scheduleConfidenceSchema.optional(),
  hoursText: z.string().optional(),
  sourceStatus: sourceStatusSchema.optional(),
  previousStartDate: z.iso.date().optional(),
  place: occasionPlaceSchema.optional(),
  area: z.enum(['city', 'region']).optional(),
  admission: z.array(occasionAdmissionSchema).optional(),
  deadlines: occasionDeadlinesSchema.optional(),
}).refine(
  (occasion) =>
    !occasion.occurrences?.length ||
    occasion.scheduleConfidence === 'continuous' ||
    occasion.scheduleConfidence === 'discrete',
  {
    message: 'occurrences are confirmed dates and need a parsed schedule',
    path: ['occurrences'],
  },
).transform(withDeadlines);
export const occasionProgrammeSchema = z.object({
  meta: z.object({ updatedAt: z.string() }),
  occasion: occasionSummarySchema,
  programme: z.array(concertSchema),
});
export const eventMetaSchema = z.object({
  week: z.number().int().min(1).max(53),
  year: z.number().int().min(1),
  updatedAt: z
    .string()
    .describe(
      'Display string, e.g. Tue 28 Jul 11:01. Not parseable; use updatedAtISO.',
    ),
  // Older feeds have no machine timestamp; production builds require it.
  updatedAtISO: z.iso.datetime({ offset: true }).optional(),
});
export const eventDataSchema = z.object({
  meta: eventMetaSchema,
  movies: z.array(movieDaySchema),
  concerts: z.array(concertSchema),
  occasions: z.array(occasionSummarySchema),
});
