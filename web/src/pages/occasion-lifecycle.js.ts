import type { APIRoute } from 'astro';
import { loadEventData } from '../data/loader';

export const prerender = true;

const { occasions } = loadEventData();

// The exported deadlines as the module nginx/occasion-lifecycle.js imports.
// Former slugs come first, so a current occasion always wins its own slug.
export const GET: APIRoute = () => new Response(`export default ${JSON.stringify(Object.fromEntries([
  ...occasions.flatMap(({ formerSlug, slug }) => formerSlug ? [[formerSlug, { movedTo: slug }]] : []),
  ...occasions.map(({ slug, deadlines }) => [slug, deadlines]),
]))};`, { headers: { 'Content-Type': 'application/javascript' } });
