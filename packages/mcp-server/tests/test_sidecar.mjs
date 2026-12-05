import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { createServer } from 'node:http';
import { homedir, tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);
const __dirname = dirname(fileURLToPath(import.meta.url));
const BRIDGE_DIR = resolve(__dirname, '..');
const SIBLING_PLUGIN_DIR = resolve(BRIDGE_DIR, '..', 'antigravity-plugin');
const PLUGIN_DIR = process.env.HERMES_SWARM_PLUGIN_DIR
  || (existsSync(SIBLING_PLUGIN_DIR) ? SIBLING_PLUGIN_DIR : join(homedir(), '.gemini', 'config', 'plugins', 'hermes-swarm'));
const SIDECAR_DIR = process.env.HERMES_SWARM_SIDECAR_DIR || join(PLUGIN_DIR, 'sidecars', 'swarm_board');
const MAIN_MJS_PATH = process.env.HERMES_SWARM_MAIN_MJS || join(SIDECAR_DIR, 'main.mjs');
const SIDECAR_JSON_PATH = join(SIDECAR_DIR, 'sidecar.json');
const PACKAGE_JSON_PATH = join(SIDECAR_DIR, 'package.json');
const BOARD_UI_DIR = join(SIDECAR_DIR, 'ui');

if (!process.env.HERMES_SWARM_SIDECAR_SDK_PATH) {
  const sdkCandidates = [
    resolve(SIDECAR_DIR, '../../../../../antigravity/lib/node_modules/sidecar_sdk/index.mjs'),
    join(homedir(), '.gemini', 'antigravity', 'lib', 'node_modules', 'sidecar_sdk', 'index.mjs'),
  ];
  if (!sdkCandidates.some((candidate) => existsSync(candidate))) {
    const mockSdkPath = join(__dirname, 'mock_sidecar_sdk.mjs');
    if (existsSync(mockSdkPath)) process.env.HERMES_SWARM_SIDECAR_SDK_PATH = mockSdkPath;
  }
}

const sidecar = await import(pathToFileURL(MAIN_MJS_PATH).href);

const PNG_1X1 = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
  'base64',
);

function walkFiles(dir, out = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) walkFiles(full, out);
    else out.push(full);
  }
  return out;
}

function stripJsComments(source) {
  return String(source)
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/(^|[^:\\])\/\/.*$/gm, '$1');
}

function resolvePythonExe() {
  if (process.env.HERMES_A2A_PYTHON && existsSync(process.env.HERMES_A2A_PYTHON)) {
    return process.env.HERMES_A2A_PYTHON;
  }
  const winVenv = join(BRIDGE_DIR, '.venv', 'Scripts', 'python.exe');
  if (existsSync(winVenv)) return winVenv;
  const nixVenv = join(BRIDGE_DIR, '.venv', 'bin', 'python');
  if (existsSync(nixVenv)) return nixVenv;
  return process.env.PYTHON || 'python';
}

async function getDeadPid() {
  const child = spawn(process.execPath, ['-e', 'process.exit(0)']);
  const pid = child.pid;
  await new Promise((resolveExit) => child.once('exit', resolveExit));
  return pid;
}

async function listenServer(server) {
  return new Promise((resolveListen, rejectListen) => {
    server.once('error', rejectListen);
    server.listen(0, '127.0.0.1', () => {
      server.removeListener('error', rejectListen);
      resolveListen(server.address().port);
    });
  });
}

function closeServer(server) {
  return new Promise((resolveClose) => {
    if (!server) return resolveClose();
    server.closeAllConnections?.();
    server.close(() => resolveClose());
  });
}

async function spawnSidecarProcess(extraEnv = {}, options = {}) {
  const env = {
    ...process.env,
    ANTIGRAVITY_LS_ADDRESS: 'http://127.0.0.1:1',
    ANTIGRAVITY_CSRF_TOKEN: 'test-csrf-token',
    ANTIGRAVITY_SIDECAR_WEB_PORT: '0',
    ...extraEnv,
  };
  if (extraEnv.ANTIGRAVITY_CONVERSATION_ID === undefined) delete env.ANTIGRAVITY_CONVERSATION_ID;
  if (extraEnv.HERMES_A2A_BRIDGE_DIR === undefined) delete env.HERMES_A2A_BRIDGE_DIR;

  const child = spawn(process.execPath, [MAIN_MJS_PATH], {
    env,
    ...(options.cwd ? { cwd: options.cwd } : {}),
    stdio: ['ignore', 'pipe', 'pipe'],
  });

  let stdout = '';
  let stderr = '';
  const port = await new Promise((resolvePort, rejectPort) => {
    const timer = setTimeout(() => rejectPort(new Error(`Timed out waiting for sidecar port. stdout=${stdout} stderr=${stderr}`)), 10000);
    child.stdout.on('data', (chunk) => {
      stdout += chunk.toString('utf-8');
      const m = /listening on 127\.0\.0\.1:(\d+)/.exec(stdout);
      if (m) { clearTimeout(timer); resolvePort(Number(m[1])); }
    });
    child.stderr.on('data', (chunk) => { stderr += chunk.toString('utf-8'); });
    child.once('exit', (code, signal) => {
      clearTimeout(timer);
      rejectPort(new Error(`Sidecar exited prematurely code=${code} signal=${signal} stderr=${stderr}`));
    });
  });

  return {
    child,
    port,
    baseUrl: `http://127.0.0.1:${port}`,
    getOutput: () => ({ stdout, stderr }),
    stop: async () => {
      if (child.exitCode === null && child.signalCode === null) {
        child.kill();
        await new Promise((resolveExit) => child.once('exit', resolveExit));
      }
    },
  };
}

// ---------------------------------------------------------------------------
// 1. Static, Read-Only & 1:1 Hygiene Checks
// ---------------------------------------------------------------------------

test('sidecar, plugin, and bundled ui/ pass syntax checks, read-only contract, and 1:1 static hygiene', async () => {
  // Dead files and legacy paths must stay deleted
  assert.equal(existsSync(join(SIDECAR_DIR, 'wakeup_bridge.mjs')), false, 'wakeup_bridge.mjs must be deleted');
  assert.equal(existsSync(join(BRIDGE_DIR, 'board_ui')), false, 'legacy packages/mcp-server/board_ui must be deleted');
  for (const deadUi of ['gif.js', 'narrator_bootstrap.js', 'channels.mjs']) {
    assert.equal(existsSync(join(BOARD_UI_DIR, deadUi)), false, `dead UI file ${deadUi} must be deleted`);
  }
  for (const deadSkill of ['hermes-swarm-monitor', 'hermes-swarm-narrator']) {
    assert.equal(existsSync(join(PLUGIN_DIR, 'skills', deadSkill)), false, `broken skill ${deadSkill} must be deleted`);
  }

  for (const scriptPath of [MAIN_MJS_PATH, join(BOARD_UI_DIR, 'app.js'), join(BOARD_UI_DIR, 'hive.js')]) {
    const { stdout, stderr } = await execFileAsync(process.execPath, ['--check', scriptPath]);
    assert.equal(stdout, '');
    assert.equal(stderr, '');
  }

  const sidecarJson = JSON.parse(readFileSync(SIDECAR_JSON_PATH, 'utf-8'));
  assert.equal(sidecarJson.has_web_ui, true);
  assert.equal(sidecarJson.agent_permissions?.allows_user_interactions, false, 'sidecar must be strictly read-only');
  assert.equal(sidecarJson.env?.SWARM_OVERVIEW, '${flag:enable-swarm-overview}');
  assert.equal(sidecarJson.env?.SWARM_GRAPH_TAB, '${flag:enable-swarm-graph-tab}');
  assert.equal(sidecarJson.env?.SWARM_RAW_TAB, '${flag:enable-swarm-raw-tab}');

  const urlHostsJson = JSON.parse(readFileSync(join(SIDECAR_DIR, 'url_hosts.json'), 'utf-8'));
  assert.equal(Array.isArray(urlHostsJson) && urlHostsJson.includes('docs.google.com'), true);

  const pkgJson = JSON.parse(readFileSync(PACKAGE_JSON_PATH, 'utf-8'));
  assert.equal(pkgJson.type, 'module');

  const sdk = await sidecar.loadSidecarSdk();
  assert.equal(typeof sdk.SidecarApp, 'function');
  assert.equal(typeof sdk.Response, 'function');

  // rules/ directory must not exist so Primary has zero always-on <user_rules> mutations
  assert.equal(existsSync(join(PLUGIN_DIR, 'rules')), false, 'rules/ directory must not exist so Primary stays 100% vanilla');
  const skillMd = readFileSync(join(PLUGIN_DIR, 'skills', 'hermes-swarm', 'SKILL.md'), 'utf-8');
  const skillMdLines = skillMd.trim().split(/\r?\n/);
  assert.ok(skillMdLines.length <= 75, `SKILL.md must be <=75 lines, got ${skillMdLines.length}`);
  assert.match(skillMd, /^disable-model-invocation:\s*true\b/m);
  assert.match(skillMd, /references\/coordinator-playbook\.md/);
  assert.doesNotMatch(skillMd, /Model="pro"|wakeup_bridge|Hop E|internal_token/i);

  const playbookPath = join(PLUGIN_DIR, 'skills', 'hermes-swarm', 'references', 'coordinator-playbook.md');
  assert.equal(existsSync(playbookPath), true, 'references/coordinator-playbook.md must exist');
  const playbook = readFileSync(playbookPath, 'utf-8');
  const playbookLines = playbook.trim().split(/\r?\n/);
  assert.ok(playbookLines.length >= 120, `coordinator-playbook.md must be un-purged (>=120 lines), got ${playbookLines.length}`);
  for (const sym of ['role_policy', 'swarm_catalog', 'set_plan', 'register_member', 'remove_member', 'switch_model', 'prune_worktrees', 'action="close"', '@#', 'swarm_wait']) {
    assert.ok(playbook.includes(sym), `coordinator-playbook.md missing required section/symbol: ${sym}`);
  }

  // Bundled UI index.html has zero external Google Fonts, inline onload, GIF modal, or Narrator iframe chrome
  const indexHtml = readFileSync(join(BOARD_UI_DIR, 'index.html'), 'utf-8');
  assert.doesNotMatch(indexHtml, /fonts\.googleapis\.com|fonts\.gstatic\.com/i);
  assert.doesNotMatch(indexHtml, /\bonload\s*=/i);
  assert.doesNotMatch(indexHtml, /gif\.js|gif-modal|graph-export-gif|ov-frame|ov-mode/);

  // main.mjs has zero ~/Tools/hermes-a2a-mcp hardcoding, zero /api/events, zero lastGoodSwarmByConv
  const mainSrc = readFileSync(MAIN_MJS_PATH, 'utf-8');
  assert.doesNotMatch(mainSrc, /hermes-a2a-mcp|wakeup_bridge|lastGoodSwarmByConv|\/api\/events|sendMessage/);
  assert.ok(mainSrc.split(/\r?\n/).length <= 450, `main.mjs should stay slim (~300-450 LOC), got ${mainSrc.split(/\r?\n/).length}`);

  const forbiddenTermRe = new RegExp(
    '\\b(?:' +
      ['c' + 'to', 'c' + 'to-gemini', 'c' + 'tomsg', 's' + 'enior', 'j' + 'unior', 'j' + 'uniors', 'y' + 'olo',
        'o' + 'rg_role', 'o' + 'rgRole', 'openFor' + 'Ct' + 'o', 'actionable' + 'Ct' + 'o', 'com' + 'pany',
        'qu' + 'een', 'recommended' + 'Models', 'own' + 'er', 'ti' + 'er1', 'agy-' + 'peer'].join('|') +
      ')\\b',
    'i',
  );
  const leadingSlashUrlRe = /(?:href|src|fetch|EventSource)\s*(?:=|\()\s*['"`]\/(?!\/)/;
  const bannedSymbols = [
    ['#' + 'swarm-switcher', /#swarm-switcher/],
    ['swarm' + 'Switcher', /swarmSwitcher/],
    ['selected' + 'Swarm', /selectedSwarm/],
    ['renderSwarm' + 'Switcher', /renderSwarmSwitcher/],
    ['state.' + 'swarms', /state\.swarms/],
    ['/board/' + 'swarms', /\/board\/swarms/],
    ['LS_TOKEN', /LS_TOKEN/],
    ['PYTHON_FALLBACK_DISPATCHER', /PYTHON_FALLBACK_DISPATCHER/],
    ['listeners(request)', /listeners\s*\(\s*['"]request['"]\s*\)/],
  ];

  for (const filePath of walkFiles(PLUGIN_DIR)) {
    if (filePath.toLowerCase().endsWith('.svg')) continue;
    const text = readFileSync(filePath, 'utf-8');
    for (const [label, re] of bannedSymbols) assert.doesNotMatch(text, re, `${label} found in ${filePath}`);
    assert.doesNotMatch(text, /\blocalStorage\b/, `localStorage found in ${filePath}`);
    assert.doesNotMatch(text, forbiddenTermRe, `Forbidden legacy term found in ${filePath}`);
    const codeOnly = /\.(?:js|mjs)$/i.test(filePath) ? stripJsComments(text) : text;
    assert.doesNotMatch(codeOnly, /\?swarm=/, `?swarm= found in ${filePath}`);
    assert.doesNotMatch(codeOnly, /\bPOST\b/, `POST found in ${filePath}`);
    if (/\.(?:html|js|mjs)$/i.test(filePath)) {
      assert.equal(leadingSlashUrlRe.test(codeOnly), false, `Leading-slash asset/API URL found in ${filePath}`);
    }
  }
});

// ---------------------------------------------------------------------------
// 2. Config, Loopback Guard, Path Validation & Multi-Server Discovery
// ---------------------------------------------------------------------------

test('createSidecarConfig, isLoopbackHttpUrl, validateFramePath, isPathWithinRoot, and injectPreloadScript behave cleanly', (t) => {
  // Default config serves bundled ./ui/ and XDG state dir with zero HERMES_A2A_BRIDGE_DIR
  const defaultCfg = sidecar.createSidecarConfig({
    HERMES_A2A_HTTP_TOKEN: 'secret-token',
    ANTIGRAVITY_CONVERSATION_ID: 'conv-host',
    ANTIGRAVITY_WORKSPACE_PATH: 'C:/Projects/host-ws',
  });
  assert.equal(defaultCfg.uiDir, BOARD_UI_DIR);
  assert.match(defaultCfg.stateDir.replace(/\\/g, '/'), /hermes-swarm\/(?:mcp-server\/)?state$/);
  assert.equal(defaultCfg.httpToken, 'secret-token');
  assert.equal(defaultCfg.conversationId, 'conv-host');

  // extractDiscoveryHints pins host conversationId (ignores ?conversationId=, ?swarm=, ?workspace=)
  assert.deepEqual(
    sidecar.extractDiscoveryHints(
      { swarm: 'evil-swarm', workspace: 'C:/Projects/evil-ws', conversationId: 'conv-idor' },
      defaultCfg,
    ),
    { conversationId: 'conv-host', workspace: 'C:/Projects/host-ws' },
  );

  // Strict loopback HTTP enforcement
  assert.equal(sidecar.isLoopbackHttpUrl('http://127.0.0.1:9910'), true);
  assert.equal(sidecar.isLoopbackHttpUrl('http://localhost:9910'), true);
  assert.equal(sidecar.isLoopbackHttpUrl('http://[::1]:9910'), true);
  assert.equal(sidecar.isLoopbackHttpUrl('https://127.0.0.1:9910'), false);
  assert.equal(sidecar.isLoopbackHttpUrl('http://198.51.100.20:9910'), false);
  assert.equal(sidecar.isLoopbackHttpUrl('http://evil.example.com:9910'), false);
  assert.equal(sidecar.isLoopbackHttpUrl('http://user:pass@127.0.0.1:9910'), false);

  assert.throws(
    () => sidecar.createSidecarConfig({ HERMES_A2A_BOARD_URL: 'http://evil.example.com:9910' }),
    /Non-loopback HERMES_A2A_BOARD_URL/,
  );
  assert.throws(
    () => sidecar.createSidecarConfig({ HERMES_A2A_BRIDGE_DIR: join(BRIDGE_DIR, 'missing-dir-xyz') }),
    /HERMES_A2A_BRIDGE_DIR does not exist/,
  );

  // Frame path validation (including UNC / traversal / non-image)
  assert.equal(sidecar.validateFramePath('shots/step1.png'), 'shots/step1.png');
  assert.equal(sidecar.validateFramePath('frames\\ok.webp'), 'frames\\ok.webp');
  for (const bad of ['../secret.png', 'shots/../../etc/passwd.png', 'shots/%2e%2e/a.png', 'shots/bad\0.png', '\\\\evil\\share\\a.png', '//evil/share/a.png', 'shots/readme.txt', '']) {
    assert.equal(sidecar.validateFramePath(bad), '', `Expected rejection for ${bad}`);
  }

  // Root containment check rejects sibling-prefix bypass
  const tempRoot = mkdtempSync(join(tmpdir(), 'hermes-sidecar-root-'));
  t.after(() => rmSync(tempRoot, { recursive: true, force: true }));
  const insideDir = join(tempRoot, 'ui');
  const siblingDir = join(tempRoot, 'ui-evil');
  mkdirSync(insideDir, { recursive: true });
  mkdirSync(siblingDir, { recursive: true });
  writeFileSync(join(insideDir, 'ok.txt'), 'ok');
  writeFileSync(join(siblingDir, 'leak.txt'), 'leak');
  assert.equal(sidecar.isPathWithinRoot(join(insideDir, 'ok.txt'), insideDir), true);
  assert.equal(sidecar.isPathWithinRoot(join(siblingDir, 'leak.txt'), insideDir), false);

  assert.equal(
    sidecar.injectPreloadScript('<html><head><script src="/preload.js"></script></head></html>'),
    '<html><head><script src="./preload.js"></script></head></html>',
  );
  assert.match(sidecar.injectPreloadScript('<html><head></head><body></body></html>'), /<script src="\.\/preload\.js"><\/script>/);
  assert.equal(sidecar.normalizeWorkspacePath('file:///C:/Projects/Alpha/'), 'c:/projects/alpha');
});

test('resolveCandidateUpstreamUrls drops non-loopback/dead entries and handleGetSwarm probes all live servers in score order', async (t) => {
  const tempState = mkdtempSync(join(tmpdir(), 'hermes-sidecar-reg-'));
  t.after(() => rmSync(tempState, { recursive: true, force: true }));

  const srvA = createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json', ETag: 'etag-a' });
    res.end(JSON.stringify({
      swarm: 'sw-a',
      primaryConversationId: 'conv-secondary',
      members: [{ name: 'coordinator', role: 'coordinator', status: 'waiting' }],
      messages: [],
    }));
  });
  const srvB = createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ conversationId: 'conv-secondary', swarm: null, member: null }));
  });
  const portA = await listenServer(srvA);
  const portB = await listenServer(srvB);
  t.after(() => closeServer(srvA));
  t.after(() => closeServer(srvB));

  const deadPid = await getDeadPid();
  writeFileSync(
    join(tempState, 'registry.json'),
    JSON.stringify({
      servers: {
        evilRemote: { pid: process.pid, httpUrl: 'http://evil.example.com:9910', primaryConversationId: 'conv-secondary', updatedAt: '2099-01-01T00:00:00Z' },
        deadOne: { pid: deadPid, httpUrl: 'http://127.0.0.1:19999', primaryConversationId: 'conv-secondary', updatedAt: '2099-01-01T00:00:00Z' },
        serverA: { pid: process.pid, httpUrl: `http://127.0.0.1:${portA}`, primaryConversationId: 'conv-a', workspacePath: 'C:/Projects/a', updatedAt: '2026-11-22T10:00:00Z' },
        serverB: { pid: process.pid, httpUrl: `http://127.0.0.1:${portB}`, primaryConversationId: 'conv-b', workspacePath: 'C:/Projects/b', updatedAt: '2026-11-22T11:00:00Z' },
      },
    }),
    'utf-8',
  );

  const cfg = sidecar.createSidecarConfig({
    HERMES_A2A_STATE_DIR: tempState,
    ANTIGRAVITY_CONVERSATION_ID: 'conv-secondary',
  });
  const candidates = sidecar.resolveCandidateUpstreamUrls({}, cfg);
  assert.deepEqual(candidates, [`http://127.0.0.1:${portB}`, `http://127.0.0.1:${portA}`]);

  // appConfig.conversationId overrides boot-time config.conversationId during multi-conversation switching
  const coordCfg = sidecar.createSidecarConfig({
    HERMES_A2A_STATE_DIR: tempState,
    ANTIGRAVITY_CONVERSATION_ID: 'conv-b',
  });
  const switchedCandidates = sidecar.resolveCandidateUpstreamUrls(
    { conversationId: 'conv-a' },
    coordCfg,
    { conversationId: 'conv-a' },
  );
  assert.deepEqual(switchedCandidates, [`http://127.0.0.1:${portA}`, `http://127.0.0.1:${portB}`]);

  // Server B is scored first (newer) and returns swarm:null -> sidecar probes Server A and finds sw-a!
  const probed = await sidecar.handleGetSwarm({}, cfg, { conversationId: 'conv-secondary' });
  assert.equal(probed.online, true);
  assert.equal(probed.swarm, 'sw-a');

  // Strict isSwarmScopedToRequest checks (including events non-empty)
  assert.equal(sidecar.isSwarmScopedToRequest({ swarm: 'a', primaryConversationId: 'c1' }, { conversationId: '' }), false);
  assert.equal(sidecar.isSwarmScopedToRequest({ swarm: 'a' }, { conversationId: 'c1' }), false);
  assert.equal(sidecar.isSwarmScopedToRequest({ events: [{ id: 1 }], primaryConversationId: 'other' }, { conversationId: 'c1' }), false);
  assert.equal(sidecar.isSwarmScopedToRequest({ swarm: null }, { conversationId: 'c1' }), true);
  assert.equal(sidecar.isSwarmScopedToRequest({ swarm: 'a', primaryConversationId: 'c1' }, { conversationId: 'c1' }), true);
});

// ---------------------------------------------------------------------------
// 3. Live SidecarApp Routes, Query IDOR Prevention, /api/swarm/raw, & POST Rejection
// ---------------------------------------------------------------------------

test('SidecarApp serves bundled UI, pins conversationId against query IDOR, proxies /api/swarm + /api/swarm/raw + /api/frame, and rejects removed routes & POSTs', async (t) => {
  const tempState = mkdtempSync(join(tmpdir(), 'hermes-sidecar-http-'));
  t.after(() => rmSync(tempState, { recursive: true, force: true }));

  const recorded = [];
  let etagMode = '200';
  let frameMode = 'png';
  let upstreamMode = 'alpha';

  const upstreamServer = createServer((req, res) => {
    const reqUrl = new URL(req.url, 'http://127.0.0.1');
    recorded.push({
      method: req.method,
      pathname: reqUrl.pathname,
      query: Object.fromEntries(reqUrl.searchParams.entries()),
      authorization: req.headers.authorization || '',
      ifNoneMatch: req.headers['if-none-match'] || '',
    });

    if (reqUrl.pathname === '/board') {
      if (upstreamMode === 'mismatched-concrete') {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ swarm: 'foreign', primaryConversationId: 'conv-other', members: [], messages: [{ seq: 1, text: 'secret' }] }));
        return;
      }
      if (etagMode === '304' && reqUrl.searchParams.get('etag') === 'etag-v1') {
        res.writeHead(304, { ETag: 'etag-v1' });
        res.end();
        return;
      }
      if (etagMode === 'json-unchanged' && reqUrl.searchParams.get('etag') === 'etag-v1') {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ unchanged: true, swarm: 'alpha', etag: 'etag-v1', primaryConversationId: 'conv-primary-a' }));
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json', ETag: 'etag-v1' });
      res.end(JSON.stringify({
        swarm: 'alpha',
        id: 'alpha',
        etag: 'etag-v1',
        primaryConversationId: 'conv-primary-a',
        swarms: [{ swarmId: 'foreign' }],
        members: [{ name: 'coordinator', role: 'coordinator', status: 'waiting', conversationId: 'conv-primary-a' }],
        messages: [],
      }));
      return;
    }

    if (reqUrl.pathname === '/board/raw') {
      const kind = reqUrl.searchParams.get('kind') || 'board';
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ swarm: 'alpha', kind, content: JSON.stringify({ swarm: 'alpha', kind }) }));
      return;
    }

    if (reqUrl.pathname === '/board/frame') {
      if (frameMode === 'bad-mime') {
        res.writeHead(200, { 'Content-Type': 'text/plain' });
        res.end('not an image');
        return;
      }
      res.writeHead(200, { 'Content-Type': 'image/png' });
      res.end(PNG_1X1);
      return;
    }

    res.writeHead(404);
    res.end();
  });

  const upstreamPort = await listenServer(upstreamServer);
  t.after(() => closeServer(upstreamServer));

  writeFileSync(
    join(tempState, 'registry.json'),
    JSON.stringify({
      servers: { alpha: { pid: process.pid, httpUrl: `http://127.0.0.1:${upstreamPort}`, primaryConversationId: 'conv-primary-a' } },
    }),
    'utf-8',
  );

  const token = 'secret-bearer-token';

  // 1. Unscoped sidecar with no conversationId never hits upstream
  const unscopedProc = await spawnSidecarProcess({
    HERMES_A2A_STATE_DIR: tempState,
    HERMES_A2A_HTTP_TOKEN: token,
    HERMES_A2A_BOARD_URL: `http://127.0.0.1:${upstreamPort}`,
  });
  try {
    const emptyRes = await fetch(`${unscopedProc.baseUrl}/api/swarm?swarm=alpha&workspace=C%3A%2Fevil`);
    assert.deepEqual(await emptyRes.json(), { conversationId: null, swarm: null, member: null });
    assert.equal(recorded.length, 0);
  } finally {
    await unscopedProc.stop();
  }

  // 2. Session-pinned sidecar
  const sidecarProc = await spawnSidecarProcess({
    HERMES_A2A_STATE_DIR: tempState,
    HERMES_A2A_HTTP_TOKEN: token,
    ANTIGRAVITY_CONVERSATION_ID: 'conv-primary-a',
  });
  t.after(() => sidecarProc.stop());

  const idxHtml = await (await fetch(`${sidecarProc.baseUrl}/`)).text();
  assert.match(idxHtml, /<script src="\.\/preload\.js"><\/script>/);
  assert.doesNotMatch(idxHtml, /fonts\.googleapis\.com/);

  for (const [p, mime] of [['/preload.js', /javascript/], ['/styles.css', /text\/css/], ['/hive.css', /text\/css/], ['/app.js', /javascript/], ['/hive.js', /javascript/]]) {
    const r = await fetch(`${sidecarProc.baseUrl}${p}`);
    assert.equal(r.status, 200, `Expected 200 for ${p}`);
    assert.match(r.headers.get('content-type') || '', mime);
  }
  for (const deadRoute of ['/gif.js', '/channels.mjs', '/narrator_bootstrap.js', '/api/events']) {
    const r = await fetch(`${sidecarProc.baseUrl}${deadRoute}`);
    assert.equal(r.status, 404, `Removed route ${deadRoute} must return 404`);
  }

  // GET /api/swarm with omitRaw=1&tail=200 + query IDOR attempt (?conversationId=conv-other MUST be ignored!)
  const swRes = await fetch(`${sidecarProc.baseUrl}/api/swarm?conversationId=conv-other&swarm=foreign&omitRaw=1&tail=200`);
  const swJson = await swRes.json();
  assert.equal(swJson.online, true);
  assert.equal(swJson.swarm, 'alpha');
  assert.equal(swJson.conversationId, 'conv-primary-a');
  assert.equal('swarms' in swJson, false);

  const lastBoardReq = recorded.filter((r) => r.pathname === '/board').at(-1);
  assert.equal(lastBoardReq.query.conversationId, 'conv-primary-a', 'Pinned appConfig.conversationId must override query ?conversationId=');
  assert.equal(lastBoardReq.query.omitRaw, '1');
  assert.equal(lastBoardReq.query.compact, '1');
  assert.equal(lastBoardReq.query.tail, '200');
  assert.equal('swarm' in lastBoardReq.query, false);
  assert.equal(lastBoardReq.authorization, `Bearer ${token}`);

  // GET /api/swarm/raw pins conversationId and proxies kind cleanly
  const rawRes = await fetch(`${sidecarProc.baseUrl}/api/swarm/raw?conversationId=conv-other&kind=meta`);
  assert.equal(rawRes.status, 200);
  const rawJson = await rawRes.json();
  assert.equal(rawJson.ok, true);
  assert.equal(rawJson.kind, 'meta');
  assert.equal(rawJson.conversationId, 'conv-primary-a');
  assert.equal(recorded.filter((r) => r.pathname === '/board/raw').at(-1).query.conversationId, 'conv-primary-a');

  const badKindRes = await fetch(`${sidecarProc.baseUrl}/api/swarm/raw?kind=secrets`);
  assert.equal(badKindRes.status, 400);

  // Mismatched concrete swarm from upstream is rejected
  upstreamMode = 'mismatched-concrete';
  const mismatchJson = await (await fetch(`${sidecarProc.baseUrl}/api/swarm`)).json();
  assert.equal(mismatchJson.swarm, null);
  upstreamMode = 'alpha';
  await fetch(`${sidecarProc.baseUrl}/api/swarm`);

  // ETag 304 and JSON unchanged
  etagMode = '304';
  const e304 = await (await fetch(`${sidecarProc.baseUrl}/api/swarm?etag=etag-v1`)).json();
  assert.equal(e304.unchanged, true);
  assert.equal(e304.swarm, 'alpha');

  etagMode = 'json-unchanged';
  const eJson = await (await fetch(`${sidecarProc.baseUrl}/api/swarm?etag=etag-v1`)).json();
  assert.equal(eJson.unchanged, true);
  assert.equal(eJson.online, true);

  // GET /api/frame pins conversationId, validates path/MIME
  const okFrame = await fetch(`${sidecarProc.baseUrl}/api/frame?conversationId=conv-other&path=${encodeURIComponent('shots/step1.png')}&seq=7`);
  assert.equal(okFrame.status, 200);
  assert.deepEqual(Buffer.from(await okFrame.arrayBuffer()), PNG_1X1);
  assert.equal(recorded.filter((r) => r.pathname === '/board/frame').at(-1).query.conversationId, 'conv-primary-a');
  assert.equal(recorded.filter((r) => r.pathname === '/board/frame').at(-1).query.seq, '7');

  for (const badPath of ['../secret.png', '%2e%2e/a.png', 'notes.txt', '\\\\host\\share\\a.png']) {
    assert.equal((await fetch(`${sidecarProc.baseUrl}/api/frame?path=${encodeURIComponent(badPath)}`)).status, 404);
  }
  frameMode = 'bad-mime';
  assert.equal((await fetch(`${sidecarProc.baseUrl}/api/frame?path=${encodeURIComponent('shots/fake.png')}`)).status, 404);

  // All POST requests rejected
  for (const p of ['/api/swarm', '/api/swarm/raw', '/api/frame', '/api/member/history', '/board/post']) {
    const r = await fetch(`${sidecarProc.baseUrl}${p}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    assert.ok(r.status === 404 || r.status === 405, `Expected 404/405 on POST ${p}, got ${r.status}`);
  }
});

// ---------------------------------------------------------------------------
// 4. Token Auto-Read/401 Rotation, Flags, Caps, Coalescing, Scope & Unchanged Preservation
// ---------------------------------------------------------------------------

test('token auto-read/401 rotation, urlHosts sanitization, caps, coalescing, unchanged member/convIds preservation, and clean 503 reporting', async (t) => {
  const tempDir = mkdtempSync(join(tmpdir(), 'hermes-sidecar-p3-'));
  t.after(() => rmSync(tempDir, { recursive: true, force: true }));
  const stateDir = join(tempDir, 'state');
  mkdirSync(stateDir, { recursive: true });
  const tokenPath = join(stateDir, 'internal_token');
  writeFileSync(tokenPath, 'tok-v1\n', 'utf-8');

  assert.equal(sidecar.resolveHttpToken({ HERMES_A2A_HTTP_TOKEN: 'env-tok' }, stateDir), 'env-tok');
  assert.equal(sidecar.resolveHttpToken({}, stateDir), 'tok-v1');

  let authCalls = 0;
  let mode = 'rotate-401';
  const mockSrv = createServer((req, res) => {
    const u = new URL(req.url, 'http://127.0.0.1');
    if (u.pathname === '/board') {
      if (mode === 'rotate-401') {
        authCalls += 1;
        if (req.headers.authorization !== 'Bearer tok-v2') {
          writeFileSync(tokenPath, 'tok-v2\n', 'utf-8');
          res.writeHead(401);
          res.end();
          return;
        }
        res.writeHead(200, { 'Content-Type': 'application/json', ETag: 'raw-7' });
        res.end(JSON.stringify({
          swarm: 'sw-p3',
          member: 'coordinator',
          primaryConversationId: 'conv-p3',
          conversationIds: ['conv-p3', 'conv-worker-3'],
          urlHosts: ['linear.app', 'BAD HOST!'],
          allowedFiles: { 'spec.md': 'file:///tmp/spec.md' },
          members: [{ name: 'coordinator', role: 'coordinator', status: 'waiting' }],
          messages: [],
        }));
        return;
      }
      if (mode === 'unscoped-unchanged') {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ unchanged: true, swarm: 'sw-unknown', etag: 'e1' }));
        return;
      }
      if (mode === 'oversized') {
        res.writeHead(200, { 'Content-Type': 'application/json', 'Content-Length': String(17 * 1024 * 1024) });
        res.end('{}');
        return;
      }
      if (mode === '503') {
        res.writeHead(503);
        res.end('busy');
        return;
      }
    }
    if (u.pathname === '/board/frame') {
      res.writeHead(200, { 'Content-Type': 'image/png', 'Content-Length': String(9 * 1024 * 1024) });
      res.end(PNG_1X1);
      return;
    }
    res.writeHead(404);
    res.end();
  });
  const port = await listenServer(mockSrv);
  t.after(() => closeServer(mockSrv));

  const cfg = sidecar.createSidecarConfig({
    HERMES_A2A_STATE_DIR: stateDir,
    HERMES_A2A_BOARD_URL: `http://127.0.0.1:${port}`,
    SWARM_OVERVIEW: 'false',
    ANTIGRAVITY_CONVERSATION_ID: 'conv-p3',
  });

  // 1) 401 token file rotation + ETag formatting + urlHosts validation + explicit flag override
  const sw = await sidecar.handleGetSwarm({}, cfg, { conversationId: 'conv-p3' });
  assert.equal(authCalls, 2);
  assert.equal(sw.etag, 'sw-p3|coordinator|raw-7');
  assert.equal(sw.builtinOverview, false);
  assert.deepEqual(sw.urlHosts, ['linear.app', 'docs.google.com']);

  // 2) 503 reports transientError:true, online:false, swarm:null (no stale lastGoodSwarmByConv cache)
  mode = '503';
  const err503 = await sidecar.handleGetSwarm({}, cfg, { conversationId: 'conv-p3' });
  assert.equal(err503.online, false);
  assert.equal(err503.transientError, true);
  assert.equal(err503.status, 503);
  assert.equal(err503.swarm, null);

  // 3) Unscoped unchanged:true fail-closed + oversized caps (502/413)
  mode = 'unscoped-unchanged';
  const unscoped = await sidecar.handleGetSwarm({ conversationId: 'conv-new', etag: 'e1' }, { ...cfg, conversationId: '' });
  assert.notEqual(unscoped.unchanged, true);
  assert.equal(unscoped.swarm, null);

  mode = 'oversized';
  const overSwarm = await sidecar.handleGetSwarm({}, cfg, { conversationId: 'conv-p3' });
  assert.equal(overSwarm.status, 502);

  const sdk = await sidecar.loadSidecarSdk();
  const overFrame = await sidecar.handleGetFrame({ path: 'shots/huge.png' }, cfg, { conversationId: 'conv-p3' }, sdk.Response);
  assert.equal(overFrame.status, 413);

  // 4) 3rd/worker conversationId & member preserved across unchanged:true and 304, + in-flight coalescing
  let upstreamCalls = 0;
  const workerConv = 'conv-worker-3';
  const unpinnedCfg = { ...cfg, conversationId: '' };
  const prime = await sidecar.handleGetSwarm({ conversationId: workerConv }, unpinnedCfg, {}, async () => new Response(JSON.stringify({
    swarm: 'sw-h3', primaryConversationId: 'conv-p3', conversationIds: ['conv-p3', workerConv], member: 'worker-3', etag: 'sw-h3|worker-3|v1', members: [], messages: [],
  }), { status: 200, headers: { 'Content-Type': 'application/json', ETag: 'sw-h3|worker-3|v1' } }));
  assert.equal(prime.member, 'worker-3');

  const fastUnch = await sidecar.handleGetSwarm({ conversationId: workerConv, etag: 'sw-h3|worker-3|v1' }, unpinnedCfg, {}, async () => new Response(JSON.stringify({
    unchanged: true, swarm: 'sw-h3', etag: 'sw-h3|worker-3|v1', primaryConversationId: 'conv-p3',
  }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  assert.equal(fastUnch.unchanged, true);
  assert.equal(fastUnch.member, 'worker-3');
  assert.equal(fastUnch.conversationIds.includes(workerConv), true);

  let release;
  const gate = new Promise((r) => { release = r; });
  const slowFetch = async () => {
    upstreamCalls += 1;
    await gate;
    return new Response(JSON.stringify({ swarm: 'sw-coal', primaryConversationId: 'conv-coal', member: 'coder', etag: 'e-c', members: [], messages: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  };
  const pending5 = Array.from({ length: 5 }, () => sidecar.handleGetSwarm({ conversationId: 'conv-coal' }, unpinnedCfg, {}, slowFetch));
  release();
  await Promise.all(pending5);
  assert.equal(upstreamCalls, 1, 'Overlapping identical handleGetSwarm calls must coalesce');

  // 5) readHtmlPage catches fs error -> 500
  const badUiDir = join(tempDir, 'bad_ui');
  mkdirSync(join(badUiDir, 'index.html'), { recursive: true });
  const htmlErr = await sidecar.readHtmlPage({ ...cfg, uiDir: badUiDir });
  assert.equal(htmlErr.status, 500);
});

// ---------------------------------------------------------------------------
// 5. /api/member/history + Real Python http_server.py Integration
// ---------------------------------------------------------------------------

test('GET /api/member/history validates params, forwards query params, and enforces 1:1 scope', async (t) => {
  const tempState = mkdtempSync(join(tmpdir(), 'hermes-sidecar-history-'));
  t.after(() => rmSync(tempState, { recursive: true, force: true }));

  const seen = [];
  let mode = 'ok';
  const upstreamServer = createServer((req, res) => {
    const reqUrl = new URL(req.url, 'http://127.0.0.1');
    seen.push({ pathname: reqUrl.pathname, searchParams: Object.fromEntries(reqUrl.searchParams.entries()), auth: req.headers.authorization || '' });
    if (reqUrl.pathname === '/board/member/history') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        ok: true,
        swarm: mode === 'mismatch' ? 'sw-other' : 'sw-hist',
        primaryConversationId: mode === 'mismatch' ? 'conv-other' : reqUrl.searchParams.get('conversationId'),
        member: reqUrl.searchParams.get('member'),
        state: 'waiting',
        messages: [{ id: 11, role: 'assistant', content: 'History payload ok' }],
      }));
      return;
    }
    res.writeHead(404);
    res.end();
  });
  const port = await listenServer(upstreamServer);
  t.after(() => closeServer(upstreamServer));

  const sidecarProc = await spawnSidecarProcess({
    HERMES_A2A_STATE_DIR: tempState,
    HERMES_A2A_BOARD_URL: `http://127.0.0.1:${port}`,
    HERMES_A2A_HTTP_TOKEN: 'hist-secret-token',
    ANTIGRAVITY_CONVERSATION_ID: '',
  });
  t.after(() => sidecarProc.stop());

  assert.equal((await fetch(`${sidecarProc.baseUrl}/api/member/history?member=backend`)).status, 400);
  assert.equal((await fetch(`${sidecarProc.baseUrl}/api/member/history?conversationId=conv-hist-1`)).status, 400);
  assert.equal(seen.length, 0);

  const okRes = await fetch(`${sidecarProc.baseUrl}/api/member/history?conversationId=conv-hist-1&member=backend&after_id=5&before_id=99&limit=50&subagent_session_id=sub-9`);
  assert.equal(okRes.status, 200);
  assert.equal((await okRes.json()).messages[0].content, 'History payload ok');
  assert.deepEqual(seen[0].searchParams, {
    conversationId: 'conv-hist-1', member: 'backend', after_id: '5', before_id: '99', limit: '50', subagent_session_id: 'sub-9',
  });
  assert.equal(seen[0].auth, 'Bearer hist-secret-token');

  mode = 'mismatch';
  const mismatchRes = await fetch(`${sidecarProc.baseUrl}/api/member/history?conversationId=conv-hist-1&member=backend`);
  assert.equal(mismatchRes.status, 403);
  assert.deepEqual((await mismatchRes.json()).messages, []);
});

test('Real Python http_server.py + runtime.py + SidecarApp end-to-end verifies /api/swarm (omitRaw), /api/swarm/raw, and /api/member/history', async (t) => {
  const cleanups = [];
  t.after(async () => { for (const fn of cleanups.reverse()) await fn(); });

  const tempDir = mkdtempSync(join(tmpdir(), 'hermes-real-py-hist-'));
  cleanups.push(() => rmSync(tempDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 }));

  const stateDir = join(tempDir, 'state');
  const hermesHome = join(tempDir, 'hermes_home');
  mkdirSync(stateDir, { recursive: true });
  mkdirSync(hermesHome, { recursive: true });

  const token = 'real-py-hist-token';
  const pyExe = resolvePythonExe();
  const pyDriver = join(tempDir, 'py_hist_driver.py');
  writeFileSync(
    pyDriver,
    `
import json, os, sqlite3, sys
from pathlib import Path

sys.path.insert(0, ${JSON.stringify(BRIDGE_DIR)})
import http_server, models, runtime

state_dir = Path(os.environ["HERMES_A2A_STATE_DIR"])
hermes_home = Path(os.environ["HERMES_HOME"])
db_path = hermes_home / "state.db"

con = sqlite3.connect(str(db_path))
con.execute(
    "CREATE TABLE sessions ("
    "id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT, "
    "input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, "
    "cache_write_tokens INTEGER, reasoning_tokens INTEGER, "
    "estimated_cost_usd REAL, actual_cost_usd REAL, model TEXT, model_config TEXT, "
    "message_count INTEGER, tool_call_count INTEGER, started_at REAL, ended_at REAL, "
    "billing_provider TEXT, billing_base_url TEXT, title TEXT)"
)
con.execute(
    "CREATE TABLE messages ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, timestamp REAL, "
    "content TEXT, reasoning TEXT, reasoning_content TEXT, display_metadata TEXT, "
    "tool_calls TEXT, tool_name TEXT, tool_call_id TEXT, compacted INTEGER)"
)
con.execute(
    "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ("hs-real-1", None, "cli", 1200, 400, 3000, 0, 80, 0.0, None, "test-model", "{}", 2, 1, 1795799100.0, None, "custom", "http://127.0.0.1", "Worker"),
)
con.execute(
    "INSERT INTO messages (session_id, role, timestamp, content, reasoning, reasoning_content, display_metadata, tool_calls, tool_name, tool_call_id, compacted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ("hs-real-1", "assistant", 1795799157.5, "Inspecting files", "Checking runtime", None, json.dumps({"reasoning_tokens": 25}), json.dumps([{"id": "tc-real-1", "name": "read_file", "arguments": {"path": "main.mjs"}}]), None, None, 0),
)
con.execute(
    "INSERT INTO messages (session_id, role, timestamp, content, reasoning, reasoning_content, display_metadata, tool_calls, tool_name, tool_call_id, compacted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ("hs-real-1", "tool", 1795799159.0, "ok", None, None, "{}", "[]", "read_file", "tc-real-1", 0),
)
con.commit()
con.close()

mgr = runtime.SwarmManager(state_dir=state_dir)
sid = "real-hist-swarm"
mgr.store.upsert_meta(
    sid,
    title="Real History Parity",
    workspace=${JSON.stringify(tempDir)},
    primary_conversation_id="conv-real-hist-prim",
)
rt = mgr.get_runtime(sid)
with rt._state_rlock:
    rt._tasks["task-real-1"] = {
        "id": "task-real-1",
        "contextId": "ctx-real-1",
        "status": {"state": models.TaskState.WORKING.value, "timestamp": models.now_iso()},
        "metadata": {
            "workerConfig": {"worker_name": "coder", "role": "worker", "model": "test-model"},
            "liveActivity": {"hermesSessionId": "hs-real-1", "tps": 18.2, "tpsEstimated": False},
            "tokens": {"pureInput": 1200, "cachedInput": 3000, "output": 400},
        },
    }
    rt._context_sessions["ctx-real-1"] = "hs-real-1"
rt._save_state()
mgr.board_service.upsert_member("coder", role="worker", state="working", task_id="task-real-1", swarm_id=sid)

ctrl = http_server.EmbeddedA2AHttpController(mgr)
url = ctrl.start(host="127.0.0.1", port=0)
print(json.dumps({"ready": True, "url": url}), flush=True)

for raw in sys.stdin:
    if raw.strip() == "quit":
        ctrl.stop()
        print(json.dumps({"ok": True}), flush=True)
        break
`,
    'utf-8',
  );

  const pyProc = spawn(pyExe, [pyDriver], {
    env: { ...process.env, HERMES_A2A_STATE_DIR: stateDir, HERMES_A2A_HTTP_TOKEN: token, HERMES_HOME: hermesHome },
    stdio: ['pipe', 'pipe', 'pipe'],
  });

  let pyStdoutBuf = '';
  let pyStderr = '';
  const bootMsg = await new Promise((resolveBoot, rejectBoot) => {
    const timer = setTimeout(() => rejectBoot(new Error(`Python hist driver timeout. stderr=${pyStderr}`)), 10000);
    pyProc.stdout.on('data', (chunk) => {
      pyStdoutBuf += chunk.toString('utf-8');
      const idx = pyStdoutBuf.indexOf('\n');
      if (idx >= 0) { clearTimeout(timer); resolveBoot(JSON.parse(pyStdoutBuf.slice(0, idx).trim())); }
    });
    pyProc.stderr.on('data', (c) => { pyStderr += c.toString('utf-8'); });
    pyProc.once('exit', (code) => { clearTimeout(timer); rejectBoot(new Error(`Python driver exited code=${code} stderr=${pyStderr}`)); });
  });
  cleanups.push(async () => {
    if (pyProc.exitCode === null) {
      try { pyProc.stdin.write('quit\n'); } catch {}
      await new Promise((r) => { const timer = setTimeout(() => { pyProc.kill(); r(); }, 2000); pyProc.once('exit', () => { clearTimeout(timer); r(); }); });
    }
  });
  assert.equal(bootMsg.ready, true);

  const sidecarProc = await spawnSidecarProcess({
    HERMES_A2A_STATE_DIR: stateDir,
    HERMES_A2A_BOARD_URL: bootMsg.url,
    HERMES_A2A_HTTP_TOKEN: token,
    ANTIGRAVITY_CONVERSATION_ID: 'conv-real-hist-prim',
  });
  cleanups.push(() => sidecarProc.stop());

  // 1) /api/swarm?omitRaw=1&tail=200 returns live swarm without bulky raw
  const swJson = await (await fetch(`${sidecarProc.baseUrl}/api/swarm?omitRaw=1&tail=200`)).json();
  assert.equal(swJson.online, true);
  assert.equal(swJson.swarm, 'real-hist-swarm');

  // 2) Lazy /api/swarm/raw?kind=board returns raw JSON string
  const rawRes = await fetch(`${sidecarProc.baseUrl}/api/swarm/raw?kind=board`);
  assert.equal(rawRes.status, 200);
  const rawJson = await rawRes.json();
  assert.equal(rawJson.ok, true);
  assert.equal(rawJson.kind, 'board');
  assert.equal(typeof rawJson.content, 'string');
  assert.match(rawJson.content, /coder/);

  // 3) /api/member/history returns 200 with real SQLite history
  const okRes = await fetch(`${sidecarProc.baseUrl}/api/member/history?member=coder&limit=10`);
  assert.equal(okRes.status, 200);
  const okJson = await okRes.json();
  assert.equal(okJson.ok, true);
  assert.equal(okJson.messages.length, 2);
  assert.equal(okJson.messages[0].content, 'Inspecting files');
});
