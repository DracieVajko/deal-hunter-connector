/*
 * Deal Hunter — Cindy plugin brain.
 *
 * This file is browser-sandbox code. It never touches the engine directly:
 * every call goes to the bundled Node worker (node/worker.cjs), which spawns the
 * Python bridge, which drives the Auto Deal Researcher engine in ./engine.
 *
 *   main.js  --cindy.node.request-->  worker.cjs  --spawn-->  deal_hunter_bridge.py
 *
 * Why the extra hop: the engine is Python with Playwright, so it cannot run in
 * the sandbox; the worker exists to give it a process and a JSON line.
 *
 * The plugin holds no credentials. The only settings are paths (engine, Python
 * interpreter, config file) and a search time limit, all stored in /kv.
 */

const PLUGIN_ID = 'deal-hunter';
const CHANNEL = 'deal-hunter';

/* Path settings: empty string means "let the bridge decide". */
const PATH_KEYS = ['engine_dir', 'python_exe', 'config_file', 'log_level'];

/* Values the plugin applies on top of the engine's config.yaml without ever
 * rewriting it. Every key here exists as an overlay key in the bridge; the two
 * lists are checked against each other by tests/check_manifest.py. */
const OVERRIDE_KEYS = [
  'country',
  'winners',
  'max_sites',
  'pages_per_site',
  'max_rounds',
  'domain',
  'condition_default',
  'llm_mode',
  'llm_endpoint',
  'llm_model',
  'browser_id',
  'browser_headless',
  'cdp_endpoint',
  'shops_enable',
  'shops_disable',
  'detail_enrichment',
  'ranking_fallback',
  'alerts_days',
  'alerts_threshold_pct',
  'watchlist_alert_pct',
  'search_limit',
  'prune_after_days'
];

const INT_KEYS = ['winners', 'max_sites', 'pages_per_site', 'max_rounds',
  'search_timeout_minutes', 'alerts_days', 'search_limit'];
const FLOAT_KEYS = ['alerts_threshold_pct', 'watchlist_alert_pct'];
const NUMERIC_KEYS = INT_KEYS.concat(FLOAT_KEYS);
const LIST_KEYS = ['shops_enable', 'shops_disable'];
const KV_KEYS = PATH_KEYS.concat(['search_timeout_minutes'], OVERRIDE_KEYS);

/* Time budgets. timeoutMs is the silence window (a worker that keeps printing
 * keeps the call alive); maxTotalMs is the hard ceiling the host allows. */
const BUDGET = {
  fast: { timeoutMs: 45000 },
  health: { timeoutMs: 60000, maxTotalMs: 300000 },
  search: { timeoutMs: 120000, maxTotalMs: 900000 }
};

/* Which bridge tool each plugin tool calls, and how long it may take. A tool
 * with `local` runs inside this file instead of the engine (settings writes). */
const TOOLS = {
  deals_status: { bridge: 'status', budget: BUDGET.fast },
  deals_health: { bridge: 'health', budget: BUDGET.health },
  deals_sites: { bridge: 'sites', budget: BUDGET.fast },
  deals_search: { bridge: 'search', budget: BUDGET.search },
  deals_history: { bridge: 'history', budget: BUDGET.fast },
  deals_deal: { bridge: 'deal', budget: BUDGET.fast },
  deals_alerts: { bridge: 'alerts', budget: BUDGET.fast },
  deals_watchlist: { bridge: 'watchlist', budget: BUDGET.fast },
  deals_reports: { bridge: 'reports', budget: BUDGET.fast },
  deals_cache: { bridge: 'cache', budget: BUDGET.fast },
  deals_prices: { bridge: 'prices', budget: BUDGET.fast },
  deals_login: { bridge: 'login', budget: BUDGET.health },
  deals_configure: { local: 'configure', budget: BUDGET.fast }
};

/* Bridge error codes the user can actually act on. Anything else keeps the
 * bridge's own wording and gets no invented hint. */
const HINTS = {
  ENGINE_NOT_FOUND:
    'The engine folder is missing. Check the engine path in this plugin\'s settings; it should contain src/cli/app.py.',
  PYTHON_NOT_FOUND:
    'The Python interpreter could not be started. Set the full path to python.exe in this plugin\'s settings.',
  PYTHON_IMPORT_ERROR:
    'Python is running but the engine\'s libraries are missing. Run: pip install -r engine/requirements.txt',
  MISSING_PROMPT: 'Ask the user what they want to buy, then call deals_search with their words.',
  MISSING_ARGUMENT: 'A required argument is missing. Read the tool schema and pass it; the message names the field.',
  BAD_ARGUMENT: 'An argument value is outside what the tool accepts. The message lists the allowed values.',
  SEARCH_FAILED:
    'The search itself failed. Check deals_health: without a reachable model the engine still searches, but it cannot judge the listings.',
  DEAL_NOT_FOUND:
    'Nothing with that URL is stored. Use deals_history to find the URL as it was saved.',
  TIMEOUT:
    'The engine ran past its time limit. Try again with fewer sites (sites or max_sites), or raise the search time limit in settings.'
};

class PluginError extends Error {
  constructor(code, message, hint) {
    super(message);
    this.code = code;
    this.hint = hint || '';
  }
}

/* ------------------------------------------------------------- settings --- */

async function readSettings() {
  let stored = {};
  try {
    const response = await fetch('/kv');
    const body = await response.json();
    stored = (body && (body.values || body.kv || body)) || {};
  } catch (_) {
    stored = {};
  }
  const settings = { overrides: {} };
  for (const key of KV_KEYS) {
    const value = stored[key];
    if (value === undefined || value === null) {
      if (!LIST_KEYS.includes(key)) settings[key] = '';
      continue;
    }
    if (LIST_KEYS.includes(key)) {
      const list = Array.isArray(value)
        ? value
        : String(value).split(',').map(function (item) { return item.trim(); });
      const clean = list.filter(function (item) { return item; });
      settings[key] = clean;
      if (clean.length) settings.overrides[key] = clean;
      continue;
    }
    const text = String(value).trim();
    settings[key] = text;
    if (OVERRIDE_KEYS.includes(key) && text !== '') settings.overrides[key] = text;
  }
  return settings;
}

/* --------------------------------------------------------------- bridge --- */

/**
 * Call one bridge tool through the Node worker.
 * @param {string} tool bridge tool name, e.g. "search"
 * @param {Record<string, *>} args tool arguments as the bridge expects them
 * @param {{timeoutMs?: number, maxTotalMs?: number}|undefined} budget
 * @param {string|undefined} callId host call id, so cancellation follows the call
 * @returns {Promise<object>} the bridge's data payload
 */
async function callBridge(tool, args, budget, callId) {
  const settings = await readSettings();
  const limits = Object.assign({}, budget || BUDGET.fast);

  // The search ceiling is the user's call, not a constant: a slow local model
  // plus six shops can need real minutes, and the host caps it at 15.
  if (tool === 'search' && settings.search_timeout_minutes) {
    const minutes = Math.min(15, Math.max(1, Number(settings.search_timeout_minutes) || 15));
    limits.maxTotalMs = minutes * 60 * 1000;
  }

  const response = await cindy.node.request({
    method: 'bridge/call',
    params: {
      tool: tool,
      args: args || {},
      settings: settings
    },
    callId: callId,
    cancelWithCall: Boolean(callId),
    timeoutMs: limits.timeoutMs,
    maxTotalMs: limits.maxTotalMs
  });

  if (!response || response.ok !== true) {
    const code = (response && response.code) || 'BRIDGE_FAILED';
    const message = (response && response.message) || 'The Deal Hunter engine did not answer.';
    throw new PluginError(code, message, HINTS[code] || '');
  }

  const result = response.result || {};
  if (result.ok === false) {
    const error = result.error || {};
    const code = error.code || 'BRIDGE_FAILED';
    throw new PluginError(code, error.message || 'The engine reported a failure.', HINTS[code] || '');
  }
  return result.data === undefined ? {} : result.data;
}

/* --------------------------------------------------------- settings I/O --- */

/** Read the raw /kv document so a write never drops keys this file does not own. */
async function readRawKv() {
  try {
    const response = await fetch('/kv');
    const body = await response.json();
    return (body && (body.values || body.kv || body)) || {};
  } catch (_) {
    return {};
  }
}

async function writeRawKv(document) {
  const response = await fetch('/kv', { method: 'PUT', body: JSON.stringify(document) });
  if (!response.ok) throw new PluginError('SETTINGS_WRITE_FAILED', 'Cindy refused the settings write (' + response.status + ').');
}

/**
 * Coerce one incoming settings value, or reject it with a code the agent can act on.
 * @param {string} key one of KV_KEYS
 * @param {*} value what the caller sent
 * @returns {*} the value to store
 */
function coerceSetting(key, value) {
  if (key === 'browser_headless') {
    const text = String(value).toLowerCase().trim();
    if (text === 'true' || text === 'headless') return 'headless';
    if (text === 'false' || text === 'visible') return 'visible';
    if (text === 'default' || text === '') return '';
    throw new PluginError('BAD_SETTING', 'browser_headless must be default, headless or visible.');
  }
  if (key === 'llm_mode') {
    const text = String(value).toLowerCase().trim();
    if (['', 'auto', 'local', 'cloud', 'none'].indexOf(text) === -1) {
      throw new PluginError('BAD_SETTING', 'llm_mode must be auto, local, cloud or none.');
    }
    return text === 'auto' ? '' : text;
  }
  if (key === 'ranking_fallback') {
    const text = String(value).toLowerCase().trim();
    if (['', 'auto', 'off', 'always'].indexOf(text) === -1) {
      throw new PluginError('BAD_SETTING', 'ranking_fallback must be auto, off or always.');
    }
    return text === 'auto' ? '' : text;
  }
  if (key === 'detail_enrichment') {
    const text = String(value).toLowerCase().trim();
    if (['', 'default', 'on', 'off'].indexOf(text) === -1) {
      throw new PluginError('BAD_SETTING', 'detail_enrichment must be default, on or off.');
    }
    return text === 'default' ? '' : text;
  }
  if (key === 'log_level') {
    const text = String(value).toUpperCase().trim();
    if (['', 'WARNING', 'INFO', 'DEBUG'].indexOf(text) === -1) {
      throw new PluginError('BAD_SETTING', 'log_level must be WARNING, INFO or DEBUG.');
    }
    return text;
  }
  if (NUMERIC_KEYS.indexOf(key) !== -1) {
    if (value === '' || value === null || value === undefined) return '';
    const number = Number(value);
    if (!Number.isFinite(number) || number < 0) {
      throw new PluginError('BAD_SETTING', key + ' must be a number of 0 or more.');
    }
    // Counts are whole; percentages may legitimately be fractional (7.5 %).
    return FLOAT_KEYS.indexOf(key) === -1 ? String(Math.floor(number)) : String(number);
  }
  if (LIST_KEYS.indexOf(key) !== -1) {
    const list = Array.isArray(value) ? value : String(value).split(',');
    const seen = [];
    for (const item of list) {
      const name = String(item).trim().toLowerCase();
      if (name && seen.indexOf(name) === -1) seen.push(name);
    }
    return seen;
  }
  return String(value === null || value === undefined ? '' : value).trim();
}

/**
 * deals_configure: write plugin settings. This never touches the engine's
 * config.yaml — every value is applied in memory for the calls that follow.
 */
async function configureTool(args) {
  const patch = {};
  const unknown = [];
  for (const [key, value] of Object.entries(args || {})) {
    if (key === 'reset') continue;
    if (KV_KEYS.indexOf(key) === -1) {
      unknown.push(key);
      continue;
    }
    patch[key] = coerceSetting(key, value);
  }
  if (unknown.length) {
    throw new PluginError(
      'UNKNOWN_SETTING',
      'Unknown setting(s): ' + unknown.join(', ') + '.',
      'Known: ' + KV_KEYS.join(', ') + '.'
    );
  }

  const document = await readRawKv();
  if (args && args.reset) {
    for (const key of Object.keys(patch)) delete document[key];
  } else {
    for (const [key, value] of Object.entries(patch)) {
      if ((LIST_KEYS.indexOf(key) !== -1 && value.length === 0) || value === '') {
        delete document[key];
      } else {
        document[key] = value;
      }
    }
  }
  await writeRawKv(document);

  const settings = await readSettings();
  return {
    saved: patch,
    reset: Boolean(args && args.reset),
    effective: {
      paths: {
        engine_dir: settings.engine_dir,
        python_exe: settings.python_exe,
        config_file: settings.config_file,
        log_level: settings.log_level
      },
      overrides: settings.overrides,
      search_timeout_minutes: settings.search_timeout_minutes
    },
    note: 'Saved. These values apply to the next tool call; config.yaml is never rewritten.'
  };
}

const LOCAL_HANDLERS = { configure: configureTool };

/* ---------------------------------------------------------------- tools --- */

async function runTool(toolName, args, callId) {
  const entry = TOOLS[toolName];
  if (!entry) {
    throw new PluginError(
      'UNKNOWN_TOOL',
      'This plugin has no tool named "' + toolName + '".',
      'Available: ' + Object.keys(TOOLS).join(', ') + '.'
    );
  }
  // A bridge tool gets the argument set the engine expects: no empty strings,
  // no nulls. A plugin-local tool keeps them, because '' is how deals_configure
  // says "remove this setting" (especially with reset).
  const clean = {};
  for (const [key, value] of Object.entries(args || {})) {
    if (value === undefined || value === null) continue;
    if (!entry.local && value === '') continue;
    clean[key] = value;
  }
  if (entry.local) {
    const handler = LOCAL_HANDLERS[entry.local];
    if (!handler) throw new PluginError('UNKNOWN_TOOL', 'No local handler named ' + entry.local + '.');
    return handler(clean, callId);
  }
  return callBridge(entry.bridge, clean, entry.budget, callId);
}

/* --------------------------------------------------------------- wiring --- */

cindy.onHostMessage(async function (msg) {
  if (!msg || msg.type !== 'tool-call') return;

  const callId = msg.callId;
  try {
    const result = await runTool(msg.tool, msg.args || {}, callId);
    cindy.send({ type: 'tool-result', callId: callId, ok: true, result: result });
  } catch (err) {
    const known = err instanceof PluginError;
    cindy.send({
      type: 'tool-result',
      callId: callId,
      ok: false,
      errorCode: known ? err.code : 'INTERNAL',
      message: (err && err.message) || 'Unexpected failure.',
      hint: known ? err.hint : ''
    });
  }
});

/* Settings page talks over BroadcastChannel only; it cannot call the network
 * or the worker by itself, so it asks this file to do it. */
const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel(CHANNEL) : null;

function reply(payload) {
  if (channel) channel.postMessage(payload);
}

if (channel) {
  channel.onmessage = async function (event) {
    const msg = event.data;
    if (!msg || msg.type !== 'settings-request') return;
    const reqId = msg.reqId;

    try {
      if (msg.action === 'status') {
        const data = await callBridge('status', {}, BUDGET.fast);
        reply({ type: 'settings-response', reqId: reqId, ok: true, status: data });
        return;
      }
      if (msg.action === 'health') {
        const data = await callBridge('health', { local: true, cloud: true }, BUDGET.health);
        reply({ type: 'settings-response', reqId: reqId, ok: true, status: data });
        return;
      }
      if (msg.action === 'sites') {
        const data = await callBridge('sites', {}, BUDGET.fast);
        reply({ type: 'settings-response', reqId: reqId, ok: true, status: data });
        return;
      }
      reply({
        type: 'settings-response',
        reqId: reqId,
        ok: false,
        message: 'Unknown settings action: ' + msg.action
      });
    } catch (err) {
      reply({
        type: 'settings-response',
        reqId: reqId,
        ok: false,
        errorCode: (err && err.code) || 'INTERNAL',
        message: (err && err.message) || 'Unexpected failure.',
        hint: (err && err.hint) || ''
      });
    }
  };
}
