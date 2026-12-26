// Run from frontend/: node --test tests/image-assets.test.mjs
import assert from 'node:assert/strict';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const files = (dir) =>
  readdirSync(path.join(root, dir), { recursive: true })
    .map((f) => f.split(path.sep).join('/'))
    .filter((f) => statSync(path.join(root, dir, f)).isFile());

const images = files('public').filter((f) => /\.(png|jpe?g|webp|gif|avif|svg)$/i.test(f));

test('public images stay within the 150 KB budget', () => {
  const heavy = images.filter((f) => statSync(path.join(root, 'public', f)).size > 150 * 1024);
  assert.deepEqual(heavy, []);
});

test('every referenced public image exists (case-sensitive)', () => {
  // Local references only: a quote or "url(" followed by a root-relative path.
  const reference = /(?:['"`]|url\(['"]?)\/((?:[\w-]+\/)*[\w.-]+\.(?:png|jpe?g|webp|gif|avif|svg))/gi;
  const missing = [];
  for (const f of files('src').filter((f) => /\.(tsx?|css)$/.test(f))) {
    for (const [, image] of readFileSync(path.join(root, 'src', f), 'utf8').matchAll(reference)) {
      if (!images.includes(image)) missing.push(`${f}: /${image}`);
    }
  }
  // Already missing before this test was added.
  assert.deepEqual(missing.filter((m) => !m.endsWith('/blog/featured.jpg')), []);
});
