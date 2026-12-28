import { afterEach, expect, test } from 'bun:test';
import { createHash } from 'node:crypto';
import {
  cpSync,
  mkdtempSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  writeFileSync,
  rmSync,
  symlinkSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { withDeadlines } from './deadlines.fixture';
import { resolveDataConfig } from './resolve';
import { readSnapshot, sameJson } from './loader';
import { publicProvenance } from './provenance';
import type { EventData } from './types';

const roots: string[] = [];
const now = Date.parse('2026-09-06T12:00:00Z');
const feed = (): EventData => ({
  meta: {
    week: 36,
    year: 2026,
    updatedAt: 'Fri 04 Sep',
    updatedAtISO: '2026-09-04T11:00:00+02:00',
  },
  movies: [],
  concerts: [],
  occasions: [],
});
function setup(mode = 'production') {
  const root = mkdtempSync(join(tmpdir(), 'handoff-'));
  roots.push(root);
  mkdirSync(join(root, 'output', 'occasions'), { recursive: true });
  const config = resolveDataConfig({ WEB_DATA_MODE: mode }, root);
  return {
    root,
    config,
    write: (data: unknown) =>
      writeFileSync(
        join(config.dataRoot, 'web_events.json'),
        JSON.stringify(data),
      ),
  };
}
const occasion = withDeadlines({
  id: 'source:festival',
  slug: 'festival',
  name: 'Festival',
  kind: 'festival',
  startDate: '2026-09-01',
  endDate: '2026-09-10',
  location: 'Hannover',
  description: '',
  sourceUrl: 'https://example.com',
  status: 'happening_now',
  programmeCount: 0,
  locationCount: 0,
  programmePath: 'occasions/festival.json',
  preview: [],
});
afterEach(() => {
  for (const root of roots.splice(0))
    rmSync(root, { recursive: true, force: true });
});
test('resolution is anchored; explicit absolute and relative roots win', () => {
  expect(resolveDataConfig({}, '/project/web').dataRoot).toBe(
    '/project/web/output',
  );
  expect(
    resolveDataConfig({ WEB_DATA_ROOT: '../fixture' }, '/project/web').dataRoot,
  ).toBe('/project/fixture');
  expect(
    resolveDataConfig({ WEB_DATA_ROOT: '/fixture' }, '/project/web').dataRoot,
  ).toBe('/fixture');
  expect(resolveDataConfig({ DEV: true }, '/project/web').mode).toBe('fixture');
});
test('invalid configuration fails closed', () => {
  for (const env of [
    { WEB_DATA_MODE: 'prod' },
    { WEB_DATA_ROOT: '' },
    ...['0', '-1', 'NaN', 'Infinity', ''].map((WEB_DATA_MAX_AGE_DAYS) => ({
      WEB_DATA_MAX_AGE_DAYS,
    })),
  ]) {
    expect(() => resolveDataConfig(env, '/project/web')).toThrow();
  }
});
test('never selects decoy parent output', () => {
  const { root, config, write } = setup();
  write(feed());
  const nested = join(root, 'web');
  mkdirSync(join(nested, 'output'), { recursive: true });
  writeFileSync(
    join(nested, 'output/web_events.json'),
    JSON.stringify({ ...feed(), meta: { ...feed().meta, week: 37 } }),
  );
  expect(readSnapshot(resolveDataConfig({}, nested), now).data.meta.week).toBe(
    37,
  );
  expect(readSnapshot(config, now).data.meta.week).toBe(36);
});
test('missing data fails in every mode', () => {
  for (const mode of ['production', 'fixture']) {
    const { config } = setup(mode);
    expect(() => readSnapshot(config, now)).toThrow('cannot read manifest');
  }
});
test('malformed JSON and invalid schema throw without payload in every mode', () => {
  for (const mode of ['production', 'fixture']) {
    const { config, write } = setup(mode);
    writeFileSync(join(config.dataRoot, 'web_events.json'), '{SECRET');
    expect(() => readSnapshot(config, now)).toThrow('malformed JSON');
    write({ ...feed(), movies: 'SECRET' });
    try {
      readSnapshot(config, now);
      throw new Error('accepted');
    } catch (error) {
      expect(String(error)).toContain('movies');
      expect(String(error)).not.toContain('SECRET');
    }
  }
});
test('freshness requires timestamp and respects exact budget', () => {
  const { config, write } = setup();
  for (const updatedAtISO of [
    undefined,
    'invalid',
    '2026-09-07T00:00:00Z',
    '2026-08-01T00:00:00Z',
  ]) {
    write({ ...feed(), meta: { ...feed().meta, updatedAtISO } });
    expect(() => readSnapshot(config, now)).toThrow();
  }
  write({
    ...feed(),
    meta: {
      ...feed().meta,
      updatedAtISO: new Date(now - 10 * 86400000).toISOString(),
    },
  });
  expect(readSnapshot(config, now).data.meta.week).toBe(36);
  expect(() => readSnapshot(config, now + 1)).toThrow('stale');
  expect(
    readSnapshot({ ...config, maxAgeDays: 11 }, now + 1).data.meta.week,
  ).toBe(36);
});
test('stale data builds only when allowed, and is marked', () => {
  const { config, write } = setup();
  const allowed = { ...config, allowStale: true };
  const dated = (days: number) =>
    write({
      ...feed(),
      meta: { ...feed().meta, updatedAtISO: new Date(now - days * 86400000).toISOString() },
    });
  dated(11);
  expect(() => readSnapshot(config, now)).toThrow('stale');
  expect(readSnapshot(allowed, now).provenance.stale).toBe(true);
  dated(10);
  expect(readSnapshot(allowed, now).provenance.stale).toBe(false);
  // It lifts the age limit alone; everything else is still refused.
  write({ ...feed(), meta: { ...feed().meta, updatedAtISO: undefined } });
  expect(() => readSnapshot(allowed, now)).toThrow('required');
});
test('the stale-data switch is off unless it says exactly true', () => {
  const resolve = (value?: string) =>
    resolveDataConfig({ WEB_DATA_ALLOW_STALE: value }, '/project/web').allowStale;
  expect([undefined, '', 'false', 'true'].map(resolve)).toEqual([false, false, false, true]);
  expect(() => resolve('yes')).toThrow('WEB_DATA_ALLOW_STALE');
});
test('programme validation is eager; nonproduction skips broken occasions', () => {
  for (const mode of ['production', 'fixture']) {
    const { config, write } = setup(mode);
    write({ ...feed(), occasions: [occasion] });
    if (mode === 'production')
      expect(() => readSnapshot(config, now)).toThrow('festival.json');
    else expect(readSnapshot(config, now).data.occasions).toEqual([]);
    writeFileSync(
      join(config.dataRoot, occasion.programmePath),
      JSON.stringify({ meta: { updatedAt: 'today' }, occasion, programme: [] }),
    );
    expect(readSnapshot(config, now).programmes.size).toBe(1);
    writeFileSync(join(config.dataRoot, occasion.programmePath), '{}');
    if (mode === 'production')
      expect(() => readSnapshot(config, now)).toThrow('validation');
    else expect(readSnapshot(config, now).data.occasions).toEqual([]);
  }
});
test('rejects path traversal, mismatched identity, and symlink escapes', () => {
  const { config, root, write } = setup();
  write({
    ...feed(),
    occasions: [{ ...occasion, programmePath: '../secret.json' }],
  });
  expect(() => readSnapshot(config, now)).toThrow('programmePath');
  write({ ...feed(), occasions: [occasion] });
  const external = join(root, 'external.json');
  writeFileSync(
    external,
    JSON.stringify({ meta: { updatedAt: 'today' }, occasion, programme: [] }),
  );
  symlinkSync(external, join(config.dataRoot, occasion.programmePath));
  expect(() => readSnapshot(config, now)).toThrow('outside');
});
test('orphan files are counted without deletion; public provenance is an allowlist', () => {
  const { config, write } = setup();
  write(feed());
  writeFileSync(join(config.dataRoot, 'occasions/orphan.json'), '{}');
  const snapshot = readSnapshot(config, now);
  expect(snapshot.provenance.orphanCount).toBe(1);
  expect(snapshot.provenance.revision).toMatch(/^[a-f0-9]{64}$/);
  // An allowlist: a new internal field must not reach the public meta tag.
  expect(Object.keys(publicProvenance(snapshot.provenance)).sort()).toEqual([
    'concertCount', 'movieCount', 'occasionCount', 'revision', 'updatedAtISO', 'week', 'year',
  ]);
  expect(JSON.stringify(publicProvenance(snapshot.provenance))).not.toContain(
    config.dataRoot,
  );
  expect(readSnapshot(config, now).provenance.revision).toBe(
    snapshot.provenance.revision,
  );
  write({
    ...feed(),
    concerts: [
      { title: 'Changed', date: '06 Sep', day: 'Sun', venue: 'Venue' },
    ],
  });
  expect(readSnapshot(config, now).provenance.revision).not.toBe(
    snapshot.provenance.revision,
  );
});

test('programme identity, date and duplicate route checks fail closed', () => {
  const { config, write } = setup();
  write({ ...feed(), occasions: [occasion] });
  for (const change of [
    { id: 'wrong' }, { startDate: '2026-09-05' }, { endDate: '2026-09-07' },
  ]) {
    writeFileSync(
      join(config.dataRoot, occasion.programmePath),
      JSON.stringify({ meta: { updatedAt: 'today' }, occasion: { ...occasion, ...change }, programme: [] }),
    );
    expect(() => readSnapshot(config, now)).toThrow('does not match manifest');
  }
  writeFileSync(
    join(config.dataRoot, occasion.programmePath),
    JSON.stringify({ meta: { updatedAt: 'today' }, occasion, programme: [] }),
  );
  const revision = readSnapshot(config, now).provenance.revision;
  writeFileSync(
    join(config.dataRoot, occasion.programmePath),
    JSON.stringify({ meta: { updatedAt: 'changed' }, occasion, programme: [] }),
  );
  expect(readSnapshot(config, now).provenance.revision).not.toBe(revision);
  write({ ...feed(), occasions: [occasion, occasion] });
  expect(() => readSnapshot(config, now)).toThrow('duplicate');
});
test('fixture mode builds from stale files', () => {
  const { config, write } = setup('fixture');
  write({
    ...feed(),
    meta: { ...feed().meta, updatedAtISO: '2020-01-01T00:00:00Z' },
  });
  expect(readSnapshot(config, now).data.meta.week).toBe(36);
});

// Minimal single-occasion snapshots taken verbatim from the 24 Nov 2026 scrape
// replay (#136). See fixtures/publication/README.md for their provenance. They
// predate exported deadlines (#150), so the copy under test gets them added.
const historical = join(import.meta.dir, 'fixtures/publication');
// Inside the 10-day freshness window of every fixture, so a failure below can
// only come from the consistency rule under test, never from staleness.
const replayClock = Date.parse('2026-11-24T12:00:00Z');
function historicalSnapshot(name: string, mode = 'production') {
  const root = mkdtempSync(join(tmpdir(), 'replay-'));
  roots.push(root);
  const output = join(root, 'output');
  cpSync(join(historical, name), output, { recursive: true });
  const manifest = readJson(join(output, 'web_events.json'));
  manifest.occasions = manifest.occasions.map(withDeadlines);
  writeFileSync(join(output, 'web_events.json'), JSON.stringify(manifest));
  for (const file of readdirSync(join(output, 'occasions'))) {
    const path = join(output, 'occasions', file);
    const programme = readJson(path);
    writeFileSync(path, JSON.stringify({ ...programme, occasion: withDeadlines(programme.occasion) }));
  }
  return {
    config: resolveDataConfig({ WEB_DATA_MODE: mode }, root),
    dataRoot: output,
  };
}
const readJson = (path: string) => JSON.parse(readFileSync(path, 'utf8'));

test('coherent historical snapshot loads with an unchanged fingerprint', () => {
  const { config, dataRoot } = historicalSnapshot('coherent-0ca2e2a');
  const snapshot = readSnapshot(config, replayClock);
  expect(snapshot.data.occasions.map((o) => o.slug)).toEqual([
    'weihnachtsmarkt-hannover',
  ]);
  expect(snapshot.programmes.size).toBe(1);
  // The fingerprint covers the raw manifest bytes and each accepted programme.
  const path = 'occasions/weihnachtsmarkt-hannover.json';
  const expected = createHash('sha256')
    .update(
      JSON.stringify([
        'web_events.json',
        readFileSync(join(dataRoot, 'web_events.json'), 'utf8'),
      ]),
    )
    .update(JSON.stringify([path, readFileSync(join(dataRoot, path), 'utf8')]))
    .digest('hex');
  expect(snapshot.provenance.revision).toBe(expected);
});
test('intermediate 13e414a snapshot with conflicting facts is rejected', () => {
  const { config } = historicalSnapshot('conflicting-13e414a');
  // Identity and dates agree; status and occurrences do not.
  expect(() => readSnapshot(config, replayClock)).toThrow(
    'programme occasion summary does not match manifest',
  );
  const fixture = historicalSnapshot('conflicting-13e414a', 'fixture');
  expect(readSnapshot(fixture.config, replayClock).data.occasions).toEqual([]);
});
test('intermediate b96f37e snapshot with a moved start date is rejected', () => {
  const { config } = historicalSnapshot('date-mismatch-b96f37e');
  expect(() => readSnapshot(config, replayClock)).toThrow(
    'programme occasion identity or date range does not match manifest',
  );
});
test('matching summaries with a wrong programme item count are rejected', () => {
  const { config, dataRoot } = historicalSnapshot('coherent-0ca2e2a');
  const manifestPath = join(dataRoot, 'web_events.json');
  const programmePath = join(dataRoot, 'occasions/weihnachtsmarkt-hannover.json');
  const manifest = readJson(manifestPath);
  const programme = readJson(programmePath);
  expect(programme.programme).toEqual([]);
  manifest.occasions[0].programmeCount = 1;
  programme.occasion.programmeCount = 1;
  writeFileSync(manifestPath, JSON.stringify(manifest));
  writeFileSync(programmePath, JSON.stringify(programme));
  expect(() => readSnapshot(config, replayClock)).toThrow(
    'programme has 0 items but manifest programmeCount is 1',
  );
});
test('fields the schema strips still take part in the summary comparison', () => {
  const { config, write } = setup();
  const programmeFile = join(config.dataRoot, occasion.programmePath);
  const legacy = { ...occasion, imageUrl: 'https://example.com/a.jpg' };
  write({ ...feed(), occasions: [legacy] });
  writeFileSync(
    programmeFile,
    JSON.stringify({ meta: { updatedAt: 'today' }, occasion, programme: [] }),
  );
  expect(() => readSnapshot(config, now)).toThrow('summary does not match');
  writeFileSync(
    programmeFile,
    JSON.stringify({
      meta: { updatedAt: 'today' },
      occasion: legacy,
      programme: [],
    }),
  );
  expect(readSnapshot(config, now).programmes.size).toBe(1);
});
test('sameJson compares structure, not key order', () => {
  expect(sameJson({ a: 1, b: [1, { c: null }] }, { b: [1, { c: null }], a: 1 })).toBe(true);
  expect(sameJson({ a: 1 }, { a: 1, b: undefined })).toBe(false);
  expect(sameJson({ a: null }, {})).toBe(false);
  expect(sameJson([1, 2], [2, 1])).toBe(false);
  expect(sameJson({ 0: 1 }, [1])).toBe(false);
  expect(sameJson(1, '1')).toBe(false);
});
