import { expect, test } from 'bun:test';
import { activeOccasionEnd, activeOccasionStart } from './activeOccasionInclude';
import { escapeAttributeDirectives } from './ssi';

test('a directive in an attribute is inert, the same value to a browser', () => {
  const html = `<a title="A <!--#include virtual='/x' --> B" data-x="<!--# endif -->">text</a>`;
  expect(escapeAttributeDirectives(html)).toBe(
    `<a title="A &lt;!--#include virtual='/x' --> B" data-x="&lt;!--# endif -->">text</a>`,
  );
});

test('the site keeps its own directives', () => {
  const html = `<ul>${activeOccasionStart('markt')}<li class="row">Markt</li>${activeOccasionEnd}</ul>`;
  expect(escapeAttributeDirectives(html)).toBe(html);
});
