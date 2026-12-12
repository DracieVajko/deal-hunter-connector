/*
 * Behavioural test for the plugin brain (main.js) and its settings layer.
 *
 * main.js is browser-sandbox code, so it cannot be imported: it is evaluated in
 * a vm context with stubbed globals (cindy, fetch, BroadcastChannel). The Node
 * worker and the Python bridge are NOT started — their calls are recorded and
 * answered from a table, which is exactly what makes the wiring testable.
 *
 * Run: node plugin/tests/smoke.mjs
 */

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

const HERE = dirname(fileURLToPath(import.meta.url));
const PLUGIN = join(HERE, '..');

let checks = 0;
const failures = [];

function check(condition, message, detail) {
  checks += 1;
  if (!condition) failures.push(message + (detail ? ` — ${detail}` : ''));
}

function stable(value) {
  if (Array.isArray(value)) return '[' + value.map(stable).join(',') + ']';
  if (value && typeof value === 'object') {
    return '{' + Object.keys(value).sort().map((k) => JSON.stringify(k) + ':' + stable(value[k])).join(',') + '}';
  }
  return JSON.stringify(value);
}

function equal(actual, expected, message) {
  const ok = stable(actual) === stable(expected);
  check(ok, message, ok ? '' : `expected ${stable(expected)}, got ${stable(actual)}`);
}

/* ---------------------------------------------------------------- harness --- */

function createHarness(initialKv = {}, nodeResponder = () => ({ ok: true, result: { ok: true, data: {} } })) {
  const state = {
    kv: { ...initialKv },
    toolCallHandler: null,
    sent: [],
    nodeCalls: [],
    broadcasts: [],
    kvWrites: []
  };

  const broadcastChannels = [];
  class FakeBroadcastChannel {
    constructor(name) {
      this.name = name;
      this.onmessage = null;
      broadcastChannels.push(this);
    }
    postMessage(data) {
      state.broadcasts.push(data);
      for (const other of broadcastChannels) {
        if (other !== this && other.onmessage) other.onmessage({ data });
      }
    }
    addEventListener() {}
    removeEventListener() {}
  }

  const context = {
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    JSON,
    Math,
    Date,
    Number,
    String,
    Boolean,
    Object,
    Array,
    Promise,
    Error,
    RegExp,
    encodeURIComponent,
    decodeURIComponent,
    BroadcastChannel: FakeBroadcastChannel,
    fetch: async (url, options) => {
      const method = (options && options.method) || 'GET';
      if (url === '/kv') {
        if (method === 'PUT') {
          state.kvWrites.push(JSON.parse(options.body));
          state.kv = JSON.parse(options.body);
        }
        return { ok: true, json: async () => ({ ...state.kv }) };
      }
      if (String(url).startsWith('cindy-ghost://')) return { ok: true, json: async () => ({}) };
      return { ok: true, json: async () => ({}) };
    },
    cindy: {
      onHostMessage(handler) {
        state.toolCallHandler = handler;
      },
      send(message) {
        state.sent.push(message);
      },
      node: {
        async request(request) {
          state.nodeCalls.push(request);
          return nodeResponder(request, state.nodeCalls.length);
        }
      }
    }
  };

  vm.createContext(context);
  const source = readFileSync(join(PLUGIN, 'main.js'), 'utf8');
  vm.runInContext(source, context, { filename: 'main.js' });

  async function callTool(tool, args, callId = 'call-1') {
    state.sent.length = 0;
    await state.toolCallHandler({ type: 'tool-call', tool, args, callId });
    return state.sent[0];
  }

  async function askSettings(action) {
    state.broadcasts.length = 0;
    return new Promise((resolve) => {
      const timer = setTimeout(() => resolve(null), 3000);
      const original = state.broadcasts.push.bind(state.broadcasts);
      state.broadcasts.push = (item) => {
        original(item);
        if (item && item.type === 'settings-request') {
          // main.js handles settings-request via channel.onmessage; the fake
          // channel only fans out between instances, so deliver it directly.
          const channel = broadcastChannels.find((c) => c.onmessage);
          if (channel) {
            channel.onmessage({ data: item }).then(() => {
              clearTimeout(timer);
              resolve(state.broadcasts.find((b) => b.type === 'settings-response') || null);
            }).catch(() => {
              clearTimeout(timer);
              resolve(null);
            });
          }
        }
        return state.broadcasts.length;
      };
      const channel = broadcastChannels.find((c) => c.onmessage);
      if (!channel) {
        clearTimeout(timer);
        resolve(null);
        return;
      }
      channel.onmessage({ data: { type: 'settings-request', reqId: 'r1', action } })
        .then(() => {
          clearTimeout(timer);
          resolve(state.broadcasts.find((b) => b.type === 'settings-response' && b.reqId === 'r1') || null);
        })
        .catch(() => {
          clearTimeout(timer);
          resolve(null);
        });
    });
  }

  return { state, callTool, askSettings, broadcastChannels };
}

/* ------------------------------------------------------------------ tests --- */

async function main() {
  // --- tool dispatch -----------------------------------------------------
  {
    const harness = createHarness({}, () => ({ ok: true, result: { ok: true, data: { deals: 5 } } }));
    const result = await harness.callTool('deals_status', {}, 'call-42');
    equal(result, { type: 'tool-result', callId: 'call-42', ok: true, result: { deals: 5 } },
      'status: result envelope');
    const call = harness.state.nodeCalls[0];
    equal(call.method, 'bridge/call', 'status: worker method');
    equal(call.params.tool, 'status', 'status: bridge verb');
    equal(call.callId, 'call-42', 'status: callId forwarded for cancellation');
    check(call.cancelWithCall === true, 'status: cancellation follows the call');
    equal(call.timeoutMs, 45000, 'status: fast budget');
  }

  // --- settings become overrides and reach the bridge --------------------
  {
    const kv = {
      engine_dir: 'D:/eng',
      python_exe: 'C:/Python313/python.exe',
      config_file: 'config.yaml',
      log_level: 'DEBUG',
      search_timeout_minutes: '7',
      country: 'CZ',
      winners: '4',
      max_rounds: '1',
      shops_disable: ['nay', 'ebay'],
      shops_enable: 'bazos',
      browser_headless: 'visible',
      detail_enrichment: 'off',
      alerts_days: '3',
      alerts_threshold_pct: '8',
      watchlist_alert_pct: '4',
      search_limit: '6',
      unknown_key: 'ignored'
    };
    const harness = createHarness(kv, () => ({ ok: true, result: { ok: true, data: {} } }));
    await harness.callTool('deals_search', { prompt: 'ssd' });
    const call = harness.state.nodeCalls[0];
    equal(call.params.settings.engine_dir, 'D:/eng', 'settings: engine_dir forwarded');
    equal(call.params.settings.python_exe, 'C:/Python313/python.exe', 'settings: python forwarded');
    equal(call.params.settings.config_file, 'config.yaml', 'settings: config forwarded');
    equal(call.params.settings.log_level, 'DEBUG', 'settings: log level forwarded');
    equal(call.params.settings.overrides, {
      country: 'CZ',
      winners: '4',
      max_rounds: '1',
      browser_headless: 'visible',
      detail_enrichment: 'off',
      alerts_days: '3',
      alerts_threshold_pct: '8',
      watchlist_alert_pct: '4',
      search_limit: '6',
      shops_enable: ['bazos'],
      shops_disable: ['nay', 'ebay']
    }, 'settings: precise override set');

    equal(call.timeoutMs, 120000, 'search: silence window');
    equal(call.maxTotalMs, 420000, 'search: 7 minutes from settings');
  }

  // --- search ceiling is clamped to the host limit -----------------------
  {
    const harness = createHarness({ search_timeout_minutes: '99' },
      () => ({ ok: true, result: { ok: true, data: {} } }));
    await harness.callTool('deals_search', { prompt: 'x' });
    equal(harness.state.nodeCalls[0].maxTotalMs, 900000, 'search: 15-minute clamp');

    const low = createHarness({ search_timeout_minutes: '0' },
      () => ({ ok: true, result: { ok: true, data: {} } }));
    await low.callTool('deals_search', { prompt: 'x' });
    equal(low.state.nodeCalls[0].maxTotalMs, 900000, 'search: 0 falls back to 15 minutes');
  }

  // --- error mapping -----------------------------------------------------
  {
    const harness = createHarness({}, () => ({ ok: false, code: 'ENGINE_NOT_FOUND', message: 'gone' }));
    const result = await harness.callTool('deals_status', {});
    equal(result.ok, false, 'transport error: not ok');
    equal(result.errorCode, 'ENGINE_NOT_FOUND', 'transport error: code kept');
    check(/engine folder/i.test(result.hint), 'transport error: actionable hint');
  }
  {
    const harness = createHarness({}, () => ({
      ok: true,
      result: { ok: false, error: { code: 'MISSING_PROMPT', message: 'need a prompt' } }
    }));
    const result = await harness.callTool('deals_search', {});
    equal(result.errorCode, 'MISSING_PROMPT', 'bridge error: code surfaced');
    check(result.hint.length > 0, 'bridge error: hint attached');
  }
  {
    const harness = createHarness({}, () => ({ ok: true, result: { ok: false, error: {} } }));
    const result = await harness.callTool('deals_status', {});
    equal(result.errorCode, 'BRIDGE_FAILED', 'empty error: stable fallback code');
  }
  {
    const harness = createHarness({}, () => ({ ok: true, result: { ok: true, data: {} } }));
    const result = await harness.callTool('deals_nope', {});
    equal(result.errorCode, 'UNKNOWN_TOOL', 'unknown tool: refused');
    check(harness.state.nodeCalls.length === 0, 'unknown tool: worker not started');
  }

  // --- argument cleaning -------------------------------------------------
  {
    const harness = createHarness({}, () => ({ ok: true, result: { ok: true, data: {} } }));
    await harness.callTool('deals_search', { prompt: 'x', max_sites: 2, brand: '', sites: null, limit: 0 });
    equal(harness.state.nodeCalls[0].params.args, { prompt: 'x', max_sites: 2, limit: 0 },
      'args: empty strings and nulls dropped, zeros kept');
  }

  // --- deals_configure ---------------------------------------------------
  {
    const harness = createHarness({ keep_me: 'yes', country: 'DE' });
    const result = await harness.callTool('deals_configure', {
      country: 'CZ', winners: '3', shops_enable: ['Bazos', 'nay', 'nay'], browser_headless: 'visible'
    });
    equal(result.ok, true, 'configure: ok');
    equal(result.result.saved.country, 'CZ', 'configure: string saved');
    equal(result.result.saved.winners, '3', 'configure: number normalised');
    equal(result.result.saved.shops_enable, ['bazos', 'nay'], 'configure: list lowercased and deduped');
    equal(harness.state.kv.keep_me, 'yes', 'configure: unrelated keys preserved');
    equal(result.result.effective.overrides.country, 'CZ', 'configure: effective state reported');
  }
  {
    const harness = createHarness({});
    const result = await harness.callTool('deals_configure', { nonsense: '1' });
    equal(result.errorCode, 'UNKNOWN_SETTING', 'configure: unknown key refused');
    check(/engine_dir/.test(result.hint), 'configure: hint lists valid keys');
    check(harness.state.kvWrites.length === 0, 'configure: nothing written on refusal');
  }
  {
    const harness = createHarness({});
    const bad = await harness.callTool('deals_configure', { browser_headless: 'maybe' });
    equal(bad.errorCode, 'BAD_SETTING', 'configure: bad enum refused');
    const badNumber = await harness.callTool('deals_configure', { max_sites: 'many' });
    equal(badNumber.errorCode, 'BAD_SETTING', 'configure: bad number refused');
    const badDetail = await harness.callTool('deals_configure', { detail_enrichment: 'half' });
    equal(badDetail.errorCode, 'BAD_SETTING', 'configure: bad detail mode refused');
    const noModel = await harness.callTool('deals_configure', { llm_mode: 'none' });
    equal(noModel.errorCode, 'UNKNOWN_SETTING', 'configure: model settings no longer exist');
    check(harness.state.kvWrites.length === 0, 'configure: still nothing written');
  }
  {
    const harness = createHarness({ winners: '4', max_sites: '2', country: 'CZ', other: 'kept' });
    const result = await harness.callTool('deals_configure', { reset: true, winners: '' });
    equal(result.ok, true, 'configure reset: ok');
    check(!('winners' in harness.state.kv), 'configure reset: listed key removed');
    equal(harness.state.kv.max_sites, '2', 'configure reset: unlisted key kept');
    equal(harness.state.kv.country, 'CZ', 'configure reset: others untouched');
    equal(harness.state.kv.other, 'kept', 'configure reset: unrelated untouched');
  }

  // --- unattended defaults and no model settings --------------------------
  {
    const harness = createHarness({}, () => ({ ok: true, result: { ok: true, data: {} } }));
    const accepted = await harness.callTool('deals_configure', {
      alerts_days: '2', alerts_threshold_pct: '7.5', search_limit: '5'
    });
    equal(accepted.ok, true, 'configure: unattended defaults accepted');
    equal(accepted.result.saved.alerts_threshold_pct, '7.5', 'configure: fractional threshold kept');
    check(!('llm_mode' in accepted.result.effective.overrides),
      'configure: effective settings never carry a model');
    const search = await harness.callTool('deals_search', { prompt: 'ssd' });
    equal(search.ok, true, 'search: runs without any model setting');
    check(!('llm' in harness.state.nodeCalls[0].params.args),
      'search: no llm argument is sent to the bridge');
  }

  // --- settings page bridge ---------------------------------------------
  {
    const harness = createHarness({}, (request) => ({
      ok: true,
      result: { ok: true, data: { engine_dir: 'E', overrides: { applied: ['country'] }, search: { enabled_sites: ['bazos'] }, sites: [{ id: 'bazos' }] } }
    }));
    const answer = await harness.askSettings('status');
    check(answer !== null, 'settings page: status answered');
    if (answer) {
      equal(answer.ok, true, 'settings page: ok');
      equal(harness.state.nodeCalls[0].params.tool, 'status', 'settings page: status calls the bridge');
    }
    const sites = await harness.askSettings('sites');
    check(sites !== null, 'settings page: sites answered');
    const health = await harness.askSettings('health');
    check(health !== null, 'settings page: health answered');
    const healthCall = harness.state.nodeCalls.filter((c) => c.params.tool === 'health').pop();
    equal(healthCall.params.args, {}, 'settings page: health probes no model');
    const unknown = await harness.askSettings('nope');
    check(unknown && unknown.ok === false, 'settings page: unknown action refused');
  }

  // --- report ------------------------------------------------------------
  if (failures.length) {
    console.log(`FAILED ${failures.length} of ${checks} checks`);
    for (const item of failures) console.log('  -', item);
    process.exit(1);
  }
  console.log(`OK ${checks} checks`);
}

main().catch((err) => {
  console.error('harness crashed:', err);
  process.exit(1);
});
