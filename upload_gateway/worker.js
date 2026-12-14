/**
 * Ease Upload Gateway (Cloudflare Worker, free plan).
 *
 * Why: Render's free plan includes 5 GB of outgoing traffic a month. Every photo the app sent through the
 * Render server went on to Bunny Storage from Render and counted against it (large videos twice: once in
 * pieces, once when the pieces were joined). Cloudflare does not charge for traffic, so the app now sends
 * file bytes here and this Worker stores them in Bunny. The Render server only hands out signed tickets
 * (where a file may be stored and how large it may be) and checks the signed receipts this Worker returns.
 *
 * Settings (Cloudflare dashboard -> this Worker -> Settings -> Variables and Secrets):
 *   BUNNY_STORAGE_PASSWORD  secret: the storage zone password (the same one Render has)
 *   GATEWAY_SECRET          secret: the same long random text as UPLOAD_GATEWAY_SECRET on Render
 *   STORAGE_ZONE            optional, default "ease-creative-suite"
 *   STORAGE_BASE            optional, default "https://storage.bunnycdn.com" (local testing only)
 *
 * Endpoints:
 *   GET  /            health check: { ok, ready }
 *   PUT  /put         one whole file. Header X-Ease-Ticket. Answers { size, receipt }
 *   PUT  /part/{n}    piece n of a large file. Header X-Ease-Ticket. Answers { ok }
 *   POST /join        { ticket } joins the pieces into one file (called by the Render server only)
 */

const PATH_RE = /^ease-gallery\/[A-Za-z0-9_\-.\/]+$/;
const MAX_JOIN_PIECES = 48;   // free plan: 50 outgoing requests per call (the pieces + the final save)

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, PUT, POST, OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type, X-Ease-Ticket',
  'Access-Control-Max-Age': '86400'
};

function json(data, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json', ...CORS } });
}

class Refused extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

const enc = new TextEncoder();

function b64urlToBytes(text) {
  const b64 = text.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (text.length % 4)) % 4);
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function bytesToB64url(bytes) {
  let bin = '';
  for (const b of new Uint8Array(bytes)) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

async function hmacKey(env) {
  if (!env.GATEWAY_SECRET || env.GATEWAY_SECRET.length < 32) throw new Refused(503, 'The upload gateway is not set up yet.');
  return crypto.subtle.importKey('raw', enc.encode(env.GATEWAY_SECRET), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign', 'verify']);
}

async function sign(env, message) {
  return bytesToB64url(await crypto.subtle.sign('HMAC', await hmacKey(env), enc.encode(message)));
}

/** Checks the ticket the Render server signed and returns what it allows. */
async function readTicket(env, ticket, mode) {
  const [body, sig] = String(ticket || '').split('.');
  if (!body || !sig) throw new Refused(401, 'This upload has no valid ticket.');
  let good = false;
  try {
    good = await crypto.subtle.verify('HMAC', await hmacKey(env), b64urlToBytes(sig), enc.encode('ticket|' + body));
  } catch (e) {
    if (e instanceof Refused) throw e;
  }
  if (!good) throw new Refused(401, 'This upload has no valid ticket.');
  const t = JSON.parse(new TextDecoder().decode(b64urlToBytes(body)));
  if (t.m !== mode) throw new Refused(400, 'This ticket is for a different kind of upload.');
  if (!t.e || Date.now() / 1000 > t.e) throw new Refused(401, 'This upload ticket has expired. Please try again.');
  for (const p of [t.p, t.d]) {
    if (p !== undefined && (!PATH_RE.test(p) || p.includes('..') || p.includes('//'))) throw new Refused(400, 'Not an upload address.');
  }
  return t;
}

function storageUrl(env, path) {
  const base = (env.STORAGE_BASE || 'https://storage.bunnycdn.com').replace(/\/+$/, '');
  return `${base}/${env.STORAGE_ZONE || 'ease-creative-suite'}/${path}`;
}

function storageKey(env) {
  if (!env.BUNNY_STORAGE_PASSWORD) throw new Refused(503, 'The upload gateway is not set up yet.');
  return env.BUNNY_STORAGE_PASSWORD;
}

/** Streams the request body (exactly `size` bytes) on to Bunny. Bytes are never held in memory. */
async function storeStream(env, path, contentType, size, stream) {
  const { readable, writable } = new FixedLengthStream(size);
  const piping = stream.pipeTo(writable).catch(() => {});
  const res = await fetch(storageUrl(env, path), {
    method: 'PUT',
    headers: { AccessKey: storageKey(env), 'Content-Type': contentType || 'application/octet-stream' },
    body: readable
  });
  await piping;
  if (res.status === 401 || res.status === 403) throw new Refused(503, 'Cloud storage refused the file: the storage password on the upload gateway is wrong.');
  if (res.status !== 200 && res.status !== 201) throw new Refused(502, `The file could not be saved to cloud storage (code ${res.status}). Please try again.`);
}

function declaredSize(request) {
  const size = parseInt(request.headers.get('Content-Length') || '0', 10);
  if (!(size > 0) || !request.body) throw new Refused(411, 'The file could not be read. Please try again.');
  return size;
}

async function putFile(request, env) {
  const t = await readTicket(env, request.headers.get('X-Ease-Ticket'), 'put');
  const size = declaredSize(request);
  if (size > t.max) throw new Refused(413, `This file is larger than ${Math.floor(t.max / 1048576)} MB.`);
  await storeStream(env, t.p, t.t, size, request.body);
  const ticket = request.headers.get('X-Ease-Ticket');
  return json({ ok: true, size, receipt: await sign(env, `receipt|${ticket}|${size}`) });
}

const pieceName = (n) => String(n).padStart(5, '0');

async function putPart(request, env, n) {
  const t = await readTicket(env, request.headers.get('X-Ease-Ticket'), 'parts');
  if (!(n >= 0 && n < t.c)) throw new Refused(400, 'Unknown piece of the file.');
  const expected = Math.min(t.s, t.z - n * t.s);
  const size = declaredSize(request);
  if (size !== expected) throw new Refused(400, 'This piece of the file has the wrong size. Please try again.');
  await storeStream(env, `${t.d}/${pieceName(n)}`, 'application/octet-stream', size, request.body);
  return json({ ok: true });
}

/** Reads the pieces one after another from Bunny and saves them as one file, without holding them in memory. */
async function joinParts(request, env) {
  const { ticket } = await request.json();
  const t = await readTicket(env, ticket, 'join');
  if (!(t.c > 0 && t.c <= MAX_JOIN_PIECES)) throw new Refused(400, 'Too many pieces to join here.');
  const key = storageKey(env);
  const { readable, writable } = new FixedLengthStream(t.z);
  const saving = fetch(storageUrl(env, t.p), {
    method: 'PUT', headers: { AccessKey: key, 'Content-Type': t.t || 'application/octet-stream' }, body: readable
  });
  const feeding = (async () => {
    try {
      for (let n = 0; n < t.c; n++) {
        const part = await fetch(storageUrl(env, `${t.d}/${pieceName(n)}`), { headers: { AccessKey: key } });
        if (part.status !== 200) throw new Refused(502, `Piece ${n} could not be read (${part.status}).`);
        await part.body.pipeTo(writable, { preventClose: true });
      }
      await writable.close();
    } catch (e) {
      try { await writable.abort(e); } catch (_) { /* already closed */ }
      throw e;
    }
  })();
  const [res] = await Promise.all([saving, feeding]);
  if (res.status !== 200 && res.status !== 201) throw new Refused(502, `Cloud storage answered ${res.status} while joining the file.`);
  return json({ ok: true, size: t.z });
}

export default {
  async fetch(request, env) {
    if (request.method === 'OPTIONS') return new Response(null, { status: 204, headers: CORS });
    const url = new URL(request.url);
    try {
      if (request.method === 'GET' && (url.pathname === '/' || url.pathname === '/health')) {
        return json({ ok: true, service: 'ease-upload-gateway',
          ready: Boolean(env.BUNNY_STORAGE_PASSWORD && env.GATEWAY_SECRET && env.GATEWAY_SECRET.length >= 32) });
      }
      if (request.method === 'PUT' && url.pathname === '/put') return await putFile(request, env);
      const part = url.pathname.match(/^\/part\/(\d{1,5})$/);
      if (request.method === 'PUT' && part) return await putPart(request, env, parseInt(part[1], 10));
      if (request.method === 'POST' && url.pathname === '/join') return await joinParts(request, env);
      return json({ detail: 'Not found.' }, 404);
    } catch (e) {
      if (e instanceof Refused) return json({ detail: e.message }, e.status);
      return json({ detail: 'The upload gateway had a problem. Please try again.' }, 500);
    }
  }
};
