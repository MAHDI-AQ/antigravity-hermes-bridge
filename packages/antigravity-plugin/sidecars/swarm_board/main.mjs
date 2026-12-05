/**
 * @fileoverview Hermes Swarm read-only observer sidecar backend (1:1 session-bound).
 * Pure read-only Antigravity `SidecarApp` proxy (`allows_user_interactions: false`):
 * serves bundled `./ui/`, `/api/swarm`, `/api/swarm/raw`, `/api/frame`, and `/api/member/history`.
 */

import { existsSync, readFileSync, realpathSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, extname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url)), BUNDLED_UI_DIR = join(__dirname, 'ui');
const DEFAULT_BOARD_URL = 'http://127.0.0.1:9910', BOARD_FETCH_TIMEOUT_MS = 10000;
const MAX_FRAME_BYTES = 8 * 1024 * 1024, MAX_SWARM_JSON_BYTES = 16 * 1024 * 1024;
const MAX_CONV_CACHE = 100, CONV_TTL_MS = 6 * 60 * 60 * 1000;
const TOKEN_TTL_MS = 3_000, REGISTRY_TTL_MS = 2_000, PID_TTL_MS = 5_000, WARN_TTL_MS = 60_000;
const HOST_RE = /^[a-z0-9-]+(?:\.[a-z0-9-]+)+$/i, DEFAULT_URL_HOSTS = ['docs.google.com'];
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1']);
const ALLOWED_FRAME_EXTS = new Set(['.png', '.jpg', '.jpeg', '.webp', '.gif']);
const ALLOWED_FRAME_MIMES = new Set(['image/png', 'image/jpeg', 'image/webp', 'image/gif']);
const ALLOWED_RAW_KINDS = new Set(['board', 'meta', 'members', 'view', 'archive']);
const STATIC_ASSETS = {
  '/styles.css': ['styles.css', 'text/css; charset=utf-8'], '/hive.css': ['hive.css', 'text/css; charset=utf-8'],
  '/app.js': ['app.js', 'application/javascript; charset=utf-8'], '/hive.js': ['hive.js', 'application/javascript; charset=utf-8'],
};
const convState = new Map(), inFlight = new Map(), tokenCache = new Map(), registryCache = new Map(), pidCache = new Map(), warnAt = new Map();
const escHtml = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const jsonResponder = (RC) => (obj, status = 200) => (typeof RC === 'function' ? new RC(JSON.stringify(obj), { status, contentType: 'application/json; charset=utf-8' }) : obj);
const hasFlag = (raw) => ['true', '1', 'false', '0'].includes(String(raw ?? '').trim().toLowerCase());
const parseFlag = (raw, fb = true) => { const t = String(raw ?? '').trim().toLowerCase(); return !t || t.startsWith('${flag:') ? fb : (['false', '0', 'off', 'no'].includes(t) ? false : (['true', '1', 'on', 'yes'].includes(t) ? true : fb)); };
const warnThrottled = (key, msg) => { const now = Date.now(); if (now - (warnAt.get(key) || 0) < WARN_TTL_MS) return; warnAt.set(key, now); if (warnAt.size > 500) warnAt.delete(warnAt.keys().next().value); console.warn(msg); };
const getConv = (conv) => { const e = convState.get(conv); return !e ? null : (Date.now() - e.ts > CONV_TTL_MS ? (convState.delete(conv), null) : e); };
const setConv = (conv, patch) => {
  if (!conv) return;
  const now = Date.now(), prev = getConv(conv) || {};
  convState.delete(conv); convState.set(conv, { ...prev, ...patch, ts: now });
  for (const [k, e] of convState.entries()) if (now - e.ts > CONV_TTL_MS || convState.size > MAX_CONV_CACHE) convState.delete(k); else break;
};

async function readBytesWithCap(res, maxBytes) {
  const cl = Number(res.headers?.get?.('content-length') ?? NaN);
  if (Number.isFinite(cl) && cl > maxBytes) { try { await res.body?.cancel?.(); } catch {} throw Object.assign(new Error(`Content-Length ${cl} exceeds ${maxBytes}`), { code: 'PAYLOAD_TOO_LARGE' }); }
  if (res.body && typeof res.body[Symbol.asyncIterator] === 'function') {
    const chunks = [];
    let total = 0;
    for await (const value of res.body) {
      const buf = Buffer.isBuffer(value) ? value : Buffer.from(value);
      if ((total += buf.length) > maxBytes) throw Object.assign(new Error(`Stream exceeded ${maxBytes} bytes`), { code: 'PAYLOAD_TOO_LARGE' });
      chunks.push(buf);
    }
    return Buffer.concat(chunks, total);
  }
  if (typeof res.arrayBuffer !== 'function') return null;
  const buf = Buffer.from(await res.arrayBuffer());
  if (buf.length > maxBytes) throw Object.assign(new Error(`Buffer exceeded ${maxBytes} bytes`), { code: 'PAYLOAD_TOO_LARGE' });
  return buf;
}

export async function loadSidecarSdk() {
  try { return await import('sidecar_sdk'); } catch {
    for (const c of [process.env.HERMES_SWARM_SIDECAR_SDK_PATH, resolve(__dirname, '../../../../../antigravity/lib/node_modules/sidecar_sdk/index.mjs'), join(homedir(), '.gemini', 'antigravity', 'lib', 'node_modules', 'sidecar_sdk', 'index.mjs')].filter(Boolean)) {
      if (existsSync(c)) return await import(pathToFileURL(c).href);
    }
    throw new Error('Unable to locate sidecar_sdk/index.mjs');
  }
}

export const isEntrypointModule = (metaUrl = import.meta.url, argv1 = process.argv[1]) =>
  Boolean(argv1) && (metaUrl === pathToFileURL(resolve(argv1)).href || (process.platform === 'win32' && metaUrl.toLowerCase() === pathToFileURL(resolve(argv1)).href.toLowerCase()));
export function isPidAlive(pid) {
  const num = typeof pid === 'number' ? pid : Number(String(pid ?? '').trim());
  if (!Number.isInteger(num) || num <= 0) return false;
  try { process.kill(num, 0); return true; } catch (err) { return err?.code === 'EPERM'; }
}
/** Strict loopback HTTP URL check (`127.0.0.1`, `localhost`, or `::1`, no credentials). */
export function isLoopbackHttpUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl.trim()) return false;
  try { const u = new URL(rawUrl.trim()); return u.protocol === 'http:' && !u.username && !u.password && LOOPBACK_HOSTS.has(u.hostname.toLowerCase().replace(/^\[|\]$/g, '')); } catch { return false; }
}
export function normalizeWorkspacePath(rawPath) {
  if (!rawPath || typeof rawPath !== 'string') return '';
  let text = rawPath.trim();
  if (!text) return '';
  if (text.startsWith('file://')) { try { text = fileURLToPath(text); } catch { text = text.replace(/^file:\/+/, ''); } }
  const wsl = /^[/\\]mnt[/\\]([a-zA-Z])([/\\].*)?$/.exec(text);
  if (wsl) text = `${wsl[1].toUpperCase()}:${wsl[2] || '/'}`;
  text = text.replace(/\\/g, '/').replace(/\/+$/, '').replace(/^\/([a-zA-Z]:(?:\/|$))/, '$1');
  return (/^[a-zA-Z]:/.test(text) || process.platform === 'win32') ? text.toLowerCase() : text;
}
export function isPathWithinRoot(candidatePath, rootDir) {
  if (!candidatePath || !rootDir) return false;
  try { const r = normalizeWorkspacePath(realpathSync(rootDir)), c = normalizeWorkspacePath(realpathSync(candidatePath)); return c === r || c.startsWith(r.endsWith('/') ? r : `${r}/`); } catch { return false; }
}
export function validateFramePath(rawPath) {
  if (typeof rawPath !== 'string') return '';
  const s = rawPath.trim();
  if (!s || s.length > 4096 || /[\0%]/.test(s) || s.startsWith('\\\\') || s.startsWith('//') || s.split(/[\\/]/).includes('..')) return '';
  return ALLOWED_FRAME_EXTS.has(extname(s).toLowerCase()) ? s : '';
}
export function loadUrlHosts(filePath = join(__dirname, 'url_hosts.json')) {
  const out = [...DEFAULT_URL_HOSTS];
  try {
    const parsed = filePath && existsSync(filePath) ? JSON.parse(readFileSync(filePath, 'utf-8')) : [];
    if (Array.isArray(parsed)) for (const x of parsed) { const h = typeof x === 'string' ? x.trim().toLowerCase() : ''; if (h && HOST_RE.test(h) && !out.includes(h)) out.push(h); }
  } catch {}
  return out;
}

function readTokenFile(fp, { useCache = false, forceRefresh = false } = {}) {
  const p = String(fp || '').trim();
  if (!p) return '';
  const full = resolve(p), now = Date.now();
  try {
    const c = useCache ? tokenCache.get(full) : null;
    if (c?.token && !forceRefresh && now - c.checkedAt < TOKEN_TTL_MS) return c.token;
    const st = statSync(full), mtimeMs = Number(st.mtimeMs) || 0, size = Number(st.size) || 0;
    if (c && !forceRefresh && c.mtimeMs === mtimeMs && c.size === size && c.token) { c.checkedAt = now; return c.token; }
    const token = readFileSync(full, 'utf-8').trim();
    if (token && useCache) tokenCache.set(full, { mtimeMs, size, token, checkedAt: now });
    return token;
  } catch { tokenCache.delete(full); return ''; }
}
export function resolveHttpToken(env = process.env, stateDir = '', explicitTokenFile = '') {
  const envTok = String(env?.HERMES_A2A_HTTP_TOKEN || '').trim();
  if (envTok) return envTok;
  for (const fp of [env?.HERMES_A2A_TOKEN_FILE, explicitTokenFile, stateDir ? join(stateDir, 'internal_token') : '']) {
    const tok = readTokenFile(fp);
    if (tok) return tok;
  }
  return '';
}
export function resolveDynamicHttpToken(config, { forceRefresh = false } = {}) {
  const envTok = String(config?.envHttpToken || '').trim();
  if (envTok) return envTok;
  if (config?.hasEnvHttpToken === true && config?.httpToken) return config.httpToken;
  for (const fp of [config?.tokenFile, config?.stateDir && join(config.stateDir, 'internal_token')]) {
    const tok = readTokenFile(fp, { useCache: true, forceRefresh });
    if (tok) return tok;
  }
  return String(config?.httpToken || '').trim();
}

export function createSidecarConfig(env = process.env, options = {}) {
  const rawBridge = String(env.HERMES_A2A_BRIDGE_DIR || '').trim(), bridgeDir = rawBridge ? resolve(rawBridge) : '';
  if (rawBridge && !existsSync(bridgeDir)) throw new Error(`Configured HERMES_A2A_BRIDGE_DIR does not exist: ${bridgeDir}`);
  const uiDir = options.uiDir ? resolve(options.uiDir) : (existsSync(BUNDLED_UI_DIR) ? BUNDLED_UI_DIR : (bridgeDir ? (existsSync(join(bridgeDir, 'ui')) ? join(bridgeDir, 'ui') : join(bridgeDir, 'board_ui')) : BUNDLED_UI_DIR));
  const rawState = String(env.HERMES_A2A_STATE_DIR || env.HERMES_SWARM_STATE_DIR || '').trim();
  const xdg = String(env.XDG_DATA_HOME || '').trim() ? resolve(String(env.XDG_DATA_HOME).trim()) : join(homedir(), '.local', 'share');
  const xdgPrimary = join(xdg, 'hermes-swarm', 'mcp-server', 'state'), xdgAlt = join(xdg, 'hermes-swarm', 'state');
  const stateDir = rawState ? resolve(rawState) : (bridgeDir ? join(bridgeDir, 'state') : (existsSync(xdgPrimary) || !existsSync(xdgAlt) ? xdgPrimary : xdgAlt));
  const registryPath = join(stateDir, 'registry.json'), tokenFile = String(env.HERMES_A2A_TOKEN_FILE || '').trim() || join(stateDir, 'internal_token');
  registryCache.delete(registryPath); tokenCache.delete(resolve(tokenFile)); tokenCache.delete(join(stateDir, 'internal_token'));
  const fallbackBoardUrl = (String(env.HERMES_A2A_BOARD_URL || '').trim() || DEFAULT_BOARD_URL).replace(/\/+$/, '');
  if (!isLoopbackHttpUrl(fallbackBoardUrl)) throw new Error(`Non-loopback HERMES_A2A_BOARD_URL rejected: ${fallbackBoardUrl}`);
  const envHttpToken = String(env?.HERMES_A2A_HTTP_TOKEN || '').trim();
  return {
    platform: options.platform || process.platform, bridgeDir, uiDir, stateDir, registryPath, tokenFile, fallbackBoardUrl,
    envHttpToken, hasEnvHttpToken: Boolean(envHttpToken), httpToken: resolveHttpToken(env, stateDir, tokenFile),
    urlHosts: Array.isArray(options.urlHosts) ? options.urlHosts.map((h) => String(h || '').trim().toLowerCase()).filter((h) => HOST_RE.test(h)) : loadUrlHosts(join(__dirname, 'url_hosts.json')),
    flags: { builtinOverview: parseFlag(env.SWARM_OVERVIEW), graphTab: parseFlag(env.SWARM_GRAPH_TAB), rawTab: parseFlag(env.SWARM_RAW_TAB) },
    explicitFlags: { builtinOverview: hasFlag(env.SWARM_OVERVIEW), graphTab: hasFlag(env.SWARM_GRAPH_TAB), rawTab: hasFlag(env.SWARM_RAW_TAB) },
    conversationId: String(env.ANTIGRAVITY_CONVERSATION_ID || '').trim(),
    projectId: String(env.ANTIGRAVITY_PROJECT_ID || '').trim(),
    workspace: String(env.ANTIGRAVITY_WORKSPACE_PATH || env.ANTIGRAVITY_WORKSPACE || options.workspace || '').trim(),
    isPidAlive: options.isPidAlive || isPidAlive,
  };
}

export const buildUpstreamHeaders = (cfg, extra = {}, opts = {}) => { const t = resolveDynamicHttpToken(cfg, opts); return t ? { ...extra, Authorization: `Bearer ${t}` } : { ...extra }; };
export const buildTargetUrl = (base, pathname, search = '') => `${String(base || DEFAULT_BOARD_URL).replace(/\/+$/, '')}${pathname.startsWith('/') ? pathname : `/${pathname}`}${search || ''}`;
/** Pin conversationId strictly from `appConfig.conversationId` / `config.conversationId` (no query IDOR). */
export const resolveScopedConversationId = (data = {}, cfg = {}, appCfg = {}) => String(appCfg?.conversationId || cfg?.conversationId || '').trim() || String(data?.conversationId || data?.conversation_id || '').trim();
export const extractDiscoveryHints = (q = {}, cfg = {}, appCfg = {}) => ({ conversationId: resolveScopedConversationId(q, cfg, appCfg), workspace: String(cfg.workspace || '').trim() });

function isPidAliveCached(pid, fn) {
  if (fn !== isPidAlive) return fn(pid);
  const num = typeof pid === 'number' ? pid : Number(String(pid ?? '').trim());
  if (!Number.isInteger(num) || num <= 0) return false;
  const now = Date.now(), c = pidCache.get(num);
  if (c && now - c.checkedAt < PID_TTL_MS) return c.alive;
  const alive = isPidAlive(num);
  pidCache.delete(num); pidCache.set(num, { alive, checkedAt: now });
  if (pidCache.size > 512) pidCache.delete(pidCache.keys().next().value);
  return alive;
}
export function readRegistryEntries(registryPath) {
  if (!registryPath) return [];
  const now = Date.now(), cached = registryCache.get(registryPath);
  if (cached && now - cached.checkedAt < REGISTRY_TTL_MS) return cached.entries;
  let st, data;
  try { st = statSync(registryPath); } catch { registryCache.delete(registryPath); return []; }
  const mtimeMs = Number(st.mtimeMs) || 0, size = Number(st.size) || 0;
  if (cached && cached.mtimeMs === mtimeMs && cached.size === size) { cached.checkedAt = now; return cached.entries; }
  try { data = JSON.parse(readFileSync(registryPath, 'utf-8').trim() || 'null'); } catch { return []; }
  if (!data || typeof data !== 'object') return [];
  const strs = (xs) => xs.filter((x) => typeof x === 'string' && x.trim()).map((x) => x.trim());
  const norm = (r) => {
    const httpUrl = r && typeof r === 'object' ? String(r.httpUrl || r.http_url || r.url || '').trim().replace(/\/+$/, '') : '';
    if (!isLoopbackHttpUrl(httpUrl)) return null;
    return {
      httpUrl, pid: r.pid ?? r.processId ?? null,
      workspaces: strs([r.workspacePath, r.workspace_path, r.workspace, r.workdir, r.workspaceRoot, r.workspace_root, r.projectDir, r.project_dir, ...(Array.isArray(r.workspaces) ? r.workspaces : [])]),
      conversationIds: [...new Set(strs([r.conversationId, r.conversation_id, r.primaryConversationId, r.coordinatorConversationId, ...(Array.isArray(r.conversationIds) ? r.conversationIds : [])]))],
      updatedAtMs: Date.parse(String(r.updatedAt || r.updated_at || r.lastSeenAt || r.startedAt || r.createdAt || '')) || 0,
    };
  };
  const entries = [], push = (c) => { for (const x of (Array.isArray(c) ? c : (c && typeof c === 'object' ? Object.values(c) : []))) { const n = norm(x); if (n) entries.push(n); } };
  const buckets = Array.isArray(data) ? [] : ['servers', 'instances', 'entries'].filter((b) => data[b] !== undefined);
  if (Array.isArray(data)) push(data); else if (buckets.length) buckets.forEach((b) => push(data[b])); else { const d = norm(data); if (d) entries.push(d); else push(data); }
  registryCache.delete(registryPath); registryCache.set(registryPath, { mtimeMs, size, checkedAt: now, entries });
  if (registryCache.size > 32) registryCache.delete(registryCache.keys().next().value);
  return entries;
}
export function resolveCandidateUpstreamUrls(q = {}, config = createSidecarConfig(), appConfig = {}) {
  const hints = extractDiscoveryHints(q, config, appConfig), normWs = normalizeWorkspacePath(hints.workspace);
  const live = readRegistryEntries(config.registryPath).filter((e) => isPidAliveCached(e.pid, config.isPidAlive || isPidAlive));
  if (!live.length) return [isLoopbackHttpUrl(config.fallbackBoardUrl) ? config.fallbackBoardUrl : DEFAULT_BOARD_URL];
  return [...new Set(live.map((entry, idx) => {
    const cm = Boolean(hints.conversationId && entry.conversationIds.includes(hints.conversationId));
    const wm = Boolean(normWs && entry.workspaces.some((w) => normalizeWorkspacePath(w) === normWs));
    return { entry, rank: cm ? (20 + (wm ? 2 : 0)) : (wm ? 10 : 0), idx };
  }).sort((a, b) => (b.rank - a.rank) || (b.entry.updatedAtMs - a.entry.updatedAtMs) || (a.idx - b.idx)).map((s) => s.entry.httpUrl))];
}
export const resolveUpstreamUrl = (q = {}, cfg = createSidecarConfig(), appCfg = {}) => resolveCandidateUpstreamUrls(q, cfg, appCfg)[0];

export function injectPreloadScript(html) {
  if (!html || /src=["']\.\/preload\.js["']/.test(html)) return html;
  if (/src=["']\/preload\.js["']/.test(html)) return html.replace(/src=(["'])\/preload\.js\1/g, 'src=$1./preload.js$1');
  return html.includes('</head>') ? html.replace('</head>', '  <script src="./preload.js"></script>\n</head>') : `<script src="./preload.js"></script>\n${html}`;
}
function collectConvIds(obj) {
  const set = new Set(), meta = obj?.meta && typeof obj.meta === 'object' ? obj.meta : {};
  if (!obj || typeof obj !== 'object') return set;
  for (const f of [obj.primaryConversationId, obj.coordinatorConversationId, obj.conversationId, meta.primaryConversationId, meta.coordinatorConversationId, meta.conversationId, ...(Array.isArray(obj.conversationIds) ? obj.conversationIds : []), ...(Array.isArray(meta.conversationIds) ? meta.conversationIds : [])]) {
    if (typeof f === 'string' && f.trim()) set.add(f.trim());
  }
  return set;
}
export function isSwarmScopedToRequest(swarmObj, { conversationId = '' } = {}) {
  const scoped = String(conversationId || '').trim();
  if (!swarmObj || typeof swarmObj !== 'object' || !scoped) return false;
  const meta = swarmObj.meta && typeof swarmObj.meta === 'object' ? swarmObj.meta : {}, convSet = collectConvIds(swarmObj);
  if (swarmObj.swarm || swarmObj.swarmId || swarmObj.id || meta.swarmId || meta.id) return convSet.has(scoped);
  return [swarmObj.messages, swarmObj.tasks, swarmObj.events].some((a) => Array.isArray(a) && a.length > 0) ? convSet.has(scoped) : (convSet.size === 0 || convSet.has(scoped));
}

async function fetchLoopback(targetUrl, config, extraHeaders, timeoutMs, fetchImpl) {
  if (!isLoopbackHttpUrl(targetUrl)) throw Object.assign(new Error(`Refusing non-loopback upstream URL: ${targetUrl}`), { code: 'NON_LOOPBACK' });
  const h1 = buildUpstreamHeaders(config, extraHeaders);
  let res = await fetchImpl(targetUrl, { headers: h1, redirect: 'manual', signal: AbortSignal.timeout(timeoutMs) });
  if (res.status === 401 && !config?.hasEnvHttpToken) {
    const h2 = buildUpstreamHeaders(config, extraHeaders, { forceRefresh: true });
    if (h2.Authorization && h2.Authorization !== h1.Authorization) {
      try { await res.body?.cancel?.(); } catch {}
      res = await fetchImpl(targetUrl, { headers: h2, redirect: 'manual', signal: AbortSignal.timeout(timeoutMs) });
    }
  }
  return res;
}
async function readJsonPayload(res) {
  const raw = await readBytesWithCap(res, MAX_SWARM_JSON_BYTES);
  return raw !== null ? JSON.parse(raw.toString('utf-8')) : await res.json();
}

export function readHtmlPage(config, ResponseClass = null) {
  let html = '', status = 200;
  try {
    const idx = join(config.uiDir, 'index.html');
    if (existsSync(idx)) html = injectPreloadScript(readFileSync(idx, 'utf-8'));
    else { status = 503; html = '<h1>Hermes Swarm UI unavailable</h1><pre>Missing bundled ui/index.html</pre>'; }
  } catch (err) { status = 500; html = `<h1>Hermes Swarm UI error</h1><pre>${escHtml(err?.message || err)}</pre>`; }
  return ResponseClass ? new ResponseClass(html, { status, contentType: 'text/html; charset=utf-8', headers: { 'Cache-Control': 'no-cache' } }) : { status, contentType: 'text/html; charset=utf-8', body: html };
}
export function readStaticAsset(filename, contentType, config, ResponseClass) {
  const candidate = resolve(config.uiDir, filename);
  if (!isPathWithinRoot(candidate, config.uiDir)) return new ResponseClass('Not found', { status: 404, contentType: 'text/plain' });
  try { return statSync(candidate).isFile() ? new ResponseClass(readFileSync(candidate), { status: 200, contentType, headers: { 'Cache-Control': 'no-cache' } }) : new ResponseClass('Not found', { status: 404, contentType: 'text/plain' }); }
  catch { return new ResponseClass('Not found', { status: 404, contentType: 'text/plain' }); }
}

const emptySwarm = (conv) => ({ online: true, transientError: false, conversationId: conv, swarm: null, member: null, members: [], messages: [] });
const failSwarm = (conv, status, error, transientError) => ({ online: false, transientError, status, error, conversationId: conv, swarm: null, member: null, members: [], messages: [] });

function processSwarmResponse(res, payload, conv, config) {
  const cached = getConv(conv);
  if (payload.unchanged === true) {
    const meta = payload.meta && typeof payload.meta === 'object' ? payload.meta : {};
    const pSwarm = String(payload.swarm || payload.swarmId || payload.id || meta.swarmId || meta.id || '').trim();
    const hasExp = Boolean(payload.conversationIds?.length || meta.conversationIds?.length), pConvs = collectConvIds(payload);
    const restore = Boolean(!hasExp && cached?.swarm && pSwarm && cached.swarm === pSwarm && cached.convIds?.includes(conv) && (!pConvs.size || [...pConvs].some((c) => cached.convIds.includes(c))));
    const cand = restore ? { ...payload, conversationIds: [...new Set([...cached.convIds, ...pConvs])] } : payload;
    const candConvs = collectConvIds(cand);
    if (!(candConvs.size ? isSwarmScopedToRequest(cand, { conversationId: conv }) : Boolean(cached?.swarm && pSwarm && cached.swarm === pSwarm))) return null;
    const { swarms: _drop, ...rest } = cand, member = rest.member ?? cached?.member ?? null;
    const convIds = candConvs.size ? [...candConvs] : (cached?.convIds ? [...cached.convIds] : []);
    setConv(conv, { ...(pSwarm ? { swarm: pSwarm } : {}), member, ...(convIds.length ? { convIds } : {}) });
    return { ...rest, ...(convIds.length ? { conversationIds: convIds } : {}), online: true, transientError: false, conversationId: conv, member };
  }
  if (!isSwarmScopedToRequest(payload, { conversationId: conv })) return null;
  const { swarms: _drop, ...rest } = payload, swarmId = rest.swarm || rest.id || rest.meta?.swarmId || null;
  if (!swarmId) return null;
  const member = rest.member ?? null, hdrEtag = res.headers?.get?.('etag') || '';
  const etag = rest.etag || (hdrEtag && !hdrEtag.includes('|') ? `${swarmId}|${member || ''}|${hdrEtag}` : hdrEtag) || undefined;
  const urlHosts = [...new Set([...(Array.isArray(rest.urlHosts) ? rest.urlHosts : []), ...(Array.isArray(config?.urlHosts) ? config.urlHosts : DEFAULT_URL_HOSTS)].map((h) => String(h || '').trim().toLowerCase()).filter((h) => HOST_RE.test(h)))];
  const flags = config?.flags || { builtinOverview: true, graphTab: true, rawTab: true }, exp = config?.explicitFlags || {};
  setConv(conv, { swarm: String(swarmId), member, convIds: [...collectConvIds(payload)] });
  return {
    ...rest, ...(etag ? { etag } : {}), urlHosts,
    allowedFiles: (rest.allowedFiles && typeof rest.allowedFiles === 'object' && !Array.isArray(rest.allowedFiles)) ? rest.allowedFiles : {},
    builtinOverview: exp.builtinOverview ? flags.builtinOverview : (rest.builtinOverview ?? flags.builtinOverview),
    graphTab: exp.graphTab ? flags.graphTab : (rest.graphTab ?? flags.graphTab),
    rawTab: exp.rawTab ? flags.rawTab : (rest.rawTab ?? flags.rawTab),
    online: true, transientError: false, conversationId: conv, member,
  };
}
export async function handleGetSwarm(data = {}, config = createSidecarConfig(), appConfig = {}, fetchImpl = fetch) {
  const conv = resolveScopedConversationId(data, config, appConfig);
  if (!conv) return { conversationId: null, swarm: null, member: null };
  const reqEtag = String(data?.etag || '').trim(), omitRaw = ['1', 'true'].includes(String(data?.omitRaw || data?.compact || '').trim().toLowerCase());
  const rawTail = String(data?.tail ?? '').trim(), tail = /^\d+$/.test(rawTail) && Number(rawTail) > 0 ? rawTail : '';
  const candidates = resolveCandidateUpstreamUrls({ conversationId: conv }, config, appConfig);
  const key = `${candidates.join(',')}|${conv}|${reqEtag}|${omitRaw ? 1 : 0}|${tail}`;
  if (inFlight.has(key)) { const s = await inFlight.get(key); return s && typeof s === 'object' ? { ...s } : s; }
  const pending = (async () => {
    const qs = new URLSearchParams({ conversationId: conv, ...(reqEtag ? { etag: reqEtag } : {}), ...(omitRaw ? { omitRaw: '1', compact: '1' } : {}), ...(tail ? { tail } : {}) });
    const hdrs = { Accept: 'application/json', ...(reqEtag ? { 'If-None-Match': reqEtag } : {}) };
    let sawOnlineEmpty = false, lastErr = null;
    for (const base of candidates) {
      try {
        const res = await fetchLoopback(buildTargetUrl(base, '/board', `?${qs}`), config, hdrs, BOARD_FETCH_TIMEOUT_MS, fetchImpl);
        if (res.status === 304) {
          try { await res.body?.cancel?.(); } catch {}
          const c = getConv(conv), member = (String(res.headers?.get?.('x-swarm-member') || '').trim() || null) ?? c?.member ?? null;
          if (member !== null) setConv(conv, { member });
          return { online: true, transientError: false, conversationId: conv, ...(c?.swarm ? { swarm: c.swarm } : {}), ...(c?.convIds?.length ? { conversationIds: [...c.convIds] } : {}), member, unchanged: true, etag: res.headers?.get?.('etag') || reqEtag };
        }
        if (!res.ok) {
          try { await res.body?.cancel?.(); } catch {}
          warnThrottled(`board:${conv}:${res.status}`, `[swarm_board] GET /board returned HTTP ${res.status} for conversationId=${conv}`);
          lastErr = failSwarm(conv, res.status, `Upstream /board returned HTTP ${res.status}`, res.status >= 500); continue;
        }
        const payload = await readJsonPayload(res);
        if (payload && typeof payload === 'object') { const m = processSwarmResponse(res, payload, conv, config); if (m) return m; }
        sawOnlineEmpty = true;
      } catch (err) {
        const timeout = err?.name === 'TimeoutError' || err?.name === 'AbortError' || /timeout/i.test(String(err?.message || ''));
        if (!timeout) {
          if (config?.registryPath) registryCache.delete(config.registryPath);
          pidCache.clear();
        }
        lastErr = failSwarm(conv, err?.code === 'PAYLOAD_TOO_LARGE' ? 502 : (timeout ? 504 : 503), String(err?.message || 'Upstream /board request failed'), true);
      }
    }
    return sawOnlineEmpty ? (convState.delete(conv), emptySwarm(conv)) : (lastErr || emptySwarm(conv));
  })();
  inFlight.set(key, pending);
  try { return await pending; } finally { if (inFlight.get(key) === pending) inFlight.delete(key); }
}

async function proxyScopedJson(pathname, qs, { conv, config, appConfig = {}, ResponseClass, fetchImpl, extraErr, requireScope, onSuccess }) {
  const reply = jsonResponder(ResponseClass);
  let last = { obj: { ok: false, error: `${pathname} unavailable`, conversationId: conv, ...extraErr }, status: 503 };
  for (const base of resolveCandidateUpstreamUrls({ conversationId: conv }, config, appConfig)) {
    try {
      const res = await fetchLoopback(buildTargetUrl(base, pathname, `?${qs}`), config, { Accept: 'application/json' }, BOARD_FETCH_TIMEOUT_MS, fetchImpl);
      if (!res.ok) {
        try { await res.body?.cancel?.(); } catch {}
        warnThrottled(`${pathname}:${conv}:${res.status}`, `[swarm_board] GET ${pathname} returned HTTP ${res.status} for conversationId=${conv}`);
        const status = [401, 403].includes(res.status) ? res.status : (res.status >= 500 ? 502 : res.status);
        last = { obj: { ok: false, status: res.status, error: `Upstream ${pathname} returned HTTP ${res.status}`, conversationId: conv, ...extraErr }, status };
        if (status === 401 || status === 403) break; else continue;
      }
      const payload = await readJsonPayload(res);
      if (!payload || typeof payload !== 'object' || ((requireScope || collectConvIds(payload).size > 0) && !isSwarmScopedToRequest(payload, { conversationId: conv }))) {
        warnThrottled(`scope:${pathname}:${conv}`, `[swarm_board] GET ${pathname} rejected 403 (scope validation failed) for conversationId=${conv}`);
        return reply({ ok: false, error: 'Payload failed conversation scope validation', conversationId: conv, ...extraErr }, 403);
      }
      return reply(onSuccess ? onSuccess(payload) : payload, 200);
    } catch (err) {
      if (err?.code === 'PAYLOAD_TOO_LARGE') return reply({ ok: false, error: 'Payload too large', conversationId: conv, ...extraErr }, 413);
      last = { obj: { ok: false, error: err?.message || `${pathname} unavailable`, conversationId: conv, ...extraErr }, status: 503 };
    }
  }
  return reply(last.obj, last.status);
}
export async function handleGetSwarmRaw(data = {}, config = createSidecarConfig(), appConfig = {}, ResponseClass = null, fetchImpl = fetch) {
  const reply = jsonResponder(ResponseClass), conv = resolveScopedConversationId(data, config, appConfig), kind = String(data?.kind || 'board').trim().toLowerCase();
  if (!conv) return reply({ ok: false, error: 'conversationId is required', content: '' }, 400);
  if (!ALLOWED_RAW_KINDS.has(kind)) return reply({ ok: false, error: `Invalid raw kind: ${kind}` }, 400);
  const qs = new URLSearchParams({ conversationId: conv, kind });
  for (const [k, v] of [['limit', data?.limit], ['since', data?.since], ['before_seq', data?.before_seq ?? data?.beforeSeq]]) if (/^\d+$/.test(String(v ?? '').trim())) qs.set(k, String(v).trim());
  return proxyScopedJson('/board/raw', qs, { conv, config, appConfig, ResponseClass, fetchImpl, extraErr: { kind }, requireScope: false, onSuccess: (p) => ({ ok: true, ...p, conversationId: conv }) });
}
export async function handleGetMemberHistory(data = {}, config = createSidecarConfig(), appConfig = {}, ResponseClass = null, fetchImpl = fetch) {
  const reply = jsonResponder(ResponseClass), conv = resolveScopedConversationId(data, config, appConfig), member = String(data?.member || data?.agent || '').trim();
  if (!conv || !member) return reply({ ok: false, error: 'conversationId and member are required', messages: [], events: [] }, 400);
  const qs = new URLSearchParams({ conversationId: conv, member });
  for (const [k, v] of [['after_id', data?.after_id ?? data?.afterId], ['before_id', data?.before_id ?? data?.beforeId], ['subagent_session_id', data?.subagent_session_id ?? data?.subagentSessionId]]) if (v !== undefined && v !== null && String(v).trim() !== '') qs.set(k, String(v).trim());
  if (/^\d+$/.test(String(data?.limit ?? '').trim())) qs.set('limit', String(data.limit).trim());
  return proxyScopedJson('/board/member/history', qs, { conv, config, appConfig, ResponseClass, fetchImpl, extraErr: { member, messages: [], events: [] }, requireScope: true });
}
export async function handleGetFrame(data = {}, config = createSidecarConfig(), appConfig = {}, ResponseClass, fetchImpl = fetch) {
  const notFound = () => new ResponseClass('Not found', { status: 404, contentType: 'text/plain' });
  const conv = resolveScopedConversationId(data, config, appConfig), cleanPath = validateFramePath(data?.path);
  if (!conv || !cleanPath) return notFound();
  const qs = new URLSearchParams({ conversationId: conv, path: cleanPath, ...(/^\d+$/.test(String(data?.seq ?? '').trim()) ? { seq: String(data.seq).trim() } : {}) });
  let lastReply = notFound();
  for (const base of resolveCandidateUpstreamUrls({ conversationId: conv }, config, appConfig)) {
    try {
      const res = await fetchLoopback(buildTargetUrl(base, '/board/frame', `?${qs}`), config, {}, 5000, fetchImpl);
      if (!res.ok) {
        try { await res.body?.cancel?.(); } catch {}
        warnThrottled(`frame:${conv}:${cleanPath}:${res.status}`, `[swarm_board] GET /board/frame returned HTTP ${res.status} for conversationId=${conv} path=${cleanPath}`);
        const status = [401, 403].includes(res.status) ? res.status : (res.status >= 500 ? 502 : 404);
        lastReply = new ResponseClass(status === 401 ? 'Unauthorized' : (status === 403 ? 'Forbidden' : (status >= 500 ? 'Upstream error' : 'Not found')), { status, contentType: 'text/plain' });
        if (status === 401 || status === 403) break; else continue;
      }
      const mime = String(res.headers?.get?.('content-type') || '').split(';')[0].trim().toLowerCase();
      if (!ALLOWED_FRAME_MIMES.has(mime)) { try { await res.body?.cancel?.(); } catch {} return notFound(); }
      const buf = await readBytesWithCap(res, MAX_FRAME_BYTES);
      return buf?.length ? new ResponseClass(buf, { status: 200, contentType: mime, headers: { 'Cache-Control': 'private, max-age=3600' } }) : notFound();
    } catch (err) {
      if (err?.code === 'PAYLOAD_TOO_LARGE') return new ResponseClass('Payload too large', { status: 413, contentType: 'text/plain' });
      lastReply = new ResponseClass('Frame unavailable', { status: 503, contentType: 'text/plain' });
    }
  }
  return lastReply;
}

export async function startSidecar(env = process.env, options = {}) {
  const config = createSidecarConfig(env, options), { SidecarApp, Response } = await loadSidecarSdk(), app = new SidecarApp();
  app.page('/', () => readHtmlPage(config, Response));
  for (const [route, [file, mime]] of Object.entries(STATIC_ASSETS)) app.api(route, () => readStaticAsset(file, mime, config, Response), 'GET');
  app.api('/api/swarm', (d) => handleGetSwarm(d, config, app.config), 'GET');
  app.api('/api/swarm/raw', (d) => handleGetSwarmRaw(d, config, app.config, Response), 'GET');
  app.api('/api/frame', (d) => handleGetFrame(d, config, app.config, Response), 'GET');
  app.api('/api/member/history', (d) => handleGetMemberHistory(d, config, app.config, Response), 'GET');
  const server = await app.run();
  let closing = false;
  const shutdown = (sig) => { if (!closing) { closing = true; try { server?.close?.(); } catch {} if (sig) process.exit(0); } };
  process.on('SIGINT', () => shutdown('SIGINT')); process.on('SIGTERM', () => shutdown('SIGTERM'));
  process.on('unhandledRejection', (err) => console.error('[swarm_board] unhandledRejection:', err?.stack || err));
  return { app, server, config };
}
export const main = () => startSidecar(process.env);
if (isEntrypointModule()) await main();
