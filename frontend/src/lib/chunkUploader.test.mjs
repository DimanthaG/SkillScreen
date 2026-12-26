// node --experimental-strip-types --test src/lib/chunkUploader.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { ChunkUploader } from './chunkUploader.ts';

const tick = () => new Promise(resolve => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

// Fake media-service: records calls; `respond` can override or delay any of them.
function harness({ respond, options } = {}) {
  const calls = [];
  const delays = [];
  const received = new Map();
  let active = 0;
  let maxActive = 0;

  const fetch = async (url, init) => {
    const path = url.replace('http://api/media/', '');
    const call = { path, headers: init.headers };
    if (path === 'upload_chunk') {
      call.index = Number(init.body.get('chunk_index'));
      call.total = init.body.get('total_chunks');
      call.body = await init.body.get('file').text();
      maxActive = Math.max(maxActive, ++active);
    } else {
      call.body = JSON.parse(init.body);
    }
    calls.push(call);
    try {
      const custom = await respond?.(call, calls);
      if (custom === 'network') throw new TypeError('fetch failed');
      const [status, data] = custom ?? defaultReply(call);
      if (path === 'upload_chunk' && status < 300) received.set(call.index, call.body);
      return new Response(JSON.stringify(data), { status });
    } finally {
      if (path === 'upload_chunk') active--;
    }
  };
  const defaultReply = call =>
    call.path === 'finalize_upload' ? [200, { status: 'done', file: '/i/v.mp4' }] : [200, {}];

  const uploader = new ChunkUploader({
    baseUrl: 'http://api',
    getTarget: () => ({ interviewId: 'iid', sessionId: 'sid' }),
    getAuthHeaders: () => ({}),
    fetch,
    // Request timeouts (>= 30 s) never fire here; backoff delays run immediately.
    setTimeout: (fn, ms) => {
      if (ms >= 30_000) return null;
      delays.push(ms);
      setImmediate(fn);
    },
    clearTimeout: () => {},
    random: () => 0.5,
    ...options,
  });

  return {
    uploader, calls, delays, received,
    add: (...names) => names.forEach(n => uploader.add(new Blob([n]))),
    of: path => calls.filter(c => c.path === path),
    merged: () => [...received].sort((a, b) => a[0] - b[0]).map(e => e[1]).join(''),
    maxActive: () => maxActive,
  };
}

const gate = () => {
  let open;
  const promise = new Promise(resolve => { open = resolve; });
  return { promise, open };
};

test('uploads while recording: chunk 0 alone, then at most 3 at once, any completion order', async () => {
  const gates = [];
  const h = harness({
    respond: call => {
      if (call.path !== 'upload_chunk') return;
      const g = gate();
      gates[call.index] = g;
      return g.promise.then(() => undefined);
    },
  });
  h.add('a', 'b', 'c', 'd', 'e');
  await settle();
  assert.deepEqual(h.of('upload_chunk').map(c => c.index), [0]);
  assert.equal(h.calls[0].path, 'reset_chunks');

  gates[0].open();
  await settle();
  assert.deepEqual(h.of('upload_chunk').map(c => c.index), [0, 1, 2, 3]);

  const done = h.uploader.finish({ user_id: 'u' });
  gates[3].open();
  await settle();
  for (const i of [4, 2]) gates[i].open();
  await settle();
  assert.equal(h.of('finalize_upload').length, 0, 'chunk 1 is still in flight');
  gates[1].open();

  assert.equal((await done).status, 'done');
  assert.equal(h.merged(), 'abcde');
  assert.equal(h.maxActive(), 3);
  assert.ok(h.of('upload_chunk').every(c => c.total === null), 'server must not auto-merge');
  assert.deepEqual(h.of('finalize_upload')[0].body,
    { user_id: 'u', session_id: 'sid', interview_id: 'iid', total_chunks: 5 });
});

test('single chunk recording, and the empty chunk MediaRecorder may emit on stop', async () => {
  const h = harness();
  h.add('only', '');
  await h.uploader.finish({});
  assert.equal(h.of('upload_chunk').length, 1);
  assert.equal(h.of('finalize_upload')[0].body.total_chunks, 1);
});

test('nothing recorded is an error, not an empty success', async () => {
  const h = harness();
  h.add('');
  await assert.rejects(h.uploader.finish({}), /No recording data/);
  assert.equal(h.calls.length, 0);
});

test('releases each blob once uploaded', async () => {
  const h = harness();
  h.add('aaaa', 'bbbb', 'cccc');
  await settle();
  assert.equal(h.uploader.retainedBytes, 0);
  assert.equal(h.uploader.hasUnsaved, true, 'not finalized yet');
  await h.uploader.finish({});
  assert.equal(h.uploader.hasUnsaved, false);
});

test('retries network errors, 408, 429, 5xx and 503 with exponential backoff', async () => {
  const failures = ['network', [408, {}], [429, {}], [500, {}], [503, {}]];
  const h = harness({ respond: c => (c.path === 'upload_chunk' ? failures.shift() : undefined) });
  h.add('a');
  await h.uploader.finish({});
  assert.equal(h.of('upload_chunk').length, 6);
  assert.deepEqual(h.delays, [750, 1500, 3000, 6000, 11250]);
});

test('does not retry other 4xx, never finalizes, and a manual retry sends the kept blob', async () => {
  let broken = true;
  const h = harness({
    respond: c => (broken && c.index === 1 ? [400, { error: 'bad chunk' }] : undefined),
  });
  h.add('a', 'b', 'c');
  await assert.rejects(h.uploader.finish({}), /1 of 3 .*bad chunk/);
  assert.equal(h.of('upload_chunk').filter(c => c.index === 1).length, 1);
  assert.equal(h.of('finalize_upload').length, 0);
  assert.equal(h.uploader.retainedBytes, 1);
  assert.equal(h.uploader.hasUnsaved, true);

  broken = false;
  await h.uploader.finish({});
  assert.equal(h.merged(), 'abc');
  assert.equal(h.of('reset_chunks').length, 1, 'retry must not wipe uploaded chunks');
});

test('a persistent outage rejects after bounded attempts, then recovers on retry', async () => {
  let down = true;
  const h = harness({ respond: () => (down ? 'network' : undefined) });
  h.add('a', 'b');
  await assert.rejects(h.uploader.finish({}), /2 of 2 .*network error/);
  assert.ok(h.of('upload_chunk').every(c => c.index === 0), 'nothing overtakes chunk 0');
  assert.equal(h.of('upload_chunk').length, 6);
  down = false;
  await h.uploader.finish({});
  assert.equal(h.merged(), 'ab');
});

test('a chunk that failed during recording is retried when the next one arrives', async () => {
  let down = true;
  const h = harness({ respond: () => (down ? 'network' : undefined) });
  h.add('a');
  await settle();
  down = false;
  h.add('b');
  await settle();
  assert.equal(h.merged(), 'ab');
});

test('queues until the ids are known', async () => {
  let target = null;
  const h = harness({ options: { getTarget: () => target } });
  h.add('a');
  await settle();
  assert.equal(h.calls.length, 0);
  target = { interviewId: 'iid', sessionId: 'sid' };
  h.add('b');
  await h.uploader.finish({});
  assert.equal(h.merged(), 'ab');
});

test('reads auth headers per request', async () => {
  let n = 0;
  const h = harness({ options: { getAuthHeaders: () => ({ Authorization: `Bearer ${++n}` }) } });
  h.add('a', 'b');
  await h.uploader.finish({});
  assert.equal(new Set(h.calls.map(c => c.headers.Authorization)).size, h.calls.length);
});

const finalizeReplies = replies => harness({
  respond: c => (c.path === 'finalize_upload' ? replies.shift() : undefined),
});

test("finalize 'completed' (no file) is success; asks again for the file path", async () => {
  const h = finalizeReplies([[200, { status: 'completed' }], [200, { status: 'done', file: '/f' }]]);
  h.add('a');
  assert.equal((await h.uploader.finish({})).file, '/f');

  const g = finalizeReplies([[200, { status: 'completed' }], [500, {}]]);
  g.add('a');
  assert.equal((await g.uploader.finish({})).status, 'completed');
});

test('finalize polls on 202 and retries 503, 5xx and network errors', async () => {
  const h = finalizeReplies([
    [503, {}], 'network', [500, {}], [202, { status: 'finalizing' }], [202, { status: 'finalizing' }],
  ]);
  h.add('a');
  assert.equal((await h.uploader.finish({})).status, 'done');
  assert.equal(h.of('finalize_upload').length, 6);
  assert.equal(h.of('upload_chunk').length, 1);
});

test('finalize 409 missing is never reported as success', async () => {
  const h = finalizeReplies([[409, { error: 'Missing chunks', missing: [1] }]]);
  h.add('a', 'b');
  await assert.rejects(h.uploader.finish({}), /missing 1 recording part/);
  assert.equal(h.uploader.hasUnsaved, true);
});

test('a finalize that failed can be retried without re-uploading', async () => {
  const h = finalizeReplies([[400, { error: 'aborted' }]]);
  h.add('a');
  await assert.rejects(h.uploader.finish({}), /aborted/);
  await h.uploader.finish({});
  assert.equal(h.of('upload_chunk').length, 1);
});

test('dispose stops the upload', async () => {
  const h = harness({ respond: () => 'network' });
  h.add('a');
  const done = assert.rejects(h.uploader.finish({}), /cancelled/);
  h.uploader.dispose();
  await done;
  assert.equal(h.uploader.hasUnsaved, false);
});
