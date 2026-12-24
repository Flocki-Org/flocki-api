import { test } from 'node:test';
import assert from 'node:assert/strict';
import worker, { relaySlack } from './index.mjs';

const env = { FLOCKI_GATEWAY_SECRET: 'synthetic-fixture-not-a-real-key' };
const hit = (host, path, init = {}, bindings = env) =>
  worker.fetch(new Request('https://' + host + '.flocki.cloud' + path, init), bindings);
const calls = [];
globalThis.fetch = async (url, init) => {
  calls.push({ url: String(url), init });
  return new Response('{"ok":true}', {
    headers: { 'Content-Type': 'application/json', 'Cache-Control': 'public, max-age=3600',
      'Set-Cookie': '__Host-flocki-session=example; Secure; HttpOnly; Path=/' },
  });
};

test('API prefix is stripped exactly once and client headers are overwritten', async () => {
  const result = await hit('citychurch', '/api/api/people?limit=2', {
    headers: { 'X-Flocki-Tenant': 'spoofed', 'X-Flocki-Gateway-Secret': 'wrong',
      'X-Gateway-Secret': 'also-wrong', Authorization: 'Bearer example' },
  });
  const { url, init } = calls.at(-1);
  assert.equal(url, 'https://flocki-api.onrender.com/api/people?limit=2');
  assert.equal(init.headers.get('x-flocki-tenant'), 'citychurch');
  assert.equal(init.headers.get('x-flocki-gateway-secret'), env.FLOCKI_GATEWAY_SECRET);
  assert.equal(init.headers.get('x-gateway-secret'), null);
  assert.equal(init.headers.get('authorization'), 'Bearer example');
  assert.equal(init.redirect, 'manual');
  assert.equal(result.headers.get('cache-control'), 'no-store');
  await hit('citychurch', '/api');
  assert.equal(calls.at(-1).url, 'https://flocki-api.onrender.com/');
});

test('forward methods and bodies without exposing the gateway credential to the browser', async () => {
  const r = await hit('citychurch', '/api/people', { method: 'POST', body: '{"name":"demo"}' });
  const { init } = calls.at(-1);
  assert.equal(init.method, 'POST');
  assert.equal(await new Response(init.body).text(), '{"name":"demo"}');
  assert.equal(r.headers.get('x-flocki-gateway-secret'), null);
  assert.doesNotMatch(await r.text(), /synthetic-fixture/);
});

test('first-party browser-auth and public website route reach API with secret', async () => {
  const r = await hit('citychurch', '/browser-auth/login', { method: 'POST', body: 'username=demo',
    headers: { Origin: 'https://citychurch.flocki.cloud', Cookie: 'example=value' } });
  assert.equal(calls.at(-1).url, 'https://flocki-api.onrender.com/browser-auth/login');
  assert.equal(calls.at(-1).init.headers.get('x-flocki-gateway-secret'), env.FLOCKI_GATEWAY_SECRET);
  assert.equal(calls.at(-1).init.headers.get('cookie'), 'example=value');
  assert.match(r.headers.get('set-cookie'), /__Host-flocki-session/);
  await hit('citychurch', '/website-api/website');
  assert.equal(calls.at(-1).url, 'https://flocki-api.onrender.com/website-api/website');
});

test('reject reserved hosts, private Slack transport, and missing binding', async () => {
  const before = calls.length;
  for (const host of ['admin', 'slack', 'www', 'api', 'mail', 'auth']) {
    assert.equal((await hit(host, '/api/people')).status, 404);
  }
  assert.equal((await hit('admin', '/login')).status, 404);
  assert.equal((await hit('slack', '/web')).status, 404);
  assert.equal((await hit('citychurch', '/api/integrations/slack/deliver', { method: 'POST' })).status, 404);
  assert.equal((await hit('citychurch', '/api/people', {}, {})).status, 503);
  assert.equal(calls.length, before);
});

test('web app and public runtime configuration never get the gateway secret', async () => {
  const r = await hit('citychurch', '/env-config.js');
  assert.match(await r.text(), /citychurch\.flocki\.cloud\/api/);
  assert.equal(r.headers.get('x-flocki-gateway-secret'), null);
  await hit('citychurch', '/login', { headers: { 'X-Flocki-Gateway-Secret': 'client-injected' } });
  assert.equal(calls.at(-1).url, 'https://flocki-admin.onrender.com/login');
  assert.equal(new Headers(calls.at(-1).init.headers).get('x-flocki-gateway-secret'), null);
});

test('absolute API redirects stay on the church host', async () => {
  const prior = globalThis.fetch;
  globalThis.fetch = async () => new Response(null, { status: 307,
    headers: { Location: 'https://flocki-api.onrender.com/people/?limit=2' } });
  try {
    const r = await hit('citychurch', '/api/people');
    assert.equal(r.headers.get('location'), 'https://citychurch.flocki.cloud/api/people/?limit=2');
  } finally { globalThis.fetch = prior; }
});


test('private Slack relay uses configured tenant and gateway binding, preserves HMAC', async () => {
  const bindings = { ...env, FLOCKI_SLACK_TENANT: 'citychurch' };
  const r = await relaySlack(new Request('https://flocki-gateway.internal/integrations/slack/deliver', {
    method: 'POST', body: '{"event":"synthetic"}',
    headers: { 'x-time': '1234567890', 'x-mac': 'synthetic-hmac',
      'X-Flocki-Tenant': 'spoofed', 'X-Flocki-Gateway-Secret': 'wrong' },
  }), bindings);
  assert.equal(r.status, 200);
  assert.equal(await r.text(), '');
  const { url, init } = calls.at(-1);
  assert.equal(url, 'https://flocki-api.onrender.com/integrations/slack/deliver');
  assert.equal(init.headers.get('x-flocki-tenant'), 'citychurch');
  assert.equal(init.headers.get('x-flocki-gateway-secret'), env.FLOCKI_GATEWAY_SECRET);
  assert.equal(init.headers.get('x-mac'), 'synthetic-hmac');
  assert.equal(init.redirect, 'manual');
  const before = calls.length;
  assert.equal((await relaySlack(new Request('https://flocki-gateway.internal/api/people', { method: 'POST' }), bindings)).status, 404);
  assert.equal((await relaySlack(new Request('https://flocki-gateway.internal/integrations/slack/deliver', { method: 'POST' }), { ...bindings, FLOCKI_SLACK_TENANT: 'slack' })).status, 503);
  assert.equal(calls.length, before);
});

test('all valid church hosts use the registry, including pending setup', async () => {
  for (const slug of ['midrandchapel', 'another-church']) {
    await hit(slug, '/api/tenant/bootstrap');
    assert.equal(calls.at(-1).url, 'https://flocki-api.onrender.com/tenant/bootstrap');
    assert.equal(calls.at(-1).init.headers.get('x-flocki-tenant'), slug);
  }
  await hit('midrandchapel', '/api/browser-auth/status');
  assert.equal(calls.at(-1).url, 'https://flocki-api.onrender.com/browser-auth/status');
  await hit('midrandchapel', '/api/website-api/website');
  assert.equal(calls.at(-1).url, 'https://flocki-api.onrender.com/website-api/website');
});
