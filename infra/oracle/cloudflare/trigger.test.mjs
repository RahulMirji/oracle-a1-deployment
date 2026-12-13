import assert from 'node:assert/strict';
import test from 'node:test';
import worker, { tick } from './trigger.mjs';

const env = { GITHUB_REPOSITORY: 'test-owner/test-repo', GITHUB_DISPATCH_TOKEN: 'test-secret', TRIGGER_TOKEN: 'test-trigger' };

test('a disabled workflow never receives another dispatch', async () => {
  const calls = [];
  const result = await tick(env, async (...args) => {
    calls.push(args);
    return Response.json({ state: 'disabled_manually' });
  });
  assert.equal(result.status, 'stopped');
  assert.equal(calls.length, 1);
});

test('an active job prevents another dispatch', async () => {
  for (const status of ['queued', 'in_progress', 'waiting', 'requested']) {
    const responses = [{ state: 'active' }, { workflow_runs: [{ status }] }];
    const result = await tick(env, async () => Response.json(responses.shift()));
    assert.equal(result.status, 'busy');
    assert.equal(responses.length, 0);
  }
});

test('an idle active workflow receives only the fixed run input', async () => {
  const responses = [{ state: 'active' }, { workflow_runs: [{ status: 'completed' }] }];
  const calls = [];
  const result = await tick(env, async (url, options) => {
    calls.push({ url, options });
    return responses.length ? Response.json(responses.shift()) : new Response(null, { status: 204 });
  });
  assert.equal(result.status, 'dispatched');
  assert.equal(calls.length, 3);
  assert.equal(calls[2].options.method, 'POST');
  assert.deepEqual(JSON.parse(calls[2].options.body), { ref: 'main', inputs: { mode: 'run' } });
});

test('API failure stops without dispatch or credential output', async () => {
  const calls = [];
  await assert.rejects(tick(env, async (...args) => {
    calls.push(args);
    return new Response('private upstream body', { status: 401 });
  }), /^Error: GitHub HTTP 401$/);
  assert.equal(calls.length, 1);
});

test('unauthenticated HTTP requests cannot trigger GitHub', async () => {
  const response = await worker.fetch(new Request('https://example.test/tick', { method: 'POST' }), env);
  assert.equal(response.status, 404);
});

test('an unset trigger secret never authorizes a request', async () => {
  const response = await worker.fetch(new Request('https://example.test/tick', {
    method: 'POST', headers: { Authorization: 'Bearer undefined' },
  }), {});
  assert.equal(response.status, 404);
});
