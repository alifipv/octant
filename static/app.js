/* OCTANT — dashboard client.
 * Vanilla JS, no dependencies, no inline scripts (CSP: script-src 'self').
 * Every server string reaches the DOM through textContent / setAttribute.
 */
(function () {
  "use strict";

  // ──────────────────────────────────────────────────────────────────
  //  Constants & state
  // ──────────────────────────────────────────────────────────────────
  const SVG_NS = "http://www.w3.org/2000/svg";
  const RAIL_CAP = 120;
  const FULL_LEDGER_LIMIT = 5000;
  const RAF_CAP = 360;
  const REDUCED_MOTION = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);

  const CHAIN_LABEL = { solana: "Solana", bsc: "BSC", crypto: "Crypto", forex: "Forex" };
  const CALL_CLASS = { ENTER: "call-enter", HOLD: "call-hold", EXIT: "call-exit", REJECT: "call-reject", WATCH: "call-watch", STALE: "call-stale", CLOSED: "call-closed" };
  const TYPE_LABEL = { decision: "Decision", entry: "Entry", exit: "Exit", fee: "Fee", rejected: "Rejected", system: "System" };
  const CHART_MODES = ["line", "candles"];
  const PREF_EQUITY_KEY = "octant.chart.equity";
  const PREF_PRICE_KEY = "octant.chart.price";
  const CHART_UP = "#c6f24e";
  const CHART_DOWN = "#ff7d68";
  // Clock-aligned bucket widths (seconds) for building candles from price marks.
  const CANDLE_STEPS = [10, 20, 30, 60, 120, 300, 600, 900, 1800, 3600];

  const S = {
    snapshot: null,
    offset: 0,
    lastSnapshotAt: 0,
    bootAt: Date.now(),
    selectedId: null,
    userSelected: false,
    chainFilter: "all",
    ledgerFilter: "all",
    expanded: new Set(),
    seen: new Set(),
    ledgerInit: false,
    sig: {},
    busy: new Set(),
    runRequested: false,
    runRequestedAt: 0,
    runBaseline: null,
    loadFailed: false,
    pollFailures: 0,
    stateFetching: false,
    streamOpen: false,
    streamEverOpened: false,
    streamLostSince: null,
    streamUnsupported: false,
    streamRetryTimer: null,
    pollTimer: null,
    source: null,
    chartSize: { w: 0, h: 0 },
    chartData: null,
    chartTooltip: null,
    miniGeom: null,
    redrawMini: null,
    pendingFocusPriceMode: null,
    equityMode: "line",
    priceMode: "line",
    pendingFocusToken: null,
    pendingFocusAuto: false,
    confirm: null,
    sessionOpen: new Set(),
    sessionDetail: { loading: false, loaded: false, error: null, records: [], requestSeq: 0 },
    ld: { open: false, type: "all", session: "all", search: "", events: [], total: 0, recordedTotal: 0, loading: false, error: null, dirty: false, loadedAt: 0, requestSeq: 0, sessionSig: "" },
    ledgerSearchTimer: null,
    clockTimer: null,
    rrTimer: null,
    priceRrTimer: null,
    toasts: [],
  };

  const $ = (id) => document.getElementById(id);

  // Chart view preferences survive reloads when localStorage is available;
  // private modes or blocked storage simply fall back to the line view.
  function readPref(key, allowed, fallback) {
    try {
      const value = window.localStorage.getItem(key);
      return allowed.indexOf(value) !== -1 ? value : fallback;
    } catch (err) {
      return fallback;
    }
  }

  function writePref(key, value) {
    try { window.localStorage.setItem(key, value); } catch (err) { /* ignore */ }
  }

  // ──────────────────────────────────────────────────────────────────
  //  DOM helpers — never use innerHTML
  // ──────────────────────────────────────────────────────────────────
  function append(node, child) {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) {
      for (const c of child) append(node, c);
      return;
    }
    node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    applyAttrs(node, attrs);
    for (const c of children) append(node, c);
    return node;
  }

  function svgEl(tag, attrs, ...children) {
    const node = document.createElementNS(SVG_NS, tag);
    applyAttrs(node, attrs);
    for (const c of children) append(node, c);
    return node;
  }

  function applyAttrs(node, attrs) {
    if (!attrs) return;
    for (const key of Object.keys(attrs)) {
      const value = attrs[key];
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.setAttribute("class", value);
      else if (key === "text") node.textContent = String(value);
      else if (key === "dataset") {
        for (const dk of Object.keys(value)) {
          if (value[dk] !== null && value[dk] !== undefined) node.dataset[dk] = String(value[dk]);
        }
      } else if (key === "style") {
        for (const sk of Object.keys(value)) node.style.setProperty(sk, String(value[sk]));
      } else if (key === "on") {
        for (const ev of Object.keys(value)) node.addEventListener(ev, value[ev]);
      } else {
        node.setAttribute(key, value === true ? "" : String(value));
      }
    }
  }

  function clear(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function setText(id, text) {
    const node = typeof id === "string" ? $(id) : id;
    if (node) node.textContent = text;
  }

  function icon(id, cls) {
    const node = svgEl("svg", { class: "icon" + (cls ? " " + cls : ""), "aria-hidden": "true", focusable: "false" });
    const use = svgEl("use", { href: "#" + id });
    node.appendChild(use);
    return node;
  }

  function clearChildrenAndSet(node, ...children) {
    if (!node) return;
    clear(node);
    for (const c of children) append(node, c);
  }

  // ──────────────────────────────────────────────────────────────────
  //  Formatting (Unicode minus, tabular numbers, honest placeholders)
  // ──────────────────────────────────────────────────────────────────
  const NF2 = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const NF0 = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });

  function num(value, fallback) {
    const n = Number(value);
    return Number.isFinite(n) ? n : (fallback === undefined ? 0 : fallback);
  }

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  function usd(value, digits) {
    const n = Number(value);
    if (!Number.isFinite(n)) return "—";
    const d = digits === undefined ? 2 : digits;
    const body = Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
    return (n < 0 ? "\u2212$" : "$") + body;
  }

  function signedUsd(value, opts) {
    const n = Number(value);
    if (!Number.isFinite(n)) return "—";
    const o = opts || {};
    const plusZero = !!o.plusZero;
    const sign = n > 0 ? "+" : (n < 0 ? "\u2212" : (plusZero ? "+" : ""));
    return sign + "$" + Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function pct(value, digits, opts) {
    const n = Number(value);
    if (!Number.isFinite(n)) return "—";
    const o = opts || {};
    const d = digits === undefined ? 2 : digits;
    const plusZero = !!o.plusZero;
    const sign = n > 0 ? "+" : (n < 0 ? "\u2212" : (plusZero ? "+" : ""));
    return sign + Math.abs(n).toFixed(d) + "%";
  }

  function signed(value, digits) {
    const n = Number(value);
    if (!Number.isFinite(n)) return "—";
    const d = digits === undefined ? 1 : digits;
    const sign = n > 0 ? "+" : (n < 0 ? "\u2212" : "");
    return sign + Math.abs(n).toFixed(d);
  }

  function fmtStopPct(value, fallback) {
    const n = Number(value);
    const fb = fallback === undefined ? 25 : Number(fallback);
    const v = Number.isFinite(n) && n > 0 ? n : (Number.isFinite(fb) && fb > 0 ? fb : 25);
    return String(Math.round(v * 10000) / 10000);
  }

  function compactUsd(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return "—";
    const a = Math.abs(n);
    if (a >= 1e9) return (n < 0 ? "\u2212$" : "$") + (a / 1e9).toFixed(2) + "B";
    if (a >= 1e6) return (n < 0 ? "\u2212$" : "$") + (a / 1e6).toFixed(2) + "M";
    if (a >= 1e3) return (n < 0 ? "\u2212$" : "$") + (a / 1e3).toFixed(1) + "k";
    return (n < 0 ? "\u2212$" : "$") + a.toFixed(a >= 100 ? 0 : 2);
  }

  function compactNum(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return "—";
    const a = Math.abs(n);
    if (a >= 1e9) return (n < 0 ? "\u2212" : "") + (a / 1e9).toFixed(1) + "B";
    if (a >= 1e6) return (n < 0 ? "\u2212" : "") + (a / 1e6).toFixed(a >= 1e7 ? 0 : 1) + "M";
    if (a >= 1e3) return (n < 0 ? "\u2212" : "") + (a / 1e3).toFixed(a >= 1e5 ? 0 : 1) + "k";
    return NF0.format(n);
  }

  function fmtPrice(value) {
    const p = Number(value);
    if (!Number.isFinite(p) || p <= 0) return "—";
    if (p >= 1000) return "$" + p.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (p >= 1) return "$" + p.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: p < 100 ? 4 : 2 });
    const magnitude = Math.floor(Math.log10(p));
    const digits = clamp(3 - magnitude, 4, 12);
    return "$" + p.toFixed(digits);
  }

  function fmtQty(value) {
    const q = Number(value);
    if (!Number.isFinite(q) || q <= 0) return "—";
    if (q >= 1e9) return (q / 1e9).toFixed(2) + "B";
    if (q >= 1e6) return (q / 1e6).toFixed(2) + "M";
    if (q >= 1000) return q.toLocaleString("en-US", { maximumFractionDigits: q >= 1e5 ? 0 : 1 });
    if (q >= 1) return q.toFixed(2);
    return q.toPrecision(3).replace(/0+$/, "").replace(/\.$/, "");
  }

  function fmtAge(seconds) {
    const s = Math.max(0, Number(seconds) || 0);
    if (s < 60) return Math.floor(s) + "s";
    if (s < 3600) {
      const m = Math.floor(s / 60);
      const r = Math.floor(s % 60);
      return r > 0 && m < 10 ? m + "m " + String(r).padStart(2, "0") + "s" : m + "m";
    }
    if (s < 86400) {
      const h = Math.floor(s / 3600);
      const m = Math.floor((s % 3600) / 60);
      return m > 0 ? h + "h " + String(m).padStart(2, "0") + "m" : h + "h";
    }
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    return h > 0 ? d + "d " + h + "h" : d + "d";
  }

  function pad2(n) { return n < 10 ? "0" + n : String(n); }

  function fmtClock(ts, withDate) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return "—";
    const d = new Date(n * 1000);
    const time = pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
    if (!withDate) return time;
    return pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " + time;
  }

  function fmtUtc(ts) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return "—";
    const d = new Date(n * 1000);
    return pad2(d.getUTCMonth() + 1) + "-" + pad2(d.getUTCDate()) + " " + pad2(d.getUTCHours()) + ":" + pad2(d.getUTCMinutes()) + " UTC";
  }

  function isoTitle(ts) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return "";
    try { return new Date(n * 1000).toISOString(); } catch (err) { return ""; }
  }

  function safeHttps(url) {
    if (typeof url !== "string" || !url) return null;
    try {
      const parsed = new URL(url);
      return parsed.protocol === "https:" ? parsed.href : null;
    } catch (err) {
      return null;
    }
  }

  function chainLabel(chain) { return CHAIN_LABEL[chain] || (chain ? String(chain) : "Chain"); }

  function sentenceCase(text) {
    const s = String(text || "").trim();
    if (!s) return "";
    if (s === s.toUpperCase()) return s.charAt(0) + s.slice(1).toLowerCase();
    return s;
  }

  // Backend copy separates clauses with middle dots; the desk reads as plain sentences.
  function tidyText(text) {
    return String(text == null ? "" : text).replace(/\s*\u00b7\s*/g, ", ");
  }

  function tidyDeep(node) {
    if (!node || typeof node !== "object") return node;
    const keys = Object.keys(node);
    for (let i = 0; i < keys.length; i++) {
      const key = keys[i];
      const value = node[key];
      if (typeof value === "string") {
        if (value.indexOf("\u00b7") >= 0) node[key] = tidyText(value);
      } else if (value && typeof value === "object") {
        tidyDeep(value);
      }
    }
    return node;
  }

  // DEX memecoins, crypto majors and FX majors share one book; older
  // checkpoints without asset_class are DEX tokens.
  function assetClassOf(item) {
    if (!item) return "dex";
    const cls = item.asset_class;
    if (cls === "crypto" || cls === "forex" || cls === "dex") return cls;
    return (item.chain === "crypto" || item.chain === "forex") ? item.chain : "dex";
  }

  function isClosedMarket(item) {
    return !!(item && assetClassOf(item) === "forex" && (item.market_closed || item.market_open === false));
  }

  function decisionAction(token) {
    if (!token || !token.decision) return "WATCH";
    const action = String(token.decision.action || "WATCH").toUpperCase();
    return CALL_CLASS[action] ? action : "WATCH";
  }

  function plural(n, one, many) { return n === 1 ? one : (many || one + "s"); }

  function serverNow() { return Date.now() / 1000 + S.offset; }

  function tokenById(id) {
    if (!S.snapshot || !Array.isArray(S.snapshot.tokens)) return null;
    for (const t of S.snapshot.tokens) if (t.id === id) return t;
    return null;
  }

  function currentSession() {
    const snap = S.snapshot;
    const sess = snap && snap.session;
    return sess && typeof sess === "object" ? sess : null;
  }

  function sessionIsStopped() {
    const snap = S.snapshot;
    const sess = currentSession();
    return !!((sess && sess.status === "stopped") || (snap && snap.meta && snap.meta.status === "stopped"));
  }

  function sessionIsPaused() {
    return !!(S.snapshot && S.snapshot.meta && S.snapshot.meta.paused);
  }

  function sessionLabel(index) {
    const n = Math.max(1, Math.round(num(index, 1)));
    return "Session #" + n;
  }

  function radarRows(filter) {
    const snap = S.snapshot;
    if (!snap || !Array.isArray(snap.tokens)) return [];
    const f = filter === undefined ? S.chainFilter : filter;
    const rows = snap.tokens.filter((t) => f === "all" || t.chain === f);
    rows.sort((a, b) => {
      const ah = a.held ? 1 : 0, bh = b.held ? 1 : 0;
      if (ah !== bh) return bh - ah;
      const ac = Number.isFinite(Number(a.conviction)) ? Number(a.conviction) : -999;
      const bc = Number.isFinite(Number(b.conviction)) ? Number(b.conviction) : -999;
      if (bc !== ac) return bc - ac;
      const ar = Number.isFinite(Number(a.trending_rank)) ? Number(a.trending_rank) : 999;
      const br = Number.isFinite(Number(b.trending_rank)) ? Number(b.trending_rank) : 999;
      if (ar !== br) return ar - br;
      const al = num(a.liquidity_usd), bl = num(b.liquidity_usd);
      if (al !== bl) return bl - al;
      return num((b.volume_usd || {}).h24, 0) - num((a.volume_usd || {}).h24, 0);
    });
    return rows;
  }

  function pickAutoToken() {
    // Auto-follow the top-ranked token on the active chain view (all chains → strongest setup).
    const rows = radarRows(S.chainFilter);
    if (rows.length) return rows[0].id;
    const all = radarRows("all");
    return all.length ? all[0].id : null;
  }

  function positionById(id) {
    if (!S.snapshot || !Array.isArray(S.snapshot.positions)) return null;
    for (const p of S.snapshot.positions) if (p.id === id) return p;
    return null;
  }

  // ──────────────────────────────────────────────────────────────────
  //  Network — state fetch, controls, SSE with polling fallback
  // ──────────────────────────────────────────────────────────────────
  function apiError(message, status, code) {
    const err = new Error(message || "Request failed");
    err.status = status || 0;
    err.code = code || "error";
    return err;
  }

  async function readJson(res) {
    try { return await res.json(); } catch (err) { return null; }
  }

  async function apiGet(path, timeoutMs) {
    const ctrl = typeof AbortController === "function" ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs || 8000) : null;
    let res;
    try {
      res = await fetch(path, {
        method: "GET",
        cache: "no-store",
        headers: { Accept: "application/json" },
        credentials: "same-origin",
        signal: ctrl ? ctrl.signal : undefined,
      });
    } catch (err) {
      throw apiError(err && err.name === "AbortError" ? "The desk did not answer in time." : "The desk is unreachable on this machine.", 0, "network");
    } finally {
      if (timer) clearTimeout(timer);
    }
    const data = await readJson(res);
    if (!res.ok || !data) {
      throw apiError((data && data.error) || ("Request failed (HTTP " + res.status + ")."), res.status, data && data.code);
    }
    return data;
  }

  async function apiPost(path, body) {
    let res;
    try {
      res = await fetch(path, {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(body || {}),
      });
    } catch (err) {
      throw apiError("The desk is unreachable on this machine.", 0, "network");
    }
    const data = await readJson(res);
    if (!res.ok || !data || data.ok === false) {
      throw apiError((data && data.error) || ("Request failed (HTTP " + res.status + ")."), res.status, data && data.code);
    }
    return data;
  }

  async function refreshState(manual) {
    if (S.stateFetching) return;
    S.stateFetching = true;
    try {
      const data = await apiGet("/api/state", 7000);
      S.pollError = null;
      S.pollFailures = 0;
      if (data && data.meta && data.account) applySnapshot(data, "poll");
      else throw apiError("The desk returned an unexpected payload.", 0, "bad_payload");
    } catch (err) {
      S.pollFailures = Math.min(999, (S.pollFailures || 0) + 1);
      if (!S.snapshot) {
        S.loadFailed = true;
        S.pollError = err.message;
      } else if (manual) {
        toast("Could not refresh state: " + err.message, "neg", "alert");
      }
      renderStatus();
      renderBanners();
      updateStreamPill();
    } finally {
      S.stateFetching = false;
    }
  }

  function updateStreamPill() {
    const pill = $("status-pill");
    if (!pill) return;
    if (sessionIsStopped()) {
      pill.title = "Trading session stopped. Logs and session history stay available; start a new session to trade again.";
      return;
    }
    const lostFor = S.streamLostSince ? Date.now() - S.streamLostSince : 0;
    if (S.streamOpen) {
      pill.title = "Paper desk live. Receiving live updates over server-sent events.";
    } else if (S.streamUnsupported) {
      pill.title = S.pollFailures >= 2
        ? "The desk is not answering; retrying every 3 seconds."
        : "This browser has no EventSource; the desk is polled every 3 seconds instead.";
    } else if (!S.streamEverOpened) {
      pill.title = S.loadFailed ? "The desk is offline; retrying automatically." : "Opening the live event stream.";
    } else if (lostFor > 4000 || S.pollFailures >= 2) {
      pill.title = S.pollFailures >= 2
        ? "The desk is unreachable; the dashboard will reconnect automatically."
        : "Live stream interrupted; polling the desk every 3 seconds.";
    } else {
      pill.title = "Reconnecting the live event stream.";
    }
  }

  function scheduleStreamReconnect() {
    if (S.streamRetryTimer) return;
    S.streamRetryTimer = setTimeout(() => {
      S.streamRetryTimer = null;
      if (!S.source && !S.streamUnsupported) connectStream();
    }, 3000);
  }

  function connectStream() {
    if (S.streamUnsupported) return;
    if (typeof window.EventSource !== "function") {
      S.streamUnsupported = true;
      updateStreamPill();
      return;
    }
    if (S.source) {
      try { S.source.close(); } catch (err) { /* ignore */ }
      S.source = null;
    }
    let es;
    try {
      es = new EventSource("/api/stream");
    } catch (err) {
      S.streamUnsupported = true;
      updateStreamPill();
      return;
    }
    S.source = es;
    es.onopen = function () {
      if (S.source !== es) return;
      S.streamOpen = true;
      S.streamEverOpened = true;
      S.streamLostSince = null;
      updateStreamPill();
      renderBanners();
    };
    es.addEventListener("snapshot", function (ev) {
      if (S.source !== es) return;
      S.streamOpen = true;
      S.streamEverOpened = true;
      S.streamLostSince = null;
      let data = null;
      try { data = JSON.parse(ev.data); } catch (err) { data = null; }
      if (data && data.meta && data.account) applySnapshot(data, "sse");
      updateStreamPill();
      renderBanners();
    });
    es.onerror = function () {
      if (S.source !== es) return;
      S.streamOpen = false;
      if (!S.streamLostSince) S.streamLostSince = Date.now();
      updateStreamPill();
      renderBanners();
      if (es.readyState === 2) {
        // The browser gave up (for example the server restarted); rebuild the stream ourselves.
        S.source = null;
        try { es.close(); } catch (err) { /* ignore */ }
        scheduleStreamReconnect();
      }
    };
  }

  function pollTick() {
    if (S.stateFetching) return;
    const quiet = sessionIsPaused() || sessionIsStopped();
    const now = Date.now();
    const silentFor = S.lastSnapshotAt ? now - S.lastSnapshotAt : Infinity;
    const initialWaitOver = now - S.bootAt > 1200;
    const stale = silentFor > 16000 && !quiet;
    if (!S.streamOpen || (stale && S.streamEverOpened) || (!S.lastSnapshotAt && initialWaitOver && (!S.streamOpen || now - S.bootAt > 3000))) {
      refreshState(false);
    }
    // Keep relative “last updated” chrome honest while polling only.
    if (S.snapshot) tickClocks();
  }

  function applyControlSnapshot(state) {
    if (state && state.meta && state.account) applySnapshot(state, "control");
  }

  // ──────────────────────────────────────────────────────────────────
  //  Snapshot ingestion
  // ──────────────────────────────────────────────────────────────────
  function applySnapshot(snap, source) {
    if (!snap || typeof snap !== "object" || !snap.meta || !snap.account) return;
    tidyDeep(snap);
    snap.tokens = Array.isArray(snap.tokens) ? snap.tokens : [];
    snap.positions = Array.isArray(snap.positions) ? snap.positions : [];
    snap.ledger = Array.isArray(snap.ledger) ? snap.ledger : [];
    snap.equity_curve = Array.isArray(snap.equity_curve) ? snap.equity_curve : [];
    snap.agents = Array.isArray(snap.agents) ? snap.agents : [];
    snap.rules = Array.isArray(snap.rules) ? snap.rules : [];
    snap.trade_history = Array.isArray(snap.trade_history) ? snap.trade_history : [];
    snap.session = snap.session && typeof snap.session === "object" ? snap.session : null;
    snap.sessions = Array.isArray(snap.sessions) ? snap.sessions : [];
    S.pollFailures = 0;

    const prevSessionId = S.snapshot && S.snapshot.session ? String(S.snapshot.session.id || "") : "";
    const nextSessionId = snap.session ? String(snap.session.id || "") : "";
    const sessionChanged = !!(prevSessionId && nextSessionId && prevSessionId !== nextSessionId);
    if (sessionChanged) resetSessionClientState();

    const serverTime = Number(snap.meta.server_time);
    if (Number.isFinite(serverTime) && serverTime > 0) S.offset = serverTime - Date.now() / 1000;
    S.lastSnapshotAt = Date.now();
    S.loadFailed = false;
    S.snapshot = snap;

    // Clear the pending “Run cycle” state as soon as a newer cycle lands.
    if (S.runRequested && S.runBaseline) {
      const cycle = num(snap.meta.cycle_number, 0);
      const last = snap.meta.last_cycle_at === undefined ? null : snap.meta.last_cycle_at;
      if (cycle > S.runBaseline.cycle || last !== S.runBaseline.last) S.runRequested = false;
    }

    // If an exit closed the position while its confirmation dialog was open, close the dialog honestly.
    if (S.confirm && S.confirm.type === "close" && !S.confirm.busy && !positionById(S.confirm.positionId)) {
      const dlg = $("dlg-confirm");
      if (dlg && dlg.open) dlg.close();
      toast("That position closed before the confirmation went through.", "info", "info");
    }

    // Selection: pinned while the token exists, otherwise auto-follow the top of the radar.
    const exists = S.selectedId && snap.tokens.some((t) => t.id === S.selectedId);
    if (S.userSelected && !exists) S.userSelected = false;
    if (!S.userSelected || !exists) S.selectedId = pickAutoToken();

    // Full-ledger dialog: flag new events without yanking the table out from under the operator.
    if (S.ld.open && S.ld.loadedAt) {
      const watchingCurrent = S.ld.session === "all" || (snap.session && S.ld.session === String(snap.session.id || ""));
      if (watchingCurrent) {
        const newest = snap.ledger[0];
        if (newest && Number(newest.ts) > S.ld.loadedAt) S.ld.dirty = true;
      }
    }
    if (sessionChanged && S.ld.open) loadFullLedger();

    renderAll();
  }

  // ──────────────────────────────────────────────────────────────────
  //  Header, banners, controls, hero
  // ──────────────────────────────────────────────────────────────────
  function feedLooksStale(snap) {
    if (!snap || !snap.tokens.length) return false;
    const now = serverNow();
    const limit = num(snap.meta.stale_after_sec, 45);
    const feedStamp = (t) => num(t.quote_received_at != null ? t.quote_received_at : t.updated_at, 0);
    return snap.tokens.every((t) => t.stale || (t.quote_age_sec !== null && num(t.quote_age_sec, 0) > limit))
      || snap.tokens.every((t) => now - feedStamp(t) > limit);
  }

  function renderStatus() {
    const snap = S.snapshot;
    const meta = snap && snap.meta;
    const pill = $("status-pill");
    const text = $("status-pill-text");
    if (pill && text) {
      pill.classList.remove("is-live", "is-starting", "is-paused", "is-degraded", "is-neutral", "is-stopped");
      let label = "Connecting";
      let cls = "is-starting";
      if (!snap) {
        label = S.loadFailed ? "Desk offline" : "Connecting";
        cls = S.loadFailed ? "is-degraded" : "is-starting";
      } else if (S.pollFailures >= 2) {
        label = "Desk unreachable"; cls = "is-degraded";
      } else if (sessionIsStopped()) {
        label = "Stopped"; cls = "is-stopped";
      } else if (meta.paused) {
        label = "Paused"; cls = "is-paused";
      } else if (meta.status === "live") {
        label = "Paper live"; cls = "is-live";
      } else if (meta.status === "starting") {
        label = "Starting"; cls = "is-starting";
      } else if (meta.status === "degraded") {
        label = feedLooksStale(snap) ? "Feed stale" : "Degraded"; cls = "is-degraded";
      } else {
        label = meta.status || "Unknown"; cls = "is-neutral";
      }
      pill.classList.add(cls);
      text.textContent = label;
    }
    const fv = $("foot-version");
    if (fv && meta && meta.version) fv.textContent = "v" + String(meta.version);
    updateStreamPill();
  }

  function renderBanners() {
    const host = $("banners");
    if (!host) return;
    const snap = S.snapshot;
    const meta = snap && snap.meta;
    const banners = [];
    const now = Date.now();

    if (!snap) {
      if (S.loadFailed) {
        banners.push({ key: "offline", tone: "danger", icon: "i-alert", title: "Cannot reach the desk", text: "The local Octant server did not answer. It may still be starting — retrying automatically.", action: { id: "retry", label: "Retry now" } });
      }
    } else if (S.pollFailures >= 2) {
      banners.push({ key: "offline", tone: "danger", icon: "i-alert", title: "Desk unreachable", text: "The local server stopped answering. The dashboard shows the last known marks and the book is frozen — nothing can trade until the desk returns. Retrying every 3 seconds." });
    } else if (sessionIsStopped()) {
      const sess = currentSession() || {};
      const settled = Math.round(num(sess.settled_count, 0));
      const settledText = settled > 0
        ? settled + " open " + plural(settled, "position") + (settled === 1 ? " was" : " were") + " settled at the last observed " + (settled === 1 ? "mark" : "marks") + " with the standard exit fee."
        : "No open positions remained at stop.";
      banners.push({
        key: "stopped",
        tone: "info",
        icon: "i-stop",
        title: sessionLabel(sess.index) + " stopped",
        text: "Final equity " + usd(num(sess.equity)) + " (" + signedUsd(num(sess.total_pnl), { plusZero: true }) + ", " + pct(num(sess.total_return_pct), 2, { plusZero: true }) + "). " + settledText + " Start a new session to trade again.",
      });
    } else {
      if (meta.paused) {
        banners.push({ key: "paused", tone: "info", icon: "i-pause", title: "Desk paused", text: "Scheduled scans are frozen. Marks, council reviews and simulated execution stay on hold until you resume.", action: { id: "resume", label: "Resume desk", busy: S.busy.has("pause") } });
      }
      if (meta.status === "degraded" || meta.last_error) {
        banners.push({ key: "degraded:" + String(meta.last_error || ""), tone: "warn", icon: "i-alert", title: "Market feed degraded", text: (meta.last_error || "Some quotes did not refresh in the last cycle.") + " Stale quotes are skipped — the desk never simulates a trade on an old mark." });
      }
      const closedFx = (snap.tokens || []).filter((t) => isClosedMarket(t));
      if (closedFx.length && !meta.paused) {
        const reopen = meta.fx_reopens_at ? " The weekly FX session reopens " + fmtUtc(meta.fx_reopens_at) + "." : "";
        banners.push({ key: "fx-closed:" + closedFx.length, tone: "info", icon: "i-info", title: "FX market closed", text: closedFx.length + " " + plural(closedFx.length, "pair") + " " + (closedFx.length === 1 ? "is" : "are") + " parked as CLOSED — no entries, exits or stop fills until spot FX reopens." + reopen });
      }
      const lostFor = S.streamLostSince ? now - S.streamLostSince : 0;
      if (!S.streamOpen && !S.streamUnsupported && S.streamEverOpened && lostFor > 6000) {
        banners.push({ key: "stream", tone: "info", icon: "i-refresh", title: "Live stream interrupted", text: "Updates are arriving by polling every 3 seconds while the stream reconnects." });
      }
    }

    const signature = JSON.stringify(banners) + "|" + S.busy.has("pause");
    if (S.sig.banners === signature) return;
    S.sig.banners = signature;
    clear(host);
    for (const b of banners) {
      const kids = [];
      if (b.icon) kids.push(el("span", { class: "banner-icon", "aria-hidden": "true" }, icon(b.icon)));
      kids.push(el("div", { class: "banner-text" },
        el("span", { class: "banner-title", text: b.title + " " }),
        b.text
      ));
      if (b.action) {
        kids.push(el("button", {
          class: "btn " + (b.action.primary ? "btn-accent" : "btn-outline") + " btn-sm", type: "button", dataset: { bannerAction: b.action.id },
          disabled: !!b.action.busy, text: b.action.busy ? "Working…" : b.action.label,
        }));
      }
      host.appendChild(el("div", { class: "banner banner-" + b.tone, dataset: { bannerKey: b.key } }, kids));
    }
  }

  function setControlIcon(btn, iconId) {
    if (!btn) return;
    const use = btn.querySelector("use");
    if (use) use.setAttribute("href", "#" + iconId);
  }

  function renderControls() {
    const snap = S.snapshot;
    const paused = !!(snap && snap.meta && snap.meta.paused);
    const stopped = sessionIsStopped();
    const pauseBtn = $("btn-pause");
    const runBtn = $("btn-run");
    const stopBtn = $("btn-stop");
    const newBtn = $("btn-new-session");
    const resetBtn = $("btn-reset");
    if (pauseBtn) {
      const busy = S.busy.has("pause");
      setControlIcon(pauseBtn, paused ? "i-play" : "i-pause");
      setText("btn-pause-label", busy ? (paused ? "Resuming…" : "Pausing…") : (paused ? "Resume" : "Pause"));
      pauseBtn.hidden = stopped;
      pauseBtn.disabled = !snap || busy || stopped;
      pauseBtn.classList.toggle("is-busy", busy);
      pauseBtn.setAttribute("aria-label", paused ? "Resume desk" : "Pause desk");
      pauseBtn.title = paused ? "Resume scheduled scans" : "Pause scheduled scans";
    }
    if (runBtn) {
      const busy = S.runRequested || S.busy.has("run");
      setText("btn-run-label", S.runRequested ? "Running…" : "Run cycle");
      runBtn.hidden = stopped;
      runBtn.disabled = !snap || busy || stopped;
      runBtn.classList.toggle("is-busy", busy);
      runBtn.setAttribute("aria-label", S.runRequested ? "Cycle requested, waiting for results" : "Run a scan cycle now");
      runBtn.title = "Ask the desk to run a scan now";
      const use = runBtn.querySelector("use");
      if (use) use.classList.toggle("spin", S.runRequested && !stopped);
    }
    if (stopBtn) {
      const busy = S.busy.has("stop_session");
      stopBtn.hidden = stopped;
      setText("btn-stop-label", busy ? "Stopping…" : "Stop session");
      stopBtn.disabled = !snap || busy || S.busy.has("reset");
      stopBtn.classList.toggle("is-busy", busy);
      stopBtn.setAttribute("aria-label", "Stop the current trading session");
      stopBtn.title = "Stop the current trading session, settle open positions at their last marks and record it in history";
    }
    if (newBtn) {
      const busy = S.busy.has("new_session");
      newBtn.hidden = !stopped;
      setText("btn-new-session-label", busy ? "Starting…" : "New session");
      newBtn.disabled = !snap || busy || S.busy.has("reset");
      newBtn.classList.toggle("is-busy", busy);
      newBtn.setAttribute("aria-label", "Start a new $85.00 trading session and choose its stop-loss");
      newBtn.title = "Start a fresh $85.00 session and choose its stop-loss; prior sessions and logs are kept";
    }
    if (resetBtn) {
      resetBtn.disabled = !snap || S.busy.has("reset");
      resetBtn.setAttribute("aria-label", "Reset paper account and clear all sessions");
      resetBtn.title = "Reset the paper account to $85.00 and clear all sessions (archived first)";
    }
  }

  function setStat(id, text, tone) {
    const node = $(id);
    if (!node) return;
    node.textContent = text;
    node.classList.remove("is-pos", "is-neg", "is-warn");
    if (tone === "pos" || tone === "neg" || tone === "warn") node.classList.add("is-" + tone);
  }

  function renderHero() {
    const snap = S.snapshot;
    const eqNode = $("equity-value");
    const delta = $("equity-delta");
    if (!snap) {
      if (eqNode) eqNode.textContent = "$85.00";
      if (delta) { delta.textContent = "+$0.00 (+0.00%)"; delta.className = "delta-value is-flat"; }
      return;
    }
    const acc = snap.account || {};
    const positions = snap.positions || [];
    const starting = num(acc.starting_balance, 85);
    const equity = num(acc.equity, starting);
    const totalPnl = num(acc.total_pnl, equity - starting);
    const totalRet = num(acc.total_return_pct, starting > 0 ? totalPnl / starting * 100 : 0);
    const open = num(acc.open_positions, positions.length);
    const maxPos = num(acc.max_positions, 3);

    if (eqNode) {
      const abs = Math.abs(equity).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      const dot = abs.lastIndexOf(".");
      const whole = dot >= 0 ? abs.slice(0, dot) : abs;
      const cents = dot >= 0 ? abs.slice(dot) : ".00";
      clear(eqNode);
      append(eqNode, (equity < 0 ? "\u2212" : "") + "$");
      append(eqNode, whole);
      append(eqNode, el("span", { class: "cents", text: cents }));
    }
    if (delta) {
      const tone = totalPnl > 1e-9 ? "is-pos" : (totalPnl < -1e-9 ? "is-neg" : "is-flat");
      delta.className = "delta-value " + tone;
      delta.textContent = signedUsd(totalPnl, { plusZero: true }) + " (" + pct(totalRet, 2, { plusZero: true }) + ")";
      delta.title = "Total equity return since the $85.00 starting balance: " + usd(equity) + " equity.";
    }

    setText("stat-cash", usd(acc.cash));
    setText("stat-deployed", usd(acc.deployed));
    setStat("stat-unrealized", signedUsd(acc.unrealized_pnl), num(acc.unrealized_pnl) > 1e-9 ? "pos" : (num(acc.unrealized_pnl) < -1e-9 ? "neg" : null));
    setStat("stat-realized", signedUsd(acc.realized_pnl), num(acc.realized_pnl) > 1e-9 ? "pos" : (num(acc.realized_pnl) < -1e-9 ? "neg" : null));
    setText("stat-fees", usd(acc.fees_paid));

    tickClocks();
  }

  function tickClocks() {
    const snap = S.snapshot;
    const tickCycle = $("tick-cycle");
    const tickAge = $("tick-age");
    const tickNext = $("tick-next");
    const tickDisc = $("tick-discovery");
    if (!tickCycle) return;
    if (!snap || !snap.meta) {
      tickCycle.textContent = "Cycle 0";
      if (tickAge) tickAge.textContent = "No marks yet";
      if (tickNext) tickNext.textContent = "Next scan pending";
      if (tickDisc) tickDisc.textContent = "Discovery pending";
      return;
    }
    const meta = snap.meta;
    const now = serverNow();
    const staleAfter = num(meta.stale_after_sec, 45);
    const stopped = sessionIsStopped();
    tickCycle.textContent = "Cycle " + num(meta.cycle_number, 0);

    const setTickTone = (node, tone) => {
      if (!node) return;
      node.classList.remove("is-warn", "is-neg");
      if (tone) node.classList.add("is-" + tone);
    };

    const lastMarket = num(meta.last_feed_at, 0) || num(meta.last_market_at, 0);
    if (tickAge) {
      if (lastMarket > 0) {
        const age = Math.max(0, now - lastMarket);
        tickAge.textContent = "Marks " + fmtAge(age) + " old";
        setTickTone(tickAge, stopped ? null : (age > staleAfter ? "neg" : (age > staleAfter * 0.7 ? "warn" : null)));
      } else {
        tickAge.textContent = "No marks yet";
        setTickTone(tickAge, null);
      }
    }
    if (tickNext) {
      if (stopped) {
        tickNext.textContent = "Scans stopped";
        setTickTone(tickNext, null);
      } else if (meta.paused) {
        tickNext.textContent = "Scan paused";
        setTickTone(tickNext, "warn");
      } else if (S.runRequested) {
        tickNext.textContent = "Cycle requested";
        setTickTone(tickNext, "warn");
      } else {
        const next = num(meta.next_cycle_at, 0);
        if (next > 0) {
          const remaining = next - now;
          tickNext.textContent = remaining > 0.5 ? "Next scan in " + Math.max(1, Math.ceil(remaining)) + "s" : "Next scan due";
          setTickTone(tickNext, remaining > num(meta.cycle_interval_sec, 10) * 2.5 ? "warn" : null);
        } else {
          tickNext.textContent = "Next scan pending";
          setTickTone(tickNext, null);
        }
      }
    }
    if (tickDisc) {
      if (stopped) {
        tickDisc.textContent = "Discovery stopped";
        setTickTone(tickDisc, null);
      } else if (meta.paused) {
        tickDisc.textContent = "Discovery paused";
        setTickTone(tickDisc, null);
      } else {
        const nextDisc = num(meta.next_discovery_at, 0);
        if (nextDisc > now) {
          tickDisc.textContent = "Discovery in " + fmtAge(nextDisc - now);
          setTickTone(tickDisc, null);
        } else if (nextDisc > 0) {
          tickDisc.textContent = "Discovery due";
          setTickTone(tickDisc, null);
        } else {
          tickDisc.textContent = "Discovery pending";
          setTickTone(tickDisc, null);
        }
      }
    }

    // Relative bits outside the hero: inspector quote age, position ages, cooldown countdown.
    document.querySelectorAll("[data-age-since]").forEach((node) => {
      const since = num(node.dataset.ageSince, 0);
      const base = node.dataset.ageBase || "";
      const age = Math.max(0, now - since);
      node.textContent = base + fmtAge(age);
    });
    document.querySelectorAll("[data-cooldown-until]").forEach((node) => {
      const until = num(node.dataset.cooldownUntil, 0);
      const left = Math.max(0, Math.ceil(until - now));
      const target = node.querySelector("[data-cooldown-left]");
      if (target) target.textContent = left > 0 ? left + "s" : "ready";
    });

    const footUptime = $("foot-uptime");
    if (footUptime) {
      const base = num(meta.uptime_sec, 0);
      const since = S.lastSnapshotAt ? Math.max(0, (Date.now() - S.lastSnapshotAt) / 1000) : 0;
      footUptime.textContent = "uptime " + fmtAge(base + Math.min(since, 120));
    }

    // Run-cycle requests should never spin forever.
    if (S.runRequested && Date.now() - S.runRequestedAt > 25000) {
      S.runRequested = false;
      renderControls();
      tickNext && tickNext.classList.add("is-warn");
      toast("No new cycle arrived within 25 seconds. The desk may be busy or the feed unreachable.", "neg", "alert");
      if (!S.streamOpen) refreshState(false);
    }

    // Surface a lost stream after a short grace period.
    if (S.snapshot) renderBanners();
  }

  // ──────────────────────────────────────────────────────────────────
  //  Chart helpers — OHLC bucketing, axes, shared formatting
  // ──────────────────────────────────────────────────────────────────
  function bucketLabel(sec) {
    const s = Number(sec);
    if (!(s > 0)) return "";
    if (s < 60) return Math.round(s) + "s";
    if (s < 3600) return (s % 60 === 0 ? String(s / 60) : (s / 60).toFixed(1)) + "m";
    return (s % 3600 === 0 ? String(s / 3600) : (s / 3600).toFixed(1)) + "h";
  }

  function medianStep(times) {
    if (times.length < 2) return 0;
    const diffs = [];
    for (let i = 1; i < times.length; i++) {
      const d = times[i] - times[i - 1];
      if (d > 0) diffs.push(d);
    }
    if (!diffs.length) return 0;
    diffs.sort((a, b) => a - b);
    return diffs[Math.floor(diffs.length / 2)];
  }

  // Bucket timestamped marks into OHLC candles. The bucket width follows the
  // mark cadence so each candle holds at least a couple of marks (a real body)
  // and lands on a readable clock step (20s, 1m, 5m …).
  function buildCandles(marks, opts) {
    const o = opts || {};
    const maxBars = o.maxBars || 44;
    const minMarks = o.minMarks || 2;
    const list = (Array.isArray(marks) ? marks : [])
      .filter((p) => p && Number.isFinite(p.t) && Number.isFinite(p.v) && p.v > 0)
      .slice()
      .sort((a, b) => a.t - b.t);
    if (!list.length) return { candles: [], bucket: 0 };
    const span = Math.max(0, list[list.length - 1].t - list[0].t);
    const cadence = medianStep(list.map((p) => p.t)) || o.cadence || 10;
    const floor = Math.max(o.minBucket || 10, cadence * minMarks);
    let bucket = CANDLE_STEPS[CANDLE_STEPS.length - 1];
    for (const step of CANDLE_STEPS) {
      if (step + 1e-9 < floor) continue;
      if (span <= step * maxBars) { bucket = step; break; }
    }
    const origin = list[0].t;
    const out = [];
    let cur = null;
    for (const p of list) {
      const idx = Math.floor((p.t - origin) / bucket + 1e-9);
      if (!cur || cur.idx !== idx) {
        cur = { idx, t: origin + idx * bucket, o: p.v, h: p.v, l: p.v, c: p.v, n: 1, d: bucket };
        out.push(cur);
      } else {
        if (p.v > cur.h) cur.h = p.v;
        if (p.v < cur.l) cur.l = p.v;
        cur.c = p.v;
        cur.n += 1;
      }
    }
    return { candles: out, bucket };
  }

  function fmtTimeShort(ts, withSeconds) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return "—";
    const d = new Date(n * 1000);
    let text = pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + (withSeconds ? ":" + pad2(d.getSeconds()) : "");
    const now = new Date();
    if (d.getFullYear() !== now.getFullYear() || d.getMonth() !== now.getMonth() || d.getDate() !== now.getDate()) {
      text = pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " + text;
    }
    return text;
  }

  function fmtStamp(ts) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return "—";
    const d = new Date(n * 1000);
    return pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }

  function fmtAxisPrice(value) {
    const p = Number(value);
    if (!Number.isFinite(p)) return "—";
    const a = Math.abs(p);
    if (a === 0) return "0";
    if (a >= 1000) return p.toLocaleString("en-US", { maximumFractionDigits: 0 });
    if (a >= 100) return p.toFixed(1);
    if (a >= 1) return p.toFixed(a >= 10 ? 2 : 3);
    if (a >= 1e-4) return p.toPrecision(3);
    return p.toExponential(2);
  }

  function paddedRange(lo, hi, base, spread, minPad) {
    let vmin = lo;
    let vmax = hi;
    if (base !== undefined && base !== null && Number.isFinite(base)) {
      vmin = Math.min(vmin, base);
      vmax = Math.max(vmax, base);
    }
    if (vmax - vmin < 1e-12) {
      const padV = Math.max(minPad || 0.5, Math.abs(vmax || 1) * (spread || 0.006));
      vmin -= padV;
      vmax += padV;
    } else {
      const padV = Math.max((vmax - vmin) * (spread || 0.16), minPad || 0.04);
      vmin -= padV;
      vmax += padV;
    }
    return { vmin, vmax };
  }

  function drawValueGrid(svg, pad, plotW, vmin, vmax, yOf, fmt, rows) {
    const grid = svgEl("g", { class: "chart-grid" });
    const right = pad.l + plotW;
    const steps = rows || 4;
    for (let i = 0; i <= steps; i++) {
      const v = vmax - (i / steps) * (vmax - vmin);
      const yy = yOf(v);
      grid.appendChild(svgEl("line", { x1: pad.l, x2: right, y1: yy.toFixed(1), y2: yy.toFixed(1), class: "chart-grid-line" }));
      grid.appendChild(svgEl("text", { x: pad.l - 9, y: (yy + 3.5).toFixed(1), "text-anchor": "end", class: "chart-axis-label", text: fmt(v) }));
    }
    svg.appendChild(grid);
  }

  function setTooltipPos(tip, x, y, W, minTop) {
    const tw = tip.offsetWidth || 180;
    const half = Math.min(Math.max(84, tw / 2 + 6), W / 2);
    tip.style.setProperty("left", clamp(x, half, W - half).toFixed(1) + "px");
    tip.style.setProperty("top", Math.max(y, minTop || 58).toFixed(1) + "px");
  }

  function fmtHm(ts) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return "\u2014";
    const d = new Date(n * 1000);
    const hm = pad2(d.getHours()) + ":" + pad2(d.getMinutes());
    const now = new Date();
    if (d.getFullYear() !== now.getFullYear() || d.getMonth() !== now.getMonth() || d.getDate() !== now.getDate()) {
      return pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " + hm;
    }
    return hm;
  }

  function equityCandleModel(raw) {
    const cadence = num(S.snapshot && S.snapshot.meta && S.snapshot.meta.cycle_interval_sec, 10);
    return buildCandles(raw.map((p) => ({ t: Number(p.t), v: Number(p.equity) })), { maxBars: 44, minMarks: 2, minBucket: cadence });
  }

  // ──────────────────────────────────────────────────────────────────
  //  Equity curve (hand-built SVG, line or candles, hover crosshair)
  // ──────────────────────────────────────────────────────────────────
  function syncEquityModeButtons() {
    const mode = S.equityMode === "candles" ? "candles" : "line";
    document.querySelectorAll("[data-equity-mode]").forEach((btn) => {
      const active = btn.dataset.equityMode === mode;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });
    const legend = $("chart-legend");
    if (!legend) return;
    const base = num(S.snapshot && S.snapshot.account && S.snapshot.account.starting_balance, 85);
    if (mode === "candles") {
      clearChildrenAndSet(legend,
        el("span", { class: "legend-candle is-up" }), "Up",
        el("span", { class: "legend-candle is-down" }), "Down",
        el("span", { class: "legend-dash" }), "Start " + usd(base)
      );
    } else {
      clearChildrenAndSet(legend,
        el("span", { class: "legend-key" }), "Equity",
        el("span", { class: "legend-dash" }), "Start " + usd(base)
      );
    }
  }

  function renderChart() {
    const snap = S.snapshot;
    const foot = $("chart-foot");
    syncEquityModeButtons();
    if (!snap) {
      if (foot) foot.textContent = "Awaiting the first scan.";
      drawChart();
      return;
    }
    const raw = (snap.equity_curve || []).filter((p) => p && Number.isFinite(Number(p.t)) && Number.isFinite(Number(p.equity)));
    const base = num(snap.account && snap.account.starting_balance, 85);
    const curve = raw.slice(-RAF_CAP);
    const n = curve.length;
    const now = n ? Number(curve[n - 1].equity) : base;
    const mode = S.equityMode === "candles" ? "candles" : "line";
    if (foot) {
      const left = el("span", { class: "chart-foot-pair" },
        el("span", { text: "Start " + usd(base) }),
        el("span", { text: "Now " + usd(now) })
      );
      const cadence = num(snap.meta && snap.meta.cycle_interval_sec, 10);
      let right;
      if (mode === "candles" && n) {
        const built = equityCandleModel(raw);
        right = el("span", { text: built.candles.length + " " + plural(built.candles.length, "candle") + ", " + bucketLabel(built.bucket) + " each, from " + raw.length + " " + plural(raw.length, "mark") });
      } else {
        right = el("span", { text: (raw.length > RAF_CAP ? "Last " + RAF_CAP + " of " + raw.length + " marks" : n + " " + plural(n, "mark")) + ", " + cadence + "s cadence" });
      }
      clearChildrenAndSet(foot, left, right);
    }
    drawChart();
  }

  function drawChart() {
    const wrap = $("chart-wrap");
    if (!wrap) return;
    clear(wrap);
    S.chartGeom = null;
    const snap = S.snapshot;
    const W = Math.max(240, Math.round(wrap.clientWidth || S.chartSize.w || 520));
    const H = Math.max(200, Math.round(wrap.clientHeight || S.chartSize.h || 232));
    S.chartSize = { w: W, h: H };

    if (!snap) {
      wrap.appendChild(el("div", { class: "chart-empty" }, el("span", { text: S.loadFailed ? "Desk unreachable — retrying." : "Connecting to the desk…" })));
      return;
    }
    const raw = (snap.equity_curve || []).filter((p) => p && Number.isFinite(Number(p.t)) && Number.isFinite(Number(p.equity)));
    const base = num(snap.account && snap.account.starting_balance, 85);
    if (!raw.length) {
      wrap.appendChild(el("div", { class: "chart-empty" }, el("span", { text: "Awaiting the first equity mark…" })));
      return;
    }
    if (S.equityMode === "candles") {
      drawEquityCandles(wrap, raw, base, W, H);
      return;
    }
    const curve = raw.slice(-RAF_CAP).map((p) => ({ t: Number(p.t), v: Number(p.equity) }));
    const pad = { l: 56, r: 18, t: 14, b: 24 };
    const plotW = W - pad.l - pad.r;
    const plotH = H - pad.t - pad.b;
    let t0, t1, pts;
    if (curve.length === 1) {
      // One point: the session opened at this balance and has not moved yet — show a flat line.
      t0 = curve[0].t - 60;
      t1 = curve[0].t;
      pts = [{ t: t0, v: curve[0].v }, { t: t1, v: curve[0].v }];
    } else {
      t0 = curve[0].t;
      const span = Math.max(1, curve[curve.length - 1].t - t0);
      t1 = t0 + Math.max(60, span);
      pts = curve;
    }

    let vmin = Math.min(base, ...pts.map((p) => p.v));
    let vmax = Math.max(base, ...pts.map((p) => p.v));
    if (vmax - vmin < 1e-9) {
      const padV = Math.max(0.5, Math.abs(base) * 0.006);
      vmin -= padV; vmax += padV;
    } else {
      const padV = Math.max((vmax - vmin) * 0.16, 0.04);
      vmin -= padV; vmax += padV;
    }

    const xOf = (t) => pad.l + ((t - t0) / (t1 - t0 || 1)) * plotW;
    const yOf = (v) => pad.t + (1 - (v - vmin) / (vmax - vmin)) * plotH;
    const xs = pts.map((p) => xOf(p.t));
    const ys = pts.map((p) => yOf(p.v));
    const lastV = pts[pts.length - 1].v;
    const below = lastV < base - 1e-9;
    const toneColor = below ? "#ff7d68" : "#c6f24e";
    const bottom = pad.t + plotH;

    const svg = svgEl("svg", {
      class: "chart-svg", viewBox: "0 0 " + W + " " + H, preserveAspectRatio: "none",
      "aria-hidden": "true", focusable: "false",
    });

    // Horizontal grid + value labels.
    const gridG = svgEl("g", { class: "chart-grid" });
    for (let i = 0; i <= 4; i++) {
      const v = vmax - (i / 4) * (vmax - vmin);
      const yy = yOf(v);
      gridG.appendChild(svgEl("line", { x1: pad.l, x2: W - pad.r, y1: yy.toFixed(1), y2: yy.toFixed(1), class: "chart-grid-line" }));
      gridG.appendChild(svgEl("text", { x: pad.l - 9, y: (yy + 3.5).toFixed(1), "text-anchor": "end", class: "chart-axis-label", text: usd(v) }));
    }
    svg.appendChild(gridG);

    // Starting-balance reference line.
    if (base > vmin && base < vmax) {
      const yb = yOf(base);
      svg.appendChild(svgEl("line", { x1: pad.l, x2: W - pad.r, y1: yb.toFixed(1), y2: yb.toFixed(1), class: "chart-base-line" }));
    }

    // Area + line.
    let lineD = "";
    for (let i = 0; i < pts.length; i++) lineD += (i === 0 ? "M" : "L") + xs[i].toFixed(1) + " " + ys[i].toFixed(1) + " ";
    const areaD = lineD + "L" + xs[xs.length - 1].toFixed(1) + " " + bottom.toFixed(1) + " L" + xs[0].toFixed(1) + " " + bottom.toFixed(1) + " Z";
    svg.appendChild(svgEl("path", { d: areaD, class: "chart-area" + (below ? " is-neg" : "") }));
    svg.appendChild(svgEl("path", { d: lineD.trim(), class: "chart-line" + (below ? " is-neg" : "") }));

    // End marker: a small solid dot, no halo.
    const endX = xs[xs.length - 1], endY = ys[ys.length - 1];
    svg.appendChild(svgEl("circle", { cx: endX.toFixed(1), cy: endY.toFixed(1), r: "3", fill: toneColor }));

    // Time axis labels.
    svg.appendChild(svgEl("text", { x: pad.l, y: H - 6, "text-anchor": "start", class: "chart-axis-label", text: fmtClock(curve[0].t) }));
    if (curve.length > 1) {
      svg.appendChild(svgEl("text", { x: W - pad.r, y: H - 6, "text-anchor": "end", class: "chart-axis-label", text: fmtClock(curve[curve.length - 1].t) }));
    }

    // Hover crosshair + focus marker.
    const cross = svgEl("line", { x1: 0, x2: 0, y1: pad.t, y2: bottom, class: "chart-cross", opacity: "0" });
    const focus = svgEl("circle", { cx: 0, cy: 0, r: "4.5", fill: "#070b08", stroke: toneColor, "stroke-width": "2", opacity: "0" });
    svg.appendChild(cross);
    svg.appendChild(focus);
    wrap.appendChild(svg);

    const tip = el("div", { class: "chart-tip" }, el("span", { class: "tip-time" }), el("strong", { class: "tip-val" }), el("span", { class: "tip-delta" }));
    wrap.appendChild(tip);
    S.chartGeom = { W, H, pad, plotW, plotH, pts, xs, ys, base, tip, cross, focus };

    wrap.setAttribute("role", "img");
    wrap.setAttribute("aria-label", "Equity curve from " + usd(base) + " to " + usd(lastV) + " across " + curve.length + " " + plural(curve.length, "mark") + ".");

    const hide = function () {
      cross.setAttribute("opacity", "0");
      focus.setAttribute("opacity", "0");
      tip.classList.remove("is-on");
    };
    const move = function (ev) {
      const g = S.chartGeom;
      if (!g) return;
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const px = (ev.clientX - rect.left) * (g.W / rect.width);
      if (px < g.pad.l - 12 || px > g.W - g.pad.r + 12) { hide(); return; }
      let best = 0, bd = Infinity;
      for (let i = 0; i < g.xs.length; i++) {
        const d = Math.abs(g.xs[i] - px);
        if (d < bd) { bd = d; best = i; }
      }
      const xx = g.xs[best], yy = g.ys[best];
      const pt = g.pts[best];
      cross.setAttribute("x1", xx.toFixed(1));
      cross.setAttribute("x2", xx.toFixed(1));
      cross.setAttribute("opacity", "1");
      focus.setAttribute("cx", xx.toFixed(1));
      focus.setAttribute("cy", yy.toFixed(1));
      focus.setAttribute("opacity", "1");
      const diff = pt.v - g.base;
      const ret = g.base > 0 ? diff / g.base * 100 : 0;
      tip.querySelector(".tip-time").textContent = "Equity at " + fmtClock(pt.t) + " local";
      tip.querySelector(".tip-val").textContent = usd(pt.v);
      tip.querySelector(".tip-delta").textContent = signedUsd(diff, { plusZero: true }) + " (" + pct(ret, 2, { plusZero: true }) + ") since start";
      tip.style.setProperty("left", clamp(xx, 84, g.W - 84).toFixed(1) + "px");
      tip.style.setProperty("top", Math.max(yy, 62).toFixed(1) + "px");
      tip.classList.add("is-on");
    };
    svg.addEventListener("pointermove", move);
    svg.addEventListener("pointerdown", move);
    svg.addEventListener("pointerleave", hide);
  }

  // ──────────────────────────────────────────────────────────────────
  //  Equity candles — the same tape bucketed into OHLC candles
  // ──────────────────────────────────────────────────────────────────
  function drawEquityCandles(wrap, raw, base, W, H) {
    const built = equityCandleModel(raw);
    const candles = built.candles;
    const bucket = built.bucket;
    if (!candles.length) {
      wrap.appendChild(el("div", { class: "chart-empty" }, el("span", { text: "Awaiting the first equity mark\u2026" })));
      return;
    }
    const pad = { l: 56, r: 18, t: 14, b: 24 };
    const plotW = W - pad.l - pad.r;
    const plotH = H - pad.t - pad.b;
    const bottom = pad.t + plotH;

    let lo = Infinity, hi = -Infinity;
    for (const c of candles) { if (c.l < lo) lo = c.l; if (c.h > hi) hi = c.h; }
    const range = paddedRange(lo, hi, base, 0.16, 0.04);
    const vmin = range.vmin, vmax = range.vmax;
    const yOf = (v) => pad.t + (1 - (v - vmin) / (vmax - vmin)) * plotH;

    const t0 = candles[0].t;
    const t1 = candles[candles.length - 1].t + bucket;
    const span = Math.max(bucket, t1 - t0);
    const xOf = (t) => pad.l + ((t - t0) / span) * plotW;
    const slotW = plotW * (bucket / span);
    const bodyW = clamp(slotW * 0.64, 2, 16);

    const svg = svgEl("svg", {
      class: "chart-svg", viewBox: "0 0 " + W + " " + H, preserveAspectRatio: "none",
      "aria-hidden": "true", focusable: "false",
    });
    drawValueGrid(svg, pad, plotW, vmin, vmax, yOf, (v) => usd(v), 4);

    // Starting-balance reference line.
    if (base > vmin && base < vmax) {
      const yb = yOf(base);
      svg.appendChild(svgEl("line", { x1: pad.l, x2: W - pad.r, y1: yb.toFixed(1), y2: yb.toFixed(1), class: "chart-base-line" }));
    }

    const geom = [];
    for (const c of candles) {
      const cx = xOf(c.t + bucket / 2);
      const up = c.c >= c.o;
      const cls = up ? "is-up" : "is-down";
      const color = up ? CHART_UP : CHART_DOWN;
      svg.appendChild(svgEl("line", {
        x1: cx.toFixed(1), x2: cx.toFixed(1), y1: yOf(c.h).toFixed(1), y2: yOf(c.l).toFixed(1),
        class: "candle-wick " + cls,
      }));
      const yTop = yOf(Math.max(c.o, c.c));
      const yBot = yOf(Math.min(c.o, c.c));
      svg.appendChild(svgEl("rect", {
        x: (cx - bodyW / 2).toFixed(1), y: yTop.toFixed(1), width: bodyW.toFixed(1),
        height: Math.max(1.5, yBot - yTop).toFixed(1), rx: Math.min(1.5, bodyW / 4).toFixed(1),
        class: "candle-body " + cls,
      }));
      geom.push({ x: cx, c: c, color: color });
    }

    // Last-close marker: a small solid dot, no halo.
    const lastG = geom[geom.length - 1];
    const lastY = yOf(lastG.c.c);
    svg.appendChild(svgEl("circle", { cx: lastG.x.toFixed(1), cy: lastY.toFixed(1), r: "3", fill: lastG.color }));

    // Time axis labels (candle open of the first, open of the last).
    svg.appendChild(svgEl("text", { x: pad.l, y: H - 6, "text-anchor": "start", class: "chart-axis-label", text: fmtHm(candles[0].t) }));
    if (candles.length > 1) {
      svg.appendChild(svgEl("text", { x: W - pad.r, y: H - 6, "text-anchor": "end", class: "chart-axis-label", text: fmtHm(candles[candles.length - 1].t) }));
    }

    const band = svgEl("rect", { x: 0, y: pad.t, width: (bodyW + 4).toFixed(1), height: plotH, rx: "2", class: "chart-band", opacity: "0" });
    svg.appendChild(band);
    wrap.appendChild(svg);

    const tip = el("div", { class: "chart-tip is-candle" },
      el("span", { class: "tip-time" }), el("strong", { class: "tip-val" }), el("span", { class: "tip-delta" }));
    wrap.appendChild(tip);

    const lastClose = lastG.c.c;
    wrap.setAttribute("role", "img");
    wrap.setAttribute("aria-label", "Equity candlestick chart, " + candles.length + " " + bucketLabel(bucket) + " " + plural(candles.length, "candle") + " from " + usd(candles[0].o) + " to " + usd(lastClose) + ", session start " + usd(base) + ".");
    S.chartGeom = { mode: "candles", W, H, geom, bucket, tip, band, bodyW };

    const hide = function () {
      band.setAttribute("opacity", "0");
      tip.classList.remove("is-on");
    };
    const move = function (ev) {
      const g = S.chartGeom;
      if (!g || g.mode !== "candles" || g.band !== band) return;
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const px = (ev.clientX - rect.left) * (g.W / rect.width);
      if (px < pad.l - 14 || px > g.W - pad.r + 14) { hide(); return; }
      let best = 0, bd = Infinity;
      for (let i = 0; i < g.geom.length; i++) {
        const d = Math.abs(g.geom[i].x - px);
        if (d < bd) { bd = d; best = i; }
      }
      const item = g.geom[best];
      const c = item.c;
      band.setAttribute("x", (item.x - (g.bodyW + 4) / 2).toFixed(1));
      band.setAttribute("opacity", "1");
      const diff = c.c - base;
      const ret = base > 0 ? diff / base * 100 : 0;
      const chg = c.o > 0 ? (c.c - c.o) / c.o * 100 : 0;
      tip.querySelector(".tip-time").textContent = "Candle at " + fmtClock(c.t) + ", " + bucketLabel(c.d) + ", " + c.n + " " + plural(c.n, "mark");
      const val = tip.querySelector(".tip-val");
      val.textContent = usd(c.c) + " (" + pct(chg, 2, { plusZero: true }) + ")";
      val.style.setProperty("color", item.color);
      tip.querySelector(".tip-delta").textContent = "O " + usd(c.o) + ", H " + usd(c.h) + ", L " + usd(c.l) + ", " + signedUsd(diff, { plusZero: true }) + " (" + pct(ret, 2, { plusZero: true }) + ") since start";
      setTooltipPos(tip, item.x, Math.max(yOf(c.h), yOf(c.c)), W, 80);
      tip.classList.add("is-on");
    };
    svg.addEventListener("pointermove", move);
    svg.addEventListener("pointerdown", move);
    svg.addEventListener("pointerleave", hide);
  }

  function setupChartResize() {
    const wrap = $("chart-wrap");
    if (!wrap) return;
    const onResize = function () {
      if (S.rrTimer) clearTimeout(S.rrTimer);
      S.rrTimer = setTimeout(function () {
        S.rrTimer = null;
        if (!wrap.clientWidth) return;
        if (wrap.clientWidth === S.chartSize.w && wrap.clientHeight === S.chartSize.h) return;
        drawChart();
      }, 90);
    };
    if (typeof window.ResizeObserver === "function") {
      const ro = new ResizeObserver(onResize);
      ro.observe(wrap);
    } else {
      window.addEventListener("resize", onResize);
    }
  }

  // ──────────────────────────────────────────────────────────────────
  //  Token avatar (images only from https; falls back to initials)
  // ──────────────────────────────────────────────────────────────────
  function initialOf(symbol) {
    const s = String(symbol || "").trim().replace(/[^A-Za-z0-9]/g, "");
    return s ? s.slice(0, 1).toUpperCase() : "?";
  }

  function avatar(imageUrl, symbol, extraClass) {
    const wrap = el("span", { class: "avatar" + (extraClass ? " " + extraClass : "") });
    wrap.appendChild(el("span", { text: initialOf(symbol), "aria-hidden": "true" }));
    const safe = safeHttps(imageUrl);
    if (safe) {
      const img = el("img", { src: safe, alt: "", loading: "lazy", decoding: "async", referrerpolicy: "no-referrer" });
      img.addEventListener("error", function () { if (img.parentNode) img.parentNode.removeChild(img); }, { once: true });
      wrap.appendChild(img);
    }
    return wrap;
  }

  // ──────────────────────────────────────────────────────────────────
  //  Position slots
  // ──────────────────────────────────────────────────────────────────
  function renderOpenSlot(pos, index) {
    const stale = !!pos.mark_stale;
    const closed = isClosedMarket(pos);
    const stopped = sessionIsStopped();
    const cushion = num(pos.distance_to_stop_pct, 0);
    const stopPct = clamp(num(pos.stop_pct, 25), 0.01, 99);
    const widthPct = clamp(cushion / (1 / (1 - stopPct / 100) - 1) * 100, 0, 100);
    const fillClass = cushion <= 5 ? " is-crit" : (cushion <= 15 ? " is-hot" : "");
    const pnl = num(pos.unrealized_pnl);
    const pnlTone = pnl > 1e-9 ? "is-pos" : (pnl < -1e-9 ? "is-neg" : "is-flat");

    const flags = [el("span", { class: "slot-chain" }, el("span", { class: "dot is-" + pos.chain, "aria-hidden": "true" }), chainLabel(pos.chain))];
    if (closed) flags.push(el("span", { class: "slot-flag", text: "Market closed" }));
    else if (pos.stop_pending) flags.push(el("span", { class: "slot-flag", text: "Stop pending" }));
    else if (stale) flags.push(el("span", { class: "slot-flag", text: "Stale mark" }));

    const stopLabels = el("div", { class: "stop-labels" },
      el("span", {}, "Stop ", el("b", { text: fmtPrice(pos.stop_price) }), ", \u2212" + fmtStopPct(stopPct) + "%"),
      el("span", { class: (cushion <= 0 ? "is-crit" : (cushion <= 5 ? "is-crit" : (cushion <= 15 ? "is-hot" : ""))) },
        cushion > 0 ? [el("b", { text: cushion.toFixed(1) + "%" }), " cushion"] : "at or below stop"
      )
    );

    const closeBtn = el("button", {
      class: "btn-close", type: "button", dataset: { closePosition: pos.id },
      disabled: stale || closed || stopped || S.busy.has("close:" + pos.id),
      title: stopped ? "Session stopped — start a new session before closing positions."
        : (closed ? "FX market is closed — exits resume when the session reopens."
          : (stale ? "Quote is stale — wait for a fresh mark before closing." : "Close this paper position at the observed market mark")),
      "aria-label": "Close " + String(pos.symbol || "token") + " position",
    }, icon("i-x"), "Close");

    return el("article", { class: "slot slot-open" + (stale ? " is-stale" : "") + (closed ? " is-closed" : ""), dataset: { slot: String(index + 1), positionId: pos.id } },
      el("div", { class: "slot-top" },
        el("span", { class: "slot-index", text: "Slot " + (index + 1) }),
        el("span", { class: "slot-flags" }, flags)
      ),
      el("div", { class: "slot-token" },
        avatar(pos.image_url, pos.symbol, "avatar-lg"),
        el("div", { class: "slot-id" },
          el("div", { class: "slot-sym", text: pos.symbol || "?" }),
          el("div", { class: "slot-name", text: pos.name || "" })
        ),
        el("div", { class: "slot-value" },
          el("div", { class: "slot-value-main", text: usd(pos.market_value) }),
          el("div", { class: "slot-value-sub" },
            el("span", { text: fmtQty(pos.quantity) + " " + (pos.symbol || "") }),
            el("span", { text: "Mark " + fmtPrice(pos.mark_price) })
          )
        )
      ),
      el("div", { class: "slot-pnl" },
        el("span", { class: "slot-pnl-main " + pnlTone, text: signedUsd(pos.unrealized_pnl) + " (" + pct(pos.unrealized_pct, 2) + ")" }),
        el("span", { class: "slot-pnl-sub", text: "net if closed " + signedUsd(pos.net_pnl_if_closed) })
      ),
      el("div", { class: "slot-stop" },
        el("div", { class: "stop-track" },
          el("div", { class: "stop-fill" + fillClass, style: { "--p": widthPct.toFixed(1) + "%" } })
        ),
        stopLabels
      ),
      el("div", { class: "slot-foot" },
        el("div", { class: "slot-foot-note" },
          el("span", { dataset: { ageSince: String(pos.opened_at || 0), ageBase: "Open " }, text: "Open " + fmtAge(pos.age_sec) }),
          el("span", {}, "Entry ", el("b", { text: fmtPrice(pos.entry_price) })),
          el("span", {}, "Conviction ", el("b", { text: signed(pos.conviction_at_entry, 0) }))
        ),
        closeBtn
      )
    );
  }

  function renderEmptySlot(index, openCount, snap) {
    const acc = snap ? snap.account : null;
    const meta = snap ? snap.meta : null;
    const paused = !!(meta && meta.paused);
    const stale = !!(snap && snap.tokens.length && feedLooksStale(snap));
    const cash = num(acc && acc.cash, 85);
    const pctCap = num(acc && acc.max_position_pct, 50) / 100;
    let cashAfter = cash;
    for (let k = openCount; k < index; k++) cashAfter *= (1 - pctCap);
    const cap = cashAfter * pctCap;

    let flag = "";
    let title = "Empty";
    let copy = "Up to " + usd(cap) + " available on the next entry.";
    if (paused) { flag = "Paused"; title = "Entry frozen"; copy = "No new position opens while the desk is paused."; }
    else if (!snap) { title = "Waiting for the desk"; copy = ""; }
    else if (stale) { flag = "Feed stale"; title = "Entries frozen"; copy = "No entries on stale marks."; }
    else if (!snap.tokens.length) { title = "Waiting for the first scan"; }

    return el("article", { class: "slot slot-empty", dataset: { slot: String(index + 1) } },
      el("div", { class: "slot-top" },
        el("span", { class: "slot-index", text: "Slot " + (index + 1) }),
        flag ? el("span", { class: "slot-flag", text: flag }) : null
      ),
      el("div", { class: "slot-empty-copy" },
        el("div", { class: "slot-empty-title", text: title }),
        copy ? el("p", { class: "slot-empty-text", text: copy }) : null
      )
    );
  }

  function renderSlots() {
    const host = $("slots");
    if (!host) return;
    const snap = S.snapshot;
    const positions = snap ? snap.positions : [];
    const maxPos = num(snap && snap.account && snap.account.max_positions, 3);
    const collapsed = sessionIsStopped() && positions.length === 0;
    host.classList.toggle("is-collapsed", collapsed);
    const cards = [];
    if (collapsed) {
      cards.push(el("article", { class: "slot slot-empty slot-stopped" },
        el("div", { class: "slot-top" },
          el("span", { class: "slot-index", text: "Slots 1\u2013" + maxPos }),
          el("span", { class: "slot-flag", text: "Stopped" })
        ),
        el("div", { class: "slot-empty-copy" },
          el("div", { class: "slot-empty-title", text: "No open positions" }),
          el("p", { class: "slot-empty-text", text: "Entries stay frozen until a new session starts." })
        )
      ));
    } else {
      for (let i = 0; i < maxPos; i++) {
        cards.push(positions[i] ? renderOpenSlot(positions[i], i) : renderEmptySlot(i, positions.length, snap));
      }
    }
    clearChildrenAndSet(host, cards);
  }

  // ──────────────────────────────────────────────────────────────────
  //  Risk envelope
  // ──────────────────────────────────────────────────────────────────
  function envCell(opts) {
    const kids = [];
    kids.push(el("div", { class: "env-label", text: opts.label }));
    kids.push(el("div", { class: "env-value" }, opts.value, opts.small ? el("small", { text: opts.small }) : null));
    if (opts.barPct !== undefined && opts.barPct !== null) {
      kids.push(el("div", { class: "env-bar" + (opts.barClass ? " " + opts.barClass : "") },
        el("span", { style: { width: clamp(num(opts.barPct), 0, 100).toFixed(1) + "%" } })));
    }
    kids.push(el("p", { class: "env-sub", text: opts.sub }));
    return el("div", { class: "env-cell" }, kids);
  }

  function renderEnvelope() {
    const host = $("envelope");
    if (!host) return;
    const snap = S.snapshot;
    const defaultStopPct = num(snap && snap.config && snap.config.stop_loss_pct, 25);
    if (!snap || !snap.account) {
      clearChildrenAndSet(host,
        envCell({ label: "Position slots", value: "—", sub: "Waiting for the desk." }),
        envCell({ label: "Next debit cap", value: "—", sub: "Half of available cash." }),
        envCell({ label: "Stop-loss", value: "\u2212" + fmtStopPct(defaultStopPct) + "%", small: "from entry", sub: "One stop per position." }),
        envCell({ label: "Exposure", value: "—", sub: "Marked value divided by equity." })
      );
      return;
    }
    const acc = snap.account;
    const activeStopPct = fmtStopPct(acc.stop_loss_pct, defaultStopPct);
    const open = num(acc.open_positions, snap.positions.length);
    const maxPos = num(acc.max_positions, 3);
    const cash = num(acc.cash);
    const nextCap = num(acc.next_allocation_cap, cash * num(acc.max_position_pct, 50) / 100);
    const feeRate = num(acc.fee_rate, 0.0025);
    const fee = nextCap * feeRate / (1 + feeRate);
    const notional = nextCap - fee;
    const stopped = sessionIsStopped();

    const freeSlots = Math.max(0, maxPos - open);
    const slotsSub = stopped
      ? "No open positions."
      : (open === 0
        ? "Next entry takes slot 1."
        : (open < maxPos
          ? open + " in use, next entry takes slot " + (open + 1) + "."
          : "Book full, no new entry until a position closes."));

    let stopSub;
    if (stopped) {
      stopSub = "Chosen again when a new session starts.";
    } else if (!open) {
      stopSub = "No stops armed yet. New entries use \u2212" + activeStopPct + "%.";
    } else if (snap.positions.some((p) => p.stop_pending)) {
      stopSub = "A stop is at its trigger, exit pending a fresh mark.";
    } else {
      const cushions = snap.positions.map((p) => num(p.distance_to_stop_pct, 0));
      const nearest = Math.min.apply(null, cushions);
      stopSub = nearest <= 0
        ? "A mark is at its stop, exit at the next observed mark."
        : "Closest mark is " + nearest.toFixed(1) + "% above its stop.";
    }

    const exposure = num(acc.exposure_pct, 0);
    const expClass = exposure > 85 ? " is-hot" : (exposure > 65 ? " is-warn" : "");

    clearChildrenAndSet(host,
      envCell({
        label: "Position slots", value: freeSlots + " / " + maxPos, small: freeSlots === 1 ? "slot free" : "slots free",
        sub: slotsSub,
      }),
      stopped
        ? envCell({ label: "Next debit cap", value: "\u2014", sub: "No new entries while the session is stopped." })
        : envCell({
          label: "Next debit cap",
          value: usd(nextCap), small: "max debit",
          barPct: cash > 0 ? nextCap / cash * 100 : 0,
          sub: "\u2248 " + usd(notional) + " notional + " + usd(fee) + " fee on " + usd(cash) + " cash.",
        }),
      envCell({
        label: "Stop-loss", value: "\u2212" + activeStopPct + "%", small: "from entry",
        sub: stopSub,
      }),
      envCell({
        label: "Exposure",
        value: exposure.toFixed(1) + "%", small: "at mark",
        barPct: exposure, barClass: expClass,
        sub: usd(acc.deployed) + " deployed, " + usd(cash) + " cash.",
      })
    );
  }

  // ──────────────────────────────────────────────────────────────────
  //  Buy & sell history (closed paper round-trips, newest first)
  // ──────────────────────────────────────────────────────────────────
  function historyCell(label, valueNode, small, sub) {
    return el("div", { class: "hs-cell" },
      el("div", { class: "hs-label", text: label }),
      el("div", { class: "hs-value" }, valueNode, small ? el("small", { text: small }) : null),
      el("div", { class: "hs-sub", text: sub })
    );
  }

  function tradeExitLabel(code) {
    const labels = { stop_loss: "Hard stop-loss", thesis_exit: "Thesis exit", manual: "Manual close", session_stop: "Session stop" };
    if (labels[code]) return labels[code];
    const words = String(code || "exit").replace(/_/g, " ").trim();
    return words ? words.charAt(0).toUpperCase() + words.slice(1) : "Exit";
  }

  function tradeRow(t) {
    const sym = t.symbol || "?";
    const prettyName = t.name && t.name !== sym ? t.name : "";
    const cls = assetClassOf(t);
    const chain = t.chain || (cls === "crypto" ? "crypto" : (cls === "forex" ? "forex" : "solana"));
    const venue = t.venue_name || t.venue || chainLabel(chain);
    const liveToken = tokenById(t.token_id);
    const pairUrl = safeHttps(t.pair_url);

    const pnl = num(t.realized_pnl, 0);
    const pnlPct = num(t.realized_pct, 0);
    const priceRet = Number(t.price_return_pct);
    const pnlTone = pnl > 1e-9 ? "t-pos" : (pnl < -1e-9 ? "t-neg" : "t-muted");
    const entryFee = num(t.entry_fee, 0);
    const exitFee = num(t.exit_fee, 0);
    const entryNotional = num(t.entry_notional, 0);
    const entrySpend = num(t.entry_spend, entryNotional + entryFee);
    const exitGross = num(t.exit_gross, 0);
    const exitNet = num(t.exit_net, 0);
    const qty = num(t.quantity, 0);
    const opened = num(t.opened_at, 0);
    const closedAt = num(t.closed_at, 0);
    const duration = t.duration_sec === null || t.duration_sec === undefined ? Math.max(0, closedAt - opened) : num(t.duration_sec, 0);
    const reasonCode = String(t.reason_code || "");
    const reasonText = String(t.reason || "");
    const exitTone = reasonCode === "stop_loss" ? "t-neg" : (reasonCode === "thesis_exit" ? "t-warn" : "t-muted");
    const closer = t.trigger_agent ? String(t.trigger_agent) : "";

    const actions = el("div", { class: "trade-actions" },
      liveToken ? el("button", {
        class: "trade-action", type: "button", dataset: { historyToken: liveToken.id },
        title: "Inspect " + sym + " in the market radar", "aria-label": "Inspect " + sym + " in the market radar",
      }, "Inspect") : null,
      pairUrl ? el("a", {
        class: "trade-action", href: pairUrl, target: "_blank", rel: "noopener noreferrer",
        title: cls === "crypto" ? "Open " + sym + " on " + venue + " (new tab)" : (cls === "forex" ? "Open " + sym + " chart on Yahoo Finance (new tab)" : "Open this pool on DexScreener (new tab)"),
        "aria-label": cls === "crypto" ? "Open " + sym + " market page in a new tab" : (cls === "forex" ? "Open " + sym + " chart in a new tab" : "Open " + sym + " pool page in a new tab"),
      }, icon("i-external"), cls === "crypto" ? "Market" : (cls === "forex" ? "Chart" : "Pool")) : null
    );

    const priceBit = Number.isFinite(priceRet) ? "Price " + pct(priceRet, 2, { plusZero: true }) + ", closed " : "Closed ";

    return el("article", { class: "trade", dataset: { tradeId: t.id || "", tokenId: t.token_id || "" } },
      el("div", { class: "trade-top" },
        el("div", { class: "trade-market" },
          avatar(t.image_url, sym, "avatar-trade"),
          el("div", { class: "trade-id" },
            el("div", { class: "trade-sym-line" },
              el("span", { class: "trade-sym", text: sym }),
              el("span", { class: "trade-chain" }, el("span", { class: "dot is-" + chain, "aria-hidden": "true" }), chainLabel(chain)),
              el("span", { class: "trade-venue", text: venue })
            ),
            el("div", { class: "trade-name", text: prettyName || sym })
          )
        ),
        el("div", { class: "trade-pnl" },
          el("span", { class: "trade-pnl-label", text: "Net P&L" }),
          el("span", { class: "trade-pnl-main " + pnlTone, text: signedUsd(pnl, { plusZero: true }) + " (" + pct(pnlPct, 2, { plusZero: true }) + ")" }),
          el("span", { class: "trade-pnl-sub", text: priceBit + fmtStamp(closedAt) + " local" })
        ),
        actions
      ),
      el("div", { class: "trade-grid" },
        el("div", { class: "trade-cell" },
          el("span", { class: "trade-label", text: "Buy" }),
          el("span", { class: "trade-price", text: fmtPrice(t.entry_price) }),
          el("span", { class: "trade-meta", text: fmtClock(opened, true) + ", qty " + fmtQty(qty) + " " + sym }),
          el("span", { class: "trade-meta", text: "Spent " + usd(entrySpend) + ": " + usd(entryNotional) + " + " + usd(entryFee) + " fee" })
        ),
        el("div", { class: "trade-cell" },
          el("span", { class: "trade-label", text: "Sell" }),
          el("span", { class: "trade-price", text: fmtPrice(t.exit_price) }),
          el("span", { class: "trade-meta", text: fmtClock(closedAt, true) + ", gross " + usd(exitGross) }),
          el("span", { class: "trade-meta", text: "Net " + usd(exitNet) + " after " + usd(exitFee) + " fee" })
        ),
        el("div", { class: "trade-cell" },
          el("span", { class: "trade-label", text: "Fees" }),
          el("span", { class: "trade-price", text: usd(entryFee + exitFee) }),
          el("span", { class: "trade-meta", text: "Entry " + usd(entryFee) + " + exit " + usd(exitFee) }),
          el("span", { class: "trade-meta", text: "0.25% per side" })
        ),
        el("div", { class: "trade-cell trade-exit" },
          el("span", { class: "trade-label", text: "Exit" }),
          el("span", { class: "trade-exit-line" },
            el("span", { class: "trade-exit-reason " + exitTone, text: tradeExitLabel(reasonCode) }),
            el("span", { class: "trade-meta", text: "Held " + fmtAge(duration) + (closer ? ", by " + closer : "") })
          ),
          reasonText ? el("span", { class: "trade-reason", text: reasonText, title: reasonText }) : el("span", { class: "trade-meta", text: "No exit note recorded." })
        )
      )
    );
  }

  function renderHistory() {
    const summaryHost = $("history-summary");
    const bodyHost = $("history-body");
    if (!summaryHost || !bodyHost) return;
    const snap = S.snapshot;
    const acc = (snap && snap.account) || {};
    const trades = (snap && Array.isArray(snap.trade_history) ? snap.trade_history.slice() : [])
      .filter((t) => t && typeof t === "object")
      .sort((a, b) => num(b.closed_at, 0) - num(a.closed_at, 0));

    const closed = Math.round(num(acc.closed_trades, trades.length));
    const wins = Math.round(num(acc.wins, 0));
    const losses = Math.round(num(acc.losses, 0));
    const scratches = Math.round(num(acc.scratches, 0));
    const rawWinRate = acc.win_rate === null || acc.win_rate === undefined ? NaN : Number(acc.win_rate);
    const winRate = Number.isFinite(rawWinRate) ? rawWinRate : null;
    const realized = num(acc.realized_pnl, 0);
    const starting = num(acc.starting_balance, 85);
    const rawRealizedPct = acc.realized_pct === null || acc.realized_pct === undefined ? NaN : Number(acc.realized_pct);
    const realizedPct = Number.isFinite(rawRealizedPct) ? rawRealizedPct : (starting > 0 ? realized / starting * 100 : 0);
    const fees = num(acc.fees_paid, 0);
    const pnlTone = realized > 1e-9 ? "t-pos" : (realized < -1e-9 ? "t-neg" : "t-muted");

    if (closed === 0 && !trades.length) {
      summaryHost.hidden = true;
      clearChildrenAndSet(summaryHost);
      clearChildrenAndSet(bodyHost, emptyBlock("No closed trades yet", "Closed trades appear here once a position exits."));
      return;
    }
    summaryHost.hidden = false;
    clearChildrenAndSet(summaryHost,
      historyCell("Closed trades", String(closed), closed === 1 ? "round-trip" : "round-trips",
        wins + " " + (wins === 1 ? "win" : "wins") + ", " + losses + " " + (losses === 1 ? "loss" : "losses") + ", " + scratches + " " + (scratches === 1 ? "scratch" : "scratches")),
      historyCell("Win rate", winRate === null ? "\u2014" : winRate.toFixed(1) + "%", winRate === null ? "No closed trades yet" : wins + " of " + closed,
        winRate === null ? "Needs a closed trade." : "Scratches count as neither."),
      historyCell("Realized P&L", el("span", { class: pnlTone, text: signedUsd(realized, { plusZero: true }) }), pct(realizedPct, 2, { plusZero: true }) + " of start",
        "Closed trades only, after both fees."),
      historyCell("Fees paid", usd(fees), "paper cash", "0.25% per side, deducted from cash.")
    );

    if (!trades.length) {
      clearChildrenAndSet(bodyHost, emptyBlock("No closed trades in view", "Closed trades were logged this session, but only the latest stay in view."));
      return;
    }

    const kept = closed > trades.length ? " (" + trades.length + " of " + closed + " kept)" : "";
    const foot = el("div", { class: "history-foot" },
      el("span", { text: "Newest first, local time" }),
      el("span", { text: trades.length + " " + plural(trades.length, "trade") + " shown" + kept })
    );
    clearChildrenAndSet(bodyHost, el("div", { class: "trade-list" }, trades.map(tradeRow)), foot);
  }

  // ──────────────────────────────────────────────────────────────────
  //  Session history (current session + recorded stops)
  // ──────────────────────────────────────────────────────────────────
  function sessionStat(label, value, tone, sub) {
    return el("div", { class: "session-stat" },
      el("dt", { text: label }),
      el("dd", {},
        el("span", { class: "ss-main" + (tone ? " " + tone : ""), text: value }),
        sub ? el("span", { class: "ss-sub", text: sub }) : null
      )
    );
  }

  function sessionTradesBlock(id, rec, open) {
    const st = S.sessionDetail;
    const loadingText = el("div", { class: "session-trades-note", text: "Loading session trades…" });
    if (!open) return el("div", { class: "session-trades", id: "sess-trades-" + id, hidden: true });
    if (st.loading && !st.loaded) return el("div", { class: "session-trades", id: "sess-trades-" + id }, loadingText);
    if (st.error && !st.loaded) {
      return el("div", { class: "session-trades", id: "sess-trades-" + id },
        el("div", { class: "session-trades-note" },
          "Could not load session trades: " + st.error + " ",
          el("button", { class: "trade-action", type: "button", dataset: { sessionRetry: id }, text: "Try again" })
        )
      );
    }
    const full = st.loaded ? st.records.find((r) => r && String(r.id) === id) : null;
    if (!full) {
      if (st.loading) return el("div", { class: "session-trades", id: "sess-trades-" + id }, loadingText);
      return el("div", { class: "session-trades", id: "sess-trades-" + id },
        el("div", { class: "session-trades-note" },
          "Trade details are not loaded yet. ",
          el("button", { class: "trade-action", type: "button", dataset: { sessionRetry: id }, text: "Load trades" })
        )
      );
    }
    const trades = (Array.isArray(full.trades) ? full.trades.slice() : [])
      .filter((t) => t && typeof t === "object")
      .sort((a, b) => num(b.closed_at, 0) - num(a.closed_at, 0));
    if (!trades.length) {
      return el("div", { class: "session-trades", id: "sess-trades-" + id },
        el("div", { class: "session-trades-note", text: "No trade details were stored for this session." })
      );
    }
    const closed = Math.round(num(rec.closed_trades, trades.length));
    const kids = [el("div", { class: "trade-list" }, trades.map(tradeRow))];
    if (closed > trades.length) {
      kids.push(el("div", { class: "session-trades-note", text: "Showing the latest " + trades.length + " of " + closed + " closed trades kept for this session." }));
    }
    return el("div", { class: "session-trades", id: "sess-trades-" + id }, kids);
  }

  function sessionCard(rec, isCurrent) {
    const id = String(rec.id || "");
    const stopped = rec.status === "stopped";
    const startedAt = num(rec.started_at, 0);
    const stoppedAt = rec.stopped_at === null || rec.stopped_at === undefined ? 0 : num(rec.stopped_at, 0);
    const starting = num(rec.starting_balance, 85);
    const equity = num(rec.equity, starting);
    const pnl = num(rec.total_pnl, equity - starting);
    const ret = num(rec.total_return_pct, 0);
    const fees = num(rec.fees_paid, 0);
    const closed = Math.round(num(rec.closed_trades, 0));
    const wins = Math.round(num(rec.wins, 0));
    const losses = Math.round(num(rec.losses, 0));
    const scratches = Math.round(num(rec.scratches, 0));
    const cycles = Math.round(num(rec.cycles, 0));
    const events = Math.round(num(rec.events_total, 0));
    const open = Math.round(num(rec.open_positions, 0));
    const settled = Math.round(num(rec.settled_count, 0));
    const cfgStop = num(S.snapshot && S.snapshot.config && S.snapshot.config.stop_loss_pct, 25);
    const stopPct = fmtStopPct(rec.stop_loss_pct, cfgStop);
    const pnlTone = pnl > 1e-9 ? "t-pos" : (pnl < -1e-9 ? "t-neg" : "t-muted");
    const dates = "Started " + fmtStamp(startedAt) + (stopped
      ? (stoppedAt > 0 ? ", stopped " + fmtStamp(stoppedAt) : ", stopped")
      : ", in progress");

    const canShowTrades = stopped && closed > 0;
    const openTrades = canShowTrades && S.sessionOpen.has(id);

    const actions = el("div", { class: "session-actions" });
    if (canShowTrades) {
      actions.appendChild(el("button", {
        class: "trade-action", type: "button", dataset: { sessionTrades: id },
        "aria-expanded": openTrades ? "true" : "false",
        "aria-controls": "sess-trades-" + id,
        text: openTrades ? "Hide trades" : "Show trades (" + closed + ")",
      }));
    }
    actions.appendChild(el("button", {
      class: "trade-action", type: "button", dataset: { sessionLedger: id },
      title: "Open the full ledger filtered to " + sessionLabel(rec.index),
      text: "View ledger",
    }));

    let noteText = "";
    if (stopped) {
      if (settled > 0) noteText = "Settled " + settled + " open " + plural(settled, "position") + " at the last observed " + plural(settled, "mark") + " with the standard exit fee.";
      else if (closed === 0) noteText = "Closed with no open positions or closed trades.";
    } else if (isCurrent && sessionIsPaused()) {
      noteText = "Desk paused. The session stays active until it is stopped.";
    }

    const kids = [
      el("header", { class: "session-head" },
        el("div", { class: "session-head-main" },
          el("h3", { class: "session-title", text: sessionLabel(rec.index) }),
          el("span", { class: "session-state " + (stopped ? "is-stopped" : "is-active"), text: stopped ? "Stopped" : "Active" }),
          el("span", { class: "session-stop", title: "Hard stop-loss for entries in this session", text: "\u2212" + stopPct + "% stop" })
        ),
        el("span", { class: "session-dates", text: dates })
      ),
      el("dl", { class: "session-stats" },
        sessionStat(stopped ? "Final equity" : "Equity", usd(equity), null, "from " + usd(starting)),
        sessionStat("Total P&L", signedUsd(pnl, { plusZero: true }), pnlTone, pct(ret, 2, { plusZero: true }) + " return"),
        sessionStat("Closed trades", String(closed), null, closed > 0 ? wins + "W, " + losses + "L, " + scratches + "S" : "none yet"),
        sessionStat("Fees paid", usd(fees), null, "0.25% per side"),
        sessionStat("Cycles", String(cycles), null, events + " " + plural(events, "event")),
        stopped
          ? sessionStat("Settled at stop", String(settled), null, settled > 0 ? "at last marks" : "none open")
          : sessionStat("Open positions", String(open), null, open > 0 ? "marked live" : "book flat")
      ),
      el("footer", { class: "session-foot" },
        noteText ? el("p", { class: "session-note", text: noteText }) : null,
        actions
      ),
    ];
    if (canShowTrades) kids.push(sessionTradesBlock(id, rec, openTrades));

    return el("article", {
      class: "session-card" + (stopped ? " is-stopped" : " is-active") + (isCurrent ? " is-current" : ""),
      dataset: { sessionId: id },
    }, kids);
  }

  async function ensureSessionDetails(force) {
    const st = S.sessionDetail;
    if (st.loading) return;
    if (st.loaded && !force) { renderSessions(); return; }
    const seq = st.requestSeq + 1;
    S.sessionDetail = { loading: true, loaded: st.loaded, error: null, records: st.records, requestSeq: seq };
    renderSessions();
    try {
      const data = await apiGet("/api/sessions", 10000);
      if (S.sessionDetail.requestSeq !== seq) return;
      tidyDeep(data);
      S.sessionDetail = {
        loading: false, loaded: true, error: null,
        records: Array.isArray(data.sessions) ? data.sessions : [],
        requestSeq: seq,
      };
    } catch (err) {
      if (S.sessionDetail.requestSeq !== seq) return;
      S.sessionDetail = { loading: false, loaded: false, error: (err && err.message) || "Request failed", records: [], requestSeq: seq };
    }
    renderSessions();
  }

  function toggleSessionTrades(id) {
    if (S.sessionOpen.has(id)) {
      S.sessionOpen.delete(id);
      renderSessions();
      return;
    }
    S.sessionOpen.add(id);
    const st = S.sessionDetail;
    const have = st.loaded && st.records.some((r) => r && String(r.id) === id);
    if (!have && !st.loading) {
      ensureSessionDetails(st.loaded);
      return;
    }
    renderSessions();
  }

  function renderSessions() {
    const host = $("sessions-body");
    if (!host) return;
    const snap = S.snapshot;
    if (!snap) {
      clearChildrenAndSet(host, emptyBlock(
        S.loadFailed ? "Session history unavailable" : "Connecting…",
        S.loadFailed ? "The session history appears when the local desk answers." : "Waiting for the first snapshot."
      ));
      return;
    }
    const active = document.activeElement;
    let focusKey = null;
    if (active && host.contains(active) && active.dataset) {
      if (active.dataset.sessionTrades) focusKey = { key: "sessionTrades", id: active.dataset.sessionTrades };
      else if (active.dataset.sessionLedger) focusKey = { key: "sessionLedger", id: active.dataset.sessionLedger };
      else if (active.dataset.sessionRetry) focusKey = { key: "sessionRetry", id: active.dataset.sessionRetry };
    }

    const cards = [];
    const seen = new Set();
    const cur = snap.session && typeof snap.session === "object" ? snap.session : null;
    if (cur && cur.id) {
      cards.push(sessionCard(cur, true));
      seen.add(String(cur.id));
    }
    const recorded = (Array.isArray(snap.sessions) ? snap.sessions.slice() : [])
      .filter((r) => r && typeof r === "object")
      .sort((a, b) => num(b.index, 0) - num(a.index, 0));
    for (const rec of recorded) {
      const id = String(rec.id || "");
      if (id && seen.has(id)) continue;
      cards.push(sessionCard(rec, false));
    }
    if (!cards.length) {
      clearChildrenAndSet(host, emptyBlock("No sessions recorded yet", "Stopping a session records its final balance, P&L, fees and trades here."));
      return;
    }
    clearChildrenAndSet(host, cards);
    if (focusKey) {
      for (const btn of host.querySelectorAll("button")) {
        if (btn.dataset && btn.dataset[focusKey.key] === focusKey.id) { btn.focus({ preventScroll: true }); break; }
      }
    }
  }

  // ──────────────────────────────────────────────────────────────────
  //  Market radar
  // ──────────────────────────────────────────────────────────────────
  function emptyBlock(title, text) {
    return el("div", { class: "empty" },
      el("div", { class: "empty-title", text: title }),
      text ? el("p", { class: "empty-text", text: text }) : null
    );
  }

  function changeTone(v) {
    const n = num(v, 0);
    return n > 1e-9 ? "t-pos" : (n < -1e-9 ? "t-neg" : "t-muted");
  }

  function syncChainButtons() {
    const snap = S.snapshot;
    const tokens = (snap && snap.tokens) || [];
    const counts = { all: tokens.length };
    Object.keys(CHAIN_LABEL).forEach((key) => { counts[key] = 0; });
    tokens.forEach((t) => { if (t && t.chain) counts[t.chain] = (counts[t.chain] || 0) + 1; });
    document.querySelectorAll("[data-chain]").forEach((btn) => {
      const key = btn.dataset.chain;
      const active = key === S.chainFilter;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      const label = key === "all" ? "All" : chainLabel(key);
      clear(btn);
      btn.appendChild(document.createTextNode(label));
      btn.appendChild(el("span", { class: "seg-n", text: String(snap ? counts[key] : 0) }));
    });
  }

  function radarTd(className, label, ...children) {
    return el("td", { class: className, dataset: { label: label } }, children);
  }

  function radarRow(token, selected) {
    const decision = token.decision || {};
    const action = decisionAction(token);
    const held = !!token.held;
    const stale = !!token.stale;
    const cls = assetClassOf(token);
    const closed = isClosedMarket(token);
    const rng24 = Number(token.range_24h_pct);
    const ch = token.changes || {};
    const vol = token.volume_usd || {};
    const conviction = Number.isFinite(Number(token.conviction)) ? Number(token.conviction) : null;
    const momentum = Number.isFinite(Number(token.momentum)) ? Number(token.momentum) : null;
    const flowScore = Number.isFinite(Number(token.flow_score)) ? Number(token.flow_score) : null;

    const symLine = el("span", { class: "token-sym-line" },
      el("span", { class: "token-sym", text: token.symbol || "?" }),
      held ? el("span", { class: "held-mark", text: "Held" }) : null
    );
    const nameLine = el("span", { class: "token-name" },
      el("span", { text: token.name || token.symbol || "" }),
      el("span", { class: "token-chain" }, el("span", { class: "dot is-" + token.chain, "aria-hidden": "true" }), chainLabel(token.chain))
    );
    const tokenBtn = el("button", {
      class: "token-btn", type: "button", dataset: { tokenId: token.id },
      "aria-pressed": selected ? "true" : "false",
      "aria-label": "Review " + (token.symbol || "token") + ", " + (decision.label || "awaiting review") + ", conviction " + (conviction === null ? "not scored" : signed(conviction, 1)),
    },
      avatar(token.image_url, token.symbol, "avatar-sm"),
      el("span", { class: "token-text" }, symLine, nameLine)
    );

    let callSub = null;
    if (closed) callSub = el("span", { class: "subnote", text: "Market closed" });
    else if (stale) callSub = el("span", { class: "subnote is-warn", text: "Quote " + fmtAge(token.quote_age_sec) + " old" });
    else if (num(token.cooldown_remaining_sec, 0) > 0) callSub = el("span", { class: "subnote is-warn", text: "Cooldown " + Math.ceil(num(token.cooldown_remaining_sec, 0)) + "s" });

    const convTone = conviction === null ? "t-muted" : (conviction >= 30 ? "t-pos" : (conviction <= -18 ? "t-neg" : "t-neutral"));
    const convBarClass = conviction === null ? "is-pos" : (conviction >= 30 ? "is-hot" : (conviction <= -18 ? "is-cold" : (conviction >= 0 ? "is-pos" : "is-neg")));
    let convFill = null;
    if (conviction !== null) {
      const v = clamp(conviction, -100, 100);
      convFill = v >= 0
        ? { left: "50%", width: (v / 2).toFixed(1) + "%" }
        : { left: (50 + v / 2).toFixed(1) + "%", width: (Math.abs(v) / 2).toFixed(1) + "%" };
    }

    const flowTone = flowScore === null ? "t-muted" : (flowScore >= 8 ? "t-pos" : (flowScore <= -8 ? "t-neg" : "t-neutral"));
    const liq = num(token.liquidity_usd, 0);
    const fdv = Number(token.fdv_usd);

    // DEX rows show pool depth and FDV; crypto majors show 24h spot volume and
    // range; FX majors show the 24h range and how many 5m bars backed it.
    let depthCell;
    if (cls === "crypto") {
      depthCell = radarTd("c-liq", "24h volume",
        el("span", { class: "cell-num", text: compactUsd(num(vol.h24, 0)) }),
        el("span", { class: "cell-sub", text: Number.isFinite(rng24) && token.range_24h_pct !== null && token.range_24h_pct !== undefined ? rng24.toFixed(2) + "% range" : "range \u2014" })
      );
    } else if (cls === "forex") {
      depthCell = radarTd("c-liq", "24h range",
        el("span", { class: "cell-num", text: Number.isFinite(rng24) && token.range_24h_pct !== null && token.range_24h_pct !== undefined ? rng24.toFixed(2) + "%" : "\u2014" }),
        el("span", { class: "cell-sub", text: token.bars_24h !== null && token.bars_24h !== undefined ? token.bars_24h + " 5m bars" : "bars \u2014" })
      );
    } else {
      depthCell = radarTd("c-liq", "Liquidity",
        el("span", { class: "cell-num", text: compactUsd(liq) }),
        el("span", { class: "cell-sub", text: Number.isFinite(fdv) && fdv > 0 ? "FDV " + compactUsd(fdv) : "FDV \u2014" })
      );
    }

    const tr = el("tr", { class: (selected ? "is-selected " : "") + (stale ? "is-stale " : "") + (closed ? "is-closed" : ""), dataset: { tokenId: token.id } },
      radarTd("c-token", "Market", tokenBtn),
      radarTd("c-price", "Price",
        el("span", { class: "cell-num" + (stale ? " t-muted" : ""), text: fmtPrice(token.price) }),
        el("span", { class: "cell-sub", text: token.quote_symbol || "USD" })
      ),
      radarTd("c-chg24", "24h",
        el("span", { class: "cell-num " + changeTone(ch.h24), text: pct(num(ch.h24, NaN), 1) }),
        el("span", { class: "cell-sub", text: "6h " + pct(num(ch.h6, NaN), 1) })
      ),
      radarTd("c-chg1", "1h",
        el("span", { class: "cell-num " + changeTone(ch.h1), text: pct(num(ch.h1, NaN), 1) }),
        el("span", { class: "cell-sub", text: "5m " + pct(num(ch.m5, NaN), 1) })
      ),
      depthCell,
      radarTd("c-flow", "Flow",
        el("span", { class: "cell-num " + flowTone, text: flowScore === null ? "\u2014" : signed(flowScore, 0) }),
        el("span", { class: "cell-sub", text: "Momentum " + (momentum === null ? "\u2014" : signed(momentum, 0)) })
      ),
      radarTd("c-conv", "Conviction",
        el("div", { class: "conv-cell" },
          el("span", { class: "cell-num " + convTone, text: conviction === null ? "\u2014" : signed(conviction, 1) }),
          el("span", { class: "conv-bar" }, el("span", { class: convBarClass, style: convFill || { left: "50%", width: "0%" } }))
        )
      ),
      radarTd("c-call", "Call",
        el("div", { class: "call-stack" },
          el("span", { class: "call " + (CALL_CLASS[action] || "call-watch"), text: sentenceCase(decision.label || action) }),
          callSub
        )
      )
    );
    return tr;
  }

  function renderRadar() {
    const snap = S.snapshot;
    syncChainButtons();
    const metaNode = $("radar-meta");
    const body = $("radar-body");
    if (!body) return;

    if (!snap) {
      if (metaNode) metaNode.textContent = S.loadFailed ? "Desk unreachable" : "Loading\u2026";
      clearChildrenAndSet(body, emptyBlock(S.loadFailed ? "Cannot reach the desk" : "Connecting to the desk", S.loadFailed ? "The watchlist appears when the local server answers. Retrying automatically." : "Loading the watchlist from the local desk."));
      return;
    }

    const all = snap.tokens || [];
    const rows = radarRows(S.chainFilter);
    const staleCount = all.filter((t) => t.stale).length;
    const closedCount = all.filter((t) => isClosedMarket(t)).length;

    if (metaNode) {
      if (!all.length) {
        metaNode.textContent = "No markets admitted yet";
      } else {
        const feedStamp = (t) => num(t.quote_received_at != null ? t.quote_received_at : t.updated_at, 0);
        const updated = all.map(feedStamp).reduce((a, b) => Math.max(a, b), 0);
        const age = updated > 0 ? Math.max(0, serverNow() - updated) : null;
        const shownPart = S.chainFilter === "all" ? all.length + " markets" : rows.length + " of " + all.length + " markets";
        const parts = [shownPart];
        if (staleCount > 0) parts.push(staleCount + " stale");
        if (closedCount > 0) parts.push(closedCount + (closedCount === 1 ? " market closed" : " markets closed"));
        parts.push(age === null ? "no marks yet" : "marks " + fmtAge(age) + " old");
        metaNode.textContent = parts.join(", ");
      }
    }

    if (!all.length) {
      let text = "The Scout is querying GeckoTerminal, Binance and Yahoo Finance for Solana and BSC pools, crypto majors and FX majors.";
      if (snap.meta && snap.meta.paused) text = "The desk is paused before its first scan. Resume to let the Scout look for markets.";
      else if (snap.meta && snap.meta.last_error) text = "The Scout could not reach a live data source yet (" + snap.meta.last_error + "). It retries automatically; no trades are simulated without live marks.";
      clearChildrenAndSet(body, emptyBlock(snap.meta && snap.meta.paused ? "Desk paused before the first scan" : "Waiting for the market scan", text));
      return;
    }

    if (!rows.length) {
      const label = S.chainFilter === "all" ? "" : " " + chainLabel(S.chainFilter);
      clearChildrenAndSet(body, emptyBlock("No" + label + " markets on the watchlist", "Nothing is admitted in this group right now. Switch groups or wait for the next discovery scan."));
      return;
    }

    const activeBefore = document.activeElement;
    let focusToken = null;
    if (activeBefore && body.contains(activeBefore)) {
      const holder = activeBefore.closest("[data-token-id]");
      if (holder) focusToken = holder.dataset.tokenId || null;
    }
    const depthHead = S.chainFilter === "crypto" ? "24h volume"
      : (S.chainFilter === "forex" ? "24h range" : (S.chainFilter === "all" ? "Depth or range" : "Liquidity"));
    const headRow = el("tr", {},
      el("th", { scope: "col", text: "Market" }),
      el("th", { scope: "col", class: "c-price", text: "Price" }),
      el("th", { scope: "col", class: "c-chg24", text: "24h" }),
      el("th", { scope: "col", class: "c-chg1", text: "1h" }),
      el("th", { scope: "col", class: "c-liq", text: depthHead }),
      el("th", { scope: "col", class: "c-flow", text: "Flow" }),
      el("th", { scope: "col", class: "c-conv", text: "Conviction" }),
      el("th", { scope: "col", class: "c-call", text: "Call" })
    );
    const tbody = el("tbody");
    rows.forEach((t) => tbody.appendChild(radarRow(t, t.id === S.selectedId)));
    const table = el("table", { class: "radar-table" }, el("thead", {}, headRow), tbody);
    clearChildrenAndSet(body, table);

    if (S.pendingFocusToken) {
      focusToken = S.pendingFocusToken;
      S.pendingFocusToken = null;
    }
    if (focusToken) {
      for (const btn of body.querySelectorAll("button.token-btn")) {
        if (btn.dataset.tokenId === focusToken) { btn.focus({ preventScroll: true }); break; }
      }
    }
  }

  // ──────────────────────────────────────────────────────────────────
  //  Token inspector
  // ──────────────────────────────────────────────────────────────────
  function setInspectorEmpty(title, text) {
    const host = $("inspector");
    if (!host) return;
    const block = emptyBlock(title, text);
    const titleNode = block.querySelector(".empty-title");
    if (titleNode) titleNode.id = "inspector-title";
    clearChildrenAndSet(host, block);
  }

  function meterFillClass(kind, value) {
    if (value === null) return { fill: "is-muted", text: "t-muted" };
    if (kind === "momentum") {
      if (value >= 12) return { fill: "is-pos", text: "t-pos" };
      if (value <= -15) return { fill: "is-neg", text: "t-neg" };
      if (value < 0) return { fill: "is-soft-neg", text: "t-neg" };
      return { fill: "is-muted", text: "t-muted" };
    }
    if (kind === "flow") {
      if (value >= 8) return { fill: "is-pos", text: "t-pos" };
      if (value <= -8) return { fill: "is-neg", text: "t-neg" };
      if (value < 0) return { fill: "is-soft-neg", text: "t-neg" };
      return { fill: "is-muted", text: "t-muted" };
    }
    if (kind === "quality") {
      if (value >= 58) return { fill: "is-pos", text: "t-pos" };
      if (value >= 42) return { fill: "is-warn", text: "t-warn" };
      return { fill: "is-neg", text: "t-neg" };
    }
    if (kind === "risk") {
      if (value < 38) return { fill: "is-pos", text: "t-pos" };
      if (value < 58) return { fill: "is-warn", text: "t-warn" };
      return { fill: "is-neg", text: "t-neg" };
    }
    if (kind === "conviction") {
      if (value >= 30) return { fill: "is-pos", text: "t-pos" };
      if (value <= -18) return { fill: "is-neg", text: "t-neg" };
      if (value < 0) return { fill: "is-soft-neg", text: "t-neg" };
      return { fill: "is-muted", text: "t-muted" };
    }
    return { fill: "is-muted", text: "t-muted" };
  }

  function meterRow(opts) {
    // opts: label, value, min, max, threshold, kind, display, title
    const value = opts.value === null || opts.value === undefined || !Number.isFinite(Number(opts.value)) ? null : Number(opts.value);
    const classes = meterFillClass(opts.kind, value);
    const head = el("div", { class: "meter-head" },
      el("span", { class: "meter-label", text: opts.label }),
      el("span", { class: "meter-val " + classes.text, text: value === null ? "\u2014" : opts.display })
    );
    const track = el("div", { class: "meter-track", title: opts.title || "" });
    if (value !== null) {
      const v = clamp(value, opts.min, opts.max);
      const range = opts.max - opts.min || 1;
      let leftPct, widthPct;
      if (opts.min < 0) {
        const zero = (0 - opts.min) / range * 100;
        track.appendChild(el("span", { class: "meter-zero", style: { left: zero.toFixed(1) + "%" } }));
        if (v >= 0) { leftPct = zero; widthPct = (v / range) * 100; }
        else { leftPct = zero + (v / range) * 100; widthPct = Math.abs(v) / range * 100; }
      } else {
        leftPct = 0; widthPct = (v - opts.min) / range * 100;
      }
      track.appendChild(el("span", {
        class: "meter-fill " + classes.fill,
        style: { left: clamp(leftPct, 0, 100).toFixed(1) + "%", width: clamp(widthPct, 0, 100).toFixed(1) + "%" },
      }));
      if (opts.threshold !== undefined && opts.threshold !== null) {
        const markPct = (opts.threshold - opts.min) / range * 100;
        track.appendChild(el("span", { class: "meter-mark", style: { left: clamp(markPct, 0, 100).toFixed(1) + "%" }, title: "Entry bar: " + signed(opts.threshold, 0) }));
      }
    }
    return el("div", { class: "meter-row" }, head, track);
  }

  function statCell(label, value, sub, valueClass) {
    const dd = el("dd", { class: valueClass || "" });
    append(dd, value);
    if (sub) dd.appendChild(el("small", { text: sub }));
    return el("div", { class: "stat" }, el("dt", { text: label }), dd);
  }

  function flowCells(token) {
    const txns = token.txns || {};
    const changes = token.changes || {};
    const cls = assetClassOf(token);
    const defs = [["m5", "5m"], ["h1", "1h"], ["h6", "6h"], ["h24", "24h"]];
    const out = [];
    for (const [key, label] of defs) {
      const entry = txns[key] || {};
      const buys = Math.max(0, num(entry.buys, 0));
      const sells = Math.max(0, num(entry.sells, 0));
      const total = buys + sells;
      const share = total > 0 ? buys / total * 100 : 50;
      const chg = Number(changes[key]);
      let titleText, bText, sText;
      if (cls === "crypto") {
        // Binance taker volume is quoted in USDT.
        titleText = label + ": " + compactUsd(buys) + " taker buys vs " + compactUsd(sells) + " taker sells";
        bText = compactUsd(buys);
        sText = compactUsd(sells);
      } else if (cls === "forex") {
        // Spot FX has no consolidated volume; these are up/down 5m bar counts.
        titleText = label + ": " + NF0.format(buys) + " up bars vs " + NF0.format(sells) + " down bars (breadth proxy)";
        bText = NF0.format(buys) + " up";
        sText = NF0.format(sells) + " dn";
      } else {
        titleText = label + ": " + NF0.format(buys) + " buys vs " + NF0.format(sells) + " sells";
        bText = compactNum(buys) + " B";
        sText = compactNum(sells) + " S";
      }
      out.push(el("div", { class: "tf-cell", title: titleText },
        el("div", { class: "tf-label", text: label }),
        el("div", { class: "tf-chg " + (Number.isFinite(chg) ? changeTone(chg) : "t-muted"), text: Number.isFinite(chg) ? pct(chg, 1) : "\u2014" }),
        el("div", { class: "tf-counts" },
          el("span", { class: "b", text: bText }),
          el("span", { class: "s", text: sText })
        ),
        el("div", { class: "tf-bar" }, el("span", { style: { width: clamp(share, 0, 100).toFixed(1) + "%" } }))
      ));
    }
    return out;
  }

  // ──────────────────────────────────────────────────────────────────
  //  Inspector price action — line or candlesticks
  //  Crypto/FX use the real 5m OHLC bars from the exchange / Yahoo feed.
  //  DEX pools have no exchange candles here, so their sampled marks are
  //  bucketed into short candles for the candle view; the line view is
  //  the raw tape.
  // ──────────────────────────────────────────────────────────────────
  function spanLabel(sec) {
    const s = Math.max(0, Number(sec) || 0);
    if (s < 60) return Math.max(1, Math.round(s)) + "s";
    if (s < 3600) return Math.max(1, Math.round(s / 60)) + "m";
    const h = Math.floor(s / 3600);
    const m = Math.round((s % 3600) / 60);
    return m > 0 ? h + "h " + m + "m" : h + "h";
  }

  function priceMarks(token) {
    let marks = (Array.isArray(token.marks) ? token.marks : [])
      .map((p) => (Array.isArray(p) && p.length >= 2 ? { t: Number(p[0]), v: Number(p[1]) } : null))
      .filter((p) => p && Number.isFinite(p.t) && p.t > 0 && Number.isFinite(p.v) && p.v > 0)
      .sort((a, b) => a.t - b.t);
    if (!marks.length && Array.isArray(token.tape) && token.tape.length) {
      // Old checkpoints only carry the un-timestamped tape: place it on the cycle cadence.
      const tape = token.tape.map(Number).filter((v) => Number.isFinite(v) && v > 0);
      const end = Number(token.updated_at) || Number(token.quote_received_at) || serverNow();
      marks = tape.map((v, i) => ({ t: end - (tape.length - 1 - i) * 10, v: v }));
    }
    return marks;
  }

  function priceBars(token) {
    return (Array.isArray(token.bars) ? token.bars : [])
      .map((b) => (Array.isArray(b) && b.length >= 5
        ? { t: Number(b[0]), o: Number(b[1]), h: Number(b[2]), l: Number(b[3]), c: Number(b[4]) } : null))
      .filter((b) => b && Number.isFinite(b.t) && b.t > 0 && [b.o, b.h, b.l, b.c].every((v) => Number.isFinite(v) && v > 0))
      .sort((a, b) => a.t - b.t);
  }

  function priceSeries(token, mode) {
    const bars = priceBars(token);
    const marks = priceMarks(token);
    if (bars.length) {
      const candles = bars.map((b) => ({ t: b.t, o: b.o, h: b.h, l: b.l, c: b.c, n: 0, d: 300 }));
      const t0 = bars[0].t;
      const t1 = bars[bars.length - 1].t + 300;
      if (mode === "candles") {
        return {
          kind: "candles", source: "ohlc", candles: candles, bucket: 300,
          t0: t0, t1: t1, firstT: bars[0].t, lastT: bars[bars.length - 1].t,
          ref: bars[0].o, over: spanLabel(bars.length * 300), marksLen: marks.length,
        };
      }
      return {
        kind: "line", source: "ohlc", points: bars.map((b) => ({ t: b.t + 150, lt: b.t, v: b.c })),
        span: 300, t0: t0, t1: t1, firstT: bars[0].t, lastT: bars[bars.length - 1].t,
        ref: bars[0].o, over: spanLabel(bars.length * 300), marksLen: marks.length,
      };
    }
    const around = (span) => {
      if (!marks.length) return { t0: 0, t1: span };
      if (marks.length === 1) return { t0: marks[0].t - span, t1: marks[0].t };
      return { t0: marks[0].t, t1: Math.max(marks[marks.length - 1].t, marks[0].t + span) };
    };
    if (mode === "candles") {
      const built = buildCandles(marks, { maxBars: 40, minMarks: 2, minBucket: 10 });
      const cs = built.candles;
      const last = cs.length ? cs[cs.length - 1] : null;
      const first = cs.length ? cs[0] : null;
      return {
        kind: "candles", source: "marks", candles: cs, bucket: built.bucket || 10,
        t0: first ? first.t : 0, t1: last ? last.t + (built.bucket || 10) : 10,
        firstT: first ? first.t : 0, lastT: last ? last.t : 0,
        ref: first ? first.o : 0, over: spanLabel((built.bucket || 10) * Math.max(1, cs.length)), marksLen: marks.length,
      };
    }
    const cadence = medianStep(marks.map((m) => m.t)) || 10;
    const span = Math.max(10, Math.round(cadence));
    const win = around(span);
    const over = marks.length > 1 ? spanLabel(marks[marks.length - 1].t - marks[0].t) : "the session";
    return {
      kind: "line", source: "marks", points: marks.map((m) => ({ t: m.t, lt: m.t, v: m.v })),
      span: span, t0: win.t0, t1: win.t1, firstT: win.t0, lastT: win.t1,
      ref: marks.length ? marks[0].v : 0, over: over, marksLen: marks.length,
    };
  }

  function drawPriceChart() {
    const wrap = $("price-wrap");
    if (!wrap) return;
    clear(wrap);
    S.priceGeom = null;
    wrap.removeAttribute("role");
    wrap.removeAttribute("aria-label");
    const foot = $("price-foot");
    const setFoot = function (parts, note) {
      if (!foot) return;
      clearChildrenAndSet(foot, el("span", { class: "price-foot-main" }, parts), el("span", { class: "price-foot-note", text: note || "" }));
    };
    const snap = S.snapshot;
    const token = snap && S.selectedId ? tokenById(S.selectedId) : null;
    if (!token) { setFoot([el("span", { text: "No market selected" })], ""); return; }

    const mode = S.priceMode === "candles" ? "candles" : "line";
    const series = priceSeries(token, mode);
    const W = Math.max(220, Math.round(wrap.clientWidth || 360));
    const H = Math.max(150, Math.round(wrap.clientHeight || 168));

    let block;
    if (series.kind === "candles") {
      const cs = series.candles;
      if (!cs.length) {
        wrap.appendChild(el("div", { class: "chart-empty" }, el("span", { text: "No candles yet \u2014 this market has no price history." })));
        setFoot([el("span", { text: "no price history yet" })], "");
        return;
      }
      let lo = Infinity, hi = -Infinity;
      for (const c of cs) { if (c.l < lo) lo = c.l; if (c.h > hi) hi = c.h; }
      block = { kind: "candles", items: cs, bucket: series.bucket, t0: series.t0, t1: series.t1, lo: lo, hi: hi, ref: series.ref, last: cs[cs.length - 1].c };
    } else {
      const pts = series.points;
      if (!pts.length) {
        wrap.appendChild(el("div", { class: "chart-empty" }, el("span", { text: "Collecting price marks \u2014 one per cycle." })));
        setFoot([el("span", { text: "no marks yet" })], "");
        return;
      }
      let lo = Infinity, hi = -Infinity;
      for (const p of pts) { if (p.v < lo) lo = p.v; if (p.v > hi) hi = p.v; }
      block = { kind: "line", items: pts, t0: series.t0, t1: series.t1, lo: lo, hi: hi, ref: series.ref, last: pts[pts.length - 1].v };
    }

    const livePrice = Number(token.price);
    let lo = block.lo, hi = block.hi;
    if (Number.isFinite(livePrice) && livePrice > 0) { lo = Math.min(lo, livePrice); hi = Math.max(hi, livePrice); }
    const minPad = Math.max(Math.abs(hi) * 0.006, 1e-15);
    const range = paddedRange(lo, hi, null, 0.14, minPad);
    const vmin = range.vmin, vmax = range.vmax;
    const pad = { l: 56, r: 10, t: 12, b: 20 };
    const plotW = Math.max(40, W - pad.l - pad.r);
    const plotH = Math.max(40, H - pad.t - pad.b);
    const bottom = pad.t + plotH;
    const t0 = block.t0, t1 = block.t1;
    const span = Math.max(1e-6, t1 - t0);
    const xOf = (t) => pad.l + ((t - t0) / span) * plotW;
    const yOf = (v) => pad.t + (1 - (v - vmin) / (vmax - vmin)) * plotH;

    const svg = svgEl("svg", {
      class: "chart-svg price-svg", viewBox: "0 0 " + W + " " + H, preserveAspectRatio: "none",
      "aria-hidden": "true", focusable: "false",
    });
    drawValueGrid(svg, pad, plotW, vmin, vmax, yOf, fmtAxisPrice, 3);

    const coarse = series.source === "ohlc" || (block.kind === "candles" && block.bucket >= 60);
    const timeText = (ts) => (coarse ? fmtHm(ts) : fmtClock(ts));
    const windowChange = block.ref > 0 ? (block.last - block.ref) / block.ref * 100 : 0;
    const tone = windowChange > 1e-9 ? CHART_UP : (windowChange < -1e-9 ? CHART_DOWN : "#9aa79c");

    let geom = null;
    let cross = null, focus = null, band = null;

    if (block.kind === "candles") {
      const slotW = plotW * (block.bucket / span);
      const bodyW = clamp(slotW * 0.62, 1.6, 13);
      geom = [];
      for (const c of block.items) {
        const cx = xOf(c.t + block.bucket / 2);
        const up = c.c >= c.o;
        const cls = up ? "is-up" : "is-down";
        const color = up ? CHART_UP : CHART_DOWN;
        svg.appendChild(svgEl("line", {
          x1: cx.toFixed(1), x2: cx.toFixed(1), y1: yOf(c.h).toFixed(1), y2: yOf(c.l).toFixed(1),
          class: "candle-wick " + cls,
        }));
        const yTop = yOf(Math.max(c.o, c.c));
        const yBot = yOf(Math.min(c.o, c.c));
        svg.appendChild(svgEl("rect", {
          x: (cx - bodyW / 2).toFixed(1), y: yTop.toFixed(1), width: bodyW.toFixed(1),
          height: Math.max(1.2, yBot - yTop).toFixed(1), rx: Math.min(1.2, bodyW / 4).toFixed(1),
          class: "candle-body " + cls,
        }));
        geom.push({ x: cx, c: c, color: color });
      }
      const lastG = geom[geom.length - 1];
      svg.appendChild(svgEl("circle", { cx: lastG.x.toFixed(1), cy: yOf(lastG.c.c).toFixed(1), r: "2.6", fill: lastG.color }));
      band = svgEl("rect", { x: "0", y: pad.t, width: (bodyW + 4).toFixed(1), height: plotH, rx: "2", class: "chart-band", opacity: "0" });
      svg.appendChild(band);
    } else {
      const pts = block.items;
      const xs = pts.map((p) => xOf(p.t));
      const ys = pts.map((p) => yOf(p.v));
      let lineD = "";
      for (let i = 0; i < pts.length; i++) lineD += (i === 0 ? "M" : "L") + xs[i].toFixed(1) + " " + ys[i].toFixed(1) + " ";
      const areaD = lineD + "L" + xs[xs.length - 1].toFixed(1) + " " + bottom.toFixed(1) + " L" + xs[0].toFixed(1) + " " + bottom.toFixed(1) + " Z";
      const areaTone = tone === CHART_DOWN ? " is-neg" : (tone === CHART_UP ? "" : " is-flat");
      svg.appendChild(svgEl("path", { d: areaD, class: "chart-area" + areaTone }));
      svg.appendChild(svgEl("path", { d: lineD.trim(), class: "chart-line" + (tone === CHART_DOWN ? " is-neg" : "") }));
      const lastI = pts.length - 1;
      svg.appendChild(svgEl("circle", { cx: xs[lastI].toFixed(1), cy: ys[lastI].toFixed(1), r: "2.8", fill: tone }));
      cross = svgEl("line", { x1: 0, x2: 0, y1: pad.t, y2: bottom, class: "chart-cross", opacity: "0" });
      focus = svgEl("circle", { cx: 0, cy: 0, r: "4.2", fill: "#070b08", stroke: tone, "stroke-width": "2", opacity: "0" });
      svg.appendChild(cross);
      svg.appendChild(focus);
      geom = { xs: xs, ys: ys, pts: pts };
    }

    svg.appendChild(svgEl("text", { x: pad.l, y: H - 5, "text-anchor": "start", class: "chart-axis-label", text: timeText(series.firstT) }));
    svg.appendChild(svgEl("text", { x: W - pad.r, y: H - 5, "text-anchor": "end", class: "chart-axis-label", text: timeText(series.lastT) }));
    wrap.appendChild(svg);

    const tip = el("div", { class: "chart-tip price-tip" + (block.kind === "candles" ? " is-candle" : "") },
      el("span", { class: "tip-time" }), el("strong", { class: "tip-val" }), el("span", { class: "tip-delta" }));
    wrap.appendChild(tip);

    const viewWord = block.kind === "candles" ? "candlestick" : "line";
    const detail = series.source === "ohlc"
      ? (block.kind === "candles" ? block.items.length + " five-minute candles" : block.items.length + " five-minute closes")
      : (block.kind === "candles" ? block.items.length + " " + bucketLabel(block.bucket) + " candles from sampled marks" : "sampled marks");
    wrap.setAttribute("role", "img");
    wrap.setAttribute("aria-label", "Price chart for " + (token.symbol || "market") + ": " + viewWord + ", " + detail + ", last " + fmtPrice(livePrice > 0 ? livePrice : block.last) + ", " + pct(windowChange, 2, { plusZero: true }) + " over " + series.over + ".");

    const lastShown = Number.isFinite(livePrice) && livePrice > 0 ? livePrice : block.last;
    const winTone = windowChange > 1e-9 ? "t-pos" : (windowChange < -1e-9 ? "t-neg" : "t-muted");
    let footNote;
    if (series.source === "ohlc") {
      footNote = block.items.length + " 5m " + (block.kind === "candles" ? "candles" : "closes") + ", " + (token.venue_name || token.venue || "exchange feed");
    } else if (block.kind === "candles") {
      footNote = block.items.length + " " + bucketLabel(block.bucket) + " candles from " + series.marksLen + " sampled " + plural(series.marksLen, "mark");
    } else {
      footNote = series.marksLen + " " + plural(series.marksLen, "mark") + ", one per scan";
    }
    setFoot([
      el("span", { text: "Last " + fmtPrice(lastShown) }),
      el("b", { class: winTone, text: pct(windowChange, 2, { plusZero: true }) }),
      el("span", { text: "over " + series.over }),
    ], footNote);

    S.priceGeom = { kind: block.kind, W: W, H: H, svg: svg, geom: geom, bucket: block.bucket || 0, coarse: coarse, bodyW: block.kind === "candles" ? clamp(plotW * (block.bucket / span) * 0.62, 1.6, 13) : 0 };

    const hide = function () {
      if (cross) cross.setAttribute("opacity", "0");
      if (focus) focus.setAttribute("opacity", "0");
      if (band) band.setAttribute("opacity", "0");
      tip.classList.remove("is-on");
    };

    const move = function (ev) {
      const g = S.priceGeom;
      if (!g || g.svg !== svg) return;
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const px = (ev.clientX - rect.left) * (g.W / rect.width);
      if (px < pad.l - 12 || px > g.W - pad.r + 12) { hide(); return; }
      if (g.kind === "candles") {
        let best = 0, bd = Infinity;
        for (let i = 0; i < g.geom.length; i++) {
          const d = Math.abs(g.geom[i].x - px);
          if (d < bd) { bd = d; best = i; }
        }
        const item = g.geom[best];
        const c = item.c;
        band.setAttribute("x", (item.x - (g.bodyW + 4) / 2).toFixed(1));
        band.setAttribute("opacity", "1");
        const chg = c.o > 0 ? (c.c - c.o) / c.o * 100 : 0;
        tip.querySelector(".tip-time").textContent = "Candle at " + (g.coarse ? fmtHm(c.t) : fmtClock(c.t)) + ", " + bucketLabel(g.bucket);
        const val = tip.querySelector(".tip-val");
        val.textContent = fmtPrice(c.c) + " (" + pct(chg, 2, { plusZero: true }) + ")";
        val.style.setProperty("color", item.color);
        tip.querySelector(".tip-delta").textContent = "O " + fmtPrice(c.o) + ", H " + fmtPrice(c.h) + ", L " + fmtPrice(c.l);
        setTooltipPos(tip, item.x, Math.max(yOf(c.h), yOf(c.c)), g.W, 88);
      } else {
        let best = 0, bd = Infinity;
        for (let i = 0; i < g.geom.xs.length; i++) {
          const d = Math.abs(g.geom.xs[i] - px);
          if (d < bd) { bd = d; best = i; }
        }
        const pt = g.geom.pts[best];
        const xx = g.geom.xs[best], yy = g.geom.ys[best];
        cross.setAttribute("x1", xx.toFixed(1));
        cross.setAttribute("x2", xx.toFixed(1));
        cross.setAttribute("opacity", "1");
        focus.setAttribute("cx", xx.toFixed(1));
        focus.setAttribute("cy", yy.toFixed(1));
        focus.setAttribute("opacity", "1");
        const diff = g.ref > 0 ? (pt.v - g.ref) / g.ref * 100 : 0;
        tip.querySelector(".tip-time").textContent = (g.coarse ? fmtHm(pt.lt) + ", 5m close" : fmtClock(pt.t) + " local");
        tip.querySelector(".tip-val").textContent = fmtPrice(pt.v);
        tip.querySelector(".tip-delta").textContent = pct(diff, 2, { plusZero: true }) + " over " + series.over;
        setTooltipPos(tip, xx, yy, g.W, 74);
      }
      tip.classList.add("is-on");
    };
    svg.addEventListener("pointermove", move);
    svg.addEventListener("pointerdown", move);
    svg.addEventListener("pointerleave", hide);
  }

  function renderInspector() {
    const host = $("inspector");
    if (!host) return;
    const snap = S.snapshot;
    if (!snap) {
      setInspectorEmpty(S.loadFailed ? "Desk unreachable" : "Waiting for the first scan", S.loadFailed ? "The inspector fills in once the local server answers. Retrying automatically." : "The inspector fills in as soon as the Scout admits markets to the watchlist.");
      return;
    }
    const token = S.selectedId ? tokenById(S.selectedId) : null;
    if (!token) {
      setInspectorEmpty("No markets to review yet", snap.meta.paused ? "The desk is paused before any market was admitted. Resume to let the Scout scan." : "The Scout is looking for Solana and BSC pools, crypto majors and FX majors. A council review appears here once a market is admitted.");
      return;
    }

    const activeNow = document.activeElement;
    const autoFocus = !!(activeNow && host.contains(activeNow) && activeNow.closest("[data-autofollow]"));
    const focusedPriceBtn = activeNow && host.contains(activeNow) ? activeNow.closest("[data-price-mode]") : null;
    const focusPriceMode = S.pendingFocusPriceMode || (focusedPriceBtn ? focusedPriceBtn.dataset.priceMode : null);
    const now = serverNow();
    const decision = token.decision || { action: "WATCH", label: "Awaiting scan", reason: "This token has not been reviewed yet.", updated_at: null };
    const action = decisionAction(token);
    const stale = !!token.stale;
    const cls = assetClassOf(token);
    const closed = isClosedMarket(token);
    const venueName = token.venue_name || token.dex_name || "DEX";
    const metrics = token.metrics || {};
    const conviction = Number.isFinite(Number(token.conviction)) ? Number(token.conviction) : (Number.isFinite(Number(metrics.conviction)) ? Number(metrics.conviction) : null);
    const momentum = token.momentum === null || token.momentum === undefined ? null : Number(token.momentum);
    const flowScore = token.flow_score === null || token.flow_score === undefined ? null : Number(token.flow_score);
    const quality = token.quality === null || token.quality === undefined ? null : Number(token.quality);
    const risk = token.risk === null || token.risk === undefined ? null : Number(token.risk);
    const ch = token.changes || {};
    const vol = token.volume_usd || {};
    const liq = num(token.liquidity_usd, 0);
    const fdv = Number(token.fdv_usd);
    const vol24 = num(vol.h24, 0), vol1 = num(vol.h1, 0), vol6 = num(vol.h6, 0);
    const pairUrl = safeHttps(token.pair_url);

    // ── Header ───────────────────────────────────────────────────────
    const autoBtn = el("button", {
      class: "chip" + (S.userSelected ? "" : " is-active"), type: "button", dataset: { autofollow: "1" },
      "aria-pressed": S.userSelected ? "false" : "true",
      title: S.userSelected ? "Return to automatically following the top-ranked market" : "The inspector follows the top-ranked market automatically; click any market to pin it",
      text: S.userSelected ? "Resume auto-follow" : "Auto-follow",
    });

    const metaLine = el("div", { class: "insp-meta" },
      el("span", { class: "insp-chain" }, el("span", { class: "dot is-" + token.chain, "aria-hidden": "true" }), chainLabel(token.chain)),
      el("span", { text: venueName + ", " + (token.quote_symbol || "USD") }),
      closed ? el("span", { class: "insp-flag", text: "Market closed" }) : null,
      token.trending_rank ? el("span", { text: (cls === "dex" ? "Trending #" : "Rank #") + token.trending_rank }) : null,
      token.held ? el("span", { class: "insp-held", text: "In the book" }) : null
    );

    const title = el("h2", { class: "insp-title", id: "inspector-title" },
      el("span", { class: "insp-sym", text: token.symbol || "?" })
    );

    const left = el("div", { class: "insp-id" },
      avatar(token.image_url, token.symbol, "avatar-lg"),
      el("div", { class: "insp-title-wrap" },
        title,
        token.name && token.name !== token.symbol ? el("div", { class: "insp-name", text: token.name }) : null,
        el("div", { class: "insp-meta-row" }, metaLine, autoBtn)
      )
    );

    const updatedLine = el("div", { class: "insp-updated" });
    const decisionAt = Number(decision.updated_at || token.decision_at);
    if (Number.isFinite(decisionAt) && decisionAt > 0) {
      const ageSpan = el("span", { dataset: { ageSince: String(decisionAt), ageBase: "Reviewed " }, text: "Reviewed " + fmtAge(Math.max(0, now - decisionAt)) });
      updatedLine.appendChild(ageSpan);
      updatedLine.appendChild(document.createTextNode(", " + fmtClock(decisionAt)));
    } else {
      updatedLine.textContent = "Not yet reviewed by the council";
    }

    const side = el("div", { class: "insp-side" },
      el("div", { class: "insp-call-line" },
        el("span", { class: "call " + (CALL_CLASS[action] || "call-watch"), text: sentenceCase(decision.label || "Awaiting scan") }),
        stale ? el("span", { class: "insp-flag", text: "Stale quote" }) : null
      ),
      updatedLine,
      pairUrl ? el("a", {
        class: "link-ext", href: pairUrl, target: "_blank", rel: "noopener noreferrer",
        title: cls === "crypto" ? "Open this market on " + venueName + " (new tab)"
          : (cls === "forex" ? "Open this pair chart on Yahoo Finance (new tab)" : "Open this pool on DexScreener (new tab)"),
      }, cls === "crypto" ? "View market" : (cls === "forex" ? "View chart" : "View pool"), icon("i-external")) : null
    );

    const head = el("div", { class: "insp-head" }, left, side);

    // ── Decision callout ─────────────────────────────────────────────
    let reasonClass = "reason";
    if (action === "REJECT" || action === "STALE") reasonClass += " is-neg";
    else if (action === "EXIT") reasonClass += " is-warn";
    else if (action === "WATCH") reasonClass += " is-neutral";
    const reason = el("div", { class: reasonClass },
      el("span", { class: "reason-label", text: "Why: " + sentenceCase(decision.label || "Awaiting scan") + (conviction === null ? "" : ", conviction " + signed(conviction, 1)) }),
      decision.reason || "No council note recorded yet."
    );

    // ── Stats ────────────────────────────────────────────────────────
    // DEX pools report depth, FDV and pool age; crypto majors report spot
    // volume and range; FX pairs report range and how many 5m bars backed it.
    const pctOfFdv = fdv > 0 ? (liq / fdv * 100).toFixed(1) + "% of FDV" : "";
    const turnover = liq > 0 ? vol24 / liq : null;
    const pace = vol24 > 0 ? vol1 / (vol24 / 24) : null;
    const created = Number(token.created_at);
    const poolAge = Number.isFinite(created) && created > 0 ? Math.max(0, now - created) : null;
    const quoteAgeNode = token.updated_at
      ? el("span", { dataset: { ageSince: String(token.updated_at), ageBase: "" }, text: fmtAge(num(token.quote_age_sec, 0)) })
      : "\u2014";
    const limit = num(snap.meta.stale_after_sec, 45);
    const ch24 = Number(ch.h24);
    const rng24 = Number(token.range_24h_pct);
    const hasRange = token.range_24h_pct !== null && token.range_24h_pct !== undefined && Number.isFinite(rng24);
    const high24 = Number(token.high_24h);
    const low24 = Number(token.low_24h);
    const bars24 = token.bars_24h === null || token.bars_24h === undefined ? null : Number(token.bars_24h);
    const coverage = token.bar_coverage === null || token.bar_coverage === undefined ? null : Number(token.bar_coverage);

    let stats;
    if (cls === "crypto") {
      stats = el("dl", { class: "stat-grid" },
        statCell("Price", fmtPrice(token.price), "per " + (token.quote_symbol || "USD"), ""),
        statCell("24h change", Number.isFinite(ch24) ? pct(ch24, 2) : "\u2014", "6h " + pct(num(ch.h6, NaN), 1), changeTone(ch24)),
        statCell("24h volume", compactUsd(vol24), "spot, quoted in USDT", ""),
        statCell("24h range", hasRange ? rng24.toFixed(2) + "%" : "\u2014", Number.isFinite(high24) && Number.isFinite(low24) ? compactUsd(low24) + " \u2013 " + compactUsd(high24) : "high / low n/a", ""),
        statCell("1h volume", compactUsd(vol1), pace === null ? "pace n/a" : pace.toFixed(2) + "\u00d7 24h pace", ""),
        statCell("Venue", token.venue_name || token.venue || "Binance", token.usd_leg || (token.quote_symbol || "USDT") + " spot", ""),
        statCell("Bars (24h)", bars24 === null ? "\u2014" : String(bars24), coverage === null ? "5m candles" : Math.round(coverage * 100) + "% of expected", ""),
        statCell("Quote age", quoteAgeNode, "limit " + limit + "s", stale ? "is-neg" : "")
      );
    } else if (cls === "forex") {
      stats = el("dl", { class: "stat-grid" },
        statCell("Price", fmtPrice(token.price), "per " + (token.quote_symbol || "USD"), ""),
        statCell("24h change", Number.isFinite(ch24) ? pct(ch24, 2) : "\u2014", "6h " + pct(num(ch.h6, NaN), 1), changeTone(ch24)),
        statCell("24h range", hasRange ? rng24.toFixed(2) + "%" : "\u2014", Number.isFinite(high24) && Number.isFinite(low24) ? fmtPrice(low24) + " \u2013 " + fmtPrice(high24) : "high / low n/a", ""),
        statCell("Session", closed ? "Closed" : "Open", closed ? "reopens " + fmtUtc(snap.meta && snap.meta.fx_reopens_at) : "spot FX, 24h on weekdays", closed ? "is-warn" : ""),
        statCell("Bars (24h)", bars24 === null ? "\u2014" : String(bars24), coverage === null ? "5m candles" : Math.round(coverage * 100) + "% of expected", ""),
        statCell("Venue", token.venue_name || token.venue || "Yahoo Finance", token.usd_leg || "spot pair", ""),
        statCell("Volume", "\u2014", "no consolidated FX volume", ""),
        statCell("Quote age", quoteAgeNode, "limit " + limit + "s", stale ? "is-neg" : "")
      );
    } else {
      stats = el("dl", { class: "stat-grid" },
        statCell("Price", fmtPrice(token.price), "per " + (token.quote_symbol || "USD"), ""),
        statCell("24h change", Number.isFinite(ch24) ? pct(ch24, 2) : "\u2014", "6h " + pct(num(ch.h6, NaN), 1), changeTone(ch24)),
        statCell("Liquidity", compactUsd(liq), pctOfFdv, ""),
        statCell("24h volume", compactUsd(vol24), turnover === null ? "depth n/a" : turnover.toFixed(1) + "\u00d7 pool depth", ""),
        statCell("Valuation", Number.isFinite(fdv) && fdv > 0 ? compactUsd(fdv) : "\u2014", "FDV", ""),
        statCell("1h volume", compactUsd(vol1), pace === null ? "pace n/a" : pace.toFixed(2) + "\u00d7 24h pace", ""),
        statCell("Pool age", poolAge === null ? "\u2014" : fmtAge(poolAge), poolAge === null ? "creation time unknown" : "since " + fmtClock(created, true), ""),
        statCell("Quote age", quoteAgeNode, "limit " + limit + "s", stale ? "is-neg" : "")
      );
    }

    // ── Meters ───────────────────────────────────────────────────────
    const readFinite = (v) => (v === null || v === undefined || !Number.isFinite(Number(v)) ? null : Number(v));
    const qualityLabel = cls === "dex" ? "Pool quality" : "Market quality";
    const meters = el("div", { class: "meters" },
      el("div", { class: "meters-title", text: "Council meters" }),
      meterRow({ label: "Momentum", kind: "momentum", value: readFinite(momentum), min: -100, max: 100, threshold: 12, display: signed(readFinite(momentum) === null ? NaN : momentum, 1), title: "Chartist momentum. Entry requires +12 or better." }),
      meterRow({ label: "Order flow", kind: "flow", value: readFinite(flowScore), min: -100, max: 100, threshold: 0, display: signed(readFinite(flowScore) === null ? NaN : flowScore, 1), title: "Flow score. Entry requires 0 or better." }),
      meterRow({ label: qualityLabel, kind: "quality", value: readFinite(quality), min: 0, max: 100, threshold: 58, display: readFinite(quality) === null ? "\u2014" : Math.round(num(quality)) + "/100", title: "Sentinel " + (cls === "dex" ? "pool" : "market") + " quality. Entry requires a Clear stance (58+)." }),
      meterRow({ label: "Bear risk", kind: "risk", value: readFinite(risk), min: 0, max: 100, threshold: 58, display: readFinite(risk) === null ? "\u2014" : Math.round(num(risk)) + "/100", title: "Skeptic bear risk. Above 58 blocks new entries; 62+ with fading momentum and flow triggers a thesis exit." }),
      meterRow({ label: "Conviction", kind: "conviction", value: readFinite(conviction), min: -100, max: 100, threshold: 30, display: signed(readFinite(conviction) === null ? NaN : conviction, 1), title: "Allocator conviction. Entry requires +30; open theses exit at \u221218 or lower." })
    );

    // ── Price action + flows ─────────────────────────────────────────
    const tfGrid = el("div", { class: "tf-grid" }, flowCells(token));
    const tape = Array.isArray(token.tape) ? token.tape : [];
    const tapeChange = Number(token.tape_change_pct);
    const tapeTone = tape.length >= 2 && Number.isFinite(tapeChange) ? changeTone(tapeChange) : "t-muted";
    const hasBars = priceBars(token).length > 0;
    const priceMode = S.priceMode === "candles" ? "candles" : "line";
    const priceSub = el("span", { class: "price-sub" },
      el("span", { text: hasBars ? "5m candles" : "Session marks" }),
      el("b", { class: tapeTone, text: tape.length >= 2 && Number.isFinite(tapeChange) ? pct(tapeChange, 2, { plusZero: true }) : "\u2014" })
    );
    const priceToggle = el("div", { class: "seg seg-sm", role: "group", "aria-label": "Price chart view" },
      el("button", { type: "button", class: "seg-btn" + (priceMode === "line" ? " is-active" : ""), dataset: { priceMode: "line" }, "aria-pressed": priceMode === "line" ? "true" : "false", text: "Line" }),
      el("button", { type: "button", class: "seg-btn" + (priceMode === "candles" ? " is-active" : ""), dataset: { priceMode: "candles" }, "aria-pressed": priceMode === "candles" ? "true" : "false", text: "Candles" })
    );
    const priceCard = el("div", { class: "price-card" },
      el("div", { class: "price-head" },
        el("div", { class: "price-head-text" },
          el("span", { class: "price-title", text: "Price action" }),
          priceSub
        ),
        priceToggle
      ),
      el("div", { class: "price-wrap", id: "price-wrap" }),
      el("div", { class: "price-foot mono", id: "price-foot" })
    );

    const flowsTitle = cls === "crypto" ? "Order flow, taker buys vs taker sells"
      : (cls === "forex" ? "Bar breadth, up bars vs down bars (5m proxy)"
        : "Order flow, buys vs sells");
    const flows = el("div", { class: "flows" },
      el("div", { class: "flows-title", text: flowsTitle }),
      tfGrid
    );

    const lower = el("div", { class: "insp-lower" }, meters, flows);

    const kids = [head, reason, stats, priceCard, lower];

    if (num(token.cooldown_remaining_sec, 0) > 0 && token.cooldown_until) {
      kids.push(el("div", { class: "cooldown-note", dataset: { cooldownUntil: String(token.cooldown_until) } },
        "Re-entry cooldown: ",
        el("strong", { dataset: { cooldownLeft: "1" }, text: Math.ceil(num(token.cooldown_remaining_sec, 0)) + "s" }),
        " (90s after exit)"
      ));
    }

    clearChildrenAndSet(host, kids);
    drawPriceChart();
    S.pendingFocusPriceMode = null;
    if (focusPriceMode) {
      const pbtn = host.querySelector('[data-price-mode="' + focusPriceMode + '"]');
      if (pbtn) pbtn.focus({ preventScroll: true });
    }
    if (autoFocus || S.pendingFocusAuto) {
      S.pendingFocusAuto = false;
      const btn = host.querySelector("button[data-autofollow]");
      if (btn) btn.focus({ preventScroll: true });
    }
  }

  // ──────────────────────────────────────────────────────────────────
  //  The eight-agent council
  // ──────────────────────────────────────────────────────────────────
  const FALLBACK_AGENTS = [
    { id: "scout", name: "Scout", role: "Market scanner", score_type: "quality", score_label: "Feed quality", tagline: "Keeps DEX pools, crypto majors and FX on the radar" },
    { id: "chartist", name: "Chartist", role: "Technical momentum", score_type: "directional", score_label: "Momentum", tagline: "Reads multi-timeframe price action" },
    { id: "flow", name: "Flow", role: "Order-flow detective", score_type: "directional", score_label: "Order flow", tagline: "Counts which side is paying the spread" },
    { id: "sentinel", name: "Sentinel", role: "Liquidity and market-structure risk", score_type: "quality", score_label: "Market quality", tagline: "Can veto any setup" },
    { id: "advocate", name: "Advocate", role: "Bull researcher", score_type: "directional", score_label: "Long thesis", tagline: "Makes the strongest evidence-based case to buy" },
    { id: "skeptic", name: "Skeptic", role: "Bear researcher", score_type: "risk", score_label: "Bear risk", tagline: "Stress-tests every thesis" },
    { id: "allocator", name: "Allocator", role: "Portfolio manager", score_type: "directional", score_label: "Conviction", tagline: "Turns research into proposals" },
    { id: "guardian", name: "Guardian", role: "Risk officer and auditor", score_type: "compliance", score_label: "Risk gate", tagline: "Every order needs its approval" },
  ];

  function agentCard(agent, opinion, token) {
    const hasOpinion = !!(opinion && typeof opinion === "object" && typeof opinion.label === "string");
    let tone = "neutral";
    if (hasOpinion && (opinion.tone === "pos" || opinion.tone === "neg" || opinion.tone === "warn" || opinion.tone === "neutral")) tone = opinion.tone;
    const score = hasOpinion && opinion.score !== null && opinion.score !== undefined && Number.isFinite(Number(opinion.score)) ? Number(opinion.score) : null;
    const scoreType = agent.score_type || "quality";
    const kind = scoreType === "directional" ? "directional" : "quality";

    let summary;
    if (hasOpinion) summary = opinion.summary || "No note recorded.";
    else if (token) summary = "Awaiting this market's first council review. " + (agent.tagline || "");
    else summary = "Waiting for a market to review. " + (agent.tagline || "");

    let display = "\u2014";
    if (score !== null) {
      if (kind === "directional") display = signed(score, 1);
      else display = Math.round(score) + "/100";
    }

    let meterFill = null;
    if (score !== null) {
      let leftPct, widthPct;
      if (kind === "directional") {
        const v = clamp(score, -100, 100);
        leftPct = v >= 0 ? 50 : 50 + v / 2;
        widthPct = Math.abs(v) / 2;
      } else {
        leftPct = 0;
        widthPct = clamp(score, 0, 100);
      }
      meterFill = el("span", { style: { left: clamp(leftPct, 0, 100).toFixed(1) + "%", width: clamp(widthPct, 0, 100).toFixed(1) + "%" } });
    }

    const meter = el("div", { class: "agent-meter" },
      kind === "directional" ? el("span", { class: "agent-meter-zero", style: { left: "50%" } }) : null,
      meterFill
    );

    return el("article", { class: "agent-card tone-" + tone, dataset: { agent: agent.id } },
      el("div", { class: "agent-head" },
        el("h3", { class: "agent-name", text: agent.name || agent.id }),
        el("span", { class: "agent-stance", text: sentenceCase(hasOpinion ? (opinion.label || "Idle") : "Idle") })
      ),
      el("div", { class: "agent-role", text: agent.role || "" }),
      el("p", { class: "agent-summary" + (hasOpinion ? "" : " is-empty"), text: summary }),
      el("div", { class: "agent-score-row" },
        el("span", { class: "agent-score-label", text: agent.score_label || "Score" }),
        el("span", { class: "agent-score", text: display })
      ),
      meter
    );
  }

  function renderCouncil() {
    const host = $("council-grid");
    if (!host) return;
    const snap = S.snapshot;
    const agents = snap && snap.agents && snap.agents.length ? snap.agents : FALLBACK_AGENTS;
    const token = snap && S.selectedId ? tokenById(S.selectedId) : null;
    const opinions = (token && token.opinions && typeof token.opinions === "object") ? token.opinions : {};
    const note = $("council-note");
    if (note) {
      if (token) {
        const d = token.decision || {};
        note.textContent = "Reviewing " + (token.symbol || "market") + ". Allocator call: " + sentenceCase(d.label || "awaiting review") + ".";
      } else if (snap) {
        note.textContent = "No market is selected yet.";
      } else {
        note.textContent = "Loading the latest opinions.";
      }
    }
    const cards = [];
    for (const agent of agents) {
      cards.push(agentCard(agent, token ? opinions[agent.id] : null, token));
    }
    clearChildrenAndSet(host, cards);
  }

  // ──────────────────────────────────────────────────────────────────
  //  Decision ledger — right rail
  // ──────────────────────────────────────────────────────────────────
  const LEDGER_CHIP_LABELS = { all: "All", decision: "Decisions", entry: "Entries", exit: "Exits", fee: "Fees", rejected: "Rejected", system: "System" };

  function eventTone(ev) {
    const type = ev.type;
    const level = ev.level;
    const action = String(ev.action || "").toUpperCase();
    if (type === "entry") return "pos";
    if (type === "exit") return level === "negative" ? "neg" : "pos";
    if (type === "rejected") return "warn";
    if (type === "fee") return "neutral";
    if (type === "system") return level === "negative" ? "neg" : (level === "warning" ? "warn" : "neutral");
    if (type === "decision") {
      if (action === "ENTER") return "pos";
      if (action === "EXIT") return "warn";
      if (action === "REJECT" || action === "STALE") return "warn";
      if (action === "HOLD") return "pos";
      return "neutral";
    }
    return "neutral";
  }

  function eventBadge(ev) {
    return TYPE_LABEL[ev.type] || sentenceCase(ev.type || "Event");
  }

  function syncLedgerChips() {
    const events = S.snapshot && Array.isArray(S.snapshot.ledger) ? S.snapshot.ledger : [];
    const counts = { all: events.length, decision: 0, entry: 0, exit: 0, fee: 0, rejected: 0, system: 0 };
    events.forEach((e) => { if (Object.prototype.hasOwnProperty.call(counts, e.type)) counts[e.type] += 1; });
    document.querySelectorAll("#ledger-filters [data-ledger-filter]").forEach((btn) => {
      const key = btn.dataset.ledgerFilter;
      const active = key === S.ledgerFilter;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      clear(btn);
      btn.appendChild(document.createTextNode(LEDGER_CHIP_LABELS[key] || key));
      btn.appendChild(el("span", { class: "chip-n", text: String(counts[key] || 0) }));
    });
  }

  function ledgerEventRow(ev, isNew) {
    const tone = eventTone(ev);
    const id = String(ev.id || "");
    const expanded = S.expanded.has(id);
    const message = String(ev.message || "");
    const time = fmtClock(ev.ts);

    const head = el("button", {
      class: "ev-head", type: "button", dataset: { evToggle: id, evFocus: "head" },
      "aria-expanded": expanded ? "true" : "false",
      title: "Expand or collapse this event",
    },
      el("span", { class: "ev-badge", text: eventBadge(ev) }),
      el("span", { class: "ev-title", text: ev.title || (TYPE_LABEL[ev.type] || "Event") }),
      el("time", { class: "ev-time", text: time, title: isoTitle(ev.ts) })
    );

    const meta = el("div", { class: "ev-meta" });
    if (ev.agent) meta.appendChild(el("span", { class: "ev-agent" }, "Agent ", el("b", { text: ev.agent })));
    if (ev.symbol) {
      meta.appendChild(el("span", { class: "ev-agent", text: [ev.symbol, ev.chain ? chainLabel(ev.chain) : null].filter(Boolean).join(", ") }));
    }
    if (ev.amount !== null && ev.amount !== undefined && Number.isFinite(Number(ev.amount))) {
      meta.appendChild(el("span", { class: "ev-amt", text: signedUsd(ev.amount) }));
    }
    const long = message.length > 120;
    if (long) {
      meta.appendChild(el("button", {
        class: "ev-more", type: "button", dataset: { evToggle: id, evFocus: "more" },
        "aria-expanded": expanded ? "true" : "false",
        text: expanded ? "Show less" : "Show more",
      }));
    }

    const body = [head, el("p", { class: "ev-msg", text: message }), meta];
    return el("article", {
      class: "ev is-" + tone + (expanded ? " is-open" : "") + (isNew ? " is-new" : ""),
      dataset: { evId: id, evType: String(ev.type || "") },
    }, body);
  }

  function ledgerEmpty(title, text) {
    return el("div", { class: "ledger-empty" }, el("b", { text: title }), text);
  }

  function renderLedger() {
    syncLedgerChips();
    const list = $("ledger-list");
    const countNode = $("ledger-count");
    const sessNode = $("ledger-session");
    const snap = S.snapshot;
    if (sessNode) {
      const sess = snap && snap.session;
      if (!sess) sessNode.textContent = "Session —";
      else {
        const state = sess.status === "stopped" ? "stopped" : (snap.meta && snap.meta.paused ? "paused" : "active");
        sessNode.textContent = sessionLabel(sess.index) + ", " + state;
      }
    }
    if (!list) return;
    list.setAttribute("aria-busy", "false");
    if (!snap) {
      clearChildrenAndSet(list, ledgerEmpty(S.loadFailed ? "Desk unreachable" : "Connecting…", S.loadFailed ? "The ledger appears when the local server answers." : "Waiting for the first snapshot."));
      if (countNode) countNode.textContent = "0";
      return;
    }

    const events = snap.ledger || [];
    const filter = S.ledgerFilter;
    const filtered = filter === "all" ? events : events.filter((e) => e.type === filter);
    const shown = filtered.slice(0, RAIL_CAP);
    const firstRender = !S.ledgerInit;
    const newIds = new Set();
    if (!firstRender) {
      for (const ev of shown) {
        if (ev && ev.id && !S.seen.has(ev.id)) newIds.add(String(ev.id));
      }
    }

    const active = document.activeElement;
    let focusEvId = null, focusKind = null;
    if (active && list.contains(active)) {
      const holder = active.closest("[data-ev-id]");
      if (holder) focusEvId = holder.dataset.evId;
      focusKind = active.dataset ? active.dataset.evFocus : null;
    }
    const prevTop = list.scrollTop;

    clear(list);
    if (!events.length) {
      list.appendChild(ledgerEmpty("No ledger events yet", "Every scan, decision, rejection, fee and fill will be recorded here."));
    } else if (!filtered.length) {
      const label = (LEDGER_CHIP_LABELS[filter] || filter).toLowerCase();
      list.appendChild(ledgerEmpty("No " + label + " events yet", "Switch the filter to see the rest of the record."));
    } else {
      const frag = document.createDocumentFragment();
      const nowMs = Date.now();
      for (const ev of shown) {
        if (!ev || typeof ev !== "object") continue;
        const id = String(ev.id || "");
        const fresh = !firstRender && newIds.has(id) && !REDUCED_MOTION && (nowMs - num(ev.ts, 0) * 1000 < 120000);
        frag.appendChild(ledgerEventRow(ev, fresh));
      }
      list.appendChild(frag);
    }

    for (const ev of events) if (ev && ev.id) S.seen.add(String(ev.id));
    if (S.seen.size > 2500) S.seen = new Set(events.map((e) => String(e.id)));
    S.ledgerInit = true;

    if (countNode) {
      countNode.textContent = filtered.length > RAIL_CAP ? RAIL_CAP + " / " + filtered.length : String(filtered.length);
      const total = num(snap.counters && snap.counters.events_total, events.length);
      countNode.title = filtered.length + " matching " + plural(filtered.length, "event") + " in the snapshot (showing newest " + shown.length + "); " + total + " recorded this session.";
    }

    list.scrollTop = prevTop;
    if (focusEvId) {
      const articles = list.querySelectorAll("[data-ev-id]");
      for (const art of articles) {
        if (art.dataset.evId !== focusEvId) continue;
        const buttons = art.querySelectorAll("[data-ev-focus]");
        for (const b of buttons) {
          if (b.dataset.evFocus === focusKind) { b.focus({ preventScroll: true }); break; }
        }
        break;
      }
    }
  }

  function toggleLedgerEvent(id) {
    const list = $("ledger-list");
    if (!list) return;
    let article = null;
    for (const node of list.querySelectorAll(".ev[data-ev-id]")) {
      if (node.dataset.evId === id) { article = node; break; }
    }
    if (!article) return;
    const open = !article.classList.contains("is-open");
    article.classList.toggle("is-open", open);
    article.querySelectorAll("[data-ev-toggle]").forEach((b) => b.setAttribute("aria-expanded", open ? "true" : "false"));
    const more = article.querySelector(".ev-more");
    if (more) more.textContent = open ? "Show less" : "Show more";
    if (open) {
      S.expanded.add(id);
      if (S.expanded.size > 240) {
        const oldest = S.expanded.values().next().value;
        S.expanded.delete(oldest);
      }
    } else {
      S.expanded.delete(id);
    }
  }

  // ──────────────────────────────────────────────────────────────────
  //  Full ledger dialog (fetch, filter, search, export)
  // ──────────────────────────────────────────────────────────────────
  function exportUrl(format) {
    let url = "/api/ledger/export?format=" + encodeURIComponent(format);
    if (S.ld.type && S.ld.type !== "all") url += "&type=" + encodeURIComponent(S.ld.type);
    if (S.ld.session && S.ld.session !== "all") url += "&session_id=" + encodeURIComponent(S.ld.session);
    return url;
  }

  function fullLedgerRows() {
    const search = S.ld.search.trim().toLowerCase();
    const terms = search ? search.split(/\s+/).filter(Boolean) : [];
    return S.ld.events.filter((ev) => {
      if (!ev || typeof ev !== "object") return false;
      if (S.ld.type !== "all" && ev.type !== S.ld.type) return false;
      if (S.ld.session && S.ld.session !== "all" && String(ev.session_id || "") !== S.ld.session) return false;
      if (!terms.length) return true;
      const meta = ev.meta && typeof ev.meta === "object" ? ev.meta : {};
      const haystack = [ev.title, ev.message, ev.agent, ev.symbol, ev.action, ev.type, ev.chain, ev.id, meta.reason_code, meta.code, meta.stage, meta.fee_kind]
        .filter((x) => x !== null && x !== undefined).join(" ").toLowerCase();
      return terms.every((t) => haystack.indexOf(t) !== -1);
    });
  }

  function fullMetaLine(ev) {
    const bits = [];
    const meta = ev.meta && typeof ev.meta === "object" ? ev.meta : {};
    if (ev.action) bits.push(String(ev.action));
    const executed = meta.executed !== undefined && meta.executed !== null ? meta.executed : ev.executed;
    if (executed !== undefined && executed !== null) bits.push(executed ? "executed" : "logged only");
    if (meta.conviction !== undefined && meta.conviction !== null && Number.isFinite(Number(meta.conviction))) bits.push("conviction " + signed(meta.conviction, 1));
    if (meta.allocation !== undefined && Number.isFinite(Number(meta.allocation))) bits.push("debit " + usd(meta.allocation));
    if (meta.fee !== undefined && Number.isFinite(Number(meta.fee))) bits.push("fee " + usd(meta.fee));
    if (meta.pnl !== undefined && Number.isFinite(Number(meta.pnl))) bits.push("P&L " + signedUsd(meta.pnl));
    if (meta.code) bits.push("code " + String(meta.code));
    if (meta.stage) bits.push("stage " + String(meta.stage));
    if (meta.fee_kind) bits.push(String(meta.fee_kind) + " fee");
    if (ev.type === "fee" && meta.rate !== undefined) bits.push((num(meta.rate) * 100).toFixed(2) + "% rate");
    return bits.join(", ");
  }

  function sessionSelectOptions() {
    const snap = S.snapshot;
    const out = [];
    if (!snap) return out;
    const seen = new Set();
    const cur = snap.session && typeof snap.session === "object" ? snap.session : null;
    if (cur && cur.id) {
      const id = String(cur.id);
      seen.add(id);
      out.push({ id, index: Math.max(1, Math.round(num(cur.index, 1))), current: true, stopped: cur.status === "stopped" });
    }
    const recs = (Array.isArray(snap.sessions) ? snap.sessions.slice() : [])
      .filter((r) => r && typeof r === "object")
      .sort((a, b) => num(b.index, 0) - num(a.index, 0));
    for (const r of recs) {
      const id = String(r.id || "");
      if (!id || seen.has(id)) continue;
      seen.add(id);
      out.push({ id, index: Math.max(1, Math.round(num(r.index, 1))), current: false, stopped: r.status !== "active" });
    }
    return out;
  }

  function syncFullLedgerSessionOptions() {
    const sel = $("full-ledger-session");
    if (!sel) return;
    const opts = sessionSelectOptions();
    const sig = JSON.stringify(opts);
    if (sig !== S.ld.sessionSig) {
      S.ld.sessionSig = sig;
      clear(sel);
      sel.appendChild(el("option", { value: "all", text: "All sessions" }));
      for (const o of opts) {
        const label = "Session #" + o.index + (o.current ? " (current)" : (o.stopped ? " (stopped)" : ""));
        sel.appendChild(el("option", { value: o.id, text: label }));
      }
    }
    if (S.ld.session !== "all" && !opts.some((o) => o.id === S.ld.session)) S.ld.session = "all";
    if (sel.value !== S.ld.session) sel.value = S.ld.session;
  }

  function syncFullLedgerChrome() {
    const ld = S.ld;
    syncFullLedgerSessionOptions();
    const select = $("full-ledger-type");
    const search = $("full-ledger-search");
    if (select && select.value !== ld.type) select.value = ld.type;
    if (search && search.value !== ld.search) search.value = ld.search;
    ["csv", "jsonl", "json"].forEach((fmt) => {
      const a = $("export-" + fmt);
      if (!a) return;
      a.setAttribute("href", exportUrl(fmt));
      a.classList.toggle("is-busy", ld.loading);
      a.setAttribute("aria-disabled", ld.loading ? "true" : "false");
      const typeText = ld.type === "all" ? "" : (LEDGER_CHIP_LABELS[ld.type] || ld.type).toLowerCase() + " events";
      const scopeText = ld.session === "all" ? "all sessions" : "this session";
      const what = typeText ? typeText + " in " + scopeText : (ld.session === "all" ? "all ledger events" : "this session's ledger events");
      a.title = "Download " + what + " as " + fmt.toUpperCase() + " (search is not applied to exports)";
    });
    const refresh = $("full-ledger-refresh");
    if (refresh) {
      refresh.disabled = ld.loading;
      refresh.classList.toggle("is-busy", ld.loading);
      const use = refresh.querySelector("use");
      if (use) use.classList.toggle("spin", ld.loading);
    }
    const summary = $("full-ledger-summary");
    if (summary) {
      summary.classList.remove("is-warn", "is-neg");
      if (ld.error) {
        summary.textContent = "Could not load the ledger: " + ld.error;
        summary.classList.add("is-neg");
      } else if (ld.loading) {
        summary.textContent = ld.events.length ? "Refreshing ledger\u2026" : "Loading ledger from disk\u2026";
      } else {
        const matched = fullLedgerRows().length;
        const sessionFiltered = ld.session !== "all";
        const bits = [matched + " of " + ld.events.length + " loaded " + plural(ld.events.length, "event") + " shown"];
        const scope = sessionFiltered ? " in this session" : " on disk";
        if (ld.total > ld.events.length) bits.push(ld.total + " recorded" + scope + " (showing newest " + ld.events.length + ")");
        else bits.push(ld.total + " recorded" + scope);
        if (sessionFiltered && ld.recordedTotal > ld.total) bits.push(ld.recordedTotal + " across all sessions");
        if (ld.search.trim()) bits.push("search is not applied to exports");
        if (ld.dirty) { bits.push("new events on the rail \u2014 press Refresh"); summary.classList.add("is-warn"); }
        summary.textContent = bits.join("; ");
      }
    }
  }

  function fullLedgerTable(rows) {
    const headRow = el("tr", {},
      el("th", { scope: "col", text: "Time (local)" }),
      el("th", { scope: "col", text: "Type" }),
      el("th", { scope: "col", text: "Event" }),
      el("th", { scope: "col", text: "Agent" }),
      el("th", { scope: "col", text: "Token" }),
      el("th", { scope: "col", text: "Amount" })
    );
    const tbody = el("tbody");
    const showSession = S.ld.session === "all";
    for (const ev of rows) {
      const tone = eventTone(ev);
      const toneClass = tone === "pos" ? " t-pos" : (tone === "neg" ? " t-neg" : (tone === "warn" ? " t-warn" : " t-muted"));
      const metaLine = fullMetaLine(ev);
      tbody.appendChild(el("tr", { dataset: { evId: String(ev.id || "") } },
        el("td", { class: "f-time", title: isoTitle(ev.ts) },
          fmtClock(ev.ts, true),
          showSession && ev.session_index !== null && ev.session_index !== undefined
            ? el("span", { class: "f-sess", text: "Session #" + Math.max(1, Math.round(num(ev.session_index, 1))) })
            : null
        ),
        el("td", { class: "f-type" }, el("span", { class: "f-type-text" + toneClass, text: TYPE_LABEL[ev.type] || String(ev.type || "?") })),
        el("td", {},
          el("div", { class: "f-title", text: ev.title || "Event" }),
          ev.message ? el("div", { class: "f-msg", text: ev.message }) : null,
          metaLine ? el("div", { class: "f-sub", text: metaLine }) : null
        ),
        el("td", { text: ev.agent || "\u2014" }),
        el("td", { text: ev.symbol ? ev.symbol + (ev.chain ? ", " + chainLabel(ev.chain) : "") : "\u2014" }),
        el("td", { class: "f-amt" + (Number(ev.amount) > 0 ? " t-pos" : (Number(ev.amount) < 0 ? " t-neutral" : " t-muted")), text: ev.amount === null || ev.amount === undefined || !Number.isFinite(Number(ev.amount)) ? "\u2014" : signedUsd(ev.amount) })
      ));
    }
    return el("table", { class: "ftable", "aria-label": "Full decision ledger" }, el("thead", {}, headRow), tbody);
  }

  function renderFullLedger(scrollTopZero) {
    if (!S.ld.open) { syncFullLedgerChrome(); return; }
    syncFullLedgerChrome();
    const body = $("full-ledger-body");
    if (!body) return;
    const ld = S.ld;
    const rows = fullLedgerRows();
    const prevTop = scrollTopZero ? 0 : body.scrollTop;
    if (ld.loading && !ld.events.length) {
      clearChildrenAndSet(body, el("div", { class: "f-empty" }, el("b", { text: "Loading the ledger\u2026" }), "Reading every recorded event from the local desk."));
    } else if (ld.error && !ld.events.length) {
      clearChildrenAndSet(body, el("div", { class: "f-empty" },
        el("b", { text: "Could not load the ledger" }),
        ld.error,
        el("div", { style: { "margin-top": "12px" } }, el("button", { class: "btn btn-outline btn-sm", type: "button", dataset: { fullLedgerRetry: "1" }, text: "Try again" }))
      ));
    } else if (!ld.events.length) {
      clearChildrenAndSet(body, el("div", { class: "f-empty" }, el("b", { text: "No ledger events yet" }), "The desk records every scan, decision, rejection, fee and fill here from the moment it starts."));
    } else if (!rows.length) {
      clearChildrenAndSet(body, el("div", { class: "f-empty" }, el("b", { text: "No events match these filters" }), "Try another session or type, clear the search, or refresh the ledger."));
    } else {
      clearChildrenAndSet(body, fullLedgerTable(rows));
    }
    body.scrollTop = prevTop;
  }

  async function loadFullLedger() {
    const ld = S.ld;
    const seq = ++ld.requestSeq;
    ld.loading = true;
    ld.error = null;
    renderFullLedger(false);
    try {
      const sessionParam = ld.session !== "all" ? "&session_id=" + encodeURIComponent(ld.session) : "";
      const data = await apiGet("/api/ledger?limit=" + FULL_LEDGER_LIMIT + sessionParam, 10000);
      if (seq !== ld.requestSeq) return;
      tidyDeep(data);
      ld.events = Array.isArray(data.events) ? data.events : [];
      ld.total = num(data.total, ld.events.length);
      ld.recordedTotal = num(data.recorded_total, ld.total);
      ld.loadedAt = ld.events.length ? num(ld.events[0].ts, 0) : 0;
      ld.loaded = true;
      ld.dirty = false;
      ld.loading = false;
      renderFullLedger(true);
    } catch (err) {
      if (seq !== ld.requestSeq) return;
      ld.loading = false;
      ld.error = err.message || "Request failed";
      renderFullLedger(false);
    }
  }

  function openFullLedger(sessionId) {
    const dlg = $("dlg-ledger");
    if (!dlg) return;
    const wanted = typeof sessionId === "string" && sessionId ? sessionId : "all";
    S.ld.open = true;
    S.ld.type = "all";
    S.ld.search = "";
    S.ld.session = wanted;
    syncFullLedgerSessionOptions();
    if (S.ld.session !== wanted) S.ld.session = "all";
    const select = $("full-ledger-type");
    const sessionSel = $("full-ledger-session");
    const search = $("full-ledger-search");
    if (select) select.value = "all";
    if (sessionSel) sessionSel.value = S.ld.session;
    if (search) search.value = "";
    if (!dlg.open) dlg.showModal();
    loadFullLedger();
  }

  // ──────────────────────────────────────────────────────────────────
  //  Rules dialog
  // ──────────────────────────────────────────────────────────────────
  function renderRules(rules, agents) {
    const host = $("rules-list");
    if (host) {
      clear(host);
      if (!rules || !rules.length) {
        host.appendChild(el("p", { class: "fine", text: "Loading the desk mandate\u2026" }));
      } else {
        for (const rule of rules) {
          host.appendChild(el("article", { class: "rule-card" },
            el("div", { class: "rule-label", text: rule.label || rule.key || "Rule" }),
            el("div", { class: "rule-value", text: rule.value || "" }),
            el("p", { class: "rule-detail", text: rule.detail || "" })
          ));
        }
      }
    }
    const ahost = $("rules-agents");
    if (ahost) {
      clear(ahost);
      if (!agents || !agents.length) {
        ahost.appendChild(el("p", { class: "fine", text: "Loading the eight-agent roster\u2026" }));
      } else {
        for (const agent of agents) {
          ahost.appendChild(el("div", { class: "rule-agent" },
            el("div", { class: "rule-agent-head" },
              el("span", { class: "rule-agent-name", text: agent.name || agent.id }),
              agent.role ? el("span", { class: "rule-agent-role", text: agent.role }) : null
            ),
            el("p", { class: "rule-agent-desc", text: agent.description || "" })
          ));
        }
      }
    }
  }

  async function openRules() {
    const dlg = $("dlg-rules");
    if (!dlg) return;
    const haveSnap = !!(S.snapshot && Array.isArray(S.snapshot.rules) && S.snapshot.rules.length && Array.isArray(S.snapshot.agents) && S.snapshot.agents.length);
    if (haveSnap) renderRules(S.snapshot.rules, S.snapshot.agents);
    else if (S.rulesCache) renderRules(S.rulesCache.rules, S.rulesCache.agents);
    else renderRules(null, null);
    if (!dlg.open) dlg.showModal();
    if (!haveSnap) {
      try {
        const data = await apiGet("/api/rules", 7000);
        tidyDeep(data);
        S.rulesCache = data;
        renderRules(data.rules, data.agents);
      } catch (err) {
        const host = $("rules-list");
        if (host) {
          clear(host);
          host.appendChild(el("p", { class: "fine", text: "Could not load the rules from the desk: " + (err.message || "unknown error") + "." }));
        }
      }
    }
  }

  // ──────────────────────────────────────────────────────────────────
  //  Toasts + confirmation dialog
  // ──────────────────────────────────────────────────────────────────
  function toast(message, tone) {
    const host = $("toasts");
    if (!host) return;
    const toneClass = tone === "pos" ? "is-pos" : (tone === "neg" ? "is-neg" : "is-info");
    const node = el("div", { class: "toast " + toneClass }, el("span", { text: tidyText(message) }));
    host.appendChild(node);
    S.toasts.push(node);
    while (S.toasts.length > 4) {
      const old = S.toasts.shift();
      if (old && old.parentNode) old.parentNode.removeChild(old);
    }
    setTimeout(function () {
      node.classList.add("is-leaving");
      setTimeout(function () {
        if (node.parentNode) node.parentNode.removeChild(node);
        S.toasts = S.toasts.filter((t) => t !== node);
      }, 240);
    }, 4800);
  }

  function confirmLi(text) { return el("li", { text }); }

  function openConfirm(cfg) {
    const dlg = $("dlg-confirm");
    if (!dlg) return;
    S.confirm = cfg;
    setText("confirm-title", cfg.title || "Are you sure?");
    clearChildrenAndSet($("confirm-body"), cfg.body || []);
    const ok = $("confirm-ok");
    const cancel = $("confirm-cancel");
    ok.textContent = cfg.okLabel || "Confirm";
    ok.className = "btn " + (cfg.okClass || "btn-accent");
    ok.disabled = false;
    cancel.textContent = cfg.cancelLabel || "Cancel";
    cancel.disabled = false;
    if (dlg.open) dlg.close();
    dlg.showModal();
    cancel.focus();
  }

  function closeConfirmDialog() {
    const dlg = $("dlg-confirm");
    if (!dlg || !dlg.open) return;
    if (S.confirm && S.confirm.busy) return;
    dlg.close();
  }

  async function onConfirmOk() {
    const dlg = $("dlg-confirm");
    const cfg = S.confirm;
    if (!dlg || !cfg || cfg.busy) return;
    cfg.busy = true;
    const ok = $("confirm-ok");
    const cancel = $("confirm-cancel");
    const label = cfg.okLabel || "Confirm";
    ok.disabled = true;
    cancel.disabled = true;
    ok.textContent = cfg.busyLabel || "Working\u2026";
    try {
      await cfg.onConfirm();
      if (dlg.open) dlg.close();
    } catch (err) {
      const message = (err && err.message) || "Unknown error";
      toast((cfg.errorPrefix || "Action failed") + ": " + message, "neg", "alert");
      if (err && (err.code === "stale_quote" || err.code === "not_found" || err.code === "no_token" || err.code === "session_stopped" || err.code === "session_active")) {
        if (dlg.open) dlg.close();
        refreshState(false);
      }
    } finally {
      cfg.busy = false;
      ok.disabled = false;
      cancel.disabled = false;
      ok.textContent = label;
    }
  }

  // ──────────────────────────────────────────────────────────────────
  //  Operator actions
  // ──────────────────────────────────────────────────────────────────
  async function doRun() {
    if (S.runRequested || !S.snapshot || sessionIsStopped()) return;
    const meta = S.snapshot.meta || {};
    S.runRequested = true;
    S.runRequestedAt = Date.now();
    S.runBaseline = { cycle: num(meta.cycle_number, 0), last: meta.last_cycle_at === undefined ? null : meta.last_cycle_at };
    renderControls();
    tickClocks();
    try {
      const data = await apiPost("/api/control", { action: "run" });
      if (data.note) toast(data.note, "info", "i-refresh");
      if (data.state) applyControlSnapshot(data.state);
      // With a live stream the next snapshot clears the pending state; polling-only clients catch it on the next poll.
    } catch (err) {
      S.runRequested = false;
      renderControls();
      tickClocks();
      toast("Could not request a cycle: " + (err.message || "unknown error"), "neg", "alert");
    }
  }

  async function togglePause() {
    const snap = S.snapshot;
    if (!snap || S.busy.has("pause") || sessionIsStopped()) return;
    const wasPaused = !!snap.meta.paused;
    S.busy.add("pause");
    renderControls();
    renderBanners();
    try {
      const data = await apiPost("/api/control", { action: wasPaused ? "resume" : "pause" });
      if (data.state) applyControlSnapshot(data.state);
      toast(wasPaused ? "Desk resumed. The next scan starts immediately." : "Desk paused. Scheduled scans are on hold.", wasPaused ? "pos" : "info", wasPaused ? "i-play" : "i-pause");
    } catch (err) {
      toast("Could not " + (wasPaused ? "resume" : "pause") + " the desk: " + (err.message || "unknown error"), "neg", "alert");
    } finally {
      S.busy.delete("pause");
      renderControls();
      renderBanners();
    }
  }

  function resetSessionClientState() {
    S.expanded = new Set();
    S.seen = new Set();
    S.ledgerInit = false;
    S.sessionOpen = new Set();
    const nextSeq = (S.sessionDetail && S.sessionDetail.requestSeq ? S.sessionDetail.requestSeq : 0) + 1;
    S.sessionDetail = { loading: false, loaded: false, error: null, records: [], requestSeq: nextSeq };
    S.runRequested = false;
    S.runBaseline = null;
    S.ld.events = [];
    S.ld.total = 0;
    S.ld.recordedTotal = 0;
    S.ld.loaded = false;
    S.ld.dirty = false;
    S.ld.loadedAt = 0;
    S.ld.session = "all";
    S.ld.sessionSig = "";
    if (S.ld.open) {
      S.ld.requestSeq += 1;
      S.ld.loading = false;
    }
  }

  function resetClientStateAfterReset() {
    resetSessionClientState();
    S.userSelected = false;
    S.pendingFocusToken = null;
  }

  function askStopSession() {
    const snap = S.snapshot;
    if (!snap || sessionIsStopped() || S.busy.has("stop_session")) return;
    const sess = currentSession() || {};
    const label = sessionLabel(sess.index);
    const openCount = Array.isArray(snap.positions) ? snap.positions.length : 0;
    const feePct = (num(snap.account && snap.account.fee_rate, 0.0025) * 100).toFixed(2) + "%";
    openConfirm({
      type: "stop_session",
      title: "Stop " + label + "?",
      body: [
        el("p", {}, "This stops trading for ", el("b", { text: label }), " and records it in session history. Scheduled scans stay off until you start a new session."),
        el("ul", {},
          openCount > 0
            ? confirmLi(openCount + " open " + plural(openCount, "position") + (openCount === 1 ? " is" : " are") + " settled at the last observed " + (openCount === 1 ? "mark" : "marks") + " with the standard " + feePct + " exit fee. Stale or closed-market quotes use the last observed mark.")
            : confirmLi("No open positions need settling."),
          confirmLi("Stopping is final for this session. Logs, closed trades and session history are kept.")
        ),
      ],
      okLabel: "Stop session",
      okClass: "btn-danger",
      busyLabel: "Stopping…",
      errorPrefix: "Stop failed",
      onConfirm: async function () {
        S.busy.add("stop_session");
        renderControls();
        renderBanners();
        try {
          const data = await apiPost("/api/control", { action: "stop_session", confirm: true });
          if (data.state) applyControlSnapshot(data.state);
          else refreshState(false);
          const after = currentSession();
          toast((after ? sessionLabel(after.index) : "Session") + " stopped and recorded in session history. Logs and history are kept.", "info", "i-stop");
        } finally {
          S.busy.delete("stop_session");
          renderControls();
          renderBanners();
        }
      },
    });
  }

  function newSessionBounds() {
    const snap = S.snapshot || {};
    const cfg = snap.config || {};
    const acc = snap.account || {};
    const sess = currentSession() || {};
    const min = num(cfg.stop_loss_min_pct, 1);
    const max = num(cfg.stop_loss_max_pct, 50);
    const dflt = clamp(num(cfg.stop_loss_pct, num(acc.stop_loss_pct, 25)), min, max);
    const last = clamp(num(sess.stop_loss_pct, num(acc.stop_loss_pct, dflt)), min, max);
    return { min, max, dflt, prefill: last };
  }

  function setNewSessionError(message) {
    const node = $("new-session-error");
    const input = $("new-session-stop");
    if (node) {
      node.textContent = message || "";
      node.hidden = !message;
    }
    if (input) {
      if (message) input.setAttribute("aria-invalid", "true");
      else input.removeAttribute("aria-invalid");
    }
  }

  function syncNewSessionHint() {
    const hint = $("new-session-hint");
    const input = $("new-session-stop");
    if (!hint || !input) return;
    const b = newSessionBounds();
    const raw = Number(input.value);
    let text = "Allowed: " + fmtStopPct(b.min) + "% to " + fmtStopPct(b.max) +
      "% below entry. Default " + fmtStopPct(b.dflt) + "%.";
    if (Number.isFinite(raw) && raw >= b.min && raw <= b.max) {
      const shown = Math.round(raw * 10000) / 10000;
      text += " A " + fmtStopPct(shown) + "% stop on a $1.00 entry sits at " + fmtPrice(1 - shown / 100) + ".";
    }
    hint.textContent = text;
  }

  function openNewSessionDialog() {
    const snap = S.snapshot;
    if (!snap || !sessionIsStopped() || S.busy.has("new_session")) return;
    const dlg = $("dlg-new-session");
    if (!dlg) return;
    const b = newSessionBounds();
    const input = $("new-session-stop");
    if (input) {
      input.min = fmtStopPct(b.min);
      input.max = fmtStopPct(b.max);
      input.step = "0.1";
      input.value = fmtStopPct(b.prefill);
    }
    setNewSessionError("");
    syncNewSessionHint();
    if (dlg.open) dlg.close();
    dlg.showModal();
    if (input) {
      input.focus();
      if (input.select) input.select();
    }
  }

  function closeNewSessionDialog() {
    const dlg = $("dlg-new-session");
    if (!dlg || !dlg.open) return;
    if (S.busy.has("new_session")) return;
    dlg.close();
  }

  function readNewSessionStop() {
    const b = newSessionBounds();
    const input = $("new-session-stop");
    const raw = input ? String(input.value || "").trim() : "";
    if (!raw) return { error: "Enter a stop-loss percentage." };
    const value = Number(raw);
    if (!Number.isFinite(value)) return { error: "Stop-loss must be a number." };
    if (value < b.min - 1e-9 || value > b.max + 1e-9) {
      return { error: "Stop-loss must be between " + fmtStopPct(b.min) + "% and " + fmtStopPct(b.max) + "% below entry." };
    }
    return { pct: Math.round(value * 10000) / 10000 };
  }

  function submitNewSession(ev) {
    if (ev && ev.preventDefault) ev.preventDefault();
    if (S.busy.has("new_session")) return;
    const check = readNewSessionStop();
    if (check.error) {
      setNewSessionError(check.error);
      const input = $("new-session-stop");
      if (input) input.focus();
      return;
    }
    setNewSessionError("");
    startNewSession(check.pct);
  }

  async function startNewSession(stopLossPct) {
    const snap = S.snapshot;
    if (!snap || !sessionIsStopped() || S.busy.has("new_session")) return;
    const dlg = $("dlg-new-session");
    const ok = $("new-session-ok");
    const cancel = $("new-session-cancel");
    const okLabel = ok ? (ok.dataset.label || ok.textContent) : "Start session";
    if (ok) { ok.dataset.label = okLabel; ok.disabled = true; ok.textContent = "Starting\u2026"; }
    if (cancel) cancel.disabled = true;
    S.busy.add("new_session");
    setNewSessionError("");
    renderControls();
    renderBanners();
    try {
      const body = { action: "start_session" };
      if (stopLossPct !== undefined && stopLossPct !== null && Number.isFinite(Number(stopLossPct))) {
        body.stop_loss_pct = Number(stopLossPct);
      }
      const data = await apiPost("/api/control", body);
      resetClientStateAfterReset();
      if (dlg && dlg.open) dlg.close();
      if (data.state) applyControlSnapshot(data.state);
      else refreshState(false);
      const after = currentSession();
      const pctUsed = fmtStopPct(after && after.stop_loss_pct, stopLossPct);
      toast((after ? sessionLabel(after.index) : "New session") + " started with $85.00 and a " + pctUsed + "% hard stop. Earlier sessions and logs are kept.", "pos", "i-play");
    } catch (err) {
      const message = (err && err.message) || "Unknown error";
      toast("Could not start a new session: " + message, "neg", "alert");
      if (err && (err.status === 409 || err.code === "session_active")) {
        if (dlg && dlg.open) dlg.close();
        refreshState(false);
      } else {
        setNewSessionError(message);
        const input = $("new-session-stop");
        if (input) input.focus();
      }
    } finally {
      S.busy.delete("new_session");
      if (ok) { ok.disabled = false; ok.textContent = okLabel; }
      if (cancel) cancel.disabled = false;
      renderControls();
      renderBanners();
    }
  }

  function askReset() {
    openConfirm({
      type: "reset",
      title: "Reset the paper account to $85.00?",
      body: [
        el("p", {}, "This clears ", el("b", { text: "all open positions, P&L, fees, recorded sessions and history" }), " and restores the $85.00 virtual balance."),
        el("ul", {},
          confirmLi("Open positions are cleared, not sold — no exit fill or fee is simulated."),
          confirmLi("The ledger, sessions and checkpoint are archived under data/archive/."),
          confirmLi("Session numbering restarts at #1, the stop-loss returns to the default and the desk unpauses and scans again.")
        ),
      ],
      okLabel: "Reset to $85.00",
      okClass: "btn-danger",
      busyLabel: "Resetting…",
      errorPrefix: "Reset failed",
      onConfirm: async function () {
        S.busy.add("reset");
        renderControls();
        try {
          const data = await apiPost("/api/control", { action: "reset", confirm: true });
          if (data.state) {
            resetClientStateAfterReset();
            applySnapshot(data.state, "control");
            renderLedger();
          }
          toast("Paper account reset to $85.00. Prior ledger and sessions were archived; the desk is scanning again.", "pos", "i-check");
        } finally {
          S.busy.delete("reset");
          renderControls();
        }
      },
    });
  }

  function askClosePosition(positionId) {
    const pos = positionById(positionId);
    if (!pos) {
      toast("That position is no longer open. The book has already been updated.", "info", "i-info");
      return;
    }
    if (isClosedMarket(pos)) {
      toast((pos.symbol || "This pair") + " trades on the FX session, which is closed right now — exits resume when it reopens.", "info", "i-info");
      return;
    }
    if (pos.mark_stale) {
      toast("Quote is stale — wait for a fresh mark before closing " + (pos.symbol || "this position") + ".", "neg", "i-alert");
      return;
    }
    const sym = pos.symbol || "token";
    const busyKey = "close:" + positionId;
    openConfirm({
      type: "close",
      positionId,
      title: "Close " + sym + " now?",
      body: [
        el("p", {}, "Sell the full paper position of ", el("b", { text: fmtQty(pos.quantity) + " " + sym }), " at the observed market mark (", el("b", { text: fmtPrice(pos.mark_price) }), "), not at a limit price you choose."),
        el("ul", {},
          confirmLi("Estimated proceeds: " + usd(pos.market_value) + " gross \u2212 " + usd(pos.exit_fee_estimate) + " exit fee = " + usd(pos.net_if_closed) + " net."),
          confirmLi("Estimated P&L at this mark: " + signedUsd(pos.net_pnl_if_closed) + ". The next mark may differ."),
          confirmLi("A " + Math.round(num((S.snapshot && S.snapshot.account && S.snapshot.account.cooldown_sec), 90)) + "-second cooldown starts; " + sym + " cannot be re-entered during it.")
        ),
      ],
      okLabel: "Close position",
      okClass: "btn-danger",
      busyLabel: "Closing\u2026",
      errorPrefix: "Close failed",
      onConfirm: async function () {
        S.busy.add(busyKey);
        renderSlots();
        try {
          const data = await apiPost("/api/positions/close", { position_id: positionId });
          if (data.state) applySnapshot(data.state, "control");
          const cd = Math.round(num(S.snapshot && S.snapshot.account && S.snapshot.account.cooldown_sec, 90));
          toast("Closed " + sym + " at the observed mark. A " + cd + "-second cooldown started.", "pos", "i-check");
        } finally {
          S.busy.delete(busyKey);
          renderSlots();
        }
      },
    });
  }

  // ──────────────────────────────────────────────────────────────────
  //  Selection + orchestration
  // ──────────────────────────────────────────────────────────────────
  function selectToken(id, pin) {
    const token = tokenById(id);
    if (!token) return;
    S.selectedId = id;
    S.userSelected = !!pin;
    S.pendingFocusToken = id;
    renderRadar();
    renderInspector();
    renderCouncil();
  }

  const CHAIN_FILTERS = ["all", "solana", "bsc", "crypto", "forex"];

  function setChain(key) {
    if (CHAIN_FILTERS.indexOf(key) === -1 || key === S.chainFilter) return;
    S.chainFilter = key;
    if (!S.userSelected) S.selectedId = pickAutoToken();
    renderRadar();
    renderInspector();
    renderCouncil();
  }

  function renderAll() {
    renderStatus();
    renderBanners();
    renderControls();
    renderHero();
    renderChart();
    renderSlots();
    renderEnvelope();
    renderHistory();
    renderSessions();
    renderRadar();
    renderInspector();
    renderCouncil();
    renderLedger();
    if (S.ld.open) syncFullLedgerChrome();
  }

  // ──────────────────────────────────────────────────────────────────
  //  Event wiring
  // ──────────────────────────────────────────────────────────────────
  function bindStaticEvents() {
    const rulesBtn = $("btn-rules");
    const runBtn = $("btn-run");
    const pauseBtn = $("btn-pause");
    const stopBtn = $("btn-stop");
    const newSessionBtn = $("btn-new-session");
    const resetBtn = $("btn-reset");
    const openLedgerBtn = $("btn-open-ledger");
    if (rulesBtn) rulesBtn.addEventListener("click", openRules);
    if (runBtn) runBtn.addEventListener("click", doRun);
    if (pauseBtn) pauseBtn.addEventListener("click", togglePause);
    if (stopBtn) stopBtn.addEventListener("click", askStopSession);
    if (newSessionBtn) newSessionBtn.addEventListener("click", openNewSessionDialog);
    if (resetBtn) resetBtn.addEventListener("click", askReset);
    if (openLedgerBtn) openLedgerBtn.addEventListener("click", function () { openFullLedger("all"); });

    const banners = $("banners");
    if (banners) {
      banners.addEventListener("click", function (ev) {
        const btn = ev.target.closest("[data-banner-action]");
        if (!btn || btn.disabled) return;
        const action = btn.dataset.bannerAction;
        if (action === "resume") togglePause();
        else if (action === "new_session") openNewSessionDialog();
        else if (action === "retry") {
          refreshState(true);
          if (!S.source && !S.streamUnsupported) connectStream();
        }
      });
    }

    const sessionsBody = $("sessions-body");
    if (sessionsBody) {
      sessionsBody.addEventListener("click", function (ev) {
        const tradesBtn = ev.target.closest("[data-session-trades]");
        if (tradesBtn) { toggleSessionTrades(tradesBtn.dataset.sessionTrades); return; }
        const ledgerBtn = ev.target.closest("[data-session-ledger]");
        if (ledgerBtn) { openFullLedger(ledgerBtn.dataset.sessionLedger); return; }
        const retryBtn = ev.target.closest("[data-session-retry]");
        if (retryBtn) { ensureSessionDetails(true); return; }
        const inspectBtn = ev.target.closest("[data-history-token]");
        if (inspectBtn) {
          const id = inspectBtn.dataset.historyToken;
          const tok = tokenById(id);
          if (!tok) return;
          if (S.chainFilter !== "all" && tok.chain !== S.chainFilter) {
            S.chainFilter = tok.chain;
            syncChainButtons();
          }
          selectToken(id, true);
          const insp = $("inspector");
          if (insp && insp.scrollIntoView) insp.scrollIntoView({ behavior: REDUCED_MOTION ? "auto" : "smooth", block: "nearest" });
        }
      });
    }

    document.querySelectorAll("[data-chain]").forEach(function (btn) {
      btn.addEventListener("click", function () { setChain(btn.dataset.chain); });
    });

    document.querySelectorAll("[data-equity-mode]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const mode = btn.dataset.equityMode;
        if (CHART_MODES.indexOf(mode) === -1 || mode === S.equityMode) return;
        S.equityMode = mode;
        writePref(PREF_EQUITY_KEY, mode);
        renderChart();
      });
    });

    window.addEventListener("resize", function () {
      if (S.priceRrTimer) clearTimeout(S.priceRrTimer);
      S.priceRrTimer = setTimeout(function () {
        S.priceRrTimer = null;
        drawPriceChart();
      }, 120);
    });

    const historyBody = $("history-body");
    if (historyBody) {
      historyBody.addEventListener("click", function (ev) {
        const btn = ev.target.closest("[data-history-token]");
        if (!btn) return;
        const id = btn.dataset.historyToken;
        const tok = tokenById(id);
        if (!tok) return;
        if (S.chainFilter !== "all" && tok.chain !== S.chainFilter) {
          S.chainFilter = tok.chain;
          syncChainButtons();
        }
        selectToken(id, true);
        const insp = $("inspector");
        if (insp && insp.scrollIntoView) insp.scrollIntoView({ behavior: REDUCED_MOTION ? "auto" : "smooth", block: "nearest" });
      });
    }

    const slotsHost = $("slots");
    if (slotsHost) {
      slotsHost.addEventListener("click", function (ev) {
        const btn = ev.target.closest("[data-close-position]");
        if (btn && !btn.disabled) askClosePosition(btn.dataset.closePosition);
      });
    }

    const radarBody = $("radar-body");
    if (radarBody) {
      radarBody.addEventListener("click", function (ev) {
        const btn = ev.target.closest("button[data-token-id]");
        let id = btn ? btn.dataset.tokenId : null;
        if (!id) {
          const row = ev.target.closest("tr[data-token-id]");
          if (row) id = row.dataset.tokenId;
        }
        if (id) selectToken(id, true);
      });
    }

    const inspector = $("inspector");
    if (inspector) {
      inspector.addEventListener("click", function (ev) {
        const modeBtn = ev.target.closest("[data-price-mode]");
        if (modeBtn) {
          const mode = modeBtn.dataset.priceMode;
          if (CHART_MODES.indexOf(mode) === -1 || mode === S.priceMode) return;
          S.priceMode = mode;
          writePref(PREF_PRICE_KEY, mode);
          S.pendingFocusPriceMode = mode;
          renderInspector();
          return;
        }
        const btn = ev.target.closest("[data-autofollow]");
        if (!btn) return;
        if (!S.userSelected) return; // already following automatically
        S.userSelected = false;
        S.selectedId = pickAutoToken();
        S.pendingFocusAuto = true;
        renderRadar();
        renderInspector();
        renderCouncil();
      });
    }

    document.querySelectorAll("[data-ledger-filter]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const key = btn.dataset.ledgerFilter;
        if (!key || key === S.ledgerFilter) return;
        S.ledgerFilter = key;
        renderLedger();
      });
    });

    const ledgerList = $("ledger-list");
    if (ledgerList) {
      ledgerList.addEventListener("click", function (ev) {
        const t = ev.target.closest("[data-ev-toggle]");
        if (t) toggleLedgerEvent(t.dataset.evToggle);
      });
    }

    // Dialog chrome: close buttons, backdrop click, busy Escape guard.
    document.querySelectorAll("[data-close-dialog]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const dlg = btn.closest("dialog");
        if (!dlg) return;
        if (dlg.id === "dlg-confirm") closeConfirmDialog();
        else if (dlg.id === "dlg-new-session") closeNewSessionDialog();
        else dlg.close();
      });
    });
    document.querySelectorAll("dialog").forEach(function (dlg) {
      dlg.addEventListener("click", function (ev) {
        if (ev.target !== dlg) return;
        if (dlg.id === "dlg-confirm") closeConfirmDialog();
        else if (dlg.id === "dlg-new-session") closeNewSessionDialog();
        else dlg.close();
      });
      dlg.addEventListener("cancel", function (ev) {
        if (dlg.id === "dlg-confirm" && S.confirm && S.confirm.busy) ev.preventDefault();
        if (dlg.id === "dlg-new-session" && S.busy.has("new_session")) ev.preventDefault();
      });
    });

    const confirmCancel = $("confirm-cancel");
    const confirmOk = $("confirm-ok");
    const confirmDlg = $("dlg-confirm");
    if (confirmCancel) confirmCancel.addEventListener("click", closeConfirmDialog);
    if (confirmOk) confirmOk.addEventListener("click", onConfirmOk);
    if (confirmDlg) confirmDlg.addEventListener("close", function () { S.confirm = null; });

    const newSessionForm = $("new-session-form");
    const newSessionCancel = $("new-session-cancel");
    const newSessionStop = $("new-session-stop");
    const newSessionDlg = $("dlg-new-session");
    if (newSessionForm) newSessionForm.addEventListener("submit", submitNewSession);
    if (newSessionCancel) newSessionCancel.addEventListener("click", closeNewSessionDialog);
    if (newSessionStop) {
      newSessionStop.addEventListener("input", function () {
        setNewSessionError("");
        syncNewSessionHint();
      });
    }
    if (newSessionDlg) {
      newSessionDlg.addEventListener("close", function () {
        setNewSessionError("");
        const ok = $("new-session-ok");
        if (ok && !S.busy.has("new_session")) {
          ok.disabled = false;
          ok.textContent = ok.dataset.label || "Start session";
        }
      });
    }

    const ledgerDlg = $("dlg-ledger");
    if (ledgerDlg) {
      ledgerDlg.addEventListener("close", function () {
        S.ld.open = false;
        S.ld.requestSeq += 1;
        S.ld.loading = false;
        if (S.ledgerSearchTimer) { clearTimeout(S.ledgerSearchTimer); S.ledgerSearchTimer = null; }
      });
    }

    const fullType = $("full-ledger-type");
    if (fullType) {
      fullType.addEventListener("change", function () {
        S.ld.type = fullType.value || "all";
        renderFullLedger(true);
      });
    }
    const fullSession = $("full-ledger-session");
    if (fullSession) {
      fullSession.addEventListener("change", function () {
        const next = fullSession.value || "all";
        if (next === S.ld.session) return;
        S.ld.session = next;
        S.ld.events = [];
        S.ld.total = 0;
        S.ld.recordedTotal = 0;
        S.ld.loadedAt = 0;
        loadFullLedger();
      });
    }
    const fullSearch = $("full-ledger-search");
    if (fullSearch) {
      fullSearch.addEventListener("input", function () {
        S.ld.search = fullSearch.value || "";
        if (S.ledgerSearchTimer) clearTimeout(S.ledgerSearchTimer);
        S.ledgerSearchTimer = setTimeout(function () {
          S.ledgerSearchTimer = null;
          if (S.ld.open) renderFullLedger(true);
        }, 140);
      });
    }
    const fullRefresh = $("full-ledger-refresh");
    if (fullRefresh) fullRefresh.addEventListener("click", function () { loadFullLedger(); });
    const fullBody = $("full-ledger-body");
    if (fullBody) {
      fullBody.addEventListener("click", function (ev) {
        if (ev.target.closest("[data-full-ledger-retry]")) loadFullLedger();
      });
    }

    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState !== "visible") return;
      if (!S.source && !S.streamUnsupported) connectStream();
      const quiet = sessionIsPaused() || sessionIsStopped();
      if (!S.streamOpen || (!quiet && Date.now() - S.lastSnapshotAt > 14000)) refreshState(false);
    });
    window.addEventListener("online", function () {
      if (!S.source && !S.streamUnsupported) connectStream();
      refreshState(false);
    });
    window.addEventListener("offline", function () { updateStreamPill(); });
  }

  function init() {
    S.equityMode = readPref(PREF_EQUITY_KEY, CHART_MODES, "line");
    S.priceMode = readPref(PREF_PRICE_KEY, CHART_MODES, "line");
    bindStaticEvents();
    setupChartResize();
    renderAll();
    refreshState(false);
    connectStream();
    if (S.pollTimer) clearInterval(S.pollTimer);
    S.pollTimer = setInterval(pollTick, 3000);
    if (S.clockTimer) clearInterval(S.clockTimer);
    S.clockTimer = setInterval(tickClocks, 1000);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
