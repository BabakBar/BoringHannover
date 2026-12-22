/**
 * Fails when the built site outgrows its budget, so a source image or another
 * large file cannot slip into the served root unnoticed. Raise a budget only
 * for something visitors need.
 */
import { readdirSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';

const MB = 1_000_000;
const dist = process.argv[2] ?? fileURLToPath(new URL('../dist/', import.meta.url));
const budgets = { 'the whole site': 25 * MB, 'index.html': 0.6 * MB, 'any one file': 2 * MB };

const files = readdirSync(dist, { recursive: true, withFileTypes: true })
  .filter(entry => entry.isFile())
  .map(entry => join(entry.parentPath, entry.name))
  .map(path => ({ path: relative(dist, path), size: statSync(path).size }))
  .sort((a, b) => b.size - a.size);
const homepage = files.find(file => file.path === 'index.html');
if (!homepage) throw new Error(`No index.html in ${dist}; build the site first`);

const measured = {
  'the whole site': files.reduce((sum, file) => sum + file.size, 0),
  'index.html': homepage.size,
  'any one file': files[0]!.size,
};
let failed = false;
for (const [name, budget] of Object.entries(budgets)) {
  const size = measured[name as keyof typeof measured];
  if (size > budget) failed = true;
  console.log(`${size > budget ? 'FAIL' : 'ok  '} ${name}: ${(size / MB).toFixed(2)} of ${budget / MB} MB`);
}
if (failed) {
  console.log('Largest files:');
  for (const { path, size } of files.slice(0, 5)) console.log(`  ${(size / MB).toFixed(2)} MB ${path}`);
  process.exit(1);
}
