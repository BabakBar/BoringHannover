import type { DataMode } from './resolve';
import type { EventData } from './types';

export interface Provenance {
  mode: DataMode;
  dataRoot: string;
  revision: string;
  week: number;
  year: number;
  updatedAtISO: string | null;
  movieCount: number;
  concertCount: number;
  occasionCount: number;
  orphanCount: number;
  /** Past the age budget but explicitly allowed: every page says so. */
  stale: boolean;
}

export function createProvenance(
  data: EventData,
  input: Pick<
    Provenance,
    'mode' | 'dataRoot' | 'revision' | 'orphanCount' | 'stale'
  >,
): Provenance {
  return {
    ...input,
    week: data.meta.week,
    year: data.meta.year,
    updatedAtISO: data.meta.updatedAtISO ?? null,
    movieCount: data.movies.reduce(
      (count, day) => count + day.movies.length,
      0,
    ),
    concertCount: data.concerts.length,
    occasionCount: data.occasions.length,
  };
}

/** What every page may state about its data. Add a field here only on purpose. */
export function publicProvenance({
  revision,
  week,
  year,
  updatedAtISO,
  movieCount,
  concertCount,
  occasionCount,
}: Provenance) {
  return { revision, week, year, updatedAtISO, movieCount, concertCount, occasionCount };
}
