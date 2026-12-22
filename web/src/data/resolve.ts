import { isAbsolute, resolve } from 'node:path';

export type DataMode = 'production' | 'fixture';
export interface DataConfig {
  mode: DataMode;
  dataRoot: string;
  maxAgeDays: number;
  /** Build older data anyway, with a visible label (README, Deployment). */
  allowStale: boolean;
}
interface DataEnv {
  WEB_DATA_MODE?: string;
  WEB_DATA_ROOT?: string;
  WEB_DATA_MAX_AGE_DAYS?: string;
  WEB_DATA_ALLOW_STALE?: string;
  DEV?: boolean;
}

export function resolveDataConfig(
  env: DataEnv,
  projectRoot: string,
): DataConfig {
  if (!isAbsolute(projectRoot)) {
    throw new Error('WEB data projectRoot must be absolute');
  }
  const mode = env.WEB_DATA_MODE ?? (env.DEV ? 'fixture' : 'production');
  const dataRoot = resolve(projectRoot, env.WEB_DATA_ROOT ?? 'output');
  const fail = (reason: string): never => {
    throw new Error(
      `[web-data] mode=${JSON.stringify(mode)} path=${JSON.stringify(dataRoot)}: ${reason}`,
    );
  };
  if (!['production', 'fixture'].includes(mode)) {
    fail('invalid WEB_DATA_MODE');
  }
  if (env.WEB_DATA_ROOT?.trim() === '') {
    fail('WEB_DATA_ROOT must not be empty');
  }
  const maxAgeDays = Number(env.WEB_DATA_MAX_AGE_DAYS ?? '10');
  if (!Number.isFinite(maxAgeDays) || maxAgeDays <= 0) {
    fail('WEB_DATA_MAX_AGE_DAYS must be a finite positive number');
  }
  // Exactly these words, so a mistyped value cannot switch the gate off.
  const allowStale = env.WEB_DATA_ALLOW_STALE || 'false';
  if (!['true', 'false'].includes(allowStale)) {
    fail('WEB_DATA_ALLOW_STALE must be true or false');
  }
  return { mode: mode as DataMode, dataRoot, maxAgeDays, allowStale: allowStale === 'true' };
}
