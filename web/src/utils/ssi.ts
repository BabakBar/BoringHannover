import { readdir, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { AstroIntegration } from 'astro';

/**
 * nginx runs SSI over the homepage and /special/, so a `<!--#` in scraped text
 * would execute there. Astro escapes `<` in text but not in attribute values.
 * `&lt;` is the same attribute value to a browser and means nothing to nginx.
 *
 * The site's own directives sit between elements and are left alone: Astro
 * escapes quotes in text, so a quoted value here is always an attribute's.
 */
export function escapeAttributeDirectives(html: string): string {
  return html.replace(/=("[^"]*")/g, (_, value: string) => `=${value.replaceAll('<!--#', '&lt;!--#')}`);
}

/** Applies the escape to every built page, whichever component wrote it. */
export function ssiSafeAttributes(): AstroIntegration {
  return {
    name: 'ssi-safe-attributes',
    hooks: {
      'astro:build:done': async ({ dir }) => {
        for (const file of await readdir(dir, { recursive: true })) {
          if (!file.endsWith('.html')) continue;
          const path = join(fileURLToPath(dir), file);
          const html = await readFile(path, 'utf8');
          const escaped = escapeAttributeDirectives(html);
          if (escaped !== html) await writeFile(path, escaped);
        }
      },
    },
  };
}
