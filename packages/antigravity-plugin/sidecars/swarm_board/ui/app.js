/*
 * Read-only Swarm Board observer frontend.
 * Single-scroll document layout, O(delta) Board append, isHidden() lifecycle guard,
 * lazy ./api/swarm/raw loading, and Master-Detail Agent Inspector.
 * Uses only relative ./ URLs so root and subpath proxies both work cleanly.
 */
(() => {
  const ACTIVE_POLL_MS = 1000;
  const IDLE_POLL_MS = 3000;
  const TABS = ['overview', 'feed', 'members', 'graph', 'raw'];
  const TAB_LABELS = { overview: 'Overview', feed: 'Board', members: 'Members', graph: 'Graph', raw: 'Raw' };
  const $ = (id) => document.getElementById(id);

  const isHidden = () => document.hidden || window.innerWidth === 0 || window.innerHeight === 0;
  let wasHidden = isHidden();

  const state = {
    conv: null,
    swarm: null,
    view: 'loading', // loading | board | empty
    etag: '',
    snap: null,
    me: null,
    seenSeqs: new Set(),
    firstLoad: true,
    emptyStreak: 0,
    hiddenAgents: new Set(),
    channel: '',
    tab: 'feed',
    prevTab: 'members',
    activeAgent: '',
    tabChosen: false,
    graphView: 'hive',
    newEdgeKeys: new Set(),
    lastOk: 0,
    expanded: new Set(),
    rawKind: 'board',
    rawCache: {},
    rawLoading: '',
    stick: true,
    clampsDirty: false,
    feedWindow: 120,
    feedRender: null,
    agentTabData: {},
    agentDetailsOpen: new Set(),
    agentPollTimer: 0,
    agentPollAbort: null,
    agentOlderAbort: null,
    pollTimer: 0,
    polling: false,
    pollGen: 0,
    pollAbort: null,
    dirtyTabs: new Set(),
    pendingNewSeqs: new Set(),
    memberByName: new Map(),
    memberByLower: new Map(),
    memberGroupByLower: new Map(),
    msgBySeq: new Map(),
    msgById: new Map(),
    channelByNorm: new Map(),
  };
  if ('scrollRestoration' in history) history.scrollRestoration = 'manual';

  const LAST_HTML = new WeakMap();
  function setHtmlIfChanged(el, html) {
    if (!el) return false;
    const strHtml = String(html ?? '');
    if (LAST_HTML.get(el) === strHtml) return false;
    LAST_HTML.set(el, strHtml);
    el.innerHTML = strHtml;
    return true;
  }

  const params = new URLSearchParams(location.search);
  const initialTab = params.get('tab');
  const urlTabChosen = !!(initialTab && TABS.includes(initialTab));
  const currentConv = () => window.sidecar?.conversationId || params.get('conversationId') || '';

  async function getJson(path, { signal, timeoutMs = 8000 } = {}) {
    const f = window.sidecar?.fetch ? window.sidecar.fetch.bind(window.sidecar) : fetch;
    const ac = new AbortController();
    let rejectRace = null;
    const raceGuard = new Promise((_, reject) => { rejectRace = reject; });
    const onAbort = () => {
      const err = signal?.reason instanceof Error ? signal.reason : new Error(`${path}: aborted`);
      ac.abort(err);
      rejectRace?.(err);
    };
    if (signal) {
      if (signal.aborted) throw (signal.reason instanceof Error ? signal.reason : new Error(`${path}: aborted`));
      signal.addEventListener('abort', onAbort, { once: true });
    }
    const timer = setTimeout(() => {
      const err = new Error(`${path}: timeout`);
      ac.abort(err);
      rejectRace?.(err);
    }, timeoutMs);
    try {
      const res = await Promise.race([f(path, { method: 'GET', signal: ac.signal }), raceGuard]);
      if (res.status === 304) return { unchanged: true, etag: state.etag, swarm: state.swarm };
      if (!res.ok) throw new Error(`${path}: ${res.status}`);
      return await Promise.race([res.json(), raceGuard]);
    } finally {
      clearTimeout(timer);
      if (signal) signal.removeEventListener('abort', onAbort);
    }
  }

  // ---------- theme ----------
  const lightMq = typeof window.matchMedia === 'function' ? window.matchMedia('(prefers-color-scheme: light)') : null;
  let lastHostBg = null;
  let schemeProbe = null;
  function parseColorRgb(raw) {
    const s = String(raw || '').trim();
    const hex3 = /^#([0-9a-f]{3})$/i.exec(s);
    if (hex3) { const h = hex3[1]; return [parseInt(h[0] + h[0], 16) / 255, parseInt(h[1] + h[1], 16) / 255, parseInt(h[2] + h[2], 16) / 255]; }
    const hex6 = /^#([0-9a-f]{6})(?:[0-9a-f]{2})?$/i.exec(s);
    if (hex6) { const h = hex6[1]; return [parseInt(h.slice(0, 2), 16) / 255, parseInt(h.slice(2, 4), 16) / 255, parseInt(h.slice(4, 6), 16) / 255]; }
    const rgb = /^rgba?\(\s*([\d.]+)\s*[,\s]\s*([\d.]+)\s*[,\s]\s*([\d.]+)/i.exec(s);
    if (rgb) return [Number(rgb[1]) / 255, Number(rgb[2]) / 255, Number(rgb[3]) / 255];
    return null;
  }
  function syncScheme() {
    const hostBg = getComputedStyle(document.documentElement).getPropertyValue('--background').trim();
    if (hostBg && hostBg === lastHostBg && document.documentElement.dataset.theme) return;
    lastHostBg = hostBg || null;
    let theme;
    if (!hostBg) {
      theme = lightMq?.matches ? 'light' : 'dark';
    } else {
      let rgb = parseColorRgb(hostBg);
      if (!rgb) {
        if (!schemeProbe) {
          schemeProbe = document.createElement('span');
          schemeProbe.style.cssText = 'position:absolute;visibility:hidden;pointer-events:none;color:var(--background, #0e0e10)';
        }
        if (!schemeProbe.isConnected) document.documentElement.appendChild(schemeProbe);
        const c = getComputedStyle(schemeProbe).color;
        schemeProbe.remove();
        const nums = (c.match(/[\d.]+/g) || []).map(Number);
        if (nums.length < 3) return;
        const scale = c.startsWith('color(') ? 1 : 255;
        rgb = nums.slice(0, 3).map((v) => v / scale);
      }
      theme = (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) < 0.5 ? 'dark' : 'light';
    }
    if (document.documentElement.dataset.theme !== theme) document.documentElement.dataset.theme = theme;
  }
  let applyingTheme = false;
  let themeObserver = null;
  function applyTheme(vars) {
    if (applyingTheme) return;
    applyingTheme = true;
    try {
      if (vars && typeof vars === 'object') {
        for (const [k, v] of Object.entries(vars)) {
          if (typeof k === 'string' && k.startsWith('--') && typeof v === 'string') {
            document.documentElement.style.setProperty(k, v);
          }
        }
      }
      syncScheme();
      themeObserver?.takeRecords();
    } finally {
      applyingTheme = false;
    }
  }
  syncScheme();
  if (lightMq) {
    const onMq = () => { lastHostBg = null; applyTheme(); };
    if (typeof lightMq.addEventListener === 'function') lightMq.addEventListener('change', onMq);
    else if (typeof lightMq.addListener === 'function') lightMq.addListener(onMq);
  }
  themeObserver = new MutationObserver(() => { if (!applyingTheme) applyTheme(); });
  themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['style'] });
  window.addEventListener('message', (event) => {
    if (event.source !== window && event.source !== window.parent) return;
    if (event.data?.type === 'theme-change') applyTheme(event.data?.payload?.cssVariables);
  });

  // ---------- helpers ----------
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const STATUS_LABEL = { working: 'Active', waiting: 'Waiting', idle: 'Waiting', parked: 'Waiting', blocked: 'Blocked', waiting_on: 'Blocked', needs_you: 'Needs attention', done: 'Done', killed: 'Retired', retired: 'Retired', failed: 'Error', error: 'Error', stuck: 'Stuck' };
  const statusLabel = (st) => STATUS_LABEL[st] || st || '';
  const members = () => state.snap?.members || [];
  function rebuildIndexes(snap) {
    state.memberByName.clear(); state.memberByLower.clear(); state.memberGroupByLower.clear();
    state.msgBySeq.clear(); state.msgById.clear(); state.channelByNorm.clear();
    for (const m of snap?.members || []) {
      if (!m || !m.name) continue;
      state.memberByName.set(m.name, m);
      const low = m.name.toLowerCase();
      if (!state.memberByLower.has(low)) state.memberByLower.set(low, m);
      const match = low.match(/^(.+)-\d+$/);
      if (match) {
        let grp = state.memberGroupByLower.get(match[1]);
        if (!grp) { grp = []; state.memberGroupByLower.set(match[1], grp); }
        grp.push(m);
      }
    }
    for (const msg of snap?.messages || []) {
      if (!msg) continue;
      if (msg.seq != null) state.msgBySeq.set(Number(msg.seq), msg);
      const mid = msg.id ?? msg.messageId ?? msg.message_id;
      if (mid != null && mid !== '') state.msgById.set(String(mid), msg);
    }
    for (const c of Array.isArray(snap?.channels) ? snap.channels : []) {
      if (!c || !c.name) continue;
      state.channelByNorm.set(String(c.name).replace(/^#/, '').trim().toLowerCase(), c);
    }
  }
  const memberOf = (name) => state.memberByName.get(name) || members().find((m) => m.name === name);
  const memberByLower = (lower) => state.memberByLower.get(lower);
  const convIdOf = (m) => m?.conversationId || m?.conversation_id || '';
  const senderOf = (m) => m?.agent || m?.sender || '';
  const textOf = (m) => m?.text || m?.summary || '';
  const msgTypeOf = (m) => m?.type || m?.kind || 'post';
  const replyToOf = (m) => m?.replyTo ?? m?.reply_to ?? null;
  function resolveReplySeq(replyTo) {
    if (replyTo == null || replyTo === '') return null;
    if (typeof replyTo === 'number') return Number.isInteger(replyTo) && replyTo > 0 ? replyTo : null;
    const s = String(replyTo).trim();
    if (!s) return null;
    if (/^#?\d+$/.test(s)) { const n = Number(s.startsWith('#') ? s.slice(1) : s); return Number.isInteger(n) && n > 0 ? n : null; }
    const hit = state.msgById.get(s);
    const seq = Number(hit?.seq);
    return Number.isInteger(seq) && seq > 0 ? seq : null;
  }
  const channelMentionsOf = (m) => m?.channelMentions || m?.channel_mentions || [];
  const viaChannelOf = (m) => m?.viaChannel || m?.via_channel || [];

  const parseTime = (t) => (t ? Date.parse(String(t).replace(' ', 'T')) : NaN);
  function normalizeTsMs(raw) {
    if (raw == null || raw === '' || typeof raw === 'boolean') return NaN;
    if (typeof raw === 'number') return (!Number.isFinite(raw) || raw <= 0) ? NaN : (raw < 1e11 ? Math.round(raw * 1000) : Math.round(raw));
    const s = String(raw).trim();
    if (!s) return NaN;
    if (/^\d+(?:\.\d+)?$/.test(s)) { const n = Number(s); return (!Number.isFinite(n) || n <= 0) ? NaN : (n < 1e11 ? Math.round(n * 1000) : Math.round(n)); }
    const parsed = parseTime(s);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : NaN;
  }
  function normalizeAgentStatus(raw, killed = false) {
    if (killed) return 'killed';
    const s = String(raw || '').trim().toLowerCase().replace(/^(?:task_state_|member_state_)/, '');
    if (s === 'working' || s === 'active' || s === 'running' || s === 'busy' || s === 'in_progress') return 'working';
    if (s === 'killed' || s === 'retired' || s === 'stopped' || s === 'canceled' || s === 'cancelled' || s === 'terminated') return 'killed';
    if (s === 'failed' || s === 'error' || s === 'errored' || s === 'stuck') return 'failed';
    if (s === 'done' || s === 'completed') return 'done';
    if (s === 'blocked' || s === 'waiting_on' || s === 'needs_you') return 'blocked';
    return 'waiting';
  }
  function formatCurrentToolLabel(ct) {
    if (ct == null || ct === '') return '';
    if (typeof ct === 'string') return ct.trim().slice(0, 180);
    if (typeof ct === 'object') {
      const name = String(ct.name || ct.toolName || ct.tool || '').trim();
      const prev = String(ct.preview || ct.argsPreview || ct.target || '').trim();
      if (name && prev) return `${/^running\s+/i.test(name) ? name : `Running ${name}`}(${prev})`.slice(0, 180);
      if (name) return (/^running\s+/i.test(name) ? name : `Running ${name}`).slice(0, 180);
      if (prev) return prev.slice(0, 180);
    }
    return '';
  }
  const msgMs = (m) => (Number.isFinite(m?.ts) ? m.ts : normalizeTsMs(m?.timestampMs ?? m?.timestamp ?? m?.time));
  const isoTime = (ms) => (Number.isFinite(ms) ? new Date(ms).toISOString() : '');
  const sameDay = (a, b) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();

  const clockFormat = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' });
  const dayClockFormat = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  const fullFormat = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'medium' });
  function fmtClock(ms) { if (!Number.isFinite(ms)) return ''; const d = new Date(ms); return (sameDay(d, new Date()) ? clockFormat : dayClockFormat).format(d); }
  const fmtFull = (ms) => (Number.isFinite(ms) ? fullFormat.format(ms) : '');
  function fmtDur(ms) {
    const s = Math.max(0, Math.round((ms || 0) / 1000));
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`;
    return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}m`;
  }
  const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

  const ICON = {
    play: '<svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path class="fill" d="M5 3.6v8.8a.5.5 0 0 0 .76.43l7-4.4a.5.5 0 0 0 0-.86l-7-4.4A.5.5 0 0 0 5 3.6z"/></svg>',
    pause: '<svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><rect class="fill" x="4" y="3.5" width="2.75" height="9" rx=".75"/><rect class="fill" x="9.25" y="3.5" width="2.75" height="9" rx=".75"/></svg>',
    arrow: '<svg class="icon arrow" width="12" height="12" viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8h9.5M9 4.5 12.5 8 9 11.5"/></svg>',
    search: '<svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="4.25"/><path d="m10.25 10.25 3.25 3.25"/></svg>',
    inbox: '<svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 9.5 4 4a1 1 0 0 1 1-.75h6a1 1 0 0 1 1 .75l1.5 5.5v2.5a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1z"/><path d="M2.5 9.5h3l1 1.5h3l1-1.5h3"/></svg>',
  };

  function collapseRecipientGroups(names, roster = members()) {
    const set = new Set(names), groups = new Map();
    for (const mem of roster) {
      const match = mem.name.match(/^(.+)-\d+$/);
      if (!match) continue;
      if (!groups.has(match[1])) groups.set(match[1], []);
      groups.get(match[1]).push(mem.name);
    }
    const collapsed = new Set(), out = [];
    for (const n of names) {
      const match = n.match(/^(.+)-\d+$/);
      const prefix = match?.[1], group = prefix ? groups.get(prefix) : null;
      if (group && group.length >= 2 && group.every((g) => set.has(g))) {
        if (!collapsed.has(prefix)) { collapsed.add(prefix); out.push(prefix); }
      } else out.push(n);
    }
    return out;
  }

  function recipientsHtml(m) {
    const sender = senderOf(m), roster = members();
    const names = collapseRecipientGroups((m.mentions || []).filter((n) => n !== sender), roster);
    const parts = names.map((n) => {
      const hit = state.memberByName.get(n) || (state.memberGroupByLower.get(n.toLowerCase()) || [])[0] || null;
      return hit
        ? `<button type="button" class="msg-mention-btn" data-feed-member="${esc(hit.name)}" title="Open @${esc(hit.name)}">@${esc(n)}</button>`
        : `<span>@${esc(n)}</span>`;
    });
    for (const c of channelMentionsOf(m)) {
      const ch = normChan(c);
      parts.push(`<button type="button" class="msg-mention-btn channel" data-channel="${esc(ch)}" title="Show only #${esc(ch)}">@#${esc(ch)}</button>`);
    }
    if (m.all) parts.push('<span>@all</span>');
    return parts.length ? `<span class="msg-to">${ICON.arrow}${parts.join('')}</span>` : '';
  }

  function transformTextNodes(html, fn) {
    let skipPre = 0, skipA = 0, skipBtn = 0;
    return String(html).replace(/(<[^>]*>)|([^<]+)/g, (m, tag, text) => {
      if (tag) {
        if (/^<pre\b/i.test(tag)) skipPre++;
        else if (/^<\/pre\b/i.test(tag)) skipPre = Math.max(0, skipPre - 1);
        else if (/^<a\b/i.test(tag)) skipA++;
        else if (/^<\/a\b/i.test(tag)) skipA = Math.max(0, skipA - 1);
        else if (/^<button\b/i.test(tag)) skipBtn++;
        else if (/^<\/button\b/i.test(tag)) skipBtn = Math.max(0, skipBtn - 1);
        return tag;
      }
      return (skipPre || skipA || skipBtn) ? text : fn(text);
    });
  }

  const MENTION_RE = /(^|[^\p{L}\p{N}_-])@([\p{L}\p{N}_-]+)/gu;
  const CHANNEL_MENTION_RE = /(^|[^\p{L}\p{N}_-])@#([a-z][a-z0-9-]{0,23})(?![\p{L}\p{N}_-])/giu;
  function highlightChannelMentions(html) {
    if (!hasChannels()) return html;
    return transformTextNodes(html, (seg) => seg.replace(CHANNEL_MENTION_RE, (all, pre, name) => {
      const c = state.channelByNorm.get(name.toLowerCase());
      if (!c) return all;
      const tip = c.archived ? `#${normChan(c.name)} is archived: this addresses nobody` : `Everyone in #${normChan(c.name)}`;
      return `${pre}<button type="button" class="mention mention-btn channel${c.archived ? ' archived' : ''}" data-channel="${esc(normChan(c.name))}" title="${esc(tip)}">@#${name}</button>`;
    }));
  }
  function highlightMentions(html) {
    html = highlightChannelMentions(html);
    return transformTextNodes(html, (seg) => seg.replace(MENTION_RE, (all, pre, name) => {
      const lower = name.toLowerCase();
      if (lower === 'all') return `${pre}<span class="mention all">@${name}</span>`;
      const m = memberByLower(lower);
      if (m) return `${pre}<button type="button" class="mention mention-btn" data-feed-member="${esc(m.name)}" title="${esc(m.name)} · ${esc(statusLabel(m.status))}">@${name}</button>`;
      const group = state.memberGroupByLower.get(lower);
      if (group && group.length) return `${pre}<button type="button" class="mention mention-btn" data-feed-member="${esc(group[0].name)}" title="${esc(group.map((mem) => mem.name).join(', '))}">@${name}</button>`;
      return all;
    }));
  }

  const CITATION_RE = /(^|[^\p{L}\p{N}_&#/-])#([1-9]\d{0,8})(?![\p{L}\p{N}_-])/gu;
  function highlightCitations(html) {
    return transformTextNodes(html, (seg) => seg.replace(CITATION_RE, (all, pre, digits) => {
      const seq = Number(digits);
      if (!Number.isInteger(seq) || seq <= 0) return all;
      const target = state.msgBySeq.get(seq);
      const tip = target ? `Go to #${seq} (${senderOf(target)})` : `Go to #${seq}`;
      return `${pre}<button type="button" class="ref seq-ref" data-seq-ref="${seq}" data-ov-seq="${seq}" data-testid="swarm-seq-ref" title="${esc(tip)}">#${seq}</button>`;
    })).replace(/<code>(<button\b[^>]*\bseq-ref\b[^>]*>#[0-9]+<\/button>)<\/code>/g, '<code class="seq-ref-only">$1</code>');
  }

  function safeHttpsHref(raw) {
    if (typeof raw !== 'string') return '';
    const trimmed = raw.trim();
    if (!/^https:\/\//i.test(trimmed)) return '';
    try {
      const u = new URL(trimmed);
      if (u.protocol !== 'https:' || u.username || u.password) return '';
      return u.href;
    } catch { return ''; }
  }

  function md(rawSrc) {
    const rawStr = String(rawSrc || '').replace(/\x00/g, '').replace(/\r\n?/g, '\n');
    const src = rawStr.length > 120000 ? `${rawStr.slice(0, 120000)}\n\n… (truncated)` : rawStr;
    const lines = src.split('\n');
    let out = '', inCode = false, codeLang = '', code = [];
    const listStack = [];
    let bqLines = [];

    const inline = (rawText) => {
      const tokens = [];
      const hold = (html) => { const idx = tokens.length; tokens.push(html); return `\x00M${idx}\x00`; };
      let t = String(rawText || '');
      t = t.replace(/`([^`\n]+)`/g, (_, c) => hold(`<code>${esc(c)}</code>`));
      t = t.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (full, label, url) => {
        const href = safeHttpsHref(url);
        return href ? hold(`<a class="ag-md-link" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`) : full;
      });
      t = t.replace(/https:\/\/[^\s<>"'`]+/g, (rawUrl) => {
        let u = rawUrl, trail = '';
        while (u.length > 8 && /[.,;:!?\]}]/.test(u[u.length - 1])) { trail = u[u.length - 1] + trail; u = u.slice(0, -1); }
        while (u.endsWith(')') && (u.match(/\(/g) || []).length < (u.match(/\)/g) || []).length) { trail = ')' + trail; u = u.slice(0, -1); }
        const href = safeHttpsHref(u);
        return href ? hold(`<a class="ag-md-link" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(u)}</a>`) + trail : rawUrl;
      });
      let html = esc(t)
        .replace(/~~([^~\n]+)~~/g, '<del>$1</del>')
        .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
        .replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,;:!?]|$)/g, '$1<em>$2</em>');
      html = html.replace(/\x00M(\d+)\x00/g, (_, idx) => tokens[Number(idx)] ?? '');
      return highlightCitations(highlightMentions(html));
    };

    const closeLists = () => {
      while (listStack.length) {
        const top = listStack.pop();
        if (top.hasOpenLi) out += '</li>';
        out += `</${top.type}>`;
      }
    };
    const flushBq = () => {
      if (!bqLines.length) return;
      out += `<blockquote>${bqLines.map((l) => (l.trim() ? `<p>${inline(l)}</p>` : '')).join('')}</blockquote>`;
      bqLines = [];
    };
    const emitCodeBlock = () => {
      const lang = codeLang ? esc(codeLang) : 'text';
      out += `<div class="ag-codeblock" data-testid="ag-codeblock"><div class="ag-codehead"><span class="ag-codelang">${lang}</span><button type="button" class="ghost-btn sm ag-codecopy" data-copy-code>Copy</button></div><pre><code>${esc(code.join('\n'))}</code></pre></div>`;
      code = []; codeLang = ''; inCode = false;
    };
    const splitRow = (line) => {
      let s = line.trim();
      if (s.startsWith('|')) s = s.slice(1);
      if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1);
      return s.split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, '|'));
    };
    const isTableSep = (line) => /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/.test(line) || /^\s*\|\s*:?-{3,}:?\s*\|\s*$/.test(line);

    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      const fence = line.match(/^\s{0,3}```(.*)$/);
      if (fence) {
        if (inCode) emitCodeBlock();
        else { flushBq(); closeLists(); inCode = true; codeLang = fence[1].trim().split(/\s+/)[0] || ''; }
        continue;
      }
      if (inCode) { code.push(line); continue; }
      const bq = line.match(/^\s{0,3}>\s?(.*)$/);
      if (bq) { closeLists(); bqLines.push(bq[1]); continue; }
      flushBq();
      if (i + 1 < lines.length && line.includes('|') && isTableSep(lines[i + 1])) {
        closeLists();
        const headers = splitRow(line);
        const aligns = splitRow(lines[i + 1]).map((c) => (c.startsWith(':') && c.endsWith(':') ? 'center' : (c.endsWith(':') ? 'right' : 'left')));
        i += 1;
        const rows = [];
        while (i + 1 < lines.length && lines[i + 1].includes('|') && lines[i + 1].trim() && !/^\s{0,3}```/.test(lines[i + 1])) { i += 1; rows.push(splitRow(lines[i])); }
        const ths = headers.map((h, idx) => `<th style="text-align:${aligns[idx] || 'left'}">${inline(h)}</th>`).join('');
        const trs = rows.map((r) => `<tr>${headers.map((_, idx) => `<td style="text-align:${aligns[idx] || 'left'}">${inline(r[idx] || '')}</td>`).join('')}</tr>`).join('');
        out += `<div class="ag-table-wrap"><table class="ag-table"><thead><tr>${ths}</tr></thead>${trs ? `<tbody>${trs}</tbody>` : ''}</table></div>`;
        continue;
      }
      if (/^\s{0,3}(?:[-*_]\s*){3,}$/.test(line)) { closeLists(); out += '<hr>'; continue; }
      const h = line.match(/^\s{0,3}(#{1,6})\s+(.*)$/);
      if (h) { closeLists(); out += `<h${Math.min(6, h[1].length)}>${inline(h[2])}</h${Math.min(6, h[1].length)}>`; continue; }
      const li = line.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
      if (li) {
        const indent = li[1].replace(/\t/g, '  ').length, type = /\d+\./.test(li[2]) ? 'ol' : 'ul';
        while (listStack.length && indent < listStack[listStack.length - 1].indent) {
          const top = listStack.pop(); if (top.hasOpenLi) out += '</li>'; out += `</${top.type}>`;
        }
        if (!listStack.length || indent > listStack[listStack.length - 1].indent) { out += `<${type}>`; listStack.push({ type, indent, hasOpenLi: false }); }
        else if (listStack[listStack.length - 1].type !== type) {
          const top = listStack.pop(); if (top.hasOpenLi) out += '</li>'; out += `</${top.type}><${type}>`; listStack.push({ type, indent, hasOpenLi: false });
        } else if (listStack[listStack.length - 1].hasOpenLi) { out += '</li>'; listStack[listStack.length - 1].hasOpenLi = false; }
        out += `<li>${inline(li[3])}`; listStack[listStack.length - 1].hasOpenLi = true;
        continue;
      }
      closeLists();
      if (line.trim()) out += `<p>${inline(line)}</p>`;
    }
    if (inCode) emitCodeBlock();
    flushBq(); closeLists();
    return out;
  }

  // ---------- member opening (never call toggleConversation on currentConv()) ----------
  const canOpenConversation = () => !!window.sidecar?.ui?.toggleConversation;
  function isAntigravityMember(m, name = '') {
    const rt = String(m?.runtime || '').trim().toLowerCase();
    if (rt === 'antigravity') return true;
    const role = m ? roleOf(m) : '';
    if (role === 'coordinator' || role === 'primary') return true;
    const n = String(name || m?.name || m?.rawName || '').trim().toLowerCase();
    const leadLow = String(window.SwarmHive?.leadName || '').trim().toLowerCase();
    return n === 'coordinator' || (leadLow && n === leadLow);
  }
  function openConversation(convId) {
    const cid = String(convId || '').trim();
    if (!cid) return false;
    if (cid === currentConv()) {
      toast('Already viewing this conversation.');
      return false;
    }
    const remote = members().find((m) => convIdOf(m) === cid && m.local === false);
    if (remote) {
      toast(`${remote.name} runs on ${remote.host?.label || 'another machine'}; open it there.`);
      return false;
    }
    if (window.sidecar?.ui?.toggleConversation) {
      window.sidecar.ui.toggleConversation(cid);
      return true;
    }
    return false;
  }
  function openMember(name, subSessionId = '') {
    const leadName = window.SwarmHive?.leadName || 'coordinator';
    const target = name === 'coordinator' ? leadName : name;
    const m = memberOf(target) || memberByLower(String(target || '').toLowerCase());
    if (m && m.local === false) {
      const rCid = convIdOf(m);
      if (rCid && rCid !== currentConv()) return openConversation(rCid);
      toast(`${m.name} runs on ${m.host?.label || 'another machine'}; open it there.`);
      return;
    }
    if (!subSessionId && isAntigravityMember(m, target)) {
      const isCoord = target === leadName || target === 'coordinator' || m?.role === 'coordinator';
      const cid = convIdOf(m) || (isCoord ? (coordinatorConv() || primaryConv()) : '');
      if (isValidConvId(cid) && canOpenConversation() && cid !== currentConv()) {
        openConversation(cid);
        return;
      }
    }
    if (m || target) openAgentInspector(m ? m.name : target, subSessionId);
  }

  function targetsOf(m, expandAll, roster = members()) {
    const sender = senderOf(m);
    if (isRoleWorker(sender, roster)) return { direct: new Set(), viaAll: new Set() };
    const direct = new Set([...(m.mentions || []), ...viaChannelOf(m)].filter((n) => n !== sender && !isRoleWorker(n, roster)));
    const viaAll = new Set();
    if (m.all && expandAll) {
      for (const mem of roster) if (mem.name !== sender && !direct.has(mem.name) && !isRoleWorker(mem, roster)) viaAll.add(mem.name);
    }
    return { direct, viaAll };
  }

  // ---------- data loading & lifecycle ----------
  let agentsMarkup = '';
  const filterMarkup = new Map();

  function resetSwarm(id, { keepPoll = false } = {}) {
    if (!keepPoll) { state.pollGen++; state.pollAbort?.abort(); }
    stopAgentPoll();
    state.activeAgent = '';
    state.agentTabData = {};
    state.agentDetailsOpen.clear();
    setHtmlIfChanged($('agent-header'), '');
    if ($('agent-older')) { $('agent-older').innerHTML = ''; $('agent-older').classList.add('hidden'); }
    if ($('agent-committed')) { $('agent-committed').innerHTML = ''; delete $('agent-committed').dataset.agPaneKey; }
    if ($('agent-live-tail')) { $('agent-live-tail').innerHTML = ''; $('agent-live-tail').classList.add('hidden'); }
    if (state.tab === 'agent') selectTab('feed');
    state.swarm = id;
    state.etag = '';
    state.snap = null;
    state.emptyStreak = 0;
    state.seenSeqs.clear();
    state.hiddenAgents.clear();
    state.channel = '';
    state.expanded.clear();
    state.dirtyTabs.clear();
    state.pendingNewSeqs.clear();
    state.rawCache = {};
    state.rawLoading = '';
    state.feedRender = null;
    state.clampsDirty = false;
    rebuildIndexes(null);
    agentsMarkup = '';
    filterMarkup.clear();
    setHtmlIfChanged($('channel-tabs'), '');
    setHtmlIfChanged($('f-channel'), '');
    setHtmlIfChanged($('swarm-meta'), '');
    $('swarm-meta')?.classList.add('hidden');
    setHtmlIfChanged($('ov-status'), '');
    setHtmlIfChanged($('ov-system'), '');
    setHtmlIfChanged($('ov-notice'), '');
    setHtmlIfChanged($('ov-ack'), '');
    setHtmlIfChanged($('raw-meta'), '');
    setHtmlIfChanged($('replay-label'), '');
    setHtmlIfChanged($('replay-caption'), '');
    if (typeof graphCache !== 'undefined') graphCache.acc = null;
    state.firstLoad = true;
    state.stick = true;
    $('f-agent').value = '';
    $('f-mention').value = '';
    if ($('f-kind')) $('f-kind').value = '';
    $('f-search').value = '';
    replayStop();
    state.tabChosen = urlTabChosen;
  }

  function syncHorizontalOverflow(el) {
    if (!el) return;
    const maxScroll = Math.max(0, el.scrollWidth - el.clientWidth);
    const hasOverflow = maxScroll > 1;
    el.classList.toggle('overflow-left', hasOverflow && el.scrollLeft > 1);
    el.classList.toggle('overflow-right', hasOverflow && el.scrollLeft < maxScroll - 1);
  }
  const syncTabsOverflow = () => {
    syncHorizontalOverflow(document.querySelector('.tabs'));
    syncHorizontalOverflow($('agents'));
    syncHorizontalOverflow($('channel-tabs'));
  };

  function syncHeaderHeight() {
    const hdr = document.querySelector('.header');
    const board = $('board');
    if (hdr && board && !board.classList.contains('hidden')) {
      board.style.setProperty('--header-h', `${Math.ceil(hdr.offsetHeight)}px`);
    }
  }

  function flushFeedLayout() {
    if (isHidden()) { state.clampsDirty = true; return; }
    if (state.clampsDirty) measureClamps();
    keepPinned();
  }

  function showView(view) {
    if (view === state.view) return;
    state.view = view;
    $('loading').classList.toggle('hidden', view !== 'loading');
    $('board').classList.toggle('hidden', view !== 'board');
    $('empty').classList.toggle('hidden', view !== 'empty');
    if (view === 'board' && state.snap) {
      syncHeaderHeight();
      const flushed = flushActiveTab();
      syncTabsOverflow();
      if (state.tab === 'feed' && !flushed) {
        flushFeedLayout();
        updateJump();
      }
    }
  }

  function isSwarmActive(snap) {
    if (!snap || !snap.swarm) return false;
    if ((snap.telemetry?.activeWorkers || 0) > 0) return true;
    const ms = Array.isArray(snap.members) ? snap.members : [];
    return ms.some((m) => !m.killed && (
      m.status === 'working' || Boolean(m.currentTool && m.currentTool.name) ||
      (Array.isArray(m.subagents) && m.subagents.some((s) => s && s.status === 'working'))
    ));
  }

  function showEmpty(conv) {
    $('swarm-meta')?.classList.add('hidden');
    setHtmlIfChanged($('swarm-meta'), '');
    $('empty-body').innerHTML = conv
      ? 'Swarms started in this conversation appear here automatically, with their board, members and @mention graph.'
      : 'Open this pane from a conversation to see its swarm. Swarms started there appear here automatically.';
    showView('empty');
  }

  function setLive(ok) {
    const live = $('live');
    const stale = !ok;
    live.classList.toggle('stale', stale);
    const label = stale ? 'Reconnecting' : 'Live';
    if ($('live-label').textContent !== label) $('live-label').textContent = label;
    live.title = stale ? 'Lost contact with the swarm sidecar; retrying' : 'Updates automatically';
  }

  function schedulePoll(ms) {
    clearTimeout(state.pollTimer);
    if (isHidden()) { wasHidden = true; return; }
    state.pollTimer = setTimeout(poll, ms);
  }

  async function poll() {
    if (isHidden()) { wasHidden = true; return; }
    const conv = currentConv();
    if (state.polling) {
      if (conv === state.conv) return;
      state.pollAbort?.abort();
    }
    if (conv !== state.conv) {
      state.conv = conv;
      resetSwarm(null);
      showView('loading');
      if ($('loading-caption')) $('loading-caption').textContent = "Looking for this conversation's swarm…";
    }
    const gen = ++state.pollGen;
    const ac = new AbortController();
    state.pollAbort = ac;
    state.polling = true;
    let delay = isSwarmActive(state.snap) ? ACTIVE_POLL_MS : IDLE_POLL_MS;
    let transientErr = false;
    try {
      const q = new URLSearchParams({ etag: state.etag, omitRaw: '1', tail: '200' });
      if (conv) q.set('conversationId', conv);
      const r = await getJson(`./api/swarm?${q}`, { signal: ac.signal, timeoutMs: 12000 });
      if (gen !== state.pollGen || conv !== currentConv()) return;
      if (!r || r.online === false || r.transientError || r.error || (r.status && r.status >= 500)) {
        transientErr = true;
        if (state.view === 'loading' && $('loading-caption')) {
          $('loading-caption').textContent = 'Waiting for swarm sidecar connection… retrying.';
        }
        return;
      }
      state.lastOk = Date.now();
      const swarmId = r.swarm !== null ? (r.swarm || r.id || r.meta?.swarmId || null) : null;
      if (!swarmId) {
        if (r.online === true || r.swarm === null) {
          state.emptyStreak += 1;
          // Require 2 consecutive authoritative misses before wiping an already-live board on the same conv
          if (!state.swarm || state.emptyStreak >= 2) {
            if (state.swarm) resetSwarm(null, { keepPoll: true });
            state.me = null;
            showEmpty(r?.conversationId || conv);
            delay = IDLE_POLL_MS;
          }
        }
        return;
      }
      state.emptyStreak = 0;
      if (swarmId !== state.swarm) resetSwarm(swarmId, { keepPoll: true });
      if (r.unchanged && !state.snap) {
        state.etag = '';
        delay = 150;
        return;
      }
      if (!r.unchanged) {
        state.me = r.member || null;
        ingest({ ...r, swarm: swarmId, id: swarmId });
        state.etag = r.etag || '';
      } else if (r.member) {
        state.me = r.member;
      }
      delay = isSwarmActive(state.snap) ? ACTIVE_POLL_MS : IDLE_POLL_MS;
      if (state.snap) showView('board');
    } catch (e) {
      if (gen === state.pollGen) {
        transientErr = true;
        if (state.view === 'loading' && $('loading-caption')) {
          $('loading-caption').textContent = 'Unable to reach swarm sidecar yet… retrying.';
        }
        console.warn(e);
      }
    } finally {
      if (gen === state.pollGen) {
        state.polling = false;
        state.pollAbort = null;
        setLive(state.lastOk > 0 && Date.now() - state.lastOk <= IDLE_POLL_MS * 4);
        schedulePoll(delay);
      }
    }
  }

  function wakeIfVisible() {
    if (isHidden()) {
      wasHidden = true;
      clearTimeout(state.pollTimer);
      clearTimeout(state.agentPollTimer);
      return false;
    }
    if (!wasHidden) return false;
    wasHidden = false;
    poll();
    if (state.tab === 'agent' && state.activeAgent) {
      fetchAgentHistory(state.activeAgent, { incremental: true });
    }
    if (state.view === 'board' && state.tab === 'feed' && state.clampsDirty) {
      flushFeedLayout();
    }
    return true;
  }
  document.addEventListener('visibilitychange', wakeIfVisible);

  function flushActiveTab(newSet = null) {
    if (newSet && newSet.size) for (const seq of newSet) state.pendingNewSeqs.add(seq);
    if (!state.snap || state.view !== 'board') return false;
    const tab = state.tab;
    if (tab === 'feed') {
      if (!state.dirtyTabs.has('feed') && !state.pendingNewSeqs.size) return false;
      const mergedNew = new Set(state.pendingNewSeqs);
      state.pendingNewSeqs.clear();
      state.dirtyTabs.delete('feed');
      renderAgents();
      renderFilters();
      renderChannels();
      renderFeed(mergedNew);
      return true;
    }
    if (tab === 'members' && state.dirtyTabs.has('members')) { state.dirtyTabs.delete('members'); renderMembers(); return true; }
    if (tab === 'graph' && state.dirtyTabs.has('graph')) { state.dirtyTabs.delete('graph'); renderGraph(); return true; }
    if (tab === 'raw' && state.dirtyTabs.has('raw')) { state.dirtyTabs.delete('raw'); renderRaw(); return true; }
    if (tab === 'overview' && state.dirtyTabs.has('overview')) { state.dirtyTabs.delete('overview'); renderOverview(); return true; }
    if (tab === 'agent' && state.activeAgent) { renderAgentPane(state.activeAgent); return true; }
    return false;
  }

  function ingest(snap) {
    const newSeqs = [], activeSeqs = new Set();
    for (const m of snap.messages || []) {
      activeSeqs.add(m.seq);
      if (!state.seenSeqs.has(m.seq)) { newSeqs.push(m.seq); state.seenSeqs.add(m.seq); }
    }
    for (const seq of state.seenSeqs) if (!activeSeqs.has(seq)) state.seenSeqs.delete(seq);
    for (const seq of state.expanded) if (!activeSeqs.has(seq)) state.expanded.delete(seq);
    state.snap = snap;
    rebuildIndexes(snap);
    const rawUnseen = Array.isArray(snap.unseen) ? snap.unseen
      : (state.me && snap.unseenBy && Array.isArray(snap.unseenBy[state.me]) ? snap.unseenBy[state.me] : null);
    state.unseen = Array.isArray(rawUnseen) ? new Set(rawUnseen) : null;
    const newSet = state.firstLoad ? new Set() : new Set(newSeqs);
    state.newEdgeKeys = new Set();
    if (!state.firstLoad) {
      for (const m of snap.messages || []) {
        if (!newSet.has(m.seq)) continue;
        const { direct, viaAll } = targetsOf(m, true);
        const sender = senderOf(m);
        for (const t of [...direct, ...viaAll]) state.newEdgeKeys.add(`${sender}>${t}`);
      }
    }
    // Single sanitizeView() call per snapshot (reused by renderOverview without recomputing)
    ov.model = overviewOn() && snap.view?.json ? sanitizeView(snap.view.json, snap) : null;
    for (const t of TABS) state.dirtyTabs.add(t);
    for (const seq of newSet) state.pendingNewSeqs.add(seq);
    renderMeta();
    renderOverviewBadge();
    autoSelectTab();
    flushActiveTab();
    if (newSet.size) {
      const live = $('live');
      live.classList.add('flash');
      setTimeout(() => live.classList.remove('flash'), 600);
    }
    state.firstLoad = false;
  }

  // ---------- rendering ----------
  window.SwarmHive.hooks = {
    members: () => selectTab('members', false, true),
    member: (name, subSessionId = '') => openMember(name, subSessionId),
  };

  const fmtTokCompact = (n) => {
    const v = Number(n) || 0;
    if (v < 1000) return String(Math.round(v));
    if (v < 100000) return `${(v / 1000).toFixed(1)}k`;
    if (v < 1000000) return `${Math.round(v / 1000)}k`;
    return `${(v / 1000000).toFixed(2)}M`;
  };
  const fmtTpsCompact = (v) => { const n = Number(v) || 0; return n < 10 ? `${n.toFixed(1)} t/s` : `${Math.round(n)} t/s`; };
  const fmtCostCompact = (c) => {
    if (c == null) return '';
    const n = Number(c);
    if (!Number.isFinite(n) || n <= 0) return '';
    return n < 0.01 ? `$${n.toFixed(3)}` : `$${n.toFixed(2)}`;
  };

  /* Crisp 1-line summary pulse folded into the sticky header subtitle */
  function renderHeaderPulse() {
    const el = $('swarm-meta');
    if (!el) return;
    const s = state.snap;
    const t = s && s.telemetry && typeof s.telemetry === 'object' ? s.telemetry : null;
    if (!t) {
      el.classList.add('hidden');
      setHtmlIfChanged(el, '');
      return;
    }
    const active = Number(t.activeWorkers) || 0;
    const waiting = Number(t.waitingWorkers) || 0;
    const subs = Number(t.subagentCount) || 0;
    const steps = Number(t.totalSteps) || 0;
    const tools = Number(t.totalToolCalls) || 0;
    const processed = Number(t.totalProcessedTokens ?? t.totalTokens) || 0;
    const pure = Number(t.pureInputTokens ?? t.newTokens ?? t.totalNewTokens) || 0;
    const cached = Number(t.cachedInputTokens ?? t.cacheReadTokens ?? t.totalCacheRead) || 0;
    const outTok = Number(t.outputTokens) || 0;
    const rawRate = t.cacheHitRate != null ? Number(t.cacheHitRate) : ((pure + cached) > 0 ? cached / (pure + cached) : 0);
    const cachePct = rawRate > 0 ? (rawRate <= 1 ? Math.round(rawRate * 100) : Math.round(rawRate)) : 0;
    const tps = Number(t.liveTps) > 0 ? Number(t.liveTps) : (Number(t.avgTps) || 0);
    const cost = t.totalCostUsd != null ? fmtCostCompact(t.totalCostUsd) : '';
    const lowCacheAlert = !!t.lowCacheHitAlert;
    const compactionWarn = Number(t.compactionWarningCount) || 0;

    const items = [];
    if (active > 0) items.push(`<span class="hp-item hp-active"><span class="hp-dot" aria-hidden="true"></span>${active} active</span>`);
    else if (waiting > 0) items.push(`<span class="hp-item">${waiting} waiting</span>`);
    if (processed > 0) {
      const tokStr = cachePct > 0 ? `${fmtTokCompact(processed)} tok (${cachePct}% hit)` : `${fmtTokCompact(processed)} tok`;
      items.push(`<span class="hp-item">${esc(tokStr)}</span>`);
    }
    if (tps > 0) items.push(`<span class="hp-item">${esc(fmtTpsCompact(tps))}</span>`);
    if (cost) items.push(`<span class="hp-item">${esc(cost)}</span>`);
    if (lowCacheAlert) items.push('<span class="hp-item hp-warn" title="Prompt cache hit rate is below 25%">Low cache</span>');
    if (compactionWarn > 0) items.push(`<span class="hp-item hp-danger" title="Workers approaching context compaction threshold">${compactionWarn} CTX!</span>`);

    const tipParts = [];
    if (active || waiting) tipParts.push(`${active} active · ${waiting} waiting`);
    if (subs > 0) tipParts.push(`${subs} subagents`);
    if (steps > 0) tipParts.push(`${steps} steps`);
    if (tools > 0) tipParts.push(`${tools} tools`);
    if (processed > 0) tipParts.push(`Processed: ${fmtTokCompact(processed)}`);
    if (pure > 0) tipParts.push(`Pure: ${fmtTokCompact(pure)}`);
    if (cached > 0) tipParts.push(`Cached: ${fmtTokCompact(cached)}`);
    if (outTok > 0) tipParts.push(`Out: ${fmtTokCompact(outTok)}`);
    if (cachePct > 0) tipParts.push(`Cache hit: ${cachePct}%`);
    if (cost) tipParts.push(`Cost: ${cost}`);
    el.title = tipParts.join(' · ');

    const html = items.join('');
    setHtmlIfChanged(el, html);
    el.classList.toggle('hidden', !html);
  }

  function renderMeta() {
    const s = state.snap;
    const allMembers = s.members || [];
    const visibleTeam = allMembers.filter((m) => !isRoleWorker(m) && !m.killed);
    const title = s.title || s.meta?.title || 'Untitled swarm';
    const dir = s.dir || s.meta?.workspace || '';
    const head = Number.isFinite(s.head) ? s.head : ((s.messages || []).length ? s.messages[s.messages.length - 1].seq : 0);
    $('swarm-title').textContent = title;
    $('swarm-title').title = `${title}\nswarm ${s.id || s.swarm || ''}\n${dir}`;
    $('tab-count-feed').textContent = head ? String(head) : '';
    $('tab-count-members').textContent = visibleTeam.length ? String(visibleTeam.length) : '';
    renderHeaderPulse();
    syncHeaderHeight();
    syncTabsOverflow();
  }

  function renderAgents() {
    const html = members().map((m) => {
      const hidden = state.hiddenAgents.has(m.name);
      const role = roleOf(m);
      const posts = Number(m.posts) || 0;
      const tip = `${m.name}${m.name === state.me ? ' (you)' : ''} · ${role}${m.model ? ' · ' + m.model : ''} · ${statusLabel(m.status)} · ${plural(posts, 'post')}\n${hidden ? 'Hidden from the board; click to show' : 'Click to hide from the board'}`;
      return `<button type="button" class="chip ${hidden ? 'dim' : ''} ${m.killed ? 'killed' : ''}" data-agent="${esc(m.name)}" data-testid="swarm-member-chip" aria-pressed="${hidden ? 'false' : 'true'}" title="${esc(tip)}"><span class="chip-name">${esc(m.name)}${m.name === state.me ? ' (you)' : ''}</span><span class="chip-count">${posts}</span></button>`;
    }).join('');
    if (html !== agentsMarkup) {
      agentsMarkup = html;
      $('agents').innerHTML = html;
      syncHorizontalOverflow($('agents'));
    }
  }

  function renderFilters() {
    const names = members().map((m) => m.name);
    const msgs = state.snap.messages || [];
    const posters = [...new Set([...names, ...msgs.map((m) => senderOf(m)).filter(Boolean)])];
    const kinds = [...new Set(['post', 'decision', 'handoff', 'escalation', 'blocker', ...msgs.filter((m) => !isControl(m)).map((m) => msgTypeOf(m)).filter(Boolean)])];
    const fill = (id, first, opts) => {
      const sel = $(id);
      if (!sel) return;
      const prev = sel.value;
      const html = `<option value="">${first}</option>` + opts.map(([v, l]) => `<option value="${esc(v)}">${esc(l)}</option>`).join('');
      if (filterMarkup.get(id) !== html) {
        if (document.activeElement === sel) return;
        filterMarkup.set(id, html);
        sel.innerHTML = html;
      }
      const next = opts.some(([v]) => v === prev) ? prev : '';
      if (sel.value !== next) sel.value = next;
      sel.classList.toggle('set', !!sel.value);
    };
    fill('f-agent', 'From anyone', posters.map((n) => [n, `From ${n}`]));
    fill('f-mention', 'To anyone', [['@none', 'To no one'], ['@all', 'To @all'], ...names.map((n) => [n, `To ${n}`])]);
    fill('f-kind', 'All kinds', kinds.map((k) => [k, `Kind: ${k}`]));
  }

  // ---------- channels ----------
  const normChan = (c) => String(c || '').replace(/^#/, '').trim().toLowerCase();
  const isDefaultChan = (c) => { const n = normChan(c); return !n || n === 'main' || n === 'general'; };
  const isControl = (m) => !!(m?.control && typeof m.control === 'object');
  const swarmChannels = () => (Array.isArray(state.snap?.channels) ? state.snap.channels : []);
  const nonDefaultChannels = () => swarmChannels().filter((c) => !isDefaultChan(c.name));
  const hasChannels = () => nonDefaultChannels().length > 0;
  function seesNow(m) { return !isControl(m) && !(state.unseen && state.unseen.has(m.seq)); }

  function renderChannels() {
    const chans = nonDefaultChannels();
    const strip = $('channel-tabs'), wrap = $('f-channel-wrap'), on = chans.length > 0;
    strip.classList.toggle('hidden', !on);
    wrap.classList.toggle('hidden', !on);
    if (!on) {
      state.channel = '';
      setHtmlIfChanged(strip, '');
      const sel = $('f-channel');
      if (sel) { if (sel.value !== '') sel.value = ''; sel.classList.remove('set'); }
      return;
    }
    const baseChan = swarmChannels().find((c) => normChan(c.name) === 'general') ? 'general' : 'main';
    const names = [baseChan, ...chans.map((c) => normChan(c.name))];
    if (state.channel && !names.includes(state.channel)) state.channel = '';
    const counts = new Map();
    for (const m of state.snap.messages || []) {
      const ch = isDefaultChan(m.channel) ? baseChan : normChan(m.channel);
      counts.set(ch, (counts.get(ch) || 0) + 1);
    }
    const tab = (value, label, tip, extra = '') => {
      const sel = state.channel === value;
      return `<button type="button" role="tab" class="channel-tab ${sel ? 'on' : ''} ${extra}" data-channel="${esc(value)}" aria-selected="${sel}" tabindex="${sel ? 0 : -1}" title="${esc(tip)}" data-testid="swarm-channel-tab">${label}</button>`;
    };
    const byName = new Map(chans.map((c) => [normChan(c.name), c]));
    const html = tab('', 'All', 'Posts in every channel') + names.map((n) => {
      const c = byName.get(n), count = counts.get(n) || 0;
      const tip = n === baseChan ? `${baseChan}: the whole swarm reads it`
        : `${n}${c?.topic ? ` · ${c.topic}` : ''}${c?.created_by || c?.createdBy ? `\ncreated by ${c.created_by || c.createdBy}` : ''}${c?.archived ? '\narchived' : ''}`;
      return tab(n, `#${esc(n)}${count ? `<span class="chip-count">${count}</span>` : ''}`, tip, c?.archived ? 'archived' : '');
    }).join('');
    setHtmlIfChanged(strip, html);
    syncHorizontalOverflow(strip);
    const sel = $('f-channel');
    const opts = '<option value="">All channels</option>' + names.map((n) => `<option value="${esc(n)}">#${esc(n)}${byName.get(n)?.archived ? ' (archived)' : ''}</option>`).join('');
    if (document.activeElement !== sel) {
      setHtmlIfChanged(sel, opts);
      if (sel.value !== state.channel) sel.value = state.channel;
    }
    sel.classList.toggle('set', !!state.channel);
  }

  function setChannel(value) { state.channel = normChan(value); renderChannels(); renderFeed(); }
  function channelChipHtml(m) {
    if (isDefaultChan(m.channel)) return '';
    const ch = normChan(m.channel);
    return `<button type="button" class="msg-channel" data-channel="${esc(ch)}" data-testid="swarm-message-channel" title="Posted in #${esc(ch)}; click to show only #${esc(ch)}">#${esc(ch)}</button>`;
  }

  function filtersActive() {
    return !!($('f-agent').value || $('f-mention').value || $('f-kind')?.value || $('f-search').value.trim() || state.hiddenAgents.size || state.channel);
  }
  function updateFilterToggle() {
    const hidden = !!($('f-agent').value || $('f-mention').value || $('f-kind')?.value || state.hiddenAgents.size || state.channel);
    const t = $('f-toggle');
    t.classList.toggle('active', hidden);
    t.title = hidden ? 'Filters (active)' : 'Filters';
  }
  function setFiltersOpen(open) {
    $('filters').classList.toggle('hidden', !open);
    $('f-toggle').setAttribute('aria-expanded', String(open));
  }

  function visibleMessages() {
    const s = state.snap;
    const from = $('f-agent').value, to = $('f-mention').value, kindFilter = $('f-kind')?.value || '';
    const q = $('f-search').value.trim().toLowerCase(), ch = state.channel;
    return (s.messages || []).filter((m) => {
      const mChan = isDefaultChan(m.channel) ? (ch === 'general' ? 'general' : 'main') : normChan(m.channel);
      if (ch && mChan !== ch) return false;
      const sender = senderOf(m);
      if (state.hiddenAgents.has(sender)) return false;
      if (from && sender !== from) return false;
      if (kindFilter && (isControl(m) ? 'control' : msgTypeOf(m)) !== kindFilter) return false;
      if (to === '@none' && ((m.mentions || []).length || m.all || channelMentionsOf(m).length)) return false;
      if (to === '@all' && !m.all) return false;
      if (to && to[0] !== '@' && !(m.all || (m.mentions || []).includes(to) || viaChannelOf(m).includes(to))) return false;
      if (q) {
        const hay = [`#${m.seq}`, sender, msgTypeOf(m), mChan, ...(m.mentions || []), ...viaChannelOf(m), ...channelMentionsOf(m).map((c) => `#${normChan(c)}`), ...(Array.isArray(m.files) ? m.files : []), m.summary || '', textOf(m)].join('\n').toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  // ---------- single-document scroll helpers ----------
  const docScrollHeight = () => Math.max(document.documentElement.scrollHeight, document.body.scrollHeight || 0);
  const nearBottom = () => (window.scrollY + window.innerHeight >= docScrollHeight() - 80);
  const feedShown = () => state.view === 'board' && state.tab === 'feed';
  function scrollToLatest(behavior = 'auto') {
    state.stick = true;
    window.scrollTo({ top: docScrollHeight(), behavior });
  }
  function keepPinned() {
    if (feedShown() && state.stick && $('f-autoscroll').checked) scrollToLatest();
  }

  function controlHtml(m) {
    const t = msgMs(m), sender = senderOf(m);
    const text = String(textOf(m) || '').replace(/^\[channel\]\s*/, '');
    return `<div class="msg msg-system" data-seq="${m.seq}" data-testid="swarm-control-message" role="note"><span class="sys-text" title="${esc(`#${m.seq} · ${sender} · ${fmtFull(t)}`)}">${esc(text)}</span><time class="ts" datetime="${esc(isoTime(t))}">${esc(fmtClock(t))}</time></div>`;
  }
  function stripLeadingMentions(text) {
    const t = String(text || '');
    return t.replace(/^(\s*@#?[\p{L}\p{N}_.-]+[,:]?)+\s*/u, '') || t;
  }

  function messageHtml(m, { unreadByMe = false } = {}) {
    if (isControl(m)) return controlHtml(m);
    const sender = senderOf(m), bodyText = textOf(m), kind = msgTypeOf(m);
    const replyTo = replyToOf(m), replySeq = resolveReplySeq(replyTo);
    const targets = [...(m.mentions || [])].filter((n) => n !== sender);
    const open = state.expanded.has(m.seq);
    const mem = memberOf(sender);
    const onRoster = !!mem;
    const t = msgMs(m), tsTitle = esc(`#${m.seq} · ${fmtFull(t)}`), dt = esc(isoTime(t));
    const cls = ['msg', unreadByMe ? 'unread-by-me' : ''].filter(Boolean).join(' ');
    const color = window.SwarmHive?.colorOf ? window.SwarmHive.colorOf(sender) : '#8a8f98';
    const avatar = window.SwarmHive?.avatarHtml ? window.SwarmHive.avatarHtml(sender)
      : `<span class="msg-av" style="--av:${esc(color)}" aria-hidden="true">${esc((sender || '?').charAt(0).toUpperCase())}</span>`;
    const kindPill = kind && kind !== 'post' ? `<span class="msg-kind ${esc(kind)}">${esc(kind)}</span>` : '';
    const replyPill = replySeq
      ? `<button type="button" class="ref seq-ref" data-seq-ref="${replySeq}" title="In reply to #${replySeq}">↩ #${replySeq}</button>`
      : (typeof replyTo === 'string' && replyTo.trim() && !/^#?\d+$/.test(replyTo.trim()) ? '<span class="msg-note">↩ reply</span>' : '');
    const authorHtml = onRoster
      ? `<button type="button" class="msg-author msg-author-btn" data-feed-member="${esc(sender)}" title="Open @${esc(sender)}">@${esc(sender)}</button>`
      : `<span class="msg-author" title="Not on the roster">@${esc(sender)}</span>`;
    const rtBadge = onRoster && window.SwarmHive?.runtimeBadgeHtml ? window.SwarmHive.runtimeBadgeHtml(mem) : '';
    const modBadge = onRoster && mem.model && window.SwarmHive?.modelPillHtml ? window.SwarmHive.modelPillHtml(mem.model, mem.provider) : '';
    const head = `<header class="msg-head">
      <span class="msg-who">${authorHtml}${rtBadge}${modBadge}${channelChipHtml(m)}${kindPill}${recipientsHtml(m)}${replyPill}${!onRoster ? '<span class="msg-note">not on roster</span>' : ''}</span>
      <time class="ts" datetime="${dt}" title="${tsTitle}">#${m.seq} · ${esc(fmtClock(t))}</time>
    </header>`;
    return `<article class="${cls}" data-seq="${m.seq}" data-testid="swarm-message" aria-label="${esc(`${sender}${targets.length || m.all ? ' to ' + [...targets, ...(m.all ? ['all'] : [])].join(', ') : ''}, ${fmtClock(t)}`)}">
      ${avatar}${head}
      <div class="msg-body md ${open ? 'open' : ''}">${md(targets.length || m.all ? stripLeadingMentions(bodyText) : bodyText)}</div>
      <button type="button" class="msg-more hidden" data-testid="swarm-message-more" aria-expanded="${open}">${open ? 'Show less' : 'Show more'}</button>
    </article>`;
  }

  let suppressScrollSync = false;
  function measureClamps(targetBodies = null) {
    if (!feedShown() || isHidden()) { state.clampsDirty = true; return; }
    const feed = $('feed');
    if (!feed) return;
    const bodies = targetBodies ? [...targetBodies] : [...feed.querySelectorAll('.msg-body')];
    if (!bodies.length) { if (!targetBodies) state.clampsDirty = false; return; }
    const prevY = window.scrollY;
    suppressScrollSync = true;
    try {
      const open = bodies.map((body) => body.classList.contains('open'));
      for (const body of bodies) { body.classList.add('clamped'); body.classList.remove('open'); }
      const overflows = bodies.map((body) => body.scrollHeight > body.clientHeight + 4);
      bodies.forEach((body, i) => {
        body.classList.toggle('open', open[i]);
        body.classList.toggle('clamped', overflows[i]);
        body.nextElementSibling?.classList.toggle('hidden', !overflows[i]);
      });
      if (!targetBodies) state.clampsDirty = false;
      if (Math.abs(window.scrollY - prevY) > 1) window.scrollTo(0, prevY);
    } finally {
      requestAnimationFrame(() => { suppressScrollSync = false; });
    }
  }

  /* Incremental O(delta) Board feed renderer: insertAdjacentHTML('beforeend') + measureClamps(newBodies) */
  function renderFeed(newSet = new Set()) {
    const feed = $('feed');
    const wasNearBottom = nearBottom();
    const myMember = state.me ? memberOf(state.me) : null;
    const myCursor = myMember ? (myMember.lastReadSeq ?? myMember.last_read_seq ?? null) : null;
    const allMsgs = visibleMessages();
    const winSize = Math.max(120, Number(state.feedWindow) || 120);
    const totalCount = allMsgs.length;
    const hiddenCount = Math.max(0, totalCount - winSize);
    const startIdx = hiddenCount;
    const msgs = hiddenCount > 0 ? allMsgs.slice(startIdx) : allMsgs;
    const allFirstSeq = totalCount ? allMsgs[0].seq : 0;
    const firstText = totalCount ? textOf(allMsgs[0]) : '';
    const lastSeq = totalCount ? allMsgs[totalCount - 1].seq : 0;
    const lastText = totalCount ? textOf(allMsgs[totalCount - 1]) : '';
    const filterKey = `${$('f-agent').value}|${$('f-mention').value}|${$('f-kind')?.value || ''}|${$('f-search').value.trim()}|${state.channel}|${[...state.hiddenAgents].sort().join(',')}|w${winSize}`;
    const rosterKey = members().map((m) => `${m.name}:${m.model || ''}:${m.runtime || ''}`).join('|');
    const prev = state.feedRender;
    const sameBase = Boolean(prev && prev.filterKey === filterKey && prev.rosterKey === rosterKey && prev.myCursor === myCursor);

    updateFilterToggle();

    const syncOlderBanner = () => {
      const existing = feed.querySelector(':scope > .feed-older-wrap');
      if (hiddenCount > 0) {
        const label = `Show older (${hiddenCount} more)`;
        if (existing) {
          const btn = existing.querySelector('[data-show-older]');
          if (btn && btn.textContent !== label) btn.textContent = label;
        } else {
          feed.insertAdjacentHTML('afterbegin', `<div class="feed-older-wrap"><button type="button" class="ghost-btn sm feed-older-btn" data-show-older data-testid="swarm-show-older">${esc(label)}</button></div>`);
        }
      } else if (existing) {
        existing.remove();
      }
    };

    const shouldStick = $('f-autoscroll').checked && state.tab === 'feed' &&
      (state.firstLoad || state.stick || (newSet.size && wasNearBottom));

    // Fast-path 1: nothing changed -> 0 DOM work
    if (sameBase && prev.totalCount === totalCount && prev.startIdx === startIdx &&
        prev.allFirstSeq === allFirstSeq && prev.firstText === firstText &&
        prev.lastSeq === lastSeq && prev.lastText === lastText) {
      if (shouldStick) scrollToLatest();
      updateJump();
      return;
    }

    let firstUnreadSeq = prev && sameBase ? prev.firstUnreadSeq : 0;
    const renderSlice = (slice) => slice.map((m) => {
      const unreadByMe = myCursor !== null && m.seq > myCursor && senderOf(m) !== state.me && seesNow(m);
      let pre = '';
      if (unreadByMe && !firstUnreadSeq) {
        firstUnreadSeq = m.seq;
        pre = '<div class="divider" role="separator" data-testid="swarm-unread-divider">New</div>';
      }
      return pre + messageHtml(m, { unreadByMe });
    }).join('');

    // Fast-path 2: O(delta) tail append without full innerHTML rebuild
    const canAppend = sameBase && prev.totalCount > 0 && totalCount > prev.totalCount &&
      totalCount - prev.totalCount < winSize && allFirstSeq === prev.allFirstSeq &&
      firstText === prev.firstText && allMsgs[prev.totalCount - 1]?.seq === prev.lastSeq &&
      textOf(allMsgs[prev.totalCount - 1]) === prev.lastText;

    if (canAppend) {
      const dropCount = Math.max(0, startIdx - prev.startIdx);
      const anchorEl = dropCount > 0 && !wasNearBottom && feedShown()
        ? feed.querySelectorAll('.msg')[dropCount] || null : null;
      const prevAnchorTop = anchorEl ? anchorEl.getBoundingClientRect().top : 0;
      for (let d = 0; d < dropCount; d++) {
        const firstMsg = feed.querySelector('.msg');
        if (!firstMsg) break;
        if (firstMsg.previousElementSibling?.classList.contains('divider')) firstMsg.previousElementSibling.remove();
        firstMsg.remove();
      }
      syncOlderBanner();
      const beforeCount = feed.children.length;
      const appendedHtml = renderSlice(allMsgs.slice(prev.totalCount));
      if (appendedHtml) feed.insertAdjacentHTML('beforeend', appendedHtml);
      if (feedShown() && !isHidden()) {
        const newBodies = [];
        for (let i = beforeCount; i < feed.children.length; i++) {
          const b = feed.children[i].querySelector?.('.msg-body');
          if (b) newBodies.push(b);
        }
        if (newBodies.length) measureClamps(newBodies);
        if (anchorEl?.isConnected) {
          const deltaTop = anchorEl.getBoundingClientRect().top - prevAnchorTop;
          if (deltaTop) window.scrollBy(0, deltaTop);
        }
      } else {
        state.clampsDirty = true;
      }
    } else {
      firstUnreadSeq = 0;
      if (startIdx > 0 && myCursor !== null) {
        for (let i = 0; i < startIdx; i++) {
          const m = allMsgs[i];
          if (m.seq > myCursor && senderOf(m) !== state.me && seesNow(m)) { firstUnreadSeq = m.seq; break; }
        }
      }
      const olderBtn = hiddenCount > 0
        ? `<div class="feed-older-wrap"><button type="button" class="ghost-btn sm feed-older-btn" data-show-older data-testid="swarm-show-older">Show older (${hiddenCount} more)</button></div>`
        : '';
      const html = totalCount ? (olderBtn + renderSlice(msgs)) : ((state.snap.messages || []).length
        ? `<div class="feed-empty" data-testid="swarm-feed-empty">${ICON.search}<div class="feed-empty-title">No posts match</div><div>Try a different search or member filter.</div><button type="button" class="ghost-btn" data-clear-filters data-testid="swarm-clear-filters">Clear filters</button></div>`
        : `<div class="feed-empty" data-testid="swarm-feed-empty">${ICON.inbox}<div class="feed-empty-title">No posts yet</div><div>Posts to the swarm board will appear here as members talk.</div></div>`);
      suppressScrollSync = true;
      feed.innerHTML = html;
      if (feedShown() && !isHidden()) measureClamps();
      else { state.clampsDirty = true; requestAnimationFrame(() => { suppressScrollSync = false; }); }
    }

    state.feedRender = { filterKey, rosterKey, myCursor, totalCount, startIdx, allFirstSeq, firstText, lastSeq, lastText, firstUnreadSeq, hiddenCount };
    for (const seq of newSet) feed.querySelector(`.msg[data-seq="${seq}"]`)?.classList.add('new');
    if (shouldStick) scrollToLatest();
    updateJump();
  }

  function updateJump() {
    const onFeed = state.tab === 'feed' && state.view === 'board';
    const scrollable = docScrollHeight() > window.innerHeight * 1.25;
    const showLatest = onFeed && !nearBottom() && scrollable;
    const showTop = onFeed && window.scrollY > 360;
    $('jump-latest').classList.toggle('hidden', !showLatest);
    $('jump-top')?.classList.toggle('hidden', !showTop);
    updateAgentJump(state.tab === 'agent' ? state.activeAgent : '');
  }

  function renderMembers() {
    window.SwarmHive.update(state.snap, $('members'), { view: 'cards' });
  }

  // ---------- Graph & Replay (slim Live bar + clickable Mentions edges) ----------
  const pillWidth = (id, maxW) => {
    const full = Math.max(68, 52 + Math.ceil(String(id).length * 6.5));
    return id === 'coordinator' ? Math.min(Math.max(maxW, 124), full) : Math.min(maxW, full);
  };

  function layout(nodes, width) {
    const nodeH = 28;
    const clampX = (x, w) => Math.max(w / 2 + 8, Math.min(width - w / 2 - 8, x));
    if (nodes.length <= 16) {
      const pos = new Map(), n = nodes.length;
      const narrow = width < 440;
      const maxPillW = Math.max(70, Math.min(narrow ? 128 : 176, Math.floor(width * (narrow ? 0.36 : 0.42))));
      const w = Math.min(maxPillW, Math.max(70, width / Math.max(3.5, Math.ceil(n / 2) + 1) - 8));
      const rx = Math.max(24, Math.min(width * 0.42, width / 2 - w / 2 - 14));
      const minRy = narrow && n >= 6 ? n * 24 : 96;
      const ry = n <= 2 ? Math.min(60, Math.max(36, rx * 0.6)) : Math.min(280, Math.max(minRy, Math.min(n * 22, rx * 0.8 + 48)));
      const cx = width / 2, cy = ry + nodeH / 2 + 20;
      nodes.forEach((node, i) => {
        const a = -Math.PI / 2 + (2 * Math.PI * i) / n;
        const pw = pillWidth(node.id, w);
        pos.set(node.id, { x: clampX(cx + rx * Math.cos(a), pw), y: cy + ry * Math.sin(a), w: pw, h: nodeH });
      });
      return { pos, height: Math.ceil(cy + ry + nodeH / 2 + 20) };
    }
    const rows = new Map();
    for (const n of nodes) { if (!rows.has(n.row)) rows.set(n.row, []); rows.get(n.row).push(n); }
    const pos = new Map();
    const minNodeW = Math.min(114, Math.max(72, width - 24)), lineH = 64, rowGap = 40;
    const perLine = Math.max(1, Math.floor((width - 16) / (minNodeW + 12)));
    let y = 32;
    for (const [, list] of [...rows.entries()].sort((a, b) => a[0] - b[0])) {
      for (let i = 0; i < list.length; i += perLine) {
        const line = list.slice(i, i + perLine), gap = width / (line.length + 1);
        const w = Math.min(168, Math.max(minNodeW, gap - 12));
        line.forEach((n, j) => {
          const pw = pillWidth(n.id, Math.max(70, Math.min(w, gap - 8)));
          pos.set(n.id, { x: clampX(gap * (j + 1), pw), y: y + (line.length > 3 && j % 2 ? 14 : 0), w: pw, h: nodeH });
        });
        y += lineH;
      }
      y += rowGap;
    }
    return { pos, height: Math.ceil(y - rowGap + 14) };
  }

  const graphMsgs = () => {
    const roster = state.snap?.members || [];
    return (state.snap?.messages || []).filter((m) => !isControl(m) && !isRoleWorker(senderOf(m), roster));
  };
  const replay = { idx: null, playing: false, timer: null, animatedSeq: null };

  function edgeGeom(a, b) {
    const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
    const nx = -dy / len, ny = dx / len, bend = 24;
    const mx = (a.x + b.x) / 2 + nx * bend, my = (a.y + b.y) / 2 + ny * bend;
    const trim = (p, q) => {
      const tx = q.x - p.x, ty = q.y - p.y, l = Math.hypot(tx, ty) || 1;
      const ux = tx / l, uy = ty / l;
      const toBorder = Math.min(ux ? p.w / 2 / Math.abs(ux) : Infinity, uy ? p.h / 2 / Math.abs(uy) : Infinity);
      const t = Math.min(0.45 * l, toBorder + 4);
      return { x: p.x + ux * t, y: p.y + uy * t };
    };
    const s1 = trim(a, { x: mx, y: my }), e1 = trim(b, { x: mx, y: my });
    return { d: `M${s1.x},${s1.y} Q${mx},${my} ${e1.x},${e1.y}`, start: s1, mx, my, end: e1 };
  }

  function createGraphAccumulator(s, all, { expandAll, hideInactive, width }) {
    const roster = s.members || [];
    const memberNames = new Set(roster.map((m) => m.name));
    const outsiders = [...new Set(all.map((m) => senderOf(m)))].filter((n) => n && !memberNames.has(n) && !isRoleWorker(n, roster));
    const allNodes = [
      ...roster.filter((m) => !isRoleWorker(m, roster)).map((m) => ({ id: m.name, row: m.role === 'coordinator' ? 0 : 1, m })),
      ...outsiders.map((n) => ({ id: n, row: 2, m: null })),
    ];
    const isKilled = (n) => Boolean(n.m?.killed || n.m?.status === 'killed');
    const active = new Set(['coordinator']), edges = new Map(), unaddressed = new Map(), broadcasts = new Map();
    const bump = (k, field) => { const e = edges.get(k) || { direct: 0, viaAll: 0 }; e[field]++; edges.set(k, e); };
    let cursor = 0, cachedLayoutKey = null, cachedLayout = null;
    const layoutFor = (nodes) => {
      const key = hideInactive ? nodes.map((n) => n.id).join('\0') : '*';
      if (key !== cachedLayoutKey) { cachedLayoutKey = key; cachedLayout = layout(nodes, width); }
      return cachedLayout;
    };
    const advanceTo = (upto) => {
      const target = Math.max(cursor, Math.min(upto, all.length));
      for (; cursor < target; cursor++) {
        const m = all[cursor], sender = senderOf(m);
        if (isRoleWorker(sender, roster)) continue;
        active.add(sender);
        const { direct, viaAll } = targetsOf(m, expandAll, roster);
        if (m.all) broadcasts.set(sender, (broadcasts.get(sender) || 0) + 1);
        if (!direct.size && !viaAll.size && !m.all && !(m.mentions || []).some((n) => n !== sender)) unaddressed.set(sender, (unaddressed.get(sender) || 0) + 1);
        for (const t of direct) { active.add(t); bump(`${sender}>${t}`, 'direct'); }
        for (const t of viaAll) { if (!hideInactive) active.add(t); bump(`${sender}>${t}`, 'viaAll'); }
      }
    };
    const snapshot = ({ replaying }) => {
      const current = replaying && cursor > 0 ? all[cursor - 1] : null;
      const curSender = current ? senderOf(current) : '';
      const currentDirect = current && !isRoleWorker(curSender, roster) ? new Set([curSender, ...targetsOf(current, false, roster).direct]) : new Set();
      const nodes = hideInactive ? allNodes.filter((n) => currentDirect.has(n.id) || (active.has(n.id) && !isKilled(n))) : allNodes;
      const { pos, height } = layoutFor(nodes);
      const isActive = (id) => !replaying || active.has(id);
      let curTargets = new Set();
      if (current) { const { direct, viaAll } = targetsOf(current, expandAll, roster); curTargets = new Set([...direct, ...viaAll]); }
      const isCur = (from, to) => !!current && from === curSender && curTargets.has(to);
      let max = 1;
      for (const [k, e] of edges) {
        const [from, to] = k.split('>');
        if (pos.has(from) && pos.has(to)) max = Math.max(max, e.direct + e.viaAll);
      }
      return { nodes, pos, height, edges, unaddressed, broadcasts, current, curTargets, max, isActive, isCur, replaying, upto: cursor };
    };
    return { advanceTo, snapshot };
  }

  const graphCache = { acc: null, snapRef: null, msgLen: 0, lastSeq: 0, expandAll: false, hideInactive: false, width: 0, upto: 0 };
  function buildGraphState(s, all, { replaying, upto, expandAll, hideInactive, width }) {
    const lastSeq = all.length ? all[all.length - 1].seq : 0;
    const canReuse = graphCache.acc && graphCache.snapRef === s && graphCache.msgLen === all.length &&
      graphCache.lastSeq === lastSeq && graphCache.expandAll === expandAll &&
      graphCache.hideInactive === hideInactive && graphCache.width === width && upto >= graphCache.upto;
    const acc = canReuse ? graphCache.acc : createGraphAccumulator(s, all, { expandAll, hideInactive, width });
    acc.advanceTo(upto);
    Object.assign(graphCache, { acc, snapRef: s, msgLen: all.length, lastSeq, expandAll, hideInactive, width, upto });
    return acc.snapshot({ replaying });
  }

  function filterBoardByEdge(from, to) {
    if (!from || !to) return;
    $('f-agent').value = from;
    $('f-agent').classList.add('set');
    $('f-mention').value = to;
    $('f-mention').classList.add('set');
    setFiltersOpen(true);
    state.stick = false;
    selectTab('feed', false, true);
    renderFeed();
    window.scrollTo({ top: 0, behavior: 'auto' });
  }

  function renderGraph() {
    if (isHidden()) return;
    const s = state.snap;
    if (!s) return;
    const hiveOn = state.graphView !== 'mentions' && !!window.SwarmHive?.map;
    $('tab-graph').classList.toggle('hive-on', hiveOn);
    $('hive').hidden = !hiveOn;
    document.querySelectorAll('.gview-btn').forEach((b) => {
      const on = (b.dataset.gview === 'hive') === hiveOn;
      b.classList.toggle('on', on);
      b.setAttribute('aria-pressed', String(on));
    });
    const all = graphMsgs(), replaying = replay.idx !== null;
    if (replaying && replay.idx > all.length) replay.idx = all.length;
    const upto = replaying ? replay.idx : all.length;
    if (hiveOn) {
      const cur = replaying && upto > 0 ? all[upto - 1] : null;
      window.SwarmHive.map(s, $('hive'), { seq: replaying ? (cur ? cur.seq : 0) : null });
      renderReplayBar(all, upto, cur);
      return;
    }
    const svg = $('graph');
    const measuredW = Math.floor(svg.clientWidth || $('tab-graph')?.clientWidth || 0);
    if (measuredW < 40) return;
    const width = Math.max(180, measuredW);
    const expandAll = $('g-all').checked;
    const hideInactive = $('g-hide-inactive')?.checked || false;
    const g = buildGraphState(s, all, { replaying, upto, expandAll, hideInactive, width });
    const { nodes, pos, height, edges, unaddressed, broadcasts, current, curTargets, max, isActive, isCur } = g;

    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svg.style.height = 'auto';
    svg.style.aspectRatio = `${width} / ${height}`;

    const animateCur = !!current && current.seq !== replay.animatedSeq;
    replay.animatedSeq = current ? current.seq : null;
    const newEdgeKeys = state.newEdgeKeys;
    state.newEdgeKeys = new Set();

    let edgesSvg = '', countsSvg = '', dots = '', curIdx = 0;
    for (const [k, e] of edges) {
      const [from, to] = k.split('>');
      const a = pos.get(from), b = pos.get(to);
      if (!a || !b) continue;
      const n = e.direct + e.viaAll;
      const { d, mx, my, end } = edgeGeom(a, b);
      const w = 1 + (3 * n) / max;
      const cur = isCur(from, to);
      const pulse = replaying ? cur && animateCur : newEdgeKeys.has(k);
      const id = cur ? `cur-edge-${curIdx++}` : '';
      const tip = `${from} → ${to}: ${e.direct} direct${e.viaAll ? `, ${e.viaAll} via @all` : ''} (click to filter Board)`;
      edgesSvg += `<g class="edge-group" data-edge-from="${esc(from)}" data-edge-to="${esc(to)}" data-testid="swarm-graph-edge" role="button" tabindex="0" aria-label="${esc(`Filter Board from ${from} to ${to}`)}">` +
        `<title>${esc(tip)}</title><path class="edge-hit" d="${d}"/>` +
        `<path ${id ? `id="${id}"` : ''} class="edge ${e.direct ? '' : 'via-all'} ${pulse ? 'pulse' : ''} ${cur ? 'cur' : ''} ${replaying && !cur ? 'past' : ''}" d="${d}" stroke-width="${w.toFixed(2)}" marker-end="url(#arrow)"/></g>`;
      if (n > 1) countsSvg += `<text class="count" x="${mx}" y="${my + 3}" text-anchor="middle">${n}</text>`;
      if (id && animateCur) dots += `<circle class="msg-dot" r="4.5"><animateMotion class="dot-anim" dur="0.9s" begin="indefinite" fill="freeze"><mpath href="#${id}"/></animateMotion></circle>`;
      else if (id) dots += `<circle class="msg-dot" r="4.5" cx="${end.x}" cy="${end.y}"/>`;
    }
    const defs = '<marker id="arrow" viewBox="0 0 10 10" refX="8.5" refY="5" markerUnits="userSpaceOnUse" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path class="arrowhead" d="M1,1.2 L9,5 L1,8.8 Q2.6,5 1,1.2 z"/></marker>';
    let nodesSvg = '';
    for (const n of nodes) {
      const p = pos.get(n.id), status = n.m?.status || '';
      const beeSrc = window.SwarmHive?.beeSrc ? window.SwarmHive.beeSrc(n.id) : '';
      const beeX = p.x - p.w / 2 + 8, dotX = beeSrc ? beeX + 22 : p.x - p.w / 2 + 14, dotY = beeSrc ? p.y - 7 : p.y;
      const labelX = beeSrc ? beeX + 28 : status ? dotX + 9 : p.x - p.w / 2 + 12;
      const maxChars = Math.max(4, Math.floor((p.x + p.w / 2 - 10 - labelX) / 6.8));
      const label = n.id.length > maxChars ? n.id.slice(0, maxChars - 1) + '…' : n.id;
      const hot = current && (n.id === senderOf(current) || curTargets.has(n.id));
      const ring = unaddressed.get(n.id), bcast = expandAll ? 0 : broadcasts.get(n.id) || 0;
      const bw = 30 + 6 * String(bcast).length, cid = convIdOf(n.m);
      const tip = n.m ? `${n.id} · ${n.m.role}${n.m.model ? ' · ' + n.m.model : ''} · ${statusLabel(status)} · ${n.m.posts || 0} posts` : `${n.id} (not on the roster)`;
      const cls = ['node', isActive(n.id) ? '' : 'inactive', hot ? 'hot' : '', status === 'killed' ? 'killed' : '', n.m ? '' : 'outsider'].filter(Boolean).join(' ');
      nodesSvg += `<g class="${cls}" data-member="${esc(n.id)}" data-conv="${esc(cid)}"><title>${esc(tip)}</title>` +
        (ring ? `<rect class="ring" x="${p.x - p.w / 2 - 4}" y="${p.y - p.h / 2 - 4}" width="${p.w + 8}" height="${p.h + 8}" rx="${p.h / 2 + 4}"/>` : '') +
        `<rect class="node-box" x="${p.x - p.w / 2}" y="${p.y - p.h / 2}" width="${p.w}" height="${p.h}" rx="${p.h / 2}"/>` +
        (beeSrc ? `<image class="node-bee" href="${beeSrc}" x="${beeX}" y="${p.y - 9}" width="22" height="18"/>` : '') +
        (status ? `<circle class="status-dot ${esc(normalizeAgentStatus(status, !!n.m?.killed))}" cx="${dotX}" cy="${dotY}" r="${beeSrc ? 3 : 3.25}"/>` : '') +
        `<text class="node-label" x="${labelX}" y="${p.y + 4}">${esc(label)}</text>` +
        (bcast ? `<g class="bcast"><rect x="${p.x + p.w / 2 - bw + 6}" y="${p.y - p.h / 2 - 7}" width="${bw}" height="14" rx="7"/><text x="${p.x + p.w / 2 - bw / 2 + 6}" y="${p.y - p.h / 2 + 3}" text-anchor="middle">@all ${bcast}</text></g>` : '') +
        '</g>';
    }
    svg.innerHTML = `<defs>${defs}</defs>${edgesSvg}${nodesSvg}${countsSvg}${dots}`;
    svg.querySelectorAll('.dot-anim').forEach((a) => a.beginElement?.());
    renderReplayBar(all, upto, current);
  }

  function renderReplayBar(all, upto, current) {
    const isReplay = replay.idx !== null;
    $('graph-player')?.classList.toggle('is-replay', isReplay);
    const slider = $('replay-slider');
    slider.max = String(all.length);
    slider.value = String(upto);
    slider.style.setProperty('--pct', `${all.length ? (100 * upto) / all.length : 100}%`);
    const play = $('replay-play');
    const playMode = !isReplay ? 'launch' : (replay.playing ? 'pause' : 'play');
    if (play.dataset.icon !== playMode) {
      play.innerHTML = playMode === 'pause' ? `${ICON.pause}<span>Pause</span>` : (playMode === 'launch' ? `${ICON.play}<span>Replay</span>` : `${ICON.play}<span>Play</span>`);
      play.dataset.icon = playMode;
      play.setAttribute('aria-label', playMode === 'pause' ? 'Pause replay' : 'Play replay');
    }
    const liveBtn = $('replay-live');
    liveBtn.classList.toggle('on', !isReplay);
    liveBtn.setAttribute('aria-pressed', String(!isReplay));
    $('replay-start').disabled = replay.idx === 0;
    $('replay-back').disabled = upto <= 0;
    $('replay-fwd').disabled = !isReplay || upto >= all.length;
    const t0 = all.length ? msgMs(all[0]) : 0;
    const labelHtml = !isReplay
      ? `<b>${plural(all.length, 'post')}</b>${all.length > 1 ? ` · ${esc(fmtDur(msgMs(all[all.length - 1]) - t0))}` : ''}`
      : `<b>${upto}</b> of ${all.length}${current ? ` · #${current.seq} (+${esc(fmtDur(msgMs(current) - t0))})` : ''}`;
    setHtmlIfChanged($('replay-label'), labelHtml);
    const cap = $('replay-caption');
    if (!current) { cap.classList.add('hidden'); setHtmlIfChanged(cap, ''); return; }
    cap.classList.remove('hidden');
    setHtmlIfChanged(cap, `<div class="msg-head"><span class="msg-who"><span class="msg-author">${esc(senderOf(current))}</span>${recipientsHtml(current)}</span><span class="ts" title="${esc(`#${current.seq} · ${fmtFull(msgMs(current))}`)}">${esc(fmtClock(msgMs(current)))}</span></div><div class="msg-body md open">${md(textOf(current))}</div>`);
  }

  function replayDelay(all, idx) {
    const speed = parseFloat($('replay-speed').value) || 1;
    if ($('replay-timing').value === 'even' || idx <= 0 || idx >= all.length) return 1400 / speed;
    return Math.min(4000, Math.max(250, ((msgMs(all[idx]) - msgMs(all[idx - 1])) || 0) / 60 / speed));
  }
  function replayStop() { replay.playing = false; clearTimeout(replay.timer); replay.timer = null; }
  function replayTick() {
    const all = graphMsgs();
    if (replay.idx === null || replay.idx >= all.length) { replayStop(); renderGraph(); return; }
    replay.idx += 1;
    renderGraph();
    if (replay.idx >= all.length) { replayStop(); renderGraph(); return; }
    replay.timer = setTimeout(replayTick, replayDelay(all, replay.idx));
  }
  function replaySeek(idx) { replayStop(); replay.idx = Math.max(0, Math.min(idx, graphMsgs().length)); renderGraph(); }
  function replayToggle() {
    if (replay.playing) { replayStop(); renderGraph(); return; }
    const n = graphMsgs().length;
    if (!n) return;
    if (replay.idx === null || replay.idx >= n) replay.idx = 0;
    replay.playing = true;
    replay.timer = setTimeout(replayTick, 300);
    renderGraph();
  }
  function replayLive() { replayStop(); replay.idx = null; renderGraph(); }

  // ---------- lazy Raw tab (fetches ./api/swarm/raw ONLY when Raw tab is open) ----------
  function fmtBytes(n) { return n < 1024 ? `${n} B` : (n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`); }
  async function fetchLazyRaw(kind) {
    if (state.tab !== 'raw') return;
    const s = state.snap;
    if (!s) return;
    const cacheKey = `${state.etag || s.swarm || ''}|${kind}`;
    if (Object.hasOwn(state.rawCache, cacheKey) || state.rawLoading === cacheKey) return;
    state.rawLoading = cacheKey;
    try {
      const q = new URLSearchParams({ kind });
      const conv = currentConv();
      if (conv) q.set('conversationId', conv);
      const res = await getJson(`./api/swarm/raw?${q}`, { timeoutMs: 8000 });
      if (res && res.ok !== false) {
        if (kind === 'archive' && Array.isArray(res.messages)) state.rawCache[cacheKey] = res.messages.map((m) => JSON.stringify(m)).join('\n');
        else if (typeof res.content === 'string') state.rawCache[cacheKey] = res.content;
        else state.rawCache[cacheKey] = null;
      } else state.rawCache[cacheKey] = null;
    } catch { state.rawCache[cacheKey] = null; }
    finally {
      if (state.rawLoading === cacheKey) state.rawLoading = '';
      if (state.tab === 'raw' && state.rawKind === kind && state.snap === s) renderRaw();
    }
  }

  function renderRaw() {
    if (state.tab !== 'raw') return;
    const s = state.snap;
    const rawObj = s.raw && typeof s.raw === 'object' ? s.raw : {};
    const fallbackBoard = () => JSON.stringify({ meta: s.meta || null, plan: s.plan || null, channels: s.channels || [], members: s.members || [], messages: s.messages || [], claims: s.claims || [] }, null, 2);
    const hasMeta = typeof rawObj.meta === 'string' || !!s.meta;
    const hasMembers = typeof rawObj.members === 'string' || Array.isArray(s.members);
    const hasView = (typeof rawObj.view === 'string' && rawObj.view.length > 0) || !!s.view?.exists;
    const archiveCount = Number(s.archiveCount ?? s.meta?.archiveCount ?? 0) || 0;
    const hasArchive = (typeof rawObj.archive === 'string' && rawObj.archive.length > 0) || archiveCount > 0;
    document.querySelectorAll('.raw-btn').forEach((b) => {
      const k = b.dataset.raw;
      if (k === 'meta') b.classList.toggle('hidden', !hasMeta);
      else if (k === 'members') b.classList.toggle('hidden', !hasMembers);
      else if (k === 'view') b.classList.toggle('hidden', !hasView);
      else if (k === 'archive') b.classList.toggle('hidden', !hasArchive);
    });
    if ((state.rawKind === 'view' && !hasView) || (state.rawKind === 'meta' && !hasMeta) || (state.rawKind === 'members' && !hasMembers) || (state.rawKind === 'archive' && !hasArchive)) state.rawKind = 'board';

    const cacheKey = `${state.etag || s.swarm || ''}|${state.rawKind}`;
    const hasCached = Object.hasOwn(state.rawCache, cacheKey);
    const cachedText = hasCached ? state.rawCache[cacheKey] : undefined;
    if (typeof rawObj[state.rawKind] !== 'string' && !hasCached && state.rawLoading !== cacheKey) fetchLazyRaw(state.rawKind);

    let text = '';
    if (state.rawKind === 'board') text = typeof rawObj.board === 'string' ? rawObj.board : (typeof cachedText === 'string' ? cachedText : fallbackBoard());
    else if (state.rawKind === 'meta') text = typeof rawObj.meta === 'string' ? rawObj.meta : (typeof cachedText === 'string' ? cachedText : JSON.stringify(s.meta || {}, null, 2));
    else if (state.rawKind === 'members') text = typeof rawObj.members === 'string' ? rawObj.members : (typeof cachedText === 'string' ? cachedText : JSON.stringify(s.members || [], null, 2));
    else if (state.rawKind === 'view') text = typeof rawObj.view === 'string' ? rawObj.view : (typeof cachedText === 'string' ? cachedText : '');
    else if (state.rawKind === 'archive') text = typeof rawObj.archive === 'string' ? rawObj.archive : (typeof cachedText === 'string' ? cachedText : (archiveCount > 0 ? `Archived messages: ${archiveCount} (stored in board_archive.jsonl)` : ''));

    const file = { board: 'board.json', meta: 'meta.json', members: 'members.json', view: 'view.json', archive: 'board_archive.jsonl' }[state.rawKind] || '';
    const lines = text ? text.split('\n').filter(Boolean).length : 0;
    const rawDir = String(state.rawKind === 'view' ? s.view?.dir || s.dir : (s.dir || s.meta?.workspace || '')).replace(/[\\/]+$/, '');
    const sep = rawDir.includes('\\') && !rawDir.includes('/') ? '\\' : '/';
    const path = rawDir ? `${rawDir}${sep}${file}` : file;
    setHtmlIfChanged($('raw-meta'), `<span class="path" title="${esc(path)}"><span dir="ltr">${esc(path)}</span></span><span class="size">· ${esc(fmtBytes(text.length))}${lines ? ` · ${plural(lines, 'line')}` : ''}</span>`);
    state.rawIsEmpty = !text;
    const shown = text || '(empty)';
    if ($('raw').textContent !== shown) $('raw').textContent = shown;
    if ($('raw-copy')) $('raw-copy').disabled = state.rawIsEmpty;
    document.querySelectorAll('.raw-btn').forEach((b) => {
      const on = b.dataset.raw === state.rawKind;
      b.classList.toggle('on', on);
      b.setAttribute('aria-pressed', String(on));
    });
  }

  // ---------- overview ----------
  const ROLE_WORKER_RE = /^(?:narrator|monitor)(?:-\d+)?$/;
  const roleOf = (m) => {
    if (!m || typeof m !== 'object') return '';
    if (m.role && m.role !== 'worker') return m.role;
    const match = String(m.name ?? '').match(/^(narrator|monitor)(?:-\d+)?$/);
    return match ? match[1] : m.role || '';
  };
  const isRoleWorker = (m, roster = members()) => {
    if (typeof m === 'string') m = (Array.isArray(roster) ? roster : members()).find((mem) => mem.name === m) || { name: m };
    if (!m || typeof m !== 'object') return false;
    const role = String(m.role || '').toLowerCase();
    return Boolean(m.roleWorker || m.narrator || role === 'narrator' || role === 'monitor' || ROLE_WORKER_RE.test(String(m.name ?? '')));
  };
  const ITEM_ID_RE = /^[a-z0-9-]{1,40}$/;
  const STALE_LAG = 10, STALE_IDLE_MS = 60 * 1000;
  const WS_STATES = ['active', 'blocked', 'review', 'queued', 'done', 'failed'];
  const ATT_KINDS = ['decision', 'failure', 'review', 'stuck', 'quota', 'error', 'fyi'];
  const SEVERITIES = ['high', 'med', 'low'];
  const str = (v, max) => (typeof v === 'string' ? v : typeof v === 'number' ? String(v) : '').slice(0, max).trim();
  const list = (v, max) => (Array.isArray(v) ? v.slice(0, max).filter((x) => x && typeof x === 'object') : []);
  const posInt = (v) => (Number.isInteger(v) && v > 0 ? v : 0);

  function cleanRefs(refs, snap) {
    const out = [];
    if (!Array.isArray(refs)) return out;
    for (const r of refs.slice(0, 12)) {
      if (typeof r === 'string') {
        const m = r.trim().match(/^#?(\d{1,9})$/);
        if (m) { const seq = Number(m[1]); if (posInt(seq)) out.push({ seq, unverified: seq > snap.head }); }
        continue;
      }
      if (!r || typeof r !== 'object') continue;
      if (posInt(r.seq)) out.push({ seq: r.seq, unverified: r.seq > snap.head });
      else if (typeof r.member === 'string' && r.member) {
        const name = str(r.member, 60);
        out.push({ member: name, unverified: !snap.members.some((m) => m.name === name) });
      }
    }
    return out;
  }

  function sanitizeView(v, snap) {
    if (!v || typeof v !== 'object' || Array.isArray(v)) return null;
    const ids = new Set();
    const itemId = (x) => { const id = typeof x === 'string' && ITEM_ID_RE.test(x) ? x : ''; if (id) ids.add(id); return id; };
    const base = (it) => { const refs = cleanRefs(it.refs, snap); return { id: itemId(it.id), refs, uncited: refs.length === 0 }; };
    const rank = (arr, x) => (arr.includes(x) ? arr.indexOf(x) : arr.length);
    const attention = list(v.attention, 30).map((a) => ({
      ...base(a), kind: ATT_KINDS.includes(a.kind) ? a.kind : 'fyi', severity: SEVERITIES.includes(a.severity) ? a.severity : 'low',
      title: str(a.title, 200), why: str(a.why, 400),
    })).filter((a) => a.title).sort((a, b) => rank(ATT_KINDS, a.kind) - rank(ATT_KINDS, b.kind) || rank(SEVERITIES, a.severity) - rank(SEVERITIES, b.severity));
    const workstreams = list(v.workstreams, 40).map((w) => {
      const rawAssignees = Array.isArray(w.assignees) ? w.assignees : (Array.isArray(w.owners) ? w.owners : (w.assignee ? [w.assignee] : []));
      return { ...base(w), title: str(w.title || w.task, 160), assignees: rawAssignees.slice(0, 8).map((o) => str(o, 60)).filter(Boolean), state: WS_STATES.includes(w.state) ? w.state : 'queued', note: str(w.note || w.evidence, 300) };
    }).filter((w) => w.title);
    const textItems = (arr) => list(arr, 30).map((m) => ({ ...base(m), text: str(m.text || m.event || m.risk, 300) })).filter((m) => m.text);
    const phase = v.phase && typeof v.phase === 'object' ? { label: str(v.phase.label, 40), index: posInt(v.phase.index), total: posInt(v.phase.total) }
      : (v.now && typeof v.now === 'object' && typeof v.now.phase === 'string' ? { label: str(v.now.phase, 40), index: 1, total: 1 } : null);
    const ack = v.feedback_ack && typeof v.feedback_ack === 'object' ? { through_seq: posInt(v.feedback_ack.through_seq), text: str(v.feedback_ack.text, 300) } : null;
    const headlineFallback = typeof v.goal === 'string' ? v.goal : (v.goal?.title || v.now?.summary || v.now?.phase || '');
    const threads = list(v.threads, 24).map((t) => ({
      id: itemId(t.id) || str(t.title, 48), title: str(t.title, 80), goal: str(t.goal, 200), now: str(t.now, 200), state: str(t.state, 24),
      workstreams: list(t.workstreams, 40).map((w) => str(w, 60)).filter(Boolean), attention: list(t.attention, 20).map((a) => str(a, 60)).filter(Boolean),
    })).filter((t) => t.title);
    return {
      ids,
      view: {
        version: posInt(v.version) || 1, as_of_seq: posInt(v.as_of_seq ?? v.board?.head), updated_at: str(v.updated_at || v.generatedAt, 40),
        headline: str(v.headline || headlineFallback, 300), running_summary: str(v.running_summary || v.runningSummary || v.summary || '', 1200),
        phase: phase?.label ? phase : null, attention, workstreams, threads, milestones: textItems(v.milestones), risks: textItems(v.risks),
        feedback_ack: ack?.text ? ack : null,
      },
    };
  }

  const ov = { model: null };
  const narratorOf = () => state.snap?.narrator || null;
  const liveNarrator = () => !!narratorOf() && !['absent', 'killed'].includes(state.snap.narratorState);
  const viewExists = () => !!state.snap?.view?.exists;
  const rawViewExists = () => viewExists() || (typeof state.snap?.raw?.view === 'string' && state.snap.raw.view.length > 0);
  const builtinOn = () => state.snap?.builtinOverview === true;
  const hasOverview = () => builtinOn() || (liveNarrator() && !!ov.model);
  const overviewOn = () => builtinOn() || viewExists();
  const graphOn = () => state.snap?.graphTab !== false;
  const rawOn = () => state.snap?.rawTab !== false;
  const isValidConvId = (id) => typeof id === 'string' && /^[A-Za-z0-9][A-Za-z0-9_-]{2,127}$/.test(id.trim());
  const primaryConv = () => { const s = state.snap; const cid = String(s?.primaryConversationId || s?.meta?.primaryConversationId || '').trim(); return isValidConvId(cid) ? cid : ''; };
  const coordinatorConv = () => { const s = state.snap; const m = (s?.members || []).find((x) => x.role === 'coordinator'); return convIdOf(m) || s?.meta?.coordinatorConversationId || ''; };

  function autoSelectTab() {
    const on = overviewOn();
    $('tabbtn-overview').classList.toggle('hidden', !on);
    $('tabbtn-graph').classList.toggle('hidden', !graphOn());
    $('tabbtn-raw').classList.toggle('hidden', !rawOn());
    $('raw-btn-view')?.classList.toggle('hidden', !rawViewExists());
    syncTabsOverflow();
    if (!rawViewExists() && state.rawKind === 'view') { state.rawKind = 'board'; state.dirtyTabs.add('raw'); }
    if ((!on && state.tab === 'overview') || (!graphOn() && state.tab === 'graph') || (!rawOn() && state.tab === 'raw')) { selectTab('feed'); return; }
    if (state.tabChosen || state.tab === 'agent') return;
    const want = hasOverview() ? 'overview' : 'feed';
    if (state.tab !== want) selectTab(want);
  }

  function nextNarratorName() {
    let max = 0;
    for (const m of members()) { const g = m.name.match(/^narrator(?:-(\d+))?$/); if (g) max = Math.max(max, g[1] ? Number(g[1]) : 1); }
    return `narrator-${max + 1}`;
  }
  const ago = (ms) => (Number.isFinite(ms) && ms > 0 ? `${fmtDur(Date.now() - ms)} ago` : '');
  const STATE_BADGE = { working: ['updating', 'The narrator is updating the overview'], waiting: ['watching', 'The narrator is waiting for new board posts'], killed: ['stopped', 'The narrator was stopped; the overview no longer updates'] };

  function renderOverviewBadge() {
    const s = state.snap;
    if (!s) return;
    const sys = s.systemAttention || [];
    const coord = (s.members || []).find((m) => m.role === 'coordinator' && !m.killed);
    const msgs = s.messages || [], lastMsg = msgs[msgs.length - 1];
    const swarmDone = !!coord && senderOf(lastMsg) === coord.name && /^\[done\]/i.test(String(textOf(lastMsg) || '').trim());
    const coordSys = coord ? sys.filter((it) => it.member === coord.name).length : 0;
    const want = swarmDone ? 0 : coordSys + (coord?.status === 'waiting' && coord.replied && coord.replyAsk ? 1 : 0);
    const badge = $('tab-badge-overview');
    if (badge) {
      const next = want ? String(want) : '';
      if (badge.textContent !== next) badge.textContent = next;
      badge.classList.toggle('hidden', !want);
      syncTabsOverflow();
    }
  }

  function renderOverviewChrome() {
    const s = state.snap;
    if (!s || !overviewOn()) return;
    const n = s.narrator, v = ov.model?.view;
    let status = '';
    if (n) {
      const [label, tip] = s.narratorState === 'paused' ? [`paused: ${n.reason === 'quota' ? 'quota' : 'error'}`, `Last step failed: ${n.detail}`] : STATE_BADGE[s.narratorState] || ['', ''];
      const read = Math.max(v?.as_of_seq || 0, n.last_read_seq || n.lastReadSeq || 0);
      const lag = Math.max(0, (s.head || 0) - read);
      const stale = !!v && s.narratorState !== 'working' && (lag >= STALE_LAG || (lag > 0 && Date.now() - (n.transcriptMtime || 0) > STALE_IDLE_MS));
      const updated = ago(s.view?.jsonMtime);
      status = `<span class="ov-who" title="${esc(`${n.name} · ${convIdOf(n)}`)}">◉ ${esc(n.name)}</span>` +
        (label ? `<span class="badge ${esc(s.narratorState)}" data-testid="swarm-overview-badge" title="${esc(tip)}">${esc(label)}</span>` : '') +
        (stale ? `<span class="badge stale" data-testid="swarm-overview-stale" title="${esc(`${plural(lag, 'post')} since update`)}">stale</span>` : '') +
        `<span class="spacer"></span><span class="ov-fresh" data-testid="swarm-overview-freshness">read #${read}${updated ? ` · updated ${esc(updated)}` : ''}</span>`;
    }
    setHtmlIfChanged($('ov-status'), status);
    $('ov-status').classList.toggle('hidden', !status);
    const sys = s.systemAttention || [];
    const sysHtml = sys.map((it) => {
      const since = it.kind === 'stuck' && it.since ? ` for ${fmtDur(Date.now() - it.since)}` : '';
      const memName = it.member && memberOf(it.member) ? it.member : '';
      const cid = it.conversationId || it.conversation_id || '';
      const openBtn = memName ? `<button type="button" class="ghost-btn sm" data-open-member="${esc(memName)}">Open</button>`
        : (canOpenConversation() && cid && cid !== currentConv() ? `<button type="button" class="ghost-btn sm" data-open="${esc(cid)}">Open</button>` : '');
      return `<div class="ov-sys ${esc(it.kind)}" role="listitem" data-testid="swarm-overview-system-item" title="${esc(it.detail || '')}"><span class="ov-sys-icon" aria-hidden="true">⚠</span><span class="ov-sys-text"><b>system:</b> ${esc(it.text)}${esc(since)}</span>${openBtn}</div>`;
    }).join('');
    setHtmlIfChanged($('ov-system'), sysHtml);
    $('ov-system').classList.toggle('hidden', !sysHtml);

    let noticeText = '';
    if (s.narratorState === 'absent') noticeText = 'No narrator in this swarm. Ask the coordinator to add one.';
    else if (s.narratorState === 'killed') noticeText = `The narrator (<b>${esc(n.name)}</b>) was stopped. Ask the coordinator to add a new one (<code>${esc(nextNarratorName())}</code>).`;
    else if (!ov.model) noticeText = s.view?.jsonError === 'too_large' ? "The narrator's view.json is over 64 KB." : (s.view?.jsonError === 'invalid' ? "The narrator's view.json isn't valid JSON yet." : "The narrator hasn't published an overview yet.");
    else if (s.view?.jsonError) noticeText = 'Showing the last good view.json; the current file is ' + (s.view.jsonError === 'too_large' ? 'over 64 KB.' : 'not valid JSON.');
    setHtmlIfChanged($('ov-notice'), noticeText);
    $('ov-notice').classList.toggle('hidden', !noticeText);

    const hasCoord = !!(s.members || []).find((m) => m.role === 'coordinator' || m.name === 'coordinator');
    $('ov-footer').classList.toggle('hidden', !n && !ov.model && !hasCoord);
    $('ov-open-coord').classList.toggle('hidden', !hasCoord && !coordinatorConv());
    const ack = v?.feedback_ack;
    const ackHtml = ack ? `Last change: “${esc(ack.text)}”${ack.through_seq ? ` <button type="button" class="ref" data-ov-seq="${ack.through_seq}">#${ack.through_seq}</button>` : ''}` : '';
    setHtmlIfChanged($('ov-ack'), ackHtml);
    $('ov-ack').classList.toggle('hidden', !ackHtml);
    renderOverviewBadge();
  }

  function renderOverview() {
    const s = state.snap;
    if (!s) return;
    // Reuse ov.model already sanitized in ingest() (no duplicate sanitizeView!)
    renderOverviewChrome();
    $('ov-plain').classList.remove('hidden');
    $('tab-overview').classList.add('clean');
    const safeSnap = ov.model ? { ...s, view: { ...s.view, json: ov.model.view } } : (s.view ? { ...s, view: { ...s.view, json: null } } : s);
    window.SwarmHive.update(safeSnap, $('ov-plain'), { view: 'overview' });
  }

  function clearFilters() {
    $('f-agent').value = ''; $('f-mention').value = '';
    if ($('f-kind')) $('f-kind').value = '';
    if ($('f-channel')) { $('f-channel').value = ''; $('f-channel').classList.remove('set'); }
    $('f-search').value = '';
    $('f-agent').classList.remove('set'); $('f-mention').classList.remove('set'); $('f-kind')?.classList.remove('set');
    state.hiddenAgents.clear(); state.channel = '';
    renderAgents(); renderChannels(); renderFeed();
  }

  function goToPost(seq) {
    const s = state.snap;
    if (!s || !posInt(seq) || !s.messages?.some((m) => m.seq === seq)) return;
    state.stick = false;
    selectTab('feed', false, true);
    let el = $('feed').querySelector(`[data-seq="${seq}"]`);
    if (!el && filtersActive()) { clearFilters(); el = $('feed').querySelector(`[data-seq="${seq}"]`); }
    if (!el) {
      const allMsgs = visibleMessages(), idx = allMsgs.findIndex((m) => m.seq === seq);
      if (idx >= 0) { state.feedWindow = Math.max(state.feedWindow, allMsgs.length - idx + 20); renderFeed(); el = $('feed').querySelector(`[data-seq="${seq}"]`); }
    }
    if (!el) return;
    state.stick = false;
    el.scrollIntoView({ block: 'center' });
    el.classList.remove('target'); void el.offsetWidth; el.classList.add('target');
    setTimeout(() => el.classList.remove('target'), 1800);
    updateJump();
  }

  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch { /* fallback */ }
    try {
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0';
      document.body.appendChild(ta); ta.select();
      const ok = document.execCommand('copy'); ta.remove();
      return ok;
    } catch { return false; }
  }

  let toastTimer = 0;
  function toast(msg) {
    const t = $('toast');
    t.textContent = msg; t.classList.remove('hidden');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.add('hidden'), 3500);
  }

  // ---------- Master-Detail Agent Inspector (per-subagent cache, zero tab pollution) ----------
  function ensureAgentData(name) {
    if (!state.agentTabData[name]) {
      state.agentTabData[name] = {
        selectedSubagent: '',
        subagents: [],
        sessions: Object.create(null),
      };
    }
    return state.agentTabData[name];
  }
  function getAgentSession(name, subId = '') {
    const data = ensureAgentData(name);
    const key = String(subId || '');
    if (!data.sessions[key]) {
      data.sessions[key] = {
        messages: [], messagesVersion: 0, telemetry: null, live: null,
        hasMore: false, totalCount: 0, lastId: 0, limit: 100,
        loading: false, error: null, stick: true, scrollTop: 0, hasNewWhileScrolled: false,
        reqGen: 0, lastCommittedSig: '', lastLiveSig: '', committedInputKey: '',
        committedDeferred: false, cachedCommittedToolIds: null,
        cachedLiveReasoning: null, cachedLiveTranscript: null,
        seenDKeys: new Set(), msgHtmlCache: new Map(),
      };
    }
    return data.sessions[key];
  }

  function saveActiveAgentScroll() {
    if (state.tab !== 'agent' || !state.activeAgent) return;
    const data = state.agentTabData[state.activeAgent];
    if (!data) return;
    const sess = getAgentSession(state.activeAgent, data.selectedSubagent);
    sess.scrollTop = window.scrollY;
  }

  function effectiveAgentStatus(name, sess, data, m) {
    if (m?.killed) return 'killed';
    const boardSt = m?.status ? normalizeAgentStatus(m.status, !!m?.killed) : '';
    if (boardSt === 'killed' || boardSt === 'failed') return boardSt;
    const tel = sess?.telemetry || {};
    const baseSt = normalizeAgentStatus(tel.state || m?.status || 'waiting', !!m?.killed);
    if (baseSt === 'killed' || baseSt === 'failed') return baseSt;
    const subId = String(data?.selectedSubagent || '').trim();
    if (subId) {
      const subs = (Array.isArray(data?.subagents) && data.subagents.length ? data.subagents : m?.subagents) || [];
      const hit = subs.find((s) => s && String(s.sessionId || s.id || '') === subId);
      if (hit) return normalizeAgentStatus(hit.state || hit.status || 'waiting', false);
    }
    return baseSt;
  }

  function updateAgentJump(name) {
    const btn = $('agent-jump-live'), dot = $('agent-jump-dot');
    if (!btn) return;
    const onAgent = !!name && state.tab === 'agent' && state.activeAgent === name && state.view === 'board';
    const data = onAgent ? state.agentTabData[name] : null;
    const sess = data ? getAgentSession(name, data.selectedSubagent) : null;
    const scrollable = docScrollHeight() > window.innerHeight + 80;
    const show = Boolean(onAgent && sess && !sess.stick && scrollable);
    btn.classList.toggle('hidden', !show);
    if (dot) dot.classList.toggle('hidden', !(show && sess?.hasNewWhileScrolled));
  }

  function stopAgentPoll() {
    clearTimeout(state.agentPollTimer);
    state.agentPollTimer = 0;
    if (state.agentPollAbort) { state.agentPollAbort.abort(); state.agentPollAbort = null; }
    if (state.agentOlderAbort) { state.agentOlderAbort.abort(); state.agentOlderAbort = null; }
  }

  function scheduleAgentPoll(name) {
    clearTimeout(state.agentPollTimer);
    state.agentPollTimer = 0;
    if (state.tab !== 'agent' || state.activeAgent !== name || isHidden()) return;
    const m = memberOf(name), data = ensureAgentData(name), sess = getAgentSession(name, data.selectedSubagent);
    const st = effectiveAgentStatus(name, sess, data, m);
    const intervalMs = st === 'working' ? 750 : 3500;
    state.agentPollTimer = setTimeout(() => {
      if (state.tab === 'agent' && state.activeAgent === name && !isHidden()) {
        fetchAgentHistory(name, { incremental: true });
      }
    }, intervalMs);
  }

  async function fetchAgentHistory(name, { incremental = false, older = false } = {}) {
    if (isHidden()) return;
    const conv = currentConv();
    if (!conv || !name) return;
    const data = ensureAgentData(name);
    const reqSub = String(data.selectedSubagent || '');
    const sess = getAgentSession(name, reqSub);
    const myGen = ++sess.reqGen;
    let olderRestore = null, beforeId = 0;
    if (older) {
      olderRestore = { prevY: window.scrollY, prevHeight: docScrollHeight() };
      if (sess.messages.length) {
        let minId = Infinity;
        for (const x of sess.messages) { const nid = Number(x?.id); if (Number.isFinite(nid) && nid > 0 && nid < minId) minId = nid; }
        if (Number.isFinite(minId) && minId > 1) beforeId = minId;
      }
      if (!beforeId) sess.limit = Math.min(300, (sess.limit || 100) + 100);
      incremental = false;
    }

    // Split olderAbort from livePollAbort so background 750ms poll NEVER aborts Show older
    const ac = new AbortController();
    if (older) {
      if (state.agentOlderAbort) state.agentOlderAbort.abort();
      state.agentOlderAbort = ac;
    } else {
      if (state.agentPollAbort) state.agentPollAbort.abort();
      state.agentPollAbort = ac;
    }

    if (!sess.messages.length) sess.loading = true;
    sess.error = null;
    if (state.tab === 'agent' && state.activeAgent === name && !sess.messages.length) renderAgentPane(name);

    const qs = new URLSearchParams({ conversationId: conv, member: name, limit: String(beforeId > 0 ? 100 : (sess.limit || 100)) });
    if (beforeId > 0) qs.set('before_id', String(beforeId));
    else if (incremental && sess.lastId > 0) qs.set('after_id', String(sess.lastId));
    if (reqSub) qs.set('subagent_session_id', reqSub);

    try {
      const res = await getJson(`./api/member/history?${qs.toString()}`, { signal: ac.signal, timeoutMs: 8000 });
      if (ac.signal.aborted || String(data.selectedSubagent || '') !== reqSub || currentConv() !== conv) return;
      if (!older && myGen !== sess.reqGen) return;
      sess.loading = false;
      const incoming = Array.isArray(res.messages) ? res.messages : [];
      let addedNew = false;
      if ((incremental && sess.lastId > 0) || beforeId > 0) {
        if (incoming.length) {
          const seen = new Set(sess.messages.map((x) => x.id));
          for (const msg of incoming) {
            if (msg && !seen.has(msg.id)) { seen.add(msg.id); sess.messages.push(msg); addedNew = true; }
          }
          if (addedNew) {
            sess.messages.sort((a, b) => (Number(a.id) || 0) - (Number(b.id) || 0));
            sess.messagesVersion = (sess.messagesVersion || 0) + 1;
          }
        }
      } else {
        const seen = new Set(), deduped = [];
        for (const msg of incoming) if (msg && !seen.has(msg.id)) { seen.add(msg.id); deduped.push(msg); }
        sess.messages = deduped;
        sess.messagesVersion = (sess.messagesVersion || 0) + 1;
      }
      if (typeof res.hasMore === 'boolean') sess.hasMore = res.hasMore;
      if (typeof res.totalCount === 'number') sess.totalCount = res.totalCount;
      let maxMsgId = 0;
      for (const x of sess.messages) { const nid = Number(x?.id) || 0; if (nid > maxMsgId) maxMsgId = nid; }
      const resLastId = (typeof res.lastId === 'number' && res.lastId > 0) ? res.lastId : 0;
      sess.lastId = (incremental || beforeId > 0) ? Math.max(sess.lastId || 0, resLastId, maxMsgId) : (resLastId || maxMsgId);
      if (Array.isArray(res.subagents)) data.subagents = res.subagents;
      const m = memberOf(name);
      sess.telemetry = {
        tokens: res.tokens || null, tps: res.tps ?? null, tpsEstimated: !!res.tpsEstimated,
        currentTool: res.currentTool ?? null, state: normalizeAgentStatus(res.state || '', !!m?.killed),
        model: res.model || '', workspace: res.workspace || res.worktreePath || res.workdir || '',
      };
      const nextLive = (!m?.killed && !reqSub && res.live && typeof res.live === 'object') ? res.live : null;
      const prevLiveSig = JSON.stringify(sess.live || null);
      const nextLiveSig = JSON.stringify(nextLive);
      sess.live = nextLive;
      if (!sess.stick && (addedNew || (nextLive && prevLiveSig !== nextLiveSig))) sess.hasNewWhileScrolled = true;
      if (state.tab === 'agent' && state.activeAgent === name) renderAgentPane(name, { olderRestore });
    } catch (err) {
      if (ac.signal.aborted || String(data.selectedSubagent || '') !== reqSub || currentConv() !== conv) return;
      sess.loading = false;
      sess.error = err?.message || 'Failed to load history';
      if (state.tab === 'agent' && state.activeAgent === name) renderAgentPane(name);
    } finally {
      if (older && state.agentOlderAbort === ac) state.agentOlderAbort = null;
      if (!older && state.agentPollAbort === ac) state.agentPollAbort = null;
      if (!older && state.tab === 'agent' && state.activeAgent === name && currentConv() === conv) scheduleAgentPoll(name);
    }
  }

  function openAgentInspector(name, subSessionId = '') {
    if (!name) return;
    saveActiveAgentScroll();
    if (state.tab !== 'agent' && TABS.includes(state.tab)) state.prevTab = state.tab;
    const data = ensureAgentData(name);
    // Always sync selectedSubagent (clears subagent when clicking parent worker!)
    data.selectedSubagent = String(subSessionId || '');
    state.activeAgent = name;
    selectTab('agent', false, true);
  }

  function closeAgentInspector() {
    saveActiveAgentScroll();
    stopAgentPoll();
    const target = TABS.includes(state.prevTab) ? state.prevTab : 'members';
    state.activeAgent = '';
    selectTab(target, false, true);
  }

  function parseToolArgsPreview(rawArgs) {
    if (rawArgs == null) return '';
    let obj = rawArgs;
    if (typeof rawArgs === 'string') {
      const s = rawArgs.trim();
      if (!s) return '';
      if (s.length > 200000) return s.slice(0, 90);
      try { obj = JSON.parse(s); } catch { return s.slice(0, 90); }
    }
    if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
      const keys = Object.keys(obj);
      if (!keys.length) return '';
      const prefKey = keys.find((k) => /^(?:path|file_path|filePath|TargetFile|command|cmd|query|pattern|url|name|text)$/i.test(k)) || keys[0];
      const firstVal = obj[prefKey];
      const valStr = typeof firstVal === 'string' ? firstVal : JSON.stringify(firstVal);
      const preview = `${prefKey}=${valStr}`;
      return preview.length > 100 ? `${preview.slice(0, 97)}...` : preview;
    }
    const strVal = JSON.stringify(obj);
    return strVal.length > 100 ? `${strVal.slice(0, 97)}...` : strVal;
  }

  const CAP_DETAIL_TEXT = 16000, CAP_DETAIL_LINES = 400, PRE_CLAMP_LINES = 16;
  function formatJsonOrText(val) {
    if (val == null) return '';
    let out = '', origLen = 0;
    if (typeof val === 'string') {
      origLen = val.length;
      if (origLen > CAP_DETAIL_TEXT) out = val.slice(0, CAP_DETAIL_TEXT);
      else {
        const t = val.trim();
        if ((t.startsWith('{') && t.endsWith('}')) || (t.startsWith('[') && t.endsWith(']'))) {
          try { out = JSON.stringify(JSON.parse(t), null, 2); } catch { out = val; }
        } else out = val;
      }
    } else {
      try { out = JSON.stringify(val, null, 2); } catch { out = String(val); }
      origLen = out.length;
    }
    let truncated = origLen > CAP_DETAIL_TEXT && out.length >= CAP_DETAIL_TEXT;
    if (out.length > CAP_DETAIL_TEXT) { out = out.slice(0, CAP_DETAIL_TEXT); truncated = true; }
    const lines = out.split('\n');
    if (lines.length > CAP_DETAIL_LINES) { out = lines.slice(0, CAP_DETAIL_LINES).join('\n'); truncated = true; }
    return truncated ? `${out}\n… (truncated, ${fmtBytes(origLen)} total)` : out;
  }

  function renderClampedPreHtml(text) {
    const lineCount = text ? text.split('\n').length : 0;
    if (lineCount > PRE_CLAMP_LINES) {
      return `<pre class="ag-tool-pre clamped">${esc(text)}</pre><button type="button" class="ghost-btn sm ag-pre-more" data-pre-toggle data-lines="${lineCount}">Show all ${lineCount} lines</button>`;
    }
    return `<pre class="ag-tool-pre">${esc(text)}</pre>`;
  }

  const TOOL_HUMAN_LABELS = {
    read_file: 'Read', write_file: 'Write', write_to_file: 'Write', create_file: 'Create file',
    edit_file: 'Edit', patch: 'Patch', patch_file: 'Patch', apply_patch: 'Apply patch',
    replace_file_content: 'Edit', multi_replace_file_content: 'Edit', str_replace_editor: 'Edit', delete_file: 'Delete file',
    terminal: 'Run terminal', bash: 'Run terminal', run_command: 'Run terminal', exec: 'Run terminal',
    search_files: 'Search', grep: 'Search', grep_search: 'Search', ripgrep: 'Search',
    find_files: 'Find files', find_by_name: 'Find files', list_dir: 'List directory', ls: 'List directory',
    post_message: 'Post to board', read_board: 'Read board', swarm_wait: 'Wait on board',
    delegate_task: 'Delegate subagent', web_search: 'Web search', search_web: 'Web search', web_fetch: 'Fetch URL', fetch_url: 'Fetch URL',
  };
  const humanToolLabel = (tcName) => TOOL_HUMAN_LABELS[String(tcName || '').trim().toLowerCase()] || '';

  function contentToText(rawContent) {
    if (rawContent == null) return '';
    if (typeof rawContent === 'string') return rawContent;
    if (Array.isArray(rawContent)) return rawContent.map((p) => (typeof p === 'string' ? p : (p && typeof p === 'object' ? String(p.text ?? p.content ?? '') : ''))).filter(Boolean).join('\n');
    if (typeof rawContent === 'object') return String(rawContent.text ?? rawContent.content ?? '');
    return String(rawContent);
  }

  /* Auto-collapse [SYSTEM/ROLE]...[TASK], [Board @mention wakeup], and "You are <name> in Hermes swarm..." preambles */
  function unwrapUserPrompt(rawContent) {
    const text = contentToText(rawContent).replace(/\r\n?/g, '\n').trim();
    const sysStart = text.match(/^\s*\[SYSTEM\s*\/\s*ROLE\]\s*\n([\s\S]*)$/i);
    if (sysStart) {
      const rest = sysStart[1];
      const splitLast = rest.match(/^([\s\S]*)\n+\[TASK\]\s*(?:\n([\s\S]*))?$/i);
      if (splitLast) return { systemBrief: splitLast[1].trim(), briefLabel: 'System / Role brief', taskText: String(splitLast[2] || '').trim() || '(See System / Role brief)' };
      const leadTask = rest.match(/^\[TASK\]\s*(?:\n([\s\S]*))?$/i);
      if (leadTask) return { systemBrief: '', briefLabel: '', taskText: String(leadTask[1] || '').trim() || '(No task text)' };
    }
    const taskOnly = text.match(/^\s*\[TASK\]\s*(?:\n([\s\S]*))?$/i);
    if (taskOnly) return { systemBrief: '', briefLabel: '', taskText: String(taskOnly[1] || '').trim() || '(No task text)' };

    const wakeupMatch = text.match(/^(\[(?:Batched\s+)?Board\s+@mention\s+wakeup[^\]]*\][^\n]*(?:\n(?:[^\n]*?(?:read_board|post_message|swarm_wait|Do not|Remember|Respond)[^\n]*))*)(\n\n[\s\S]+)?$/i);
    if (wakeupMatch) {
      const rest = String(wakeupMatch[2] || '').trim();
      if (rest) return { systemBrief: wakeupMatch[1].trim(), briefLabel: 'Board wakeup preamble', taskText: rest };
      const lines = text.split('\n');
      if (lines.length > 2) return { systemBrief: lines[0].trim(), briefLabel: 'Board wakeup preamble', taskText: lines.slice(1).join('\n').trim() };
    }

    const swarmPreMatch = text.match(/^(You\s+are\s+[`'"*]?[\w-]+[`'"*]?\s+(?:in\s+(?:this\s+)?(?:Hermes\s+)?swarm|\(Tier-)[\s\S]*?)\n+(?:(?:Task|Assignment|Goal|Objective)\s*:\s*|\n)([\s\S]+)$/i);
    if (swarmPreMatch && swarmPreMatch[1].length >= 40) {
      return { systemBrief: swarmPreMatch[1].trim(), briefLabel: 'Swarm role preamble', taskText: swarmPreMatch[2].trim() };
    }
    return { systemBrief: '', briefLabel: '', taskText: text };
  }

  function resolveAllowedFileUri(rawPath) {
    if (!rawPath || typeof rawPath !== 'string' || rawPath.includes('\0') || rawPath.includes('%') || rawPath.startsWith('\\\\')) return null;
    const norm = rawPath.trim().replace(/\\/g, '/').replace(/\/+$/, '');
    if (!norm || norm.split('/').includes('..')) return null;
    const allowed = state.snap?.allowedFiles;
    if (!allowed || typeof allowed !== 'object') return null;
    const isSafeUri = (u) => typeof u === 'string' && /^file:\/\/\//i.test(u) && !u.includes('..') && !/%2e/i.test(u);
    const trimUriSlash = (u) => (u.length > 8 && u.endsWith('/') ? u.slice(0, -1) : u);
    const normWin = (p) => String(p || '').replace(/\\/g, '/').replace(/\/+$/, '').replace(/^[A-Z]:/, (d) => d.toLowerCase());
    if (Object.hasOwn(allowed, rawPath) && isSafeUri(allowed[rawPath])) return allowed[rawPath];
    if (Object.hasOwn(allowed, norm) && isSafeUri(allowed[norm])) return allowed[norm];
    const allowedEntries = Object.entries(allowed).filter(([, u]) => isSafeUri(u)).map(([k, u]) => ({ keyNorm: normWin(k), uri: trimUriSlash(u) }));
    const candidateRoots = [state.snap?.workspace, state.snap?.meta?.workspace, state.snap?.dir, state.snap?.view?.dir].map((r) => String(r || '').trim()).filter(Boolean);
    const authorizedRoots = [];
    for (const r of candidateRoots) {
      const nr = normWin(r);
      const hit = nr && allowedEntries.find((e) => e.keyNorm === nr);
      if (hit && !authorizedRoots.some((x) => x.normRoot === nr)) authorizedRoots.push({ normRoot: nr, uriRoot: hit.uri });
    }
    const primaryRoot = authorizedRoots[0] || null;
    const encodeRelUri = (uriRoot, rel) => {
      const parts = rel.split('/').filter(Boolean);
      if (!parts.length || parts.some((p) => p === '..' || p === '.')) return null;
      return `${uriRoot}/${parts.map((p) => encodeURIComponent(p)).join('/')}`;
    };
    if (!/^(?:\/|[a-zA-Z]:\/)/.test(norm)) {
      const rel = norm.replace(/^\.\//, '');
      if (!rel) return null;
      if (Object.hasOwn(allowed, rel) && isSafeUri(allowed[rel])) return allowed[rel];
      const built = primaryRoot ? encodeRelUri(primaryRoot.uriRoot, rel) : null;
      return built && isSafeUri(built) ? built : null;
    }
    const nNorm = normWin(norm);
    for (const e of allowedEntries) if (e.keyNorm === nNorm) return e.uri;
    for (const root of authorizedRoots) {
      if (nNorm === root.normRoot) return root.uriRoot;
      if (nNorm.startsWith(`${root.normRoot}/`)) {
        const built = encodeRelUri(root.uriRoot, norm.slice(root.normRoot.length + 1));
        return built && isSafeUri(built) ? built : null;
      }
    }
    return null;
  }

  const FILE_MUTATE_RE = /^(?:edit_file|write_file|write_to_file|create_file|patch|patch_file|apply_patch|str_replace_editor|replace_file_content|multi_replace_file_content|delete_file)$/i;
  function countLines(strVal) {
    if (typeof strVal !== 'string' || !strVal.length) return 0;
    const norm = strVal.replace(/\r\n?/g, '\n'), lines = norm.split('\n');
    return norm.endsWith('\n') ? Math.max(1, lines.length - 1) : lines.length;
  }
  const normSlashPath = (p) => String(p || '').trim().replace(/\\/g, '/').replace(/\/{2,}/g, '/').replace(/\/+$/, '');
  const cmpPathKey = (p) => normSlashPath(p).replace(/^[A-Z]:/, (d) => d.toLowerCase());
  function workspaceRootsFor(name, sess) {
    const m = memberOf(name);
    const primary = [m?.worktreePath, m?.workspace, m?.workdir, sess?.telemetry?.workspace, state.snap?.workspace, state.snap?.meta?.workspace].map(normSlashPath).filter(Boolean);
    const listRoots = primary.length ? primary : [state.snap?.dir, state.snap?.view?.dir].map(normSlashPath).filter(Boolean);
    const seen = new Set(), out = [];
    for (const r of listRoots) {
      const cmp = cmpPathKey(r).toLowerCase();
      if (!seen.has(cmp)) { seen.add(cmp); out.push({ raw: r, cmp, isWin: /^[a-z]:\//i.test(r) }); }
    }
    return out;
  }
  function normalizeFileForTurn(rawPath, roots) {
    if (!rawPath || typeof rawPath !== 'string' || rawPath.includes('\0') || rawPath.includes('%') || rawPath.startsWith('\\\\')) return null;
    const norm = normSlashPath(rawPath), segs = norm.split('/').filter(Boolean);
    if (!norm || !segs.length || segs.includes('..')) return null;
    const normCmp = cmpPathKey(norm), normCmpLower = normCmp.toLowerCase();
    if (/(?:^|\/)(?:appdata\/local\/)?\.?hermes\/(?:cache|scratch)(?:\/|$)/i.test(normCmpLower) && !roots.some((r) => normCmpLower === r.cmp || normCmpLower.startsWith(`${r.cmp}/`))) return null;
    if (/^(?:\/|[a-zA-Z]:\/)/.test(norm)) {
      for (const r of roots) {
        const hit = r.isWin ? (normCmpLower === r.cmp || normCmpLower.startsWith(`${r.cmp}/`)) : (normCmp === r.raw || normCmp.startsWith(`${r.raw}/`));
        if (hit) {
          const rel = norm.slice(r.raw.length).replace(/^\/+/, '');
          return rel ? { key: r.isWin ? rel.toLowerCase() : rel, path: rel } : null;
        }
      }
      return roots.length > 0 ? null : { key: normCmpLower, path: norm };
    }
    const rel = norm.replace(/^\.\//, '');
    if (!rel) return null;
    return { key: (roots.some((r) => r.isWin) || rawPath.includes('\\')) ? rel.toLowerCase() : rel, path: rel };
  }
  function extractToolFileChange(tcName, tcArgs, resMsg) {
    if (!FILE_MUTATE_RE.test(String(tcName || '').trim())) return null;
    let obj = tcArgs;
    if (typeof tcArgs === 'string') { const s = tcArgs.trim(); if (!s || s.length > 200000) return null; try { obj = JSON.parse(s); } catch { return null; } }
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return null;
    const rawPath = obj.path || obj.file_path || obj.filePath || obj.TargetFile || obj.file || obj.filename || obj.target;
    if (typeof rawPath !== 'string' || !rawPath.trim()) return null;
    let added = 0, deleted = 0;
    if (Array.isArray(obj.ReplacementChunks)) {
      for (const ch of obj.ReplacementChunks) if (ch && typeof ch === 'object') { deleted += countLines(ch.TargetContent ?? ch.old_string ?? ''); added += countLines(ch.ReplacementContent ?? ch.new_string ?? ''); }
    } else if (obj.old_string != null || obj.new_string != null || obj.TargetContent != null || obj.ReplacementContent != null) {
      deleted = countLines(String(obj.old_string ?? obj.TargetContent ?? '')); added = countLines(String(obj.new_string ?? obj.ReplacementContent ?? ''));
    } else if (typeof obj.content === 'string' || typeof obj.CodeContent === 'string') {
      added = countLines(String(obj.content ?? obj.CodeContent ?? ''));
    } else if (typeof obj.patch === 'string' || typeof obj.diff === 'string') {
      for (const l of String(obj.patch ?? obj.diff).replace(/\r\n?/g, '\n').split('\n')) {
        if (l.startsWith('+') && !l.startsWith('+++')) added++; else if (l.startsWith('-') && !l.startsWith('---')) deleted++;
      }
    }
    if (!added && !deleted && resMsg?.content && typeof resMsg.content === 'string' && resMsg.content.length < 4096) {
      try { const rObj = JSON.parse(resMsg.content); if (rObj && typeof rObj === 'object') { added = Math.max(0, Number(rObj.added ?? rObj.additions) || 0); deleted = Math.max(0, Number(rObj.deleted ?? rObj.deletions ?? rObj.removed) || 0); } } catch { /* ignore */ }
    }
    return { path: rawPath.trim(), added, deleted };
  }

  function extractPostedSeq(tcName, resMsg) {
    if (!/(?:^|_)(?:post_message|board_post)$/i.test(String(tcName || '').trim()) || !resMsg) return 0;
    const raw = resMsg.content ?? resMsg.result ?? resMsg.output ?? '';
    if (raw && typeof raw === 'object') return posInt(Number(raw.seq ?? raw.message?.seq ?? raw.post?.seq));
    const s = String(raw || '').trim();
    if (!s) return 0;
    try {
      const parsed = JSON.parse(s);
      const n = posInt(Number(parsed?.seq ?? parsed?.message?.seq ?? parsed?.post?.seq));
      if (n) return n;
    } catch { /* fallback regex */ }
    const m = /(?:"seq"\s*:\s*|#)(\d{1,9})\b/.exec(s);
    return m ? posInt(Number(m[1])) : 0;
  }

  function formatWorkedLabel(startMs, endMs) {
    if (Number.isFinite(startMs) && Number.isFinite(endMs)) {
      const dur = Math.max(0, endMs - startMs);
      return dur < 1000 ? 'Worked <1s' : `Worked ${fmtDur(dur)}`;
    }
    return 'Worked';
  }

  function renderToolCardHtml(dKey, tcName, tcArgs, resMsg, { st = 'waiting', durationMs = NaN } = {}) {
    const isOpen = state.agentDetailsOpen.has(dKey);
    const argPrev = parseToolArgsPreview(tcArgs);
    const outStr = resMsg ? formatJsonOrText(resMsg.content ?? resMsg.result ?? resMsg.output ?? '') : '';
    const isErr = Boolean(resMsg && (/^error[:\s]/i.test(outStr.trim()) || resMsg.status === 'error' || resMsg.isError));
    const stLabel = resMsg ? (isErr ? 'error' : 'ok') : (st === 'working' ? 'running' : 'stopped');
    const stCls = resMsg ? (isErr ? 'error' : 'ok') : (st === 'working' ? 'running' : '');
    const human = humanToolLabel(tcName);
    const durStr = Number.isFinite(durationMs) && durationMs >= 0 ? (durationMs < 1000 ? `${Math.round(durationMs)}ms` : fmtDur(durationMs)) : '';
    const postedSeq = extractPostedSeq(tcName, resMsg);
    const seqBtn = postedSeq ? `<button type="button" class="ref seq-ref" data-seq-ref="${postedSeq}" data-testid="ag-post-seq-link" title="Jump to Board #${postedSeq}">Board #${postedSeq} ↗</button>` : '';
    const argsStr = tcArgs ? formatJsonOrText(tcArgs) : '';
    const html = `<details class="ag-tool-card" data-ag-dkey="${esc(dKey)}"${isOpen ? ' open' : ''}>
      <summary>
        ${human ? `<span class="ag-tool-label">${esc(human)}</span>` : ''}
        <span class="ag-tool-name">${esc(tcName)}</span>
        ${argPrev ? `<span class="ag-tool-prev">${esc(argPrev)}</span>` : '<span class="ag-tool-prev"></span>'}
        ${seqBtn}
        ${durStr ? `<span class="ag-tool-dur">${esc(durStr)}</span>` : ''}
        <span class="ag-tool-status ${stCls}">${stLabel}</span>
      </summary>
      <div class="ag-tool-detail">
        ${argsStr ? `<div><div class="ag-tool-sec-lbl">Arguments</div>${renderClampedPreHtml(argsStr)}</div>` : ''}
        ${resMsg ? `<div><div class="ag-tool-sec-lbl">Result</div>${renderClampedPreHtml(outStr || '(empty)')}</div>` : ''}
      </div>
    </details>`;
    return { html, isErr };
  }

  function groupAgentTimeline(messages, { name, st, data, sess }) {
    const toolResultsById = new Map();
    let lastUserIdx = -1;
    for (let idx = 0; idx < messages.length; idx++) {
      const msg = messages[idx];
      if (!msg) continue;
      if (msg.role === 'user') lastUserIdx = idx;
      if (msg.role === 'tool' && msg.toolCallId) toolResultsById.set(msg.toolCallId, msg);
    }
    const subKey = data?.selectedSubagent || 'main';
    const liveWgKey = `live-wg:${name}:${subKey}`;
    const liveThinkKey = `live-think:${name}:${subKey}`;
    const wsRoots = workspaceRootsFor(name, sess);
    const cache = sess.msgHtmlCache;
    const pairedToolIds = new Set(), committedToolCallIds = new Set(), timeline = [];
    let curWork = null, turnFiles = new Map(), turnKey = '0', prevEndMs = NaN;

    const cachedMd = (ck, raw) => {
      const prev = cache.get(ck);
      if (prev && prev.raw === raw) return prev.html;
      const html = md(raw);
      cache.set(ck, { raw, html });
      if (cache.size > 600) cache.delete(cache.keys().next().value);
      return html;
    };

    const recordFileChange = (fc) => {
      if (!fc) return;
      const scoped = normalizeFileForTurn(fc.path, wsRoots);
      if (!scoped) return;
      const prev = turnFiles.get(scoped.key) || { path: scoped.path, added: 0, deleted: 0 };
      prev.added += fc.added; prev.deleted += fc.deleted;
      turnFiles.set(scoped.key, prev);
    };

    const flushWork = () => {
      if (!curWork) return;
      const dKey = `wg:${name}:${curWork.firstId}`;
      if (curWork.inCurrentTurn && sess.seenDKeys && !sess.seenDKeys.has(dKey)) {
        if (state.agentDetailsOpen.has(liveWgKey)) state.agentDetailsOpen.add(dKey);
        sess.seenDKeys.add(dKey);
      }
      const isOpen = state.agentDetailsOpen.has(dKey);
      const startMs = (curWork.tools === 0 && Number.isFinite(curWork.minMs) && Number.isFinite(curWork.maxMs) &&
        curWork.minMs === curWork.maxMs && Number.isFinite(curWork.prevEndMs) && curWork.prevEndMs < curWork.maxMs)
        ? curWork.prevEndMs : curWork.minMs;
      const parts = [formatWorkedLabel(startMs, curWork.maxMs)];
      if (curWork.steps > 0) parts.push(plural(curWork.steps, 'step'));
      if (curWork.tools > 0) parts.push(plural(curWork.tools, 'tool'));
      const errPill = curWork.errors > 0 ? `<span class="ag-err-pill" data-testid="ag-err-pill">${curWork.errors} ${curWork.errors === 1 ? 'error' : 'errors'}</span>` : '';
      const html = `<details class="ag-work-group" data-ag-dkey="${esc(dKey)}"${isOpen ? ' open' : ''}>
        <summary><span>${esc(parts.join(' · '))}</span>${errPill}<span class="ag-work-chev" aria-hidden="true"></span></summary>
        <div class="ag-work-rail">${curWork.parts.join('')}</div>
      </details>`;
      const sig = `${curWork.parts.length}|${curWork.errors}|${startMs}|${curWork.maxMs}|${curWork.parts.join('\0').length}|${curWork.lastSig}`;
      timeline.push({ key: `wg:${curWork.firstId}`, sig, html });
      curWork = null;
    };

    const flushFiles = () => {
      if (!turnFiles.size) return;
      const listFiles = [...turnFiles.values()];
      const totalAdd = listFiles.reduce((a, f) => a + f.added, 0);
      const totalDel = listFiles.reduce((a, f) => a + f.deleted, 0);
      const dKey = `files:${name}:${turnKey}`;
      const isOpen = state.agentDetailsOpen.has(dKey);
      const rows = listFiles.map((f) => {
        const uri = resolveAllowedFileUri(f.path);
        const shortName = f.path.replace(/\\/g, '/').split('/').slice(-2).join('/') || f.path;
        const pathEl = uri ? `<button type="button" class="ag-fc-path ag-fc-open" data-ag-file="${esc(f.path)}" title="Open ${esc(f.path)}">${esc(shortName)}</button>`
          : `<span class="ag-fc-path" title="${esc(f.path)}">${esc(shortName)}</span>`;
        return `<li class="ag-fc-row">${pathEl}${f.added > 0 ? `<span class="ag-fc-add">+${f.added}</span>` : ''}${f.deleted > 0 ? `<span class="ag-fc-del">-${f.deleted}</span>` : ''}</li>`;
      }).join('');
      const html = `<details class="ag-files-changed" data-ag-dkey="${esc(dKey)}" data-testid="ag-files-changed"${isOpen ? ' open' : ''}>
        <summary><span class="ag-fc-count">${listFiles.length} ${listFiles.length === 1 ? 'file' : 'files'} changed</span>${totalAdd > 0 ? `<span class="ag-fc-add">+${totalAdd}</span>` : ''}${totalDel > 0 ? `<span class="ag-fc-del">-${totalDel}</span>` : ''}<span class="ag-fc-chev" aria-hidden="true"></span></summary>
        <ul class="ag-fc-list">${rows}</ul>
      </details>`;
      timeline.push({ key: `fc:${turnKey}`, sig: listFiles.map((f) => `${f.path}:${f.added}:${f.deleted}`).join('|'), html });
      turnFiles = new Map();
    };

    const ensureWork = (id, tsMs, inCurrentTurn) => {
      if (!curWork) curWork = { firstId: id, minMs: tsMs, maxMs: tsMs, prevEndMs, inCurrentTurn, steps: 0, tools: 0, errors: 0, parts: [], lastSig: '' };
      else {
        if (inCurrentTurn) curWork.inCurrentTurn = true;
        if (Number.isFinite(tsMs)) {
          curWork.minMs = Number.isFinite(curWork.minMs) ? Math.min(curWork.minMs, tsMs) : tsMs;
          curWork.maxMs = Number.isFinite(curWork.maxMs) ? Math.max(curWork.maxMs, tsMs) : tsMs;
        }
      }
      return curWork;
    };

    for (let idx = 0; idx < messages.length; idx++) {
      const msg = messages[idx];
      if (!msg) continue;
      const inCurrentTurn = idx > lastUserIdx;
      if (msg.compacted) {
        flushWork();
        timeline.push({ key: `cmp:${msg.id}`, sig: '1', html: '<div class="ag-compacted" role="separator"><span>Context compacted</span></div>' });
      }
      const tsMs = normalizeTsMs(msg.timestampMs ?? msg.timestamp ?? msg.ts);
      const tsStr = Number.isFinite(tsMs) ? fmtClock(tsMs) : '', tsTitle = Number.isFinite(tsMs) ? fmtFull(tsMs) : '';

      if (msg.role === 'system') {
        flushWork();
        const dKey = `sys:${name}:${msg.id}`, isOpen = state.agentDetailsOpen.has(dKey);
        const sysBody = cachedMd(`sys:${msg.id}`, msg.content || '');
        timeline.push({
          key: `sys:${msg.id}`, sig: `${msg.id}|${String(msg.content || '').length}`,
          html: `<details class="ag-sys" data-ag-dkey="${esc(dKey)}"${isOpen ? ' open' : ''}><summary>System / Role brief${tsStr ? ` · <span title="${esc(tsTitle)}">${esc(tsStr)}</span>` : ''}</summary><div class="ag-sys-body md">${sysBody}</div></details>`,
        });
        if (Number.isFinite(tsMs)) prevEndMs = tsMs;
        continue;
      }

      if (msg.role === 'tool') {
        if (msg.toolCallId && pairedToolIds.has(msg.toolCallId)) continue;
        const w = ensureWork(msg.id, tsMs, inCurrentTurn);
        w.tools += 1;
        const tcRes = renderToolCardHtml(`tool:${name}:${msg.id}`, msg.toolName || 'tool', '', msg, { st });
        if (tcRes.isErr) w.errors += 1;
        w.parts.push(tcRes.html);
        w.lastSig = `t:${msg.id}:${tcRes.isErr ? 1 : 0}`;
        if (Number.isFinite(tsMs)) prevEndMs = tsMs;
        continue;
      }

      if (msg.role === 'user') {
        flushWork(); flushFiles();
        turnKey = String(msg.id);
        const { systemBrief, briefLabel, taskText } = unwrapUserPrompt(msg.content || '');
        const sysDKey = `usys:${name}:${msg.id}`, sysOpen = state.agentDetailsOpen.has(sysDKey);
        const sysDisclosure = systemBrief
          ? `<details class="ag-sys ag-sys-inline" data-ag-dkey="${esc(sysDKey)}"${sysOpen ? ' open' : ''}><summary>${esc(briefLabel || 'Swarm preamble')}</summary><div class="ag-sys-body md">${cachedMd(`usys:${msg.id}`, systemBrief)}</div></details>`
          : '';
        const uHtml = `<div class="ag-user-wrap" data-testid="ag-user-prompt">${sysDisclosure}<div class="ag-user-pill md">${cachedMd(`u:${msg.id}`, taskText)}</div>${tsStr ? `<div class="ag-user-meta"><span class="ag-msg-ts" title="${esc(tsTitle)}">${esc(tsStr)}</span></div>` : ''}</div>`;
        timeline.push({ key: `u:${msg.id}`, sig: `${msg.id}|${taskText.length}|${systemBrief.length}`, html: uHtml });
        if (Number.isFinite(tsMs)) prevEndMs = tsMs;
        continue;
      }

      const tcs = Array.isArray(msg.toolCalls) ? msg.toolCalls : [];
      let stepEndMs = tsMs;
      if (msg.reasoning || tcs.length > 0) {
        const w = ensureWork(msg.id, tsMs, inCurrentTurn);
        w.steps += 1;
        if (msg.reasoning) {
          const dKey = `think:${name}:${msg.id}`;
          if (inCurrentTurn && sess.seenDKeys && !sess.seenDKeys.has(dKey)) {
            if (state.agentDetailsOpen.has(liveThinkKey)) state.agentDetailsOpen.add(dKey);
            sess.seenDKeys.add(dKey);
          }
          const isOpen = state.agentDetailsOpen.has(dKey), rTok = Number(msg.reasoningTokens) || 0;
          w.parts.push(`<details class="ag-think" data-ag-dkey="${esc(dKey)}"${isOpen ? ' open' : ''}><summary>Thought process${rTok > 0 ? ` · ${fmtTokCompact(rTok)} tok` : ''}</summary><div class="ag-think-body md">${cachedMd(`th:${msg.id}`, msg.reasoning)}</div></details>`);
        }
        for (let i = 0; i < tcs.length; i++) {
          const tc = tcs[i] || {}, tcId = tc.id || tc.toolCallId || '';
          if (tcId) committedToolCallIds.add(tcId);
          const tcName = tc.name || tc.function?.name || 'tool';
          const tcArgs = tc.arguments ?? tc.function?.arguments ?? tc.args ?? '';
          const resMsg = tcId ? toolResultsById.get(tcId) : null;
          let tcDur = NaN;
          if (resMsg) {
            if (tcId) pairedToolIds.add(tcId);
            const resMs = normalizeTsMs(resMsg.timestampMs ?? resMsg.timestamp ?? resMsg.ts);
            if (Number.isFinite(resMs)) {
              if (Number.isFinite(tsMs)) tcDur = Math.max(0, resMs - tsMs);
              w.maxMs = Number.isFinite(w.maxMs) ? Math.max(w.maxMs, resMs) : resMs;
              stepEndMs = Number.isFinite(stepEndMs) ? Math.max(stepEndMs, resMs) : resMs;
            }
          }
          recordFileChange(extractToolFileChange(tcName, tcArgs, resMsg));
          w.tools += 1;
          const dKey = `tc:${name}:${msg.id}:${tcId || i}`;
          if (tcId && sess.seenDKeys && !sess.seenDKeys.has(dKey)) {
            if (state.agentDetailsOpen.has(`live-tc:${name}:${tcId}`)) state.agentDetailsOpen.add(dKey);
            sess.seenDKeys.add(dKey);
          }
          const tcRes = renderToolCardHtml(dKey, tcName, tcArgs, resMsg, { st, durationMs: tcDur });
          if (tcRes.isErr) w.errors += 1;
          w.parts.push(tcRes.html);
        }
        w.lastSig = `a:${msg.id}:${w.tools}:${w.errors}:${String(msg.reasoning || '').length}`;
      }

      if (msg.content && String(msg.content).trim()) {
        flushWork();
        const rawReply = String(msg.content);
        const rHtml = `<div class="ag-reply-wrap" data-ag-msg-id="${esc(msg.id)}"><div class="ag-reply md">${cachedMd(`r:${msg.id}`, rawReply)}</div><div class="ag-reply-foot"><button type="button" class="ghost-btn sm" data-copy-reply>Copy</button>${tsStr ? `<span class="ag-msg-ts" title="${esc(tsTitle)}">${esc(tsStr)}</span>` : ''}</div></div>`;
        timeline.push({ key: `r:${msg.id}`, sig: `${msg.id}|${rawReply.length}|${tsStr}`, html: rHtml });
      }
      if (Number.isFinite(stepEndMs)) prevEndMs = stepEndMs;
    }
    flushWork(); flushFiles();
    return { timeline, committedToolCallIds };
  }

  function reconcileCommitted(committedEl, timeline) {
    let deferred = false;
    const existingByKey = new Map();
    for (const child of [...committedEl.children]) {
      if (child.dataset?.agKey) existingByKey.set(child.dataset.agKey, child);
      else child.remove();
    }
    const desiredKeys = new Set(timeline.map((b) => b.key));
    for (const [k, node] of existingByKey) {
      if (!desiredKeys.has(k)) { if (hasSelectionInside(node)) deferred = true; else node.remove(); }
    }
    let cursor = committedEl.firstElementChild;
    for (const item of timeline) {
      let node = existingByKey.get(item.key);
      if (!node) {
        const tmp = document.createElement('div'); tmp.innerHTML = item.html;
        node = tmp.firstElementChild;
        if (!node) continue;
        node.dataset.agKey = item.key; node.dataset.agSig = item.sig;
        committedEl.insertBefore(node, cursor);
        continue;
      }
      if (node.dataset.agSig !== item.sig) {
        if (hasSelectionInside(node)) deferred = true;
        else {
          const wasCursor = cursor === node, tmp = document.createElement('div'); tmp.innerHTML = item.html;
          const fresh = tmp.firstElementChild;
          if (fresh) {
            fresh.dataset.agKey = item.key; fresh.dataset.agSig = item.sig;
            committedEl.replaceChild(fresh, node); node = fresh;
            if (wasCursor) cursor = fresh;
          }
        }
      }
      if (node !== cursor) committedEl.insertBefore(node, cursor);
      else cursor = cursor.nextElementSibling;
    }
    return deferred;
  }

  function stripCommittedPrefix(rawLive, committedList) {
    let rem = String(rawLive || '').trim();
    if (!rem || !committedList.length) return rem;
    if (committedList[committedList.length - 1] === rem) return '';
    let i = 0;
    while (i < committedList.length && !rem.startsWith(committedList[i])) i++;
    while (i < committedList.length && rem) {
      const chunk = committedList[i++];
      if (!chunk) continue;
      if (rem === chunk) return '';
      if (rem.startsWith(chunk) && /^\s/.test(rem.slice(chunk.length))) rem = rem.slice(chunk.length).trimStart();
    }
    return rem && committedList.includes(rem) ? '' : rem;
  }

  function hasSelectionInside(el) {
    if (!el) return false;
    const sel = window.getSelection?.();
    if (!sel || sel.isCollapsed || !sel.rangeCount) return false;
    return el.contains(sel.anchorNode) || el.contains(sel.focusNode);
  }

  function buildLiveTailSpec(name, data, sess, st, committedToolCallIds, tps, tpsEst) {
    if (st !== 'working') return null;
    const live = sess.live && typeof sess.live === 'object' ? sess.live : null;
    const tel = sess.telemetry || {}, m = memberOf(name);
    const curLabel = formatCurrentToolLabel(live?.currentTool ?? tel.currentTool) || (m?.activity ? String(m.activity) : '');
    const trace = Array.isArray(live?.toolTrace) ? live.toolTrace : [];
    const liveTools = trace.filter((tc) => { const tcId = tc?.toolCallId || tc?.id || ''; return !tcId || !committedToolCallIds.has(tcId); });
    const elapsedMs = Number(live?.elapsedMs);
    const durSuffix = Number.isFinite(elapsedMs) && elapsedMs > 0 ? ` · ${fmtDur(elapsedMs)}` : '';
    const summaryText = curLabel ? `Active${durSuffix} · ${curLabel}` : `Active${durSuffix || '…'}`;
    const tpsBadge = tps > 0 ? `${tpsEst ? '~' : ''}${fmtTpsCompact(tps)}` : '';

    let lastUserIdx = -1;
    for (let i = sess.messages.length - 1; i >= 0; i--) if (sess.messages[i]?.role === 'user') { lastUserIdx = i; break; }
    const turnAssts = sess.messages.slice(lastUserIdx + 1).filter((msg) => msg?.role === 'assistant');
    const dedupedReasoning = stripCommittedPrefix(live?.reasoning, turnAssts.map((msg) => String(msg.reasoning || '').trim()).filter(Boolean));
    const dedupedTranscript = stripCommittedPrefix(live?.transcript, turnAssts.map((msg) => String(msg.content || '').trim()).filter(Boolean));

    const liveParts = [];
    if (dedupedReasoning) {
      const rKey = `live-think:${name}:${data.selectedSubagent || 'main'}`;
      const rOpen = state.agentDetailsOpen.has(rKey);
      let reasoningHtml;
      if (sess.cachedLiveReasoning && sess.cachedLiveReasoning.raw === dedupedReasoning) reasoningHtml = sess.cachedLiveReasoning.html;
      else { reasoningHtml = md(dedupedReasoning); sess.cachedLiveReasoning = { raw: dedupedReasoning, html: reasoningHtml }; }
      liveParts.push({
        key: rKey, sig: `${dedupedReasoning.length}|${dedupedReasoning.slice(-40)}`,
        html: `<details class="ag-think" data-ag-dkey="${esc(rKey)}"${rOpen ? ' open' : ''}><summary>Thought process</summary><div class="ag-think-body md">${reasoningHtml}</div></details>`,
      });
    } else sess.cachedLiveReasoning = null;

    for (let i = 0; i < liveTools.length; i++) {
      const tc = liveTools[i] || {}, tcId = tc.toolCallId || tc.id || String(i), dKey = `live-tc:${name}:${tcId}`;
      const tcArgs = tc.arguments ?? tc.preview ?? '';
      const hasRes = tc.status === 'ok' || tc.status === 'error' || tc.result != null || tc.output != null;
      const resMsg = hasRes ? { content: tc.result ?? tc.output ?? '', status: tc.status } : null;
      const tcRes = renderToolCardHtml(dKey, tc.name || 'tool', tcArgs, resMsg, { st: 'working', durationMs: Number.isFinite(Number(tc.durationMs)) ? Number(tc.durationMs) : NaN });
      liveParts.push({ key: dKey, sig: `${tc.status || ''}|${tc.durationMs || ''}|${String(tcArgs).length}|${String(tc.result ?? tc.output ?? '').length}`, html: tcRes.html });
    }

    const wgKey = `live-wg:${name}:${data.selectedSubagent || 'main'}`, wgOpen = state.agentDetailsOpen.has(wgKey);
    let transcriptHtml = '';
    if (dedupedTranscript) {
      if (sess.cachedLiveTranscript && sess.cachedLiveTranscript.raw === dedupedTranscript) transcriptHtml = sess.cachedLiveTranscript.html;
      else { transcriptHtml = md(dedupedTranscript); sess.cachedLiveTranscript = { raw: dedupedTranscript, html: transcriptHtml }; }
    } else sess.cachedLiveTranscript = null;
    const transcriptSig = dedupedTranscript ? `${dedupedTranscript.length}|${dedupedTranscript.slice(-64)}` : '';
    return { wgKey, wgOpen, summaryText, tpsBadge, liveParts, transcriptHtml, transcriptSig };
  }

  function reconcileLiveTail(liveTail, spec) {
    let wgEl = liveTail.querySelector(':scope > details.ag-live-work');
    if (wgEl && wgEl.dataset.agDkey !== spec.wgKey) { liveTail.innerHTML = ''; wgEl = null; }
    if (!wgEl) {
      const tmp = document.createElement('div');
      tmp.innerHTML = `<details class="ag-work-group ag-live-work" data-ag-dkey="${esc(spec.wgKey)}"${spec.wgOpen ? ' open' : ''}><summary><span class="live-dot" aria-hidden="true"></span><span class="animate-shimmer-text">${esc(spec.summaryText)}</span>${spec.tpsBadge ? `<span class="ag-live-tps-pill">${esc(spec.tpsBadge)}</span>` : ''}</summary><div class="ag-work-rail"></div></details>`;
      wgEl = tmp.firstElementChild;
      liveTail.prepend(wgEl);
    } else {
      if (wgEl.open !== spec.wgOpen && state.agentDetailsOpen.has(spec.wgKey)) wgEl.open = true;
      const shim = wgEl.querySelector(':scope > summary .animate-shimmer-text');
      if (shim && shim.textContent !== spec.summaryText) shim.textContent = spec.summaryText;
      const summaryEl = wgEl.querySelector(':scope > summary');
      let tpsEl = summaryEl?.querySelector('.ag-live-tps-pill');
      if (spec.tpsBadge) {
        if (!tpsEl && summaryEl) { tpsEl = document.createElement('span'); tpsEl.className = 'ag-live-tps-pill'; summaryEl.appendChild(tpsEl); }
        if (tpsEl && tpsEl.textContent !== spec.tpsBadge) tpsEl.textContent = spec.tpsBadge;
      } else if (tpsEl) tpsEl.remove();
    }
    const summaryEl = wgEl.querySelector(':scope > summary');
    let chev = summaryEl?.querySelector('.ag-work-chev');
    if (spec.liveParts.length && summaryEl && !chev) {
      chev = document.createElement('span'); chev.className = 'ag-work-chev'; chev.setAttribute('aria-hidden', 'true');
      summaryEl.appendChild(chev);
    } else if (!spec.liveParts.length && chev) chev.remove();

    let rail = wgEl.querySelector(':scope > .ag-work-rail');
    if (spec.liveParts.length) {
      if (!rail) { rail = document.createElement('div'); rail.className = 'ag-work-rail'; wgEl.appendChild(rail); }
      const existing = new Map();
      for (const ch of [...rail.children]) { if (ch.dataset?.agKey) existing.set(ch.dataset.agKey, ch); else ch.remove(); }
      const wanted = new Set(spec.liveParts.map((p) => p.key));
      for (const [k, node] of existing) if (!wanted.has(k)) node.remove();
      let cursor = rail.firstElementChild;
      for (const part of spec.liveParts) {
        let node = existing.get(part.key);
        if (!node) {
          const tmp = document.createElement('div'); tmp.innerHTML = part.html; node = tmp.firstElementChild;
          if (!node) continue;
          node.dataset.agKey = part.key; node.dataset.agSig = part.sig;
          rail.insertBefore(node, cursor);
          continue;
        }
        if (node.dataset.agSig !== part.sig && !hasSelectionInside(node)) {
          const tmp = document.createElement('div'); tmp.innerHTML = part.html; const fresh = tmp.firstElementChild;
          if (fresh) {
            const wasOpen = node.open;
            const nSum = node.querySelector(':scope > summary'), fSum = fresh.querySelector(':scope > summary');
            if (nSum && fSum && nSum.innerHTML !== fSum.innerHTML) nSum.innerHTML = fSum.innerHTML;
            const nBody = node.querySelector(':scope > .ag-think-body, :scope > .ag-tool-detail');
            const fBody = fresh.querySelector(':scope > .ag-think-body, :scope > .ag-tool-detail');
            if (nBody && fBody && nBody.innerHTML !== fBody.innerHTML) nBody.innerHTML = fBody.innerHTML;
            node.open = wasOpen || state.agentDetailsOpen.has(part.key);
            node.dataset.agSig = part.sig;
          }
        }
        if (node !== cursor) rail.insertBefore(node, cursor); else cursor = cursor.nextElementSibling;
      }
    } else if (rail) rail.remove();

    let replyEl = liveTail.querySelector(':scope > .ag-live-reply');
    if (spec.transcriptHtml) {
      if (!replyEl) {
        replyEl = document.createElement('div'); replyEl.className = 'ag-reply ag-live-reply md';
        replyEl.dataset.agSig = spec.transcriptSig; replyEl.innerHTML = spec.transcriptHtml;
        liveTail.appendChild(replyEl);
      } else if (replyEl.dataset.agSig !== spec.transcriptSig && !hasSelectionInside(replyEl)) {
        replyEl.dataset.agSig = spec.transcriptSig; replyEl.innerHTML = spec.transcriptHtml;
      }
    } else if (replyEl && !hasSelectionInside(replyEl)) replyEl.remove();
  }

  function renderAgentPane(name, { olderRestore = null } = {}) {
    const header = $('agent-header'), feed = $('agent-feed'), olderEl = $('agent-older');
    const committed = $('agent-committed'), liveTail = $('agent-live-tail');
    if (!header || !feed || !committed || !liveTail) return;

    const data = ensureAgentData(name), m = memberOf(name);
    const subId = String(data.selectedSubagent || '').trim();
    const sess = getAgentSession(name, subId);
    const tel = sess.telemetry || {};
    const st = effectiveAgentStatus(name, sess, data, m);
    const paneKey = `${name}:${subId}`;
    const switchedPane = committed.dataset.agPaneKey !== paneKey;
    if (switchedPane) {
      // Unconditionally clear selection and DOM on agent/subagent switch (zero cross-agent leak!)
      window.getSelection?.()?.removeAllRanges?.();
      committed.innerHTML = '';
      liveTail.innerHTML = '';
      liveTail.classList.add('hidden');
      committed.dataset.agPaneKey = paneKey;
      sess.lastCommittedSig = '';
      sess.lastLiveSig = '';
      sess.committedInputKey = '';
      sess.committedDeferred = false;
    }

    const subList = (Array.isArray(data.subagents) && data.subagents.length ? data.subagents : m?.subagents) || [];
    const subObj = subId ? (subList.find((s) => s && String(s.sessionId || s.id || '') === subId) || null) : null;
    const snapSub = subId && Array.isArray(m?.subagents) ? (m.subagents.find((s) => s && String(s.sessionId || s.id || '') === subId) || null) : null;
    const fallbackRec = subId ? (subObj || snapSub) : m;
    const hasKeys = (o) => Boolean(o && typeof o === 'object' && Object.keys(o).length > 0);
    const model = tel.model || fallbackRec?.model || '';
    const provider = fallbackRec?.provider || m?.provider || '';
    const tok = hasKeys(tel.tokens) ? tel.tokens : (hasKeys(fallbackRec?.tokens) ? fallbackRec.tokens : (subId && hasKeys(snapSub?.tokens) ? snapSub.tokens : {}));
    const processed = Number(tok.totalProcessed ?? tok.total) || 0;
    const pure = Number(tok.pureInput ?? tok.uncachedInput ?? tok.input) || 0;
    const cached = Number(tok.cachedInput ?? tok.cacheRead) || 0;
    const outTok = Number(tok.output) || 0;
    const ctxUsed = Number(tok.contextUsed) || 0, ctxLimit = Number(tok.contextLimit) || 0;
    let ctxPct = Number(tok.contextPct) || 0;
    if (ctxPct <= 0 && ctxUsed > 0 && ctxLimit > 0) ctxPct = (ctxUsed / ctxLimit) * 100;
    const ctxCls = ctxPct >= 85 ? 'crit' : (ctxPct >= 70 ? 'warn' : '');
    const tps = Number((tel.tps != null && tel.tps > 0) ? tel.tps : (fallbackRec?.tps ?? snapSub?.tps ?? tel.tps)) || 0;
    const tpsEst = !!(tel.tps != null && tel.tps > 0 ? tel.tpsEstimated : (fallbackRec?.tpsEstimated ?? snapSub?.tpsEstimated ?? tel.tpsEstimated));
    const color = window.SwarmHive?.colorOf ? window.SwarmHive.colorOf(name) : '#8a8f98';
    const avatar = window.SwarmHive?.avatarHtml ? window.SwarmHive.avatarHtml(name)
      : `<span class="msg-av" style="--av:${esc(color)}" aria-hidden="true">${esc(name.charAt(0).toUpperCase())}</span>`;

    const subPills = subList.length
      ? `<div class="agent-sub-pills" role="group" aria-label="Session switcher">
          <button type="button" class="agent-sub-pill ${!subId ? 'active' : ''}" data-sub-id="">Main</button>
          ${subList.map((s) => {
            const sid = String(s.sessionId || s.id || '');
            const snapMatch = Array.isArray(m?.subagents) ? m.subagents.find((x) => x && String(x.sessionId || x.id || '') === sid) : null;
            const lbl = String(s.label || s.name || s.title || snapMatch?.name || sid.slice(0, 12));
            const sSt = normalizeAgentStatus(s.state || s.status || snapMatch?.status || 'waiting', false);
            return `<button type="button" class="agent-sub-pill ${subId === sid ? 'active' : ''}" data-sub-id="${esc(sid)}" title="${esc(sid)}"><span class="agent-sub-dot ${esc(sSt)}" aria-hidden="true"></span><span>${esc(lbl)}</span></button>`;
          }).join('')}
        </div>` : '';

    const backLabel = TAB_LABELS[state.prevTab] || 'Members';
    const isCoord = name === (window.SwarmHive?.leadName || 'coordinator') || m?.role === 'coordinator';
    const targetIdeCid = isCoord ? (primaryConv() || coordinatorConv()) : convIdOf(m);
    const showOpenIde = isAntigravityMember(m, name) && canOpenConversation() && isValidConvId(targetIdeCid) && targetIdeCid !== currentConv();
    const rtBadge = window.SwarmHive?.runtimeBadgeHtml ? window.SwarmHive.runtimeBadgeHtml(m || { name, runtime: isCoord ? 'antigravity' : 'hermes' }) : '';
    const modPill = window.SwarmHive?.modelPillHtml ? window.SwarmHive.modelPillHtml(model, provider) : '';

    const metricsBits = [];
    if (ctxPct > 0 || (ctxUsed > 0 && ctxLimit > 0)) {
      metricsBits.push(`<span class="agent-ctx-wrap"><span class="agent-ctx-bar"><span class="agent-ctx-fill ${ctxCls}" style="width:${Math.min(100, Math.max(0, Math.round(ctxPct)))}%"></span></span><span class="agent-ctx-label ${ctxCls}">CTX ${ctxUsed > 0 && ctxLimit > 0 ? `${fmtTokCompact(ctxUsed)}/${fmtTokCompact(ctxLimit)} ` : ''}${Math.round(ctxPct)}%</span></span>`);
    }
    if (processed > 0) metricsBits.push(`<span title="Processed / Pure / Cached / Out">${fmtTokCompact(processed)} proc${pure > 0 ? ` · ${fmtTokCompact(pure)} pure` : ''}${cached > 0 ? ` · ${fmtTokCompact(cached)} cached` : ''}${outTok > 0 ? ` · ${fmtTokCompact(outTok)} out` : ''}</span>`);
    if (tps > 0) metricsBits.push(`<span>${tpsEst ? '~' : ''}${esc(fmtTpsCompact(tps))}</span>`);

    const headHtml = `
      <div class="ag-breadcrumb">
        <button type="button" class="ag-back-btn" data-ag-back data-testid="swarm-agent-back">← ${esc(backLabel)}</button>
        <span class="ag-sep" aria-hidden="true">/</span>
        <div class="agent-head-id">
          ${avatar}
          <span class="agent-head-name${st === 'killed' ? ' killed' : ''}">@${esc(name)}</span>
          <span class="agent-status-chip ${esc(st)}"><span class="status-dot ${esc(st)}" aria-hidden="true"></span>${esc(statusLabel(st))}</span>
          ${rtBadge}
          ${modPill}
        </div>
        ${showOpenIde ? `<div class="agent-head-actions"><button type="button" class="ghost-btn sm" data-ag-open-chat="${esc(targetIdeCid)}" title="Open IDE conversation (${esc(targetIdeCid)})">Open Chat ↗</button></div>` : ''}
      </div>
      ${metricsBits.length ? `<div class="agent-head-metrics">${metricsBits.join('')}</div>` : ''}
      ${subPills}`;
    setHtmlIfChanged(header, headHtml);

    // Show older sits at TOP of #agent-feed (not inside #agent-header)
    if (olderEl) {
      if (sess.hasMore) {
        setHtmlIfChanged(olderEl, '<button type="button" class="ghost-btn sm feed-older-btn" data-ag-older data-testid="swarm-agent-show-older">Show older messages</button>');
        olderEl.classList.remove('hidden');
      } else {
        olderEl.classList.add('hidden');
        setHtmlIfChanged(olderEl, '');
      }
    }

    const wasNearBottom = nearBottom();
    let committedChanged = false, committedToolIds = new Set();

    if (sess.loading && !sess.messages.length) {
      if (sess.lastCommittedSig !== 'loading') {
        sess.lastCommittedSig = 'loading'; sess.committedInputKey = ''; sess.cachedCommittedToolIds = null;
        committed.innerHTML = '<div class="ag-empty">Loading agent history…</div>';
        committedChanged = true;
      }
    } else if (sess.error && !sess.messages.length) {
      const errSig = `err:${sess.error}`;
      if (sess.lastCommittedSig !== errSig) {
        sess.lastCommittedSig = errSig; sess.committedInputKey = ''; sess.cachedCommittedToolIds = null;
        committed.innerHTML = `<div class="ag-empty">${esc(sess.error)}</div>`;
        committedChanged = true;
      }
    } else if (!sess.messages.length) {
      if (sess.lastCommittedSig !== 'empty') {
        sess.lastCommittedSig = 'empty'; sess.committedInputKey = ''; sess.cachedCommittedToolIds = null;
        committed.innerHTML = '<div class="ag-empty">No session history recorded yet.</div>';
        committedChanged = true;
      }
    } else {
      const afCount = state.snap?.allowedFiles ? Object.keys(state.snap.allowedFiles).length : 0;
      const committedInputKey = `${paneKey}|v${sess.messagesVersion || 0}|n${sess.messages.length}|l${sess.lastId || 0}|s${st}|af${afCount}`;
      if (sess.committedInputKey === committedInputKey && !sess.committedDeferred && sess.cachedCommittedToolIds) {
        committedToolIds = sess.cachedCommittedToolIds;
      } else {
        const { timeline, committedToolCallIds } = groupAgentTimeline(sess.messages, { name, st, data, sess });
        committedToolIds = committedToolCallIds;
        sess.cachedCommittedToolIds = committedToolCallIds;
        const cSig = timeline.map((b) => `${b.key}=${b.sig}`).join('\n');
        if (sess.lastCommittedSig !== cSig) {
          const deferred = reconcileCommitted(committed, timeline);
          sess.committedDeferred = deferred;
          if (!deferred) { sess.lastCommittedSig = cSig; sess.committedInputKey = committedInputKey; }
          committedChanged = true;
        } else { sess.committedDeferred = false; sess.committedInputKey = committedInputKey; }
      }
    }

    const tailSpec = buildLiveTailSpec(name, data, sess, st, committedToolIds, tps, tpsEst);
    let tailChanged = false;
    if (tailSpec) {
      const nextTailSig = JSON.stringify({ s: tailSpec.summaryText, tp: tailSpec.tpsBadge, p: tailSpec.liveParts.map((x) => [x.key, x.sig]), t: tailSpec.transcriptSig });
      if (sess.lastLiveSig !== nextTailSig) { sess.lastLiveSig = nextTailSig; reconcileLiveTail(liveTail, tailSpec); tailChanged = true; }
      liveTail.classList.remove('hidden');
    } else {
      sess.lastLiveSig = '';
      if (!liveTail.classList.contains('hidden')) liveTail.classList.add('hidden');
      if (liveTail.innerHTML !== '' && !hasSelectionInside(liveTail)) liveTail.innerHTML = '';
    }

    if (olderRestore) {
      window.scrollTo(0, olderRestore.prevY + Math.max(0, docScrollHeight() - olderRestore.prevHeight));
    } else if (switchedPane) {
      if (sess.stick) window.scrollTo(0, docScrollHeight());
      else window.scrollTo(0, sess.scrollTop || 0);
    } else if ((sess.stick || wasNearBottom) && !hasSelectionInside(feed)) {
      if (committedChanged || tailChanged) window.scrollTo(0, docScrollHeight());
    }
    updateAgentJump(name);
  }

  // ---------- tabs & events ----------
  $('tab-overview').addEventListener('click', (e) => {
    const openMem = e.target.closest('[data-open-member]');
    if (openMem) { window.SwarmHive?.hooks?.member?.(openMem.dataset.openMember, openMem.dataset.openSubagent || ''); return; }
    const open = e.target.closest('[data-open]');
    if (open) return openConversation(open.dataset.open);
    const seq = e.target.closest('[data-ov-seq]');
    if (seq && seq.dataset.ovSeq) goToPost(Number(seq.dataset.ovSeq));
  });
  $('ov-open-coord').addEventListener('click', () => openMember(window.SwarmHive?.leadName || 'coordinator'));

  function selectTab(tab, focus = false, byUser = false) {
    if (byUser) state.tabChosen = true;
    const isAgent = tab === 'agent';
    if (state.tab === 'agent' && !isAgent) saveActiveAgentScroll();
    if (!isAgent) stopAgentPoll();

    document.querySelectorAll('.tabs .tab').forEach((x) => {
      const on = isAgent ? false : x.dataset.tab === tab;
      x.classList.toggle('active', on);
      x.setAttribute('aria-selected', String(on));
      x.tabIndex = on ? 0 : (isAgent && x.dataset.tab === state.prevTab ? 0 : -1);
      if (on && focus) x.focus();
    });
    const switched = byUser && tab !== state.tab;
    const targetBodyId = isAgent ? 'tab-agent' : `tab-${tab}`;
    document.querySelectorAll('.tab-body').forEach((x) => {
      const on = x.id === targetBodyId;
      x.classList.toggle('active', on);
      x.classList.toggle('tab-fade', on && switched);
    });
    state.tab = tab;
    if (isAgent && state.activeAgent) {
      const data = ensureAgentData(state.activeAgent);
      const sess = getAgentSession(state.activeAgent, data.selectedSubagent);
      renderAgentPane(state.activeAgent);
      fetchAgentHistory(state.activeAgent, { incremental: !!sess.messages.length });
    } else if (state.snap) {
      const wasDirty = state.dirtyTabs.has(tab);
      flushActiveTab();
      if (!wasDirty && state.view === 'board') {
        if (tab === 'graph') renderGraph();
        else if (tab === 'overview') renderOverview();
        else if (tab === 'members') renderMembers();
        else if (tab === 'feed') flushFeedLayout();
      }
      if (switched && tab !== 'feed') window.scrollTo(0, 0);
    }
    syncHeaderHeight();
    updateJump();
  }

  const tabsNav = document.querySelector('.tabs');
  tabsNav.addEventListener('click', (e) => {
    const t = e.target.closest('.tab[data-tab]');
    if (t) selectTab(t.dataset.tab, false, true);
  });
  tabsNav.addEventListener('scroll', () => syncHorizontalOverflow(tabsNav), { passive: true });
  $('agents')?.addEventListener('scroll', () => syncHorizontalOverflow($('agents')), { passive: true });
  $('channel-tabs')?.addEventListener('scroll', () => syncHorizontalOverflow($('channel-tabs')), { passive: true });
  tabsNav.addEventListener('keydown', (e) => {
    const tabs = [...document.querySelectorAll('.tabs .tab')].filter((el) => !el.classList.contains('hidden')).map((el) => el.dataset.tab);
    if (!tabs.length) return;
    const i = Math.max(0, tabs.indexOf(state.tab));
    let next = null;
    if (e.key === 'ArrowRight') next = tabs[(i + 1) % tabs.length];
    else if (e.key === 'ArrowLeft') next = tabs[(i - 1 + tabs.length) % tabs.length];
    else if (e.key === 'Home') next = tabs[0];
    else if (e.key === 'End') next = tabs[tabs.length - 1];
    if (!next) return;
    e.preventDefault(); e.stopPropagation();
    selectTab(next, true, true);
  });

  $('agent-header')?.addEventListener('click', (e) => {
    if (state.tab !== 'agent' || !state.activeAgent) return;
    const name = state.activeAgent;
    if (e.target.closest('[data-ag-back]')) return closeAgentInspector();
    const chatBtn = e.target.closest('[data-ag-open-chat]');
    if (chatBtn && isValidConvId(chatBtn.dataset.agOpenChat)) return openConversation(chatBtn.dataset.agOpenChat);
    const subBtn = e.target.closest('[data-sub-id]');
    if (subBtn) {
      const nextSub = subBtn.dataset.subId || '';
      const data = ensureAgentData(name);
      if (data.selectedSubagent === nextSub) return;
      saveActiveAgentScroll();
      data.selectedSubagent = nextSub;
      const sess = getAgentSession(name, nextSub);
      renderAgentPane(name);
      fetchAgentHistory(name, { incremental: !!sess.messages.length });
    }
  });
  $('agent-feed')?.addEventListener('toggle', (e) => {
    const d = e.target.closest('details[data-ag-dkey]');
    if (!d) return;
    if (d.open) state.agentDetailsOpen.add(d.dataset.agDkey);
    else state.agentDetailsOpen.delete(d.dataset.agDkey);
  }, true);
  $('agent-feed')?.addEventListener('click', async (e) => {
    if (e.target.closest('[data-ag-older]') && state.activeAgent) {
      fetchAgentHistory(state.activeAgent, { older: true });
      return;
    }
    const seqRef = e.target.closest('[data-seq-ref], [data-ov-seq]');
    if (seqRef) {
      e.preventDefault();
      e.stopPropagation();
      const targetSeq = Number(seqRef.dataset.seqRef || seqRef.dataset.ovSeq);
      if (targetSeq) goToPost(targetSeq);
      return;
    }
    const preToggle = e.target.closest('[data-pre-toggle]');
    if (preToggle) {
      const pre = preToggle.previousElementSibling;
      if (pre) {
        const opened = pre.classList.toggle('open');
        preToggle.textContent = opened ? 'Collapse' : `Show all ${preToggle.dataset.lines || ''} lines`;
      }
      return;
    }
    const copyCodeBtn = e.target.closest('[data-copy-code]');
    if (copyCodeBtn) {
      const ok = await copyText(copyCodeBtn.closest('.ag-codeblock')?.querySelector('pre code')?.textContent || '');
      copyCodeBtn.textContent = ok ? 'Copied' : 'Failed';
      setTimeout(() => { copyCodeBtn.textContent = 'Copy'; }, 1200);
      return;
    }
    const copyReplyBtn = e.target.closest('[data-copy-reply]');
    if (copyReplyBtn) {
      const replyEl = copyReplyBtn.closest('.ag-reply-wrap')?.querySelector('.ag-reply');
      const ok = await copyText(replyEl?.innerText || replyEl?.textContent || '');
      copyReplyBtn.textContent = ok ? 'Copied' : 'Failed';
      setTimeout(() => { copyReplyBtn.textContent = 'Copy'; }, 1200);
      return;
    }
    const fileBtn = e.target.closest('[data-ag-file]');
    if (fileBtn) {
      const uri = resolveAllowedFileUri(fileBtn.dataset.agFile || '');
      if (uri && window.sidecar?.ui?.toggleAuxPane) window.sidecar.ui.toggleAuxPane({ tabType: 'fileView', uri });
      else toast('Opening files needs the app.');
    }
  });
  $('agent-jump-live')?.addEventListener('click', () => {
    if (state.tab !== 'agent' || !state.activeAgent) return;
    const data = ensureAgentData(state.activeAgent);
    const sess = getAgentSession(state.activeAgent, data.selectedSubagent);
    sess.stick = true;
    sess.hasNewWhileScrolled = false;
    window.scrollTo({ top: docScrollHeight(), behavior: 'auto' });
    updateAgentJump(state.activeAgent);
  });

  ['f-agent', 'f-mention', 'f-kind'].forEach((id) => $(id)?.addEventListener('input', () => {
    $(id).classList.toggle('set', !!$(id).value);
    if (state.snap) renderFeed();
  }));
  let searchTimer = 0;
  $('f-search').addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { if (state.snap) renderFeed(); }, 120);
  });
  $('f-search').addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    const match = /^#?(\d+)$/.exec($('f-search').value.trim());
    if (match) {
      const seq = Number(match[1]);
      if (posInt(seq) && state.snap?.messages?.some((m) => m.seq === seq)) { e.preventDefault(); clearTimeout(searchTimer); goToPost(seq); }
    }
  });
  $('f-toggle').addEventListener('click', () => setFiltersOpen($('filters').classList.contains('hidden')));
  $('f-channel').addEventListener('input', () => state.snap && setChannel($('f-channel').value));
  $('channel-tabs').addEventListener('click', (e) => { const t = e.target.closest('[data-channel]'); if (t && state.snap) setChannel(t.dataset.channel); });
  $('channel-tabs').addEventListener('keydown', (e) => {
    if (!state.snap || !['ArrowRight', 'ArrowLeft'].includes(e.key)) return;
    const tabs = [...$('channel-tabs').querySelectorAll('[data-channel]')];
    const i = tabs.findIndex((t) => t.dataset.channel === state.channel);
    const next = tabs[(i + (e.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
    e.preventDefault(); setChannel(next.dataset.channel);
    $('channel-tabs').querySelector(`[data-channel="${CSS.escape(next.dataset.channel)}"]`)?.focus();
  });
  $('agents').addEventListener('click', (e) => {
    const c = e.target.closest('[data-agent]');
    if (!c) return;
    const name = c.dataset.agent;
    if (state.hiddenAgents.has(name)) state.hiddenAgents.delete(name); else state.hiddenAgents.add(name);
    renderAgents(); renderFeed();
    $('agents').querySelector(`[data-agent="${CSS.escape(name)}"]`)?.focus();
  });

  $('feed').addEventListener('click', async (e) => {
    const copyCodeBtn = e.target.closest('[data-copy-code]');
    if (copyCodeBtn) {
      const ok = await copyText(copyCodeBtn.closest('.ag-codeblock')?.querySelector('pre code')?.textContent || '');
      copyCodeBtn.textContent = ok ? 'Copied' : 'Failed';
      setTimeout(() => { copyCodeBtn.textContent = 'Copy'; }, 1200);
      return;
    }
    if (e.target.closest('[data-show-older]')) {
      const prevH = docScrollHeight(), prevY = window.scrollY;
      state.feedWindow = (Number(state.feedWindow) || 120) + 120;
      state.stick = false;
      renderFeed();
      window.scrollTo(0, prevY + Math.max(0, docScrollHeight() - prevH));
      return;
    }
    if (e.target.closest('[data-clear-filters]')) { clearFilters(); return; }
    const openMem = e.target.closest('[data-feed-member], [data-open-member]');
    if (openMem) { window.SwarmHive?.hooks?.member?.(openMem.dataset.feedMember || openMem.dataset.openMember, openMem.dataset.openSubagent || ''); return; }
    const chip = e.target.closest('.msg-channel[data-channel], .msg-mention-btn[data-channel], .mention-btn[data-channel]');
    if (chip) { setChannel(chip.dataset.channel); return; }
    const seqRef = e.target.closest('[data-seq-ref], [data-ov-seq]');
    if (seqRef) { const targetSeq = Number(seqRef.dataset.seqRef || seqRef.dataset.ovSeq); if (targetSeq) goToPost(targetSeq); return; }
    let more = e.target.closest('.msg-more');
    if (!more) {
      const row = e.target.closest('.feed .msg');
      if (!row || e.target.closest('a, button, input, pre, code, details, summary, [data-seq-ref], [data-feed-member], [data-open-member]')) return;
      if (String(window.getSelection?.() || '').length) return;
      const btn = row.querySelector('.msg-more');
      if (!btn || btn.classList.contains('hidden')) return;
      more = btn;
    }
    const body = more.previousElementSibling, seq = Number(more.closest('.msg').dataset.seq);
    const open = body.classList.toggle('open');
    more.textContent = open ? 'Show less' : 'Show more';
    more.setAttribute('aria-expanded', String(open));
    if (open) { state.expanded.add(seq); state.stick = false; } else state.expanded.delete(seq);
    updateJump();
  });

  $('jump-latest').addEventListener('click', () => scrollToLatest('smooth'));
  $('jump-top')?.addEventListener('click', () => { state.stick = false; window.scrollTo({ top: 0, behavior: 'smooth' }); });
  $('f-autoscroll').addEventListener('input', () => { if ($('f-autoscroll').checked && feedShown()) scrollToLatest(); });

  // Single document scroll listener for Board & Agent Inspector
  window.addEventListener('scroll', () => {
    if (state.view !== 'board') return;
    if (feedShown()) {
      if (!suppressScrollSync) state.stick = nearBottom();
      $('tab-feed').querySelector('.toolbar')?.classList.toggle('stuck', window.scrollY > 4);
    } else if (state.tab === 'agent' && state.activeAgent) {
      const data = state.agentTabData[state.activeAgent];
      if (data) {
        const sess = getAgentSession(state.activeAgent, data.selectedSubagent);
        sess.scrollTop = window.scrollY;
        sess.stick = nearBottom();
        if (sess.stick) sess.hasNewWhileScrolled = false;
      }
    }
    updateJump();
  }, { passive: true });

  document.querySelectorAll('.gview-btn').forEach((b) => b.addEventListener('click', () => { state.graphView = b.dataset.gview; renderGraph(); }));
  $('graph').addEventListener('click', (e) => {
    const edge = e.target.closest('.edge-group[data-edge-from][data-edge-to]');
    if (edge) { filterBoardByEdge(edge.dataset.edgeFrom, edge.dataset.edgeTo); return; }
    const g = e.target.closest('.node');
    if (!g) return;
    const mem = g.dataset.member;
    if (mem && memberOf(mem)) window.SwarmHive?.hooks?.member?.(mem);
    else if (g.dataset.conv) openConversation(g.dataset.conv);
  });
  $('graph').addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const edge = e.target.closest('.edge-group[data-edge-from][data-edge-to]');
    if (!edge) return;
    e.preventDefault();
    filterBoardByEdge(edge.dataset.edgeFrom, edge.dataset.edgeTo);
  });
  $('replay-caption').addEventListener('click', async (e) => {
    const copyCodeBtn = e.target.closest('[data-copy-code]');
    if (copyCodeBtn) {
      const ok = await copyText(copyCodeBtn.closest('.ag-codeblock')?.querySelector('pre code')?.textContent || '');
      copyCodeBtn.textContent = ok ? 'Copied' : 'Failed';
      setTimeout(() => { copyCodeBtn.textContent = 'Copy'; }, 1200);
      return;
    }
    const openMem = e.target.closest('[data-feed-member], [data-open-member]');
    if (openMem) { window.SwarmHive?.hooks?.member?.(openMem.dataset.feedMember || openMem.dataset.openMember); return; }
    const seqRef = e.target.closest('[data-seq-ref], [data-ov-seq]');
    if (seqRef) { const targetSeq = Number(seqRef.dataset.seqRef || seqRef.dataset.ovSeq); if (targetSeq) goToPost(targetSeq); }
  });

  document.querySelectorAll('.raw-btn').forEach((b) => b.addEventListener('click', () => { state.rawKind = b.dataset.raw; if (state.snap) renderRaw(); }));
  $('raw-copy').addEventListener('click', async () => {
    if (state.rawIsEmpty) return toast('Nothing to copy.');
    const label = $('raw-copy-label');
    label.textContent = (await copyText($('raw').textContent)) ? 'Copied' : 'Copy failed';
    setTimeout(() => { label.textContent = 'Copy'; }, 1200);
  });
  $('g-all').addEventListener('input', () => state.snap && renderGraph());
  $('g-hide-inactive')?.addEventListener('input', () => state.snap && renderGraph());
  $('replay-play').addEventListener('click', () => state.snap && replayToggle());
  $('replay-start').addEventListener('click', () => state.snap && replaySeek(0));
  $('replay-back').addEventListener('click', () => state.snap && replaySeek((replay.idx ?? graphMsgs().length) - 1));
  $('replay-fwd').addEventListener('click', () => state.snap && replaySeek((replay.idx ?? graphMsgs().length) + 1));
  $('replay-live').addEventListener('click', () => state.snap && replayLive());
  $('replay-slider').addEventListener('input', (e) => state.snap && replaySeek(parseInt(e.target.value, 10)));
  document.addEventListener('keydown', (e) => {
    if (state.tab !== 'graph' || !state.snap || e.target.matches('input, select, textarea, button, [role="tab"]')) return;
    if (e.key === ' ') { e.preventDefault(); replayToggle(); }
    else if (e.key === 'ArrowLeft') replaySeek((replay.idx ?? graphMsgs().length) - 1);
    else if (e.key === 'ArrowRight') replaySeek((replay.idx ?? graphMsgs().length) + 1);
  });

  // Single coordinated rAF ResizeObserver (replaces 4 overlapping observers + 5s unconditional interval)
  let resizeRaf = 0, lastBoardW = 0;
  function scheduleLayoutReflow() {
    cancelAnimationFrame(resizeRaf);
    if (wakeIfVisible() || isHidden()) return;
    resizeRaf = requestAnimationFrame(() => {
      resizeRaf = 0;
      if (isHidden() || !state.snap || state.view !== 'board') return;
      syncHeaderHeight();
      syncTabsOverflow();
      const boardW = Math.floor($('board')?.clientWidth || 0);
      const widthChanged = Math.abs(boardW - lastBoardW) >= 4;
      if (boardW >= 40) lastBoardW = boardW;
      if (state.tab === 'graph' && widthChanged) {
        if (state.graphView === 'mentions') renderGraph();
        else window.SwarmHive?.redrawMap?.();
      } else if (state.tab === 'feed') {
        if (widthChanged || state.clampsDirty) measureClamps();
        keepPinned();
        updateJump();
      } else if (widthChanged) {
        state.clampsDirty = true;
      }
      window.SwarmHive?.snapAllBees?.();
    });
  }
  window.addEventListener('resize', scheduleLayoutReflow, { passive: true });
  if (typeof ResizeObserver === 'function') {
    const layoutRo = new ResizeObserver(scheduleLayoutReflow);
    const boardEl = $('board'), headerEl = document.querySelector('.header');
    if (boardEl) layoutRo.observe(boardEl);
    if (headerEl) layoutRo.observe(headerEl);
  }
  document.fonts?.ready?.then(() => { if (state.snap && feedShown() && !isHidden()) measureClamps(); });

  if (urlTabChosen) selectTab(initialTab, false, true);
  if (params.get('replay')) replay.idx = parseInt(params.get('replay'), 10) || 0;
  $('replay-play').innerHTML = `${ICON.play}<span>Replay</span>`;
  $('replay-play').dataset.icon = 'launch';
  poll();
})();
