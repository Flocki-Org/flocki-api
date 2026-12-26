const WEB_ORIGIN = "https://flocki-admin.onrender.com";
const API_ORIGIN = "https://flocki-api.onrender.com";
// The authenticated API registry is authoritative for tenant existence and status.
const RESERVED_TENANTS = new Set(["www", "admin", "slack", "api", "auth", "mail", "assets", "app", "static", "cdn", "status", "health", "healthz"]);
const validTenant = slug => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(slug || "") && !RESERVED_TENANTS.has(slug);
const TENANT_HOST = /^([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.flocki\.cloud$/;
const API_PATH = /^\/api(?:\/|$)/;
const AUTH_PATH = /^\/browser-auth(?:\/|$)/;
const PUBLIC_API_PATH = /^\/website-api(?:\/|$)/;
const PLATFORM_PATHS = new Set(["/api/platform/provisioning/tokens", "/api/platform/demo/inspect", "/api/platform/demo/rotate"]);
const TELEGRAM_WEBHOOK = /^\/api\/webhooks\/telegram\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const TRELLO_WEBHOOK = /^\/api\/webhooks\/trello\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const PRIVATE_SLACK_PATH = /^\/(?:flocki-slack\/v1(?:\/|$)|integrations\/slack\/deliver(?:\/|$))/i;
const notEnabled = () => new Response("Not enabled on this test route", { status: 404 });
const noStore = { "Cache-Control": "no-store" };

function apiLocation(location, origin, tenantOrigin, prefix) {
  try {
    const redirect = new URL(location, origin);
    if (redirect.origin !== API_ORIGIN) return location;
    // FastAPI slash normalization may return an absolute origin URL.
    const target = new URL(tenantOrigin);
    target.pathname = prefix + redirect.pathname;
    target.search = redirect.search;
    target.hash = redirect.hash;
    return target.href;
  } catch {
    return location;
  }
}

export default {
  async fetch(request, env) {
    const incoming = new URL(request.url);
    // The apex hosts the platform's own UI, never a church tenant. Only
    // this exact operator API endpoint can reach the API from the apex.
    if (incoming.hostname === "flocki.cloud") {
      return apexRequest(request, incoming, env);
    }
    const tenant = incoming.hostname.match(TENANT_HOST)?.[1];
    if (!validTenant(tenant)) {
      return new Response("Unknown hostname", { status: 404 });
    }

    if (TELEGRAM_WEBHOOK.test(incoming.pathname)) {
      return telegramWebhook(request, incoming, env, tenant);
    }

    if (TRELLO_WEBHOOK.test(incoming.pathname)) {
      return trelloWebhook(request, incoming, env, tenant);
    }

    if (incoming.pathname === "/env-config.js" &&
        ["GET", "HEAD"].includes(request.method)) {
      // The existing frontend constructs its base URL from this runtime config.
      const config = { APP_API_PROTOCOL: "https", APP_API_URL: incoming.hostname + "/api", APP_API_PORT: "" };
      return new Response(request.method === "HEAD" ? null : "window._env_ = " + JSON.stringify(config) + ";\n", {
        headers: { ...noStore, "Content-Type": "application/javascript; charset=utf-8", "X-Content-Type-Options": "nosniff" }
      });
    }

    const prefixed = API_PATH.test(incoming.pathname);
    const isApi = prefixed || AUTH_PATH.test(incoming.pathname) || PUBLIC_API_PATH.test(incoming.pathname);
    if (isApi) {
      if (!env.FLOCKI_GATEWAY_SECRET) {
        return new Response("Gateway unavailable", { status: 503, headers: noStore });
      }
      const origin = new URL(API_ORIGIN);
      origin.pathname = prefixed ? incoming.pathname.slice(4) || "/" : incoming.pathname;
      origin.search = incoming.search;
      let decodedPath;
      try { decodedPath = decodeURIComponent(origin.pathname); } catch { return new Response("Invalid path", { status: 400 }); }
      if (PRIVATE_SLACK_PATH.test(decodedPath) || /^\/(?:platform|webhooks\/telegram|webhooks\/trello)(?:\/|$)/i.test(decodedPath)) return notEnabled();
      const headers = new Headers(request.headers);
      headers.delete("host");
      headers.delete("forwarded");
      headers.delete("x-forwarded-host");
      headers.delete("x-forwarded-proto");
      headers.delete("X-Flocki-Tenant");
      headers.delete("X-Flocki-Gateway-Secret");
      headers.delete("X-Gateway-Secret");
      headers.set("X-Flocki-Tenant", tenant);
      headers.set("X-Flocki-Gateway-Secret", env.FLOCKI_GATEWAY_SECRET);
      const response = await fetch(origin, {
        method: request.method,
        headers,
        body: ["GET", "HEAD"].includes(request.method) ? undefined : request.body,
        redirect: "manual",
        cf: { cacheEverything: false, cacheTtl: 0 },
      });
      const resultHeaders = new Headers(response.headers);
      resultHeaders.set("Cache-Control", "no-store");
      const location = resultHeaders.get("Location");
      if (location) resultHeaders.set("Location", apiLocation(location, origin, incoming.origin, prefixed ? "/api" : ""));
      return new Response(response.body, { status: response.status, statusText: response.statusText, headers: resultHeaders });
    }

    // Preserve the existing frontend gateway for every subdomain.
    if (!["GET", "HEAD"].includes(request.method) ||
        /^\/(api|browser-auth)(\/|$)/i.test(incoming.pathname)) return notEnabled();
    const origin = new URL(WEB_ORIGIN);
    origin.pathname = incoming.pathname;
    origin.search = incoming.search;
    return fetch(origin, {
      method: request.method,
      headers: { "X-Flocki-Tenant": tenant },
      redirect: "manual",
    });
  },
};

async function trelloWebhook(request, incoming, env, tenant) {
  const noCache = { ...noStore, "X-Content-Type-Options": "nosniff" };
  if (!["HEAD", "POST"].includes(request.method) || incoming.search) return notEnabled();
  if (!env.FLOCKI_GATEWAY_SECRET) {
    return new Response("Gateway unavailable", { status: 503, headers: noCache });
  }
  const headers = {
    "X-Flocki-Gateway-Secret": env.FLOCKI_GATEWAY_SECRET,
    "X-Flocki-Tenant": tenant,
  };
  let body;
  if (request.method === "POST") {
    const reader = request.body?.getReader();
    if (!reader) return new Response("Expected JSON", { status: 400, headers: noCache });
    const chunks = [];
    let size = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > 262144) {
        await reader.cancel();
        return new Response("Payload too large", { status: 413, headers: noCache });
      }
      chunks.push(value);
    }
    body = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.byteLength; }
    headers["Content-Type"] = request.headers.get("Content-Type") || "application/json";
    const signature = request.headers.get("X-Trello-Webhook");
    if (signature) headers["X-Trello-Webhook"] = signature;
  }
  const response = await fetch(API_ORIGIN + incoming.pathname.slice(4), {
    method: request.method, headers, body, redirect: "manual", cf: { cacheEverything: false, cacheTtl: 0 },
  });
  if (response.status >= 300 && response.status < 400) {
    if (response.body) await response.body.cancel();
    return new Response("Gateway unavailable", { status: 502, headers: noCache });
  }
  return new Response(request.method === "HEAD" ? null : response.body, { status: response.status, headers: {
    ...noCache, "Content-Type": response.headers.get("Content-Type") || "application/json",
  } });
}

async function telegramWebhook(request, incoming, env, tenant) {
  const noCache = { ...noStore, "X-Content-Type-Options": "nosniff" };
  if (request.method !== "POST" || incoming.search) return notEnabled();
  if (!env.FLOCKI_GATEWAY_SECRET) {
    return new Response("Gateway unavailable", { status: 503, headers: noCache });
  }
  const reader = request.body?.getReader();
  if (!reader) return new Response("Expected JSON", { status: 400, headers: noCache });
  const chunks = [];
  let size = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > 262144) {
      await reader.cancel();
      return new Response("Payload too large", { status: 413, headers: noCache });
    }
    chunks.push(value);
  }
  const body = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.byteLength; }
  const headers = { "Content-Type": request.headers.get("Content-Type") || "application/json",
    "X-Flocki-Gateway-Secret": env.FLOCKI_GATEWAY_SECRET, "X-Flocki-Tenant": tenant };
  const secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
  if (secret) headers["X-Telegram-Bot-Api-Secret-Token"] = secret;
  const response = await fetch(API_ORIGIN + incoming.pathname.slice(4), {
    method: "POST", headers, body, redirect: "manual", cf: { cacheEverything: false, cacheTtl: 0 },
  });
  if (response.status >= 300 && response.status < 400) {
    if (response.body) await response.body.cancel();
    return new Response("Gateway unavailable", { status: 502, headers: noCache });
  }
  return new Response(response.body, { status: response.status, headers: {
    ...noCache, "Content-Type": response.headers.get("Content-Type") || "application/json",
  } });
}

async function apexRequest(request, incoming, env) {
  const noCache = { ...noStore, "X-Content-Type-Options": "nosniff" };
  if (PLATFORM_PATHS.has(incoming.pathname)) {
    if (request.method !== "POST" || incoming.search) return notEnabled();
    if (request.headers.has("Origin") && request.headers.get("Origin") !== incoming.origin) {
      return new Response("Forbidden", { status: 403, headers: noCache });
    }
    const authorization = request.headers.get("Authorization") || "";
    if (!/^Bearer [^,\s]{32,512}$/i.test(authorization)) {
      return new Response("Forbidden", { status: 403, headers: noCache });
    }
    if (!env.FLOCKI_GATEWAY_SECRET) {
      return new Response("Gateway unavailable", { status: 503, headers: noCache });
    }
    if (!(request.headers.get("Content-Type") || "").toLowerCase().startsWith("application/json")) {
      return new Response("Expected JSON", { status: 415, headers: noCache });
    }
    // Bounded body; do not forward cookies, user-supplied tenant or gateway headers.
    const reader = request.body?.getReader();
    if (!reader) return new Response("Expected JSON", { status: 400, headers: noCache });
    const chunks = [];
    let size = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > 4096) {
        await reader.cancel();
        return new Response("Payload too large", { status: 413, headers: noCache });
      }
      chunks.push(value);
    }
    const body = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.byteLength; }
    const response = await fetch(API_ORIGIN + incoming.pathname.slice(4), {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: authorization,
        "X-Flocki-Gateway-Secret": env.FLOCKI_GATEWAY_SECRET },
      body, redirect: "manual", cf: { cacheEverything: false, cacheTtl: 0 },
    });
    // Never follow/forward upstream redirects, cookies or other credential headers.
    if (response.status >= 300 && response.status < 400) {
      if (response.body) await response.body.cancel();
      return new Response("Gateway unavailable", { status: 502, headers: noCache });
    }
    return new Response(response.body, { status: response.status, headers: {
      ...noCache, "Content-Type": response.headers.get("Content-Type") || "application/json",
    } });
  }
  if (!["GET", "HEAD"].includes(request.method) ||
      /^\/(api|browser-auth|website-api|internal)(?:\/|$)/i.test(incoming.pathname)) return notEnabled();
  const origin = new URL(WEB_ORIGIN);
  origin.pathname = incoming.pathname;
  origin.search = incoming.search;
  const response = await fetch(origin, { method: request.method, redirect: "manual" });
  if (incoming.pathname === "/platform/tenants" || incoming.pathname === "/platform/tenants/") {
    const headers = new Headers(response.headers);
    headers.set("Cache-Control", "no-store");
    headers.set("Referrer-Policy", "no-referrer");
    headers.set("X-Frame-Options", "DENY");
    headers.set("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'");
    return new Response(response.body, { status: response.status, headers });
  }
  return response;
}

// Only the named Worker service binding can invoke this function. Slack's public
// webhook remains on its separate Worker, and the API still validates its HMAC.
export async function relaySlack(request, env) {
  const url = new URL(request.url);
  if (request.method !== "POST" || url.hostname !== "flocki-gateway.internal" ||
      url.pathname !== "/integrations/slack/deliver" || url.search) return notEnabled();
  const tenant = env.FLOCKI_SLACK_TENANT;
  if (!env.FLOCKI_GATEWAY_SECRET || !validTenant(tenant)) {
    return new Response("Gateway unavailable", { status: 503, headers: noStore });
  }
  const headers = new Headers({
    "content-type": "application/json",
    "x-time": request.headers.get("x-time") || "",
    "x-mac": request.headers.get("x-mac") || "",
    "X-Flocki-Tenant": tenant,
    "X-Flocki-Gateway-Secret": env.FLOCKI_GATEWAY_SECRET,
  });
  const response = await fetch(API_ORIGIN + "/integrations/slack/deliver", {
    method: "POST", body: request.body, headers, redirect: "manual",
    cf: { cacheEverything: false, cacheTtl: 0 },
  });
  // Only the status and retry delay are needed by the consumer. Never return
  // upstream data or headers containing credentials to the caller.
  if (response.body) await response.body.cancel();
  const result = new Headers(noStore);
  const retryAfter = response.headers.get("Retry-After");
  if (retryAfter) result.set("Retry-After", retryAfter);
  return new Response(null, { status: response.status, headers: result });
}
