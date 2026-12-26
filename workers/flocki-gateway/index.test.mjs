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

test('apex operator endpoint uses the fixed API, strips tenant and cookies, and disallows other API paths', async () => {
  const apex = (path, init) => worker.fetch(new Request('https://flocki.cloud' + path, init), env);
  const operator = 'Bearer synthetic-operator-' + 'x'.repeat(40);
  const init = () => ({ method: 'POST', body: '{"slug":"test","admin_email":"admin@example.org"}',
    headers: { Authorization: operator, 'Content-Type': 'application/json',
      Origin: 'https://flocki.cloud', Cookie: 'irrelevant=1',
      'X-Flocki-Tenant': 'citychurch', 'X-Flocki-Gateway-Secret': 'fake' } });
  const response = await apex('/api/platform/provisioning/tokens', init());
  const call = calls.at(-1);
  assert.equal(call.url, 'https://flocki-api.onrender.com/platform/provisioning/tokens');
  const h = new Headers(call.init.headers);
  assert.equal(h.get('authorization'), operator);
  assert.equal(h.get('x-flocki-gateway-secret'), env.FLOCKI_GATEWAY_SECRET);
  assert.equal(h.get('x-flocki-tenant'), null);
  assert.equal(h.get('cookie'), null);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.equal(response.headers.get('set-cookie'), null);
  const before = calls.length;
  assert.equal((await apex('/api/people', init())).status, 404);
  assert.equal((await apex('/api/platform/provisioning/tokens?x=1', init())).status, 404);
  assert.equal((await apex('/api/platform/provisioning/tokens', { ...init(), headers: { ...init().headers, Origin: 'https://other.example' } })).status, 403);
  assert.equal((await hit('citychurch', '/api/platform/provisioning/tokens', init())).status, 404);
  assert.equal(calls.length, before);
});

test('apex renders the trusted Flocki web app and platform page is not framed or cached', async () => {
  const r = await worker.fetch(new Request('https://flocki.cloud/platform/tenants'), env);
  assert.equal(calls.at(-1).url, 'https://flocki-admin.onrender.com/platform/tenants');
  assert.equal(r.headers.get('cache-control'), 'no-store');
  assert.match(r.headers.get('content-security-policy'), /frame-ancestors 'none'/);
  await worker.fetch(new Request('https://flocki.cloud/'), env);
  assert.equal(calls.at(-1).url, 'https://flocki-admin.onrender.com/');
  assert.equal(new Headers(calls.at(-1).init.headers).get('x-flocki-tenant'), null);
});

test('demo inspect and hard reset are exact apex-only operator routes', async () => {
  const operator = 'Bearer synthetic-operator-' + 'x'.repeat(40);
  const opts = () => ({ method:'POST', body:'{"slug":"example"}', headers: {
    Authorization: operator, 'Content-Type':'application/json', Origin:'https://flocki.cloud',
    'X-Flocki-Tenant':'citychurch', Cookie:'irrelevant=1' } });
  for (const path of ['/demo/inspect', '/demo/rotate']) {
    const response = await worker.fetch(new Request('https://flocki.cloud/api/platform'+path,opts()),env);
    const call = calls.at(-1);
    assert.equal(call.url, 'https://flocki-api.onrender.com/platform'+path);
    assert.equal(new Headers(call.init.headers).get('x-flocki-tenant'),null);
    assert.equal(new Headers(call.init.headers).get('cookie'),null);
    assert.equal(response.headers.get('cache-control'),'no-store');
    assert.equal((await hit('citychurch','/api/platform'+path,opts())).status,404);
  }
  assert.equal((await worker.fetch(new Request('https://flocki.cloud/api/platform/demo/unknown',opts()),env)).status,404);
});

test('Telegram webhook is tenant-specific and preserves only authenticated forwarding headers', async () => {
  const path = '/api/webhooks/telegram/12345678-1234-1234-1234-123456789abc';
  const opts = () => ({ method: 'POST', body: '{"update_id":42}', headers: {
    'Content-Type': 'application/json', 'X-Flocki-Tenant': 'spoofed',
    'X-Flocki-Gateway-Secret': 'wrong', 'X-Telegram-Bot-Api-Secret-Token': 'fixture',
    'Cookie': 'private=1', 'Authorization': 'Bearer client-token',
  }});
  for (const tenant of ['citychurch', 'midrandchapel']) {
    const result = await hit(tenant, path, opts());
    const { url, init } = calls.at(-1), headers = new Headers(init.headers);
    assert.equal(url, 'https://flocki-api.onrender.com' + path.slice(4));
    assert.equal(headers.get('x-flocki-tenant'), tenant);
    assert.equal(headers.get('x-flocki-gateway-secret'), env.FLOCKI_GATEWAY_SECRET);
    assert.equal(headers.get('x-telegram-bot-api-secret-token'), 'fixture');
    assert.equal(headers.get('cookie'), null);
    assert.equal(headers.get('authorization'), null);
    assert.equal(init.redirect, 'manual');
    assert.equal(await new Response(init.body).text(), '{"update_id":42}');
    assert.equal(result.headers.get('set-cookie'), null);
    assert.equal(result.headers.get('cache-control'), 'no-store');
  }
  const before = calls.length;
  assert.equal((await hit('citychurch', path + '?foo=bar', opts())).status, 404);
  assert.equal((await hit('citychurch', path + '/', opts())).status, 404);
  assert.equal((await hit('citychurch', path)).status, 404);
  assert.equal((await hit('citychurch', path, opts(), {})).status, 503);
  assert.equal((await hit('admin', path, opts())).status, 404);
  assert.equal((await worker.fetch(new Request('https://flocki.cloud' + path, opts()), env)).status, 404);
  assert.equal((await hit('citychurch', path, {method:'POST',body:'x'.repeat(262145)})).status, 413);
  assert.equal(calls.length, before);
});

test('Trello webhook accepts HEAD and POST and preserves only the signature header', async () => {
  const path = '/api/webhooks/trello/12345678-1234-1234-1234-123456789abc';
  const head = await hit('citychurch', path, { method: 'HEAD', headers: {
    'X-Flocki-Tenant': 'spoofed', 'X-Flocki-Gateway-Secret': 'wrong', Cookie: 'private=1',
  }});
  assert.equal(calls.at(-1).url, 'https://flocki-api.onrender.com' + path.slice(4));
  assert.equal(calls.at(-1).init.method, 'HEAD');
  assert.equal(new Headers(calls.at(-1).init.headers).get('x-flocki-tenant'), 'citychurch');
  assert.equal(head.status, 200);
  const post = await hit('citychurch', path, { method: 'POST', body: '{"action":{"id":"a1"}}', headers: {
    'Content-Type': 'application/json', 'X-Trello-Webhook': 'signed',
    'X-Flocki-Tenant': 'spoofed', Cookie: 'private=1', Authorization: 'Bearer client-token',
  }});
  const headers = new Headers(calls.at(-1).init.headers);
  assert.equal(calls.at(-1).init.method, 'POST');
  assert.equal(headers.get('x-trello-webhook'), 'signed');
  assert.equal(headers.get('cookie'), null);
  assert.equal(headers.get('authorization'), null);
  assert.equal(await new Response(calls.at(-1).init.body).text(), '{"action":{"id":"a1"}}');
  assert.equal(post.headers.get('set-cookie'), null);
  const before = calls.length;
  assert.equal((await hit('citychurch', path, { method: 'GET' })).status, 404);
  assert.equal((await hit('citychurch', path + '?foo=bar', { method: 'POST', body: '{}' })).status, 404);
  assert.equal((await hit('citychurch', path, { method: 'POST', body: 'x'.repeat(262145) })).status, 413);
  assert.equal(calls.length, before);
});

test('Telegram refuses upstream redirects rather than forwarding the webhook secret', async () => {
  const prior = globalThis.fetch;
  const path = '/api/webhooks/telegram/12345678-1234-1234-1234-123456789abc';
  globalThis.fetch = async () => new Response(null, {status: 307, headers: {Location: 'https://elsewhere.example'}});
  try {
    const result = await hit('citychurch', path, {method:'POST',body:'{}'});
    assert.equal(result.status, 502);
    assert.equal(result.headers.get('location'), null);
  } finally { globalThis.fetch = prior; }
});
