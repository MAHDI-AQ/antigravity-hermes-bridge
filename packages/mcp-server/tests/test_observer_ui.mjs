import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer, request as httpRequest } from 'node:http';
import { homedir, tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const BRIDGE_DIR = resolve(__dirname, '..');
const SIBLING_SIDECAR_DIR = resolve(BRIDGE_DIR, '..', 'antigravity-plugin', 'sidecars', 'swarm_board');
const SIDECAR_DIR = process.env.HERMES_SWARM_SIDECAR_DIR
  || (existsSync(SIBLING_SIDECAR_DIR)
    ? SIBLING_SIDECAR_DIR
    : join(homedir(), '.gemini', 'config', 'plugins', 'hermes-swarm', 'sidecars', 'swarm_board'));
const UI_DIR = join(SIDECAR_DIR, 'ui');
const MAIN_MJS_PATH = process.env.HERMES_SWARM_MAIN_MJS || join(SIDECAR_DIR, 'main.mjs');

if (!process.env.HERMES_SWARM_SIDECAR_SDK_PATH) {
  const sdkCandidates = [
    resolve(SIDECAR_DIR, '../../../../../antigravity/lib/node_modules/sidecar_sdk/index.mjs'),
    join(homedir(), '.gemini', 'antigravity', 'lib', 'node_modules', 'sidecar_sdk', 'index.mjs'),
  ];
  if (!sdkCandidates.some((c) => existsSync(c))) {
    const mockSdk = join(__dirname, 'mock_sidecar_sdk.mjs');
    if (existsSync(mockSdk)) process.env.HERMES_SWARM_SIDECAR_SDK_PATH = mockSdk;
  }
}

function resolvePythonExe() {
  if (process.env.HERMES_A2A_PYTHON && existsSync(process.env.HERMES_A2A_PYTHON)) return process.env.HERMES_A2A_PYTHON;
  const winVenv = join(BRIDGE_DIR, '.venv', 'Scripts', 'python.exe');
  if (existsSync(winVenv)) return winVenv;
  const nixVenv = join(BRIDGE_DIR, '.venv', 'bin', 'python');
  if (existsSync(nixVenv)) return nixVenv;
  return process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
}

async function loadPlaywright() {
  for (const pkg of ['playwright', 'playwright-core']) {
    try {
      const mod = await import(pkg);
      return mod.default || mod;
    } catch { /* try next */ }
  }
  const candidates = [];
  const npxCache = join(homedir(), 'AppData', 'Local', 'npm-cache', '_npx');
  if (existsSync(npxCache)) {
    for (const sub of readdirSync(npxCache)) {
      candidates.push(join(npxCache, sub, 'node_modules', 'playwright-core', 'index.js'));
      candidates.push(join(npxCache, sub, 'node_modules', 'playwright', 'index.js'));
    }
  }
  const linksDir = join(homedir(), 'AppData', 'Local', 'ms-playwright', '.links');
  if (existsSync(linksDir)) {
    for (const entry of readdirSync(linksDir)) {
      try { candidates.push(join(readFileSync(join(linksDir, entry), 'utf-8').trim(), 'index.js')); } catch { /* ignore */ }
    }
  }
  for (const c of candidates) {
    if (existsSync(c)) {
      const mod = await import(pathToFileURL(c).href);
      return mod.default || mod;
    }
  }
  throw new Error('Playwright package could not be resolved');
}

function findBrowserExecutable() {
  for (const p of [
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ]) {
    if (existsSync(p)) return p;
  }
  return undefined;
}

async function launchBrowser(pw) {
  try {
    return await pw.chromium.launch({ headless: true });
  } catch {
    const executablePath = findBrowserExecutable();
    if (!executablePath) throw new Error('No Chromium executable available');
    return await pw.chromium.launch({ headless: true, executablePath });
  }
}

const CHROMIUM_UNSAFE_PORTS = new Set([1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080]);
async function listenServer(server) {
  for (let i = 0; i < 8; i++) {
    const port = await new Promise((res, rej) => {
      server.once('error', rej);
      server.listen(0, '127.0.0.1', () => { server.removeListener('error', rej); res(server.address().port); });
    });
    if (!CHROMIUM_UNSAFE_PORTS.has(port)) return port;
    await closeServer(server);
  }
  throw new Error('Failed to bind Chromium-safe port');
}
function closeServer(server) {
  return new Promise((res) => {
    if (!server) return res();
    server.closeAllConnections?.();
    server.close(() => res());
  });
}

async function spawnSidecarProcess(extraEnv = {}) {
  const env = {
    ...process.env,
    ANTIGRAVITY_LS_ADDRESS: 'http://127.0.0.1:1',
    ANTIGRAVITY_CSRF_TOKEN: 'test-csrf-token',
    ANTIGRAVITY_PROJECT_ID: 'test-project-id',
    ANTIGRAVITY_SIDECAR_WEB_PORT: '0',
    ...extraEnv,
  };
  if (extraEnv.ANTIGRAVITY_CONVERSATION_ID === undefined) delete env.ANTIGRAVITY_CONVERSATION_ID;
  const child = spawn(process.execPath, [MAIN_MJS_PATH], { env, stdio: ['ignore', 'pipe', 'pipe'] });
  let stdout = '', stderr = '';
  const port = await new Promise((resolvePort, rejectPort) => {
    const timer = setTimeout(() => rejectPort(new Error(`Sidecar timeout. stdout=${stdout} stderr=${stderr}`)), 10000);
    child.stdout.on('data', (c) => {
      stdout += c.toString('utf-8');
      const m = /listening on 127\.0\.0\.1:(\d+)/.exec(stdout);
      if (m) { clearTimeout(timer); resolvePort(Number(m[1])); }
    });
    child.stderr.on('data', (c) => { stderr += c.toString('utf-8'); });
    child.once('exit', (code, sig) => { clearTimeout(timer); rejectPort(new Error(`Sidecar exited code=${code} sig=${sig} stderr=${stderr}`)); });
  });
  return {
    child,
    port,
    baseUrl: `http://127.0.0.1:${port}`,
    stop: async () => {
      if (child.exitCode === null && child.signalCode === null) {
        child.kill();
        await new Promise((r) => { const tm = setTimeout(() => { try { child.kill('SIGKILL'); } catch {} r(); }, 1500); child.once('exit', () => { clearTimeout(tm); r(); }); });
      }
      child.unref();
    },
  };
}

function createSubpathProxy(targetPort, subpathPrefix) {
  const proxyLeaks = [];
  const server = createServer((req, res) => {
    const reqUrl = new URL(req.url, 'http://127.0.0.1');
    if (!reqUrl.pathname.startsWith(subpathPrefix)) {
      proxyLeaks.push(reqUrl.pathname);
      res.writeHead(404, { 'Content-Type': 'text/plain' });
      res.end(`Subpath escape blocked: ${reqUrl.pathname}`);
      return;
    }
    const stripped = reqUrl.pathname.slice(subpathPrefix.length) || '/';
    const fwd = httpRequest(
      { hostname: '127.0.0.1', port: targetPort, path: `${stripped}${reqUrl.search}`, method: req.method, headers: req.headers },
      (upRes) => { res.writeHead(upRes.statusCode || 502, upRes.headers); upRes.pipe(res); },
    );
    fwd.on('error', (err) => { res.writeHead(502); res.end(String(err)); });
    req.pipe(fwd);
  });
  return { server, proxyLeaks };
}

function parseRgb(colorStr) {
  const s = String(colorStr || '').trim();
  const hex = s.match(/^#([0-9a-f]{6})$/i);
  if (hex) {
    const n = parseInt(hex[1], 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }
  const m = s.match(/[\d.]+/g);
  return m && m.length >= 3 ? m.slice(0, 3).map(Number) : [0, 0, 0];
}
function relLuminance([r, g, b]) {
  const f = (v) => { const s = v / 255; return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4; };
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
}
function contrastRatio(fgStr, bgStr) {
  const l1 = relLuminance(parseRgb(fgStr)), l2 = relLuminance(parseRgb(bgStr));
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

/**
 * Spawns a real Python EmbeddedA2AHttpController + SwarmManager + SQLite state.db
 * and returns JSON-line RPC helpers (post_message, quit) so Playwright tests run
 * against the real backend contract with zero mocked /api/swarm responses.
 */
async function startRealBackend(tempDir, token, convId) {
  const stateDir = join(tempDir, 'state');
  const hermesHome = join(tempDir, 'hermes_home');
  mkdirSync(stateDir, { recursive: true });
  mkdirSync(hermesHome, { recursive: true });

  const driverPath = join(tempDir, 'real_ui_backend.py');
  writeFileSync(
    driverPath,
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
    ("hs-coder-1", None, "cli", 1800, 620, 9200, 0, 120, 0.04, None, "openrouter/qwen/qwen3-coder", "{}", 7, 3, 1795799100.0, None, "openrouter", "http://127.0.0.1", "Coder Worker"),
)
con.execute(
    "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ("hs-sub-1", "hs-coder-1", "subagent", 400, 180, 1200, 0, 20, 0.01, None, "flash-lite", "{}", 2, 0, 1795799120.0, None, "openrouter", "http://127.0.0.1", "Schema Auditor"),
)
con.execute(
    "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ("hs-rev-1", None, "cli", 600, 200, 2400, 0, 0, 0.01, None, "claude-sonnet-4", "{}", 2, 0, 1795799110.0, None, "anthropic", "http://127.0.0.1", "Reviewer"),
)

coder_msgs = [
    ("hs-coder-1", "user", 1795799101.0, "[SYSTEM / ROLE]\\nYou are coder in Hermes swarm.\\n\\n[TASK]\\nImplement single-scroll responsive layout.", None, None, "{}", "[]", None, None, 0),
    ("hs-coder-1", "assistant", 1795799103.0, "", "Checking styles and running test suite", None, json.dumps({"reasoning_tokens": 42}),
     json.dumps([
       {"id": "tc-1", "name": "edit_file", "arguments": json.dumps({"path": "ui/styles.css", "old_string": "a", "new_string": "a\\nb\\nc"})},
       {"id": "tc-2", "name": "bash", "arguments": json.dumps({"command": "node --test"})},
       {"id": "tc-3", "name": "post_message", "arguments": json.dumps({"text": "@coordinator Ready for review"})},
     ]), None, None, 0),
    ("hs-coder-1", "tool", 1795799104.0, json.dumps({"ok": True, "added": 3, "deleted": 1}), None, None, "{}", "[]", "edit_file", "tc-1", 0),
    ("hs-coder-1", "tool", 1795799105.0, "Error: flaky port check\\n" + "\\n".join(f"trace line {i}" for i in range(1, 24)), None, None, "{}", "[]", "bash", "tc-2", 0),
    ("hs-coder-1", "tool", 1795799106.0, json.dumps({"ok": True, "seq": 2}), None, None, "{}", "[]", "post_message", "tc-3", 0),
    ("hs-coder-1", "assistant", 1795799108.0, "Completed layout overhaul and posted #2 on the board.", None, None, "{}", "[]", None, None, 0),
    ("hs-coder-1", "user", 1795799112.0, "[Board @mention wakeup] Read new board posts with read_board.\\n\\nPlease double-check sticky headers.", None, None, "{}", "[]", None, None, 0),
]
for row in coder_msgs:
    con.execute("INSERT INTO messages (session_id, role, timestamp, content, reasoning, reasoning_content, display_metadata, tool_calls, tool_name, tool_call_id, compacted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)

con.execute("INSERT INTO messages (session_id, role, timestamp, content, reasoning, reasoning_content, display_metadata, tool_calls, tool_name, tool_call_id, compacted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ("hs-sub-1", "user", 1795799121.0, "Audit CSS contrast tokens", None, None, "{}", "[]", None, None, 0))
con.execute("INSERT INTO messages (session_id, role, timestamp, content, reasoning, reasoning_content, display_metadata, tool_calls, tool_name, tool_call_id, compacted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ("hs-sub-1", "assistant", 1795799125.0, "Subagent verified AA contrast >= 5.0:1.", None, None, "{}", "[]", None, None, 0))

con.execute("INSERT INTO messages (session_id, role, timestamp, content, reasoning, reasoning_content, display_metadata, tool_calls, tool_name, tool_call_id, compacted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ("hs-rev-1", "user", 1795799111.0, "Review PR diffs", None, None, "{}", "[]", None, None, 0))
con.execute("INSERT INTO messages (session_id, role, timestamp, content, reasoning, reasoning_content, display_metadata, tool_calls, tool_name, tool_call_id, compacted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ("hs-rev-1", "assistant", 1795799115.0, "Reviewer verified zero regressions.", None, None, "{}", "[]", None, None, 0))
con.commit()
con.close()

mgr = runtime.SwarmManager(state_dir=state_dir)
sid = "real-ui-swarm"
mgr.store.upsert_meta(
    sid,
    title="Phase 5A Real UI Verification",
    workspace=${JSON.stringify(tempDir)},
    primary_conversation_id=${JSON.stringify(convId)},
    coordinator_conversation_id=${JSON.stringify(convId)},
)
mgr.board_service.set_plan(
    {
        "goal": {"title": "Verify single-scroll responsive UI", "line": "Full Phase 5A verification"},
        "threads": [{"id": "th-ui", "title": "Board UI", "goal": "Single scroll & inspector", "tasks": ["coder", "reviewer"]}],
        "tasks": {"coder": "Overhaul responsive board UI", "reviewer": "Verify accessibility and contrast"},
    },
    swarm_id=sid,
)
mgr.board_service.channel_action("create", channel="backend", topic="API & sidecar", actor="coordinator", swarm_id=sid)

rt = mgr.get_runtime(sid)
with rt._state_rlock:
    rt._tasks["task-coder"] = {
        "id": "task-coder",
        "contextId": "ctx-coder",
        "status": {"state": models.TaskState.WORKING.value, "timestamp": models.now_iso()},
        "metadata": {
            "workerConfig": {"worker_name": "coder", "role": "worker", "model": "openrouter/qwen/qwen3-coder", "provider": "openrouter"},
            "liveActivity": {
                "hermesSessionId": "hs-coder-1",
                "tps": 42.5,
                "tpsEstimated": False,
                "steps": 7,
                "toolCalls": 3,
                "currentTool": {"name": "edit_file", "preview": "ui/styles.css"},
                "recentTools": [{"name": "edit_file", "preview": "ui/styles.css", "status": "ok", "durationMs": 420}],
                "subagents": [
                    {"id": "hs-sub-1", "sessionId": "hs-sub-1", "name": "schema-auditor", "task": "Audit CSS contrast tokens", "status": "working", "model": "flash-lite", "steps": 2, "tps": 64.0},
                    {"id": "hs-sub-2", "sessionId": "hs-sub-2", "name": "scroll-checker", "task": "Verify sticky bars", "status": "completed", "model": "flash-lite", "steps": 1},
                ],
            },
            "tokens": {"pureInput": 1800, "cachedInput": 9200, "output": 620, "totalProcessed": 11620, "contextUsed": 48000, "contextLimit": 128000, "contextPct": 37.5},
        },
    }
    rt._context_sessions["ctx-coder"] = "hs-coder-1"
    rt._tasks["task-rev"] = {
        "id": "task-rev",
        "contextId": "ctx-rev",
        "status": {"state": models.TaskState.INPUT_REQUIRED.value, "timestamp": models.now_iso()},
        "metadata": {
            "workerConfig": {"worker_name": "reviewer", "role": "worker", "model": "anthropic/claude-sonnet-4", "provider": "anthropic"},
            "liveActivity": {"hermesSessionId": "hs-rev-1", "tps": 28.0, "steps": 3, "toolCalls": 1},
            "tokens": {"pureInput": 600, "cachedInput": 2400, "output": 200, "totalProcessed": 3200, "contextUsed": 16000, "contextLimit": 200000, "contextPct": 8.0},
        },
    }
    rt._context_sessions["ctx-rev"] = "hs-rev-1"
rt._save_state()

mgr.board_service.upsert_member("coordinator", role="coordinator", tier=1, state="working", model="claude-opus-4-6", provider="antigravity", runtime="antigravity", conversation_id=${JSON.stringify(convId)}, swarm_id=sid)
mgr.board_service.upsert_member("architect", role="specialist", tier=2, state="waiting", model="gemini-pro", provider="antigravity", runtime="antigravity", conversation_id="conv-other-ide-99", swarm_id=sid)
mgr.board_service.upsert_member("coder", role="worker", state="working", task_id="task-coder", model="openrouter/qwen/qwen3-coder", provider="openrouter", swarm_id=sid)
mgr.board_service.upsert_member("reviewer", role="worker", state="waiting", task_id="task-rev", model="anthropic/claude-sonnet-4", provider="anthropic", swarm_id=sid)
mgr.board_service.upsert_member("old-bot", role="worker", state="killed", killed=True, model="legacy-mini", swarm_id=sid)
for i in range(1, 14):
    mgr.board_service.upsert_member(f"worker-pad-{i}", role="worker", state="waiting", model="qwen3-mini", swarm_id=sid)

mgr.board_service.post_message(sender="coordinator", summary="@coder @reviewer Kickoff responsive single-scroll overhaul.\\n\\nSecond paragraph checking spacing.", swarm_id=sid)
mgr.board_service.post_message(sender="coder", summary="@coordinator Posted initial layout pass.\\n\\n" + "\\n\\n".join([f"Paragraph {k}: verifying clamp and multi-paragraph margins cleanly." for k in range(1, 9)]), channel="backend", swarm_id=sid)
mgr.board_service.post_message(sender="reviewer", summary="@coder Reviewed #1 and #2 — contrast looks crisp.", swarm_id=sid)
for i in range(4, 24):
    mgr.board_service.post_message(sender="coder" if i % 2 == 0 else "reviewer", summary=f"Progress update {i} for scroll verification.\\n\\nFollow-up detail line {i}.", swarm_id=sid)

ctrl = http_server.EmbeddedA2AHttpController(mgr)
url = ctrl.start(host="127.0.0.1", port=0)
print(json.dumps({"ready": True, "url": url}), flush=True)

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    if line == "quit":
        ctrl.stop()
        print(json.dumps({"ok": True}), flush=True)
        break
    cmd = json.loads(line)
    if cmd.get("op") == "post":
        res = mgr.board_service.post_message(sender=cmd["agent"], summary=cmd["text"], swarm_id=sid)
        print(json.dumps({"ok": True, "seq": res.get("seq")}), flush=True)
`,
    'utf-8',
  );

  const proc = spawn(resolvePythonExe(), [driverPath], {
    env: { ...process.env, HERMES_A2A_STATE_DIR: stateDir, HERMES_A2A_HTTP_TOKEN: token, HERMES_HOME: hermesHome },
    stdio: ['pipe', 'pipe', 'pipe'],
  });

  let stdoutBuf = '', stderr = '';
  let lineWaiter = null;
  const lineQueue = [];
  proc.stdout.on('data', (chunk) => {
    stdoutBuf += chunk.toString('utf-8');
    let nl;
    while ((nl = stdoutBuf.indexOf('\n')) >= 0) {
      const line = stdoutBuf.slice(0, nl).trim();
      stdoutBuf = stdoutBuf.slice(nl + 1);
      if (!line) continue;
      if (lineWaiter) { const w = lineWaiter; lineWaiter = null; w.resolve(JSON.parse(line)); }
      else lineQueue.push(JSON.parse(line));
    }
  });
  proc.stderr.on('data', (c) => { stderr += c.toString('utf-8'); });

  const nextLine = () => new Promise((resolveLine, rejectLine) => {
    if (lineQueue.length) return resolveLine(lineQueue.shift());
    const tm = setTimeout(() => rejectLine(new Error(`Python backend timeout. stderr=${stderr}`)), 10000);
    lineWaiter = { resolve: (v) => { clearTimeout(tm); resolveLine(v); } };
    proc.once('exit', (code) => { clearTimeout(tm); rejectLine(new Error(`Python backend exited code=${code} stderr=${stderr}`)); });
  });

  const boot = await nextLine();
  assert.equal(boot.ready, true);

  return {
    stateDir,
    url: boot.url,
    postMessage: async (agent, text) => {
      proc.stdin.write(`${JSON.stringify({ op: 'post', agent, text })}\n`);
      return await nextLine();
    },
    stop: async () => {
      if (proc.exitCode === null && proc.signalCode === null) {
        try { proc.stdin.write('quit\n'); proc.stdin.end(); } catch { /* ignore */ }
        await new Promise((r) => { const tm = setTimeout(() => { try { proc.kill('SIGKILL'); } catch {} r(); }, 1500); proc.once('exit', () => { clearTimeout(tm); r(); }); });
      }
      proc.unref();
    },
  };
}

// ---------------------------------------------------------------------------
// 1. Static layout, pure-rem, WCAG-AA, and anti-bloat contract checks
// ---------------------------------------------------------------------------
test('UI static contracts: single-scroll, pure rem in hive.css, overflow-x:clip, WCAG-AA, zero dead chrome', () => {
  const html = readFileSync(join(UI_DIR, 'index.html'), 'utf-8');
  const styles = readFileSync(join(UI_DIR, 'styles.css'), 'utf-8');
  const hiveCss = readFileSync(join(UI_DIR, 'hive.css'), 'utf-8');
  const appJs = readFileSync(join(UI_DIR, 'app.js'), 'utf-8');
  const hiveJs = readFileSync(join(UI_DIR, 'hive.js'), 'utf-8');

  assert.doesNotMatch(html, /telemetry-strip|agent-live-foot|fonts\.googleapis\.com/i);
  assert.doesNotMatch(styles, /html\s*\{[^}]*overflow:\s*hidden/);
  assert.doesNotMatch(styles, /body\s*\{[^}]*height:\s*100%[^}]*overflow:\s*hidden/);
  assert.doesNotMatch(styles, /content-visibility:\s*auto/);
  assert.match(styles, /--sw-fg-faint:\s*#808896\b/i);
  assert.match(styles, /@container\s+board\s*\(max-width:\s*440px\)/);
  assert.match(styles, /\.feed\s+\.msg-body\s+p\s*\{[^}]*margin:\s*0\s+0\s+0\.5em/);

  assert.match(hiveCss, /\.pane\s+\.o2\s*\{[^}]*overflow-x:\s*clip/);
  assert.doesNotMatch(hiveCss, /\.pane\s+\.o2\s*\{[^}]*overflow-x:\s*hidden/);
  assert.match(hiveCss, /\.pane\s+\.hv-svg\s*\{[^}]*overflow:\s*visible/);
  assert.match(hiveCss, /\.pane\s+\.hv-nm\s*\{[^}]*max-width:\s*5\.5rem/);
  assert.doesNotMatch(hiveCss, /font-size:\s*\d+(?:\.\d+)?px/, 'hive.css must use pure rem font sizes');
  assert.match(hiveCss, /@container\s+board\s*\(max-width:\s*440px\)/);

  const appCode = appJs.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:\\])\/\/.*$/gm, '$1');
  assert.match(appCode, /const\s+isHidden\s*=\s*\(\)\s*=>/);
  assert.match(appCode, /insertAdjacentHTML\('beforeend'/);
  assert.doesNotMatch(appCode, /setInterval\s*\(/, '5s unconditional renderMeta interval must stay removed');
  assert.equal((appCode.match(/sanitizeView\(/g) || []).length, 2, 'sanitizeView should only be defined once and called once in ingest()');
  assert.doesNotMatch(appCode, /openAgentTabs|renderAgentTabs|tab-agent-dot|agent-live-foot|telemetry-strip/);
  assert.doesNotMatch(hiveJs, /addEventListener\('wheel'/, 'hive.js must not hijack Ctrl+Wheel zoom');
});

// ---------------------------------------------------------------------------
// 2-6. Real Python http_server.py + SidecarApp Playwright E2E Suite
// ---------------------------------------------------------------------------
test('Real Python http_server.py + SidecarApp Playwright E2E: single-scroll, zoom/sticky/AA, O(delta), isHidden, Master-Detail Inspector, Graph & subpath parity', async (t) => {
  const cleanups = [];
  t.after(async () => {
    for (let i = cleanups.length - 1; i >= 0; i--) {
      try { await cleanups[i](); } catch { /* ignore cleanup error */ }
    }
  });

  const tempDir = mkdtempSync(join(tmpdir(), 'hermes-ui-e2e-'));
  cleanups.push(() => rmSync(tempDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 }));

  const pw = await loadPlaywright();
  const browser = await launchBrowser(pw);
  cleanups.push(() => browser.close());

  const token = 'ui-e2e-token';
  const convId = 'conv-prim-e2e';
  const backend = await startRealBackend(tempDir, token, convId);
  cleanups.push(() => backend.stop());

  const sidecarProc = await spawnSidecarProcess({
    HERMES_A2A_STATE_DIR: backend.stateDir,
    HERMES_A2A_BOARD_URL: backend.url,
    HERMES_A2A_HTTP_TOKEN: token,
    ANTIGRAVITY_CONVERSATION_ID: convId,
  });
  cleanups.push(() => sidecarProc.stop());

  const subpath = '/sidecar/ui-test';
  const { server: proxyServer, proxyLeaks } = createSubpathProxy(sidecarProc.port, subpath);
  const proxyPort = await listenServer(proxyServer);
  cleanups.push(() => closeServer(proxyServer));

  const rootUrl = `${sidecarProc.baseUrl}/?conversationId=${encodeURIComponent(convId)}`;
  const subpathUrl = `http://127.0.0.1:${proxyPort}${subpath}/?conversationId=${encodeURIComponent(convId)}`;

  async function openPage(opts) {
    const context = await browser.newContext(opts);
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    await page.route('**/_sidecar/get-conversation-metadata', (route) => route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ projectId: 'test-project-id' }),
    }));
    return { context, page };
  }

  // --- Subtest A: Root / + Subpath proxy, lazy /api/swarm/raw, centered vs fluid, AA contrast, unified badges ---
  await t.test('root + subpath parity, lazy raw, 820px vs fluid, WCAG-AA, unified badges', async () => {
    for (const [label, url] of [['root', rootUrl], ['subpath', subpathUrl]]) {
      const { context, page } = await openPage({ viewport: { width: 1280, height: 800 }, colorScheme: 'dark' });
      const errors = [];
      const reqUrls = [];
      page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
      page.on('console', (m) => { if (m.type() === 'error') errors.push(`console.error: ${m.text()}`); });
      page.on('request', (req) => reqUrls.push(req.url()));

      await page.goto(url, { waitUntil: 'domcontentloaded' });
      await page.waitForSelector('[data-testid="swarm-board"]:not(.hidden)');

      // 1-line header telemetry pulse (no global telemetry-strip wall)
      const pulseText = await page.locator('[data-testid="swarm-header-pulse"]').innerText();
      assert.match(pulseText, /active/i, `[${label}] header pulse shows active count`);
      assert.match(pulseText, /tok/i, `[${label}] header pulse shows tokens`);
      assert.match(pulseText, /t\/s/i, `[${label}] header pulse shows t/s`);
      assert.equal(await page.locator('#telemetry-strip').count(), 0);

      // Single-scroll root + readable 820px centered column on Overview/Members/Board vs fluid on Graph/Raw
      const layoutMetrics = await page.evaluate(() => {
        const h = getComputedStyle(document.documentElement);
        const b = getComputedStyle(document.body);
        const ov = document.getElementById('tab-overview').getBoundingClientRect();
        return { htmlOvY: h.overflowY, bodyOvY: b.overflowY, ovWidth: Math.round(ov.width) };
      });
      assert.notEqual(layoutMetrics.htmlOvY, 'hidden');
      assert.notEqual(layoutMetrics.bodyOvY, 'hidden');
      assert.ok(layoutMetrics.ovWidth <= 822 && layoutMetrics.ovWidth >= 700, `[${label}] Overview column width expected <=820px, got ${layoutMetrics.ovWidth}`);

      // Lazy /api/swarm/raw MUST NOT have been called yet!
      assert.equal(reqUrls.filter((u) => u.includes('/api/swarm/raw')).length, 0, `[${label}] /api/swarm/raw must not load before Raw tab opens`);

      // Check Raw tab is fluid 100% AND triggers lazy /api/swarm/raw
      await page.click('[data-testid="swarm-tab-raw"]');
      await page.waitForFunction(() => (document.getElementById('raw')?.textContent || '').includes('coder'));
      const rawW = await page.evaluate(() => Math.round(document.getElementById('tab-raw').getBoundingClientRect().width));
      assert.ok(rawW > 950, `[${label}] Raw tab must be fluid 100% width at 1280px, got ${rawW}`);
      assert.ok(reqUrls.some((u) => u.includes('/api/swarm/raw')), `[${label}] Raw tab must lazily fetch /api/swarm/raw`);

      // Check unified .model-pill + IDE ↗ / Hermes › badges & WCAG-AA contrast on dark + light themes
      await page.click('[data-testid="swarm-tab-members"]');
      await page.waitForSelector('.o2-mrow');
      const memberInfo = await page.evaluate(() => {
        const badges = [...document.querySelectorAll('[data-testid="swarm-runtime-badge"]')].map((e) => e.textContent.trim());
        const models = [...document.querySelectorAll('[data-testid="swarm-model-pill"]')].map((e) => e.textContent.trim());
        const tsEl = document.querySelector('.o2-mts') || document.querySelector('.o2-mmetrics');
        const tsColor = tsEl ? getComputedStyle(tsEl).color : '';
        return { badges, models, tsColor };
      });
      assert.ok(memberInfo.badges.includes('IDE ↗'), `[${label}] IDE ↗ badge missing`);
      assert.ok(memberInfo.badges.includes('Hermes ›'), `[${label}] Hermes › badge missing`);
      assert.ok(memberInfo.models.some((m) => m.includes('qwen3-coder')), `[${label}] unified model pill missing`);
      assert.ok(contrastRatio(memberInfo.tsColor, '#16171b') >= 4.5, `[${label}] dark faint contrast < 4.5:1 (${memberInfo.tsColor})`);

      // Retired section: retired worker uses muted grey + line-through (never red!)
      await page.click('.o2-mret');
      await page.waitForSelector('.o2-mrow.retired .o2-mauth');
      const retiredStyle = await page.evaluate(() => {
        const el = document.querySelector('.o2-mrow.retired .o2-mauth');
        const cs = getComputedStyle(el);
        return { deco: cs.textDecorationLine, color: cs.color };
      });
      assert.match(retiredStyle.deco, /line-through/);
      assert.notEqual(retiredStyle.color, 'rgb(224, 93, 93)', 'Retired member must never be red');

      // Light theme WCAG-AA contrast check
      await page.emulateMedia({ colorScheme: 'light' });
      await page.evaluate(() => { document.documentElement.dataset.theme = 'light'; });
      const lightFaint = await page.evaluate(() => getComputedStyle(document.querySelector('.o2-mts') || document.querySelector('.o2-mmetrics')).color);
      assert.ok(contrastRatio(lightFaint, '#ffffff') >= 4.5, `[${label}] light faint contrast < 4.5:1 (${lightFaint})`);

      assert.deepEqual(errors, [], `[${label}] unexpected errors: ${errors.join('; ')}`);
      await context.close();
    }
    assert.deepEqual(proxyLeaks, [], `Subpath proxy leaks detected: ${proxyLeaks.join(', ')}`);
  });

  // --- Subtest B: Responsive narrow (360px), 200% zoom, sticky .o2-mtop, keyboard .o2-mrow, multi-paragraph Board ---
  await t.test('360px narrow, 200% zoom, sticky .o2-mtop, keyboard .o2-mrow, Board spacing', async () => {
    const { context, page } = await openPage({ viewport: { width: 360, height: 640 }, colorScheme: 'dark' });
    await page.goto(rootUrl, { waitUntil: 'domcontentloaded' });
    await page.waitForSelector('[data-testid="swarm-board"]:not(.hidden)');

    // Check Members sticky .o2-mtop actually sticks when scrolling down!
    await page.click('[data-testid="swarm-tab-members"]');
    await page.waitForSelector('[data-testid="swarm-members-sticky-bar"]');
    const beforeSticky = await page.evaluate(() => {
      window.scrollTo(0, 600);
      return {
        scrollY: window.scrollY,
        headerBottom: Math.round(document.querySelector('.header').getBoundingClientRect().bottom),
        stickyTop: Math.round(document.querySelector('[data-testid="swarm-members-sticky-bar"]').getBoundingClientRect().top),
        overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      };
    });
    assert.ok(beforeSticky.scrollY > 200, 'Document should scroll on Members');
    assert.ok(Math.abs(beforeSticky.stickyTop - beforeSticky.headerBottom) <= 6, `Sticky .o2-mtop failed to stick: stickyTop=${beforeSticky.stickyTop} headerBottom=${beforeSticky.headerBottom}`);
    assert.ok(beforeSticky.overflowX <= 1, `360px Members horizontal overflow: ${beforeSticky.overflowX}px`);

    // Simulate 200% font-scale zoom (root font-size 32px): zero horizontal overflow and zero clipped pill text
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; window.scrollTo(0, 0); });
    const zoomCheck = await page.evaluate(() => {
      const overflowX = document.documentElement.scrollWidth - document.documentElement.clientWidth;
      const pills = [...document.querySelectorAll('.model-pill, .rt-badge')];
      const clipped = pills.filter((el) => el.scrollHeight > el.clientHeight + 3).length;
      return { overflowX, pillCount: pills.length, clipped };
    });
    assert.ok(zoomCheck.overflowX <= 1, `200% zoom horizontal overflow: ${zoomCheck.overflowX}px`);
    assert.ok(zoomCheck.pillCount > 0 && zoomCheck.clipped === 0, `200% zoom clipped ${zoomCheck.clipped}/${zoomCheck.pillCount} pills`);
    await page.evaluate(() => { document.documentElement.style.fontSize = ''; });

    // Multi-paragraph Board spacing restored
    await page.click('[data-testid="swarm-tab-feed"]');
    await page.waitForSelector('[data-testid="swarm-message"]');
    const paraMargin = await page.evaluate(() => {
      const p = document.querySelector('.feed .msg-body p');
      return p ? parseFloat(getComputedStyle(p).marginBottom) : 0;
    });
    assert.ok(paraMargin > 0, `Multi-paragraph Board margin-bottom must be >0, got ${paraMargin}`);

    // Keyboard accessibility: .o2-mrow has role="button" tabindex="0" and Enter opens Agent Inspector
    await page.click('[data-testid="swarm-tab-members"]');
    await page.waitForSelector('.o2-mrow[data-open-member="coder"]');
    const rowA11y = await page.evaluate(() => {
      const r = document.querySelector('.o2-mrow[data-open-member="coder"]');
      return { role: r?.getAttribute('role'), tabIndex: r?.getAttribute('tabindex') };
    });
    assert.equal(rowA11y.role, 'button');
    assert.equal(rowA11y.tabIndex, '0');
    await page.focus('.o2-mrow[data-open-member="coder"]');
    await page.keyboard.press('Enter');
    await page.waitForSelector('[data-testid="swarm-agent-pane"].active');
    assert.match(await page.locator('[data-testid="swarm-agent-header"]').innerText(), /@coder/);

    await context.close();
  });

  // --- Subtest C: O(delta) Board append + isHidden() 0x0 iframe guard ---
  await t.test('O(delta) Board append and isHidden() 0x0 pause/resume', async () => {
    const { context, page } = await openPage({ viewport: { width: 900, height: 700 }, colorScheme: 'dark' });
    let swarmPolls = 0;
    page.on('request', (req) => { if (req.url().includes('/api/swarm?')) swarmPolls++; });

    await page.setContent(`<!doctype html><html><body style="margin:0"><iframe id="sc" src="${rootUrl}&tab=feed" style="width:900px;height:700px;border:0"></iframe></body></html>`, { waitUntil: 'domcontentloaded' });
    const frame = page.frameLocator('#sc');
    await frame.locator('.msg[data-seq="1"]').waitFor();

    // Mark existing DOM node so we can prove incremental append NEVER rewrites innerHTML
    await frame.locator('.msg[data-seq="1"]').evaluate((el) => { el.__deltaPreserved = true; });
    const posted = await backend.postMessage('coder', '@coordinator Incremental delta append message!');
    assert.ok(posted.seq > 20);
    await frame.locator(`.msg[data-seq="${posted.seq}"]`).waitFor({ timeout: 6000 });
    const preserved = await frame.locator('.msg[data-seq="1"]').evaluate((el) => el.__deltaPreserved === true);
    assert.equal(preserved, true, 'Existing .msg[data-seq="1"] DOM node must be preserved on O(delta) append');

    // Collapse sidecar iframe to 0x0 (matches closed IDE sidecar pane): polls must halt immediately!
    await page.evaluate(() => { const f = document.getElementById('sc'); f.style.width = '0px'; f.style.height = '0px'; });
    await page.waitForTimeout(350);
    const pollsBefore = swarmPolls;
    await page.waitForTimeout(2100);
    assert.equal(swarmPolls, pollsBefore, `Expected 0 polls while 0x0 hidden, saw ${swarmPolls - pollsBefore}`);

    // Restore iframe -> wakeIfVisible() immediately resumes polling
    await page.evaluate(() => { const f = document.getElementById('sc'); f.style.width = '900px'; f.style.height = '700px'; });
    await page.waitForTimeout(600);
    assert.ok(swarmPolls > pollsBefore, 'Restoring iframe from 0x0 must wake polling');

    await context.close();
  });

  // --- Subtest D: Master-Detail Inspector, safe toggleConversation, subagent cache, selection clear, #seq jump & Graph edges ---
  await t.test('Master-Detail Inspector, safe toggleConversation, subagent cache, #seq jump, slim Graph & clickable edges', async () => {
    const { context, page } = await openPage({ viewport: { width: 1100, height: 760 }, colorScheme: 'dark' });
    await page.addInitScript(() => {
      window.__toggledConvs = [];
      const attach = () => {
        if (!window.sidecar) window.sidecar = {};
        if (!window.sidecar.ui) window.sidecar.ui = {};
        window.sidecar.ui.toggleConversation = (cid) => window.__toggledConvs.push(cid);
      };
      attach();
      window.addEventListener('DOMContentLoaded', attach);
    });

    await page.goto(`${rootUrl}&tab=members`, { waitUntil: 'domcontentloaded' });
    await page.waitForSelector('.o2-mrow[data-open-member="coordinator"]');

    // Zero .tab-agent tabs & zero nested <span role="button"> inside <button role="tab">
    assert.equal(await page.locator('.tab-agent').count(), 0);
    assert.equal(await page.locator('button[role="tab"] [role="button"]').count(), 0);

    // Clicking @coordinator (same convId as currentConv) MUST NOT call toggleConversation(currentConv)!
    await page.click('.o2-mrow[data-open-member="coordinator"]');
    await page.waitForSelector('[data-testid="swarm-agent-pane"].active');
    assert.deepEqual(await page.evaluate(() => window.__toggledConvs), [], 'Never call toggleConversation on currentConv()');

    // Return via breadcrumb back button -> click @architect (different IDE convId) -> DOES call toggleConversation!
    await page.click('[data-testid="swarm-agent-back"]');
    await page.waitForSelector('#tab-members.active');
    await page.click('.o2-mrow[data-open-member="architect"]');
    assert.deepEqual(await page.evaluate(() => window.__toggledConvs), ['conv-other-ide-99']);

    // Open @coder -> verify Master-Detail Inspector ergonomics
    await page.click('.o2-mrow[data-open-member="coder"]');
    await page.waitForSelector('[data-testid="swarm-agent-committed"] .ag-work-group');
    assert.equal(await page.locator('#agent-live-foot').count(), 0, 'Duplicate #agent-live-foot must not exist');
    const coderText = await page.locator('[data-testid="swarm-agent-pane"]').innerText();
    assert.match(coderText, /← Members/);
    assert.match(coderText, /@coder/);
    assert.match(coderText, /1 error/i, 'Work-group summary must surface nested tool error count');
    assert.match(coderText, /Board wakeup preamble|System \/ Role brief/i, 'Swarm preambles must auto-collapse');

    // Expand work-group -> verify post_message #2 link and line-clamped pre toggle
    await page.click('.ag-work-group > summary');
    await page.waitForSelector('[data-testid="ag-post-seq-link"]');
    assert.match(await page.locator('[data-testid="ag-post-seq-link"]').innerText(), /#2/);

    // Switch to Tier-3 subagent -> back to Main (instant cache, zero flash)
    await page.click('.agent-sub-pill[data-sub-id="hs-sub-1"]');
    await page.waitForFunction(() => (document.getElementById('agent-committed')?.textContent || '').includes('AA contrast'));
    await page.click('.agent-sub-pill[data-sub-id=""]');
    assert.match(await page.locator('[data-testid="swarm-agent-committed"]').innerText(), /Completed layout overhaul/);

    // Select text inside coder, switch to reviewer -> verify selection cleared & zero cross-agent DOM leak
    await page.evaluate(() => {
      const el = document.querySelector('#agent-committed .ag-reply');
      const r = document.createRange();
      r.selectNodeContents(el);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(r);
    });
    await page.click('[data-testid="swarm-agent-back"]');
    await page.click('.o2-mrow[data-open-member="reviewer"]');
    await page.waitForFunction(() => (document.getElementById('agent-committed')?.textContent || '').includes('zero regressions'));
    const revCommitted = await page.locator('[data-testid="swarm-agent-committed"]').innerText();
    assert.doesNotMatch(revCommitted, /Completed layout overhaul/, 'Cross-agent selection must never leak DOM into next worker');

    // Re-open coder and click post_message Board #2 ↗ jump link -> switches to Board & highlights #2
    await page.click('[data-testid="swarm-agent-back"]');
    await page.click('.o2-mrow[data-open-member="coder"]');
    await page.waitForSelector('[data-testid="ag-post-seq-link"]');
    await page.click('[data-testid="ag-post-seq-link"]');
    await page.waitForSelector('#tab-feed.active .msg[data-seq="2"]');

    // Graph tab: slim Live bar, Hive SVG overflow:visible & hv-nm 88px, clickable Mentions edges
    await page.click('[data-testid="swarm-tab-graph"]');
    await page.waitForSelector('.hv-svg');
    const graphChecks = await page.evaluate(() => {
      const controlsVisible = getComputedStyle(document.querySelector('[data-testid="swarm-replay-controls"]')).display !== 'none';
      const svgOv = getComputedStyle(document.querySelector('.hv-svg')).overflow;
      const nm = document.querySelector('.hv-nm');
      const nmMaxW = nm ? getComputedStyle(nm).maxWidth : '88px';
      return { controlsVisible, svgOv, nmMaxW };
    });
    assert.equal(graphChecks.controlsVisible, false, 'Replay controls must be hidden in slim Live mode');
    assert.equal(graphChecks.svgOv, 'visible', '.hv-svg must keep overflow: visible');
    assert.equal(graphChecks.nmMaxW, '88px', '.hv-nm must be widened to 88px (5.5rem)');

    // Clicking Replay reveals controls; clicking Live hides them again
    await page.click('[data-testid="swarm-replay-play"]');
    assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector('[data-testid="swarm-replay-controls"]')).display !== 'none'), true);
    await page.click('#replay-live');
    assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector('[data-testid="swarm-replay-controls"]')).display !== 'none'), false);

    // Mentions view: click curved edge midpoint coordinator -> coder filters Board From coordinator -> To coder!
    await page.click('#gview-mentions');
    await page.waitForSelector('[data-testid="swarm-graph-edge"][data-edge-from="coordinator"][data-edge-to="coder"] .edge-hit');
    const edgePt = await page.evaluate(() => {
      const path = document.querySelector('[data-testid="swarm-graph-edge"][data-edge-from="coordinator"][data-edge-to="coder"] .edge-hit');
      const pt = path.getPointAtLength(path.getTotalLength() / 2);
      const screen = pt.matrixTransform(path.getScreenCTM());
      return { x: screen.x, y: screen.y };
    });
    await page.mouse.click(edgePt.x, edgePt.y);
    await page.waitForSelector('#tab-feed.active');
    const filterVals = await page.evaluate(() => ({
      from: document.getElementById('f-agent').value,
      to: document.getElementById('f-mention').value,
    }));
    assert.deepEqual(filterVals, { from: 'coordinator', to: 'coder' });

    await context.close();
  });

  // --- Subtest E: Empty state renders cleanly when conversation has no swarm ---
  await t.test('empty state renders cleanly when conversation has no swarm', async () => {
    const emptySidecar = await spawnSidecarProcess({
      HERMES_A2A_STATE_DIR: backend.stateDir,
      HERMES_A2A_BOARD_URL: backend.url,
      HERMES_A2A_HTTP_TOKEN: token,
      ANTIGRAVITY_CONVERSATION_ID: 'conv-no-swarm-xyz',
    });
    cleanups.push(() => emptySidecar.stop());
    const { context, page } = await openPage({ viewport: { width: 420, height: 640 }, colorScheme: 'dark' });
    await page.goto(`${emptySidecar.baseUrl}/?conversationId=conv-no-swarm-xyz`, { waitUntil: 'domcontentloaded' });
    await page.waitForSelector('[data-testid="swarm-empty-state"]:not(.hidden)');
    assert.match(await page.locator('[data-testid="swarm-empty-title"]').innerText(), /No swarm/i);
    await context.close();
  });
});
