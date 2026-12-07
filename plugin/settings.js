/* Deal Hunter — settings page.
 *
 * Stores paths and search preferences in /kv. The page cannot reach the engine
 * itself: it asks main.js over BroadcastChannel, and main.js drives the Node
 * worker. Nothing here writes the engine's config.yaml — preferences are
 * applied in memory for the calls that follow.
 */

const CHANNEL = 'deal-hunter';
const PATH_KEYS = ['engine_dir', 'python_exe', 'config_file', 'log_level'];
const NUMBER_KEYS = ['search_timeout_minutes', 'winners', 'max_sites', 'pages_per_site', 'max_rounds',
  'alerts_days', 'alerts_threshold_pct', 'watchlist_alert_pct', 'search_limit',
  'prune_after_days'];
const TEXT_KEYS = ['country', 'domain', 'condition_default', 'llm_mode', 'llm_endpoint', 'llm_model',
  'browser_id', 'browser_headless', 'cdp_endpoint', 'detail_enrichment', 'ranking_fallback'];
const ALL_KEYS = PATH_KEYS.concat(NUMBER_KEYS, TEXT_KEYS, ['shops_enable', 'shops_disable']);

const channel = new BroadcastChannel(CHANNEL);
const $ = function (id) { return document.getElementById(id); };

/* Chosen shop ids, kept in memory until Save. */
let shopState = null;

function setResult(text, kind, detail) {
  const box = $('result');
  box.className = 'status' + (kind ? ' ' + kind : '');
  box.textContent = text;
  $('detail').textContent = detail || '';
}

function flash(text) {
  $('saved').textContent = text;
  setTimeout(function () { $('saved').textContent = ''; }, 2600);
}

/* /kv is a whole-document PUT, so preserve keys this page does not own. */
async function readKv() {
  try {
    const response = await fetch('/kv');
    const body = await response.json();
    return (body && (body.values || body.kv || body)) || {};
  } catch (_) {
    return {};
  }
}

async function writeKv(next) {
  const response = await fetch('/kv', { method: 'PUT', body: JSON.stringify(next) });
  if (!response.ok) throw new Error('Could not save settings (' + response.status + ').');
}

function asList(value) {
  if (Array.isArray(value)) return value.filter(Boolean);
  if (typeof value === 'string' && value.trim()) return value.split(',').map(function (i) { return i.trim(); }).filter(Boolean);
  return [];
}

async function load() {
  const stored = await readKv();
  const simpleKeys = ALL_KEYS.filter(function (key) {
    return key !== 'shops_enable' && key !== 'shops_disable';
  });
  for (const key of simpleKeys) {
    const value = stored[key];
    $(key).value = value === undefined || value === null ? '' : String(value);
  }
  if (!$('search_timeout_minutes').value) $('search_timeout_minutes').value = '15';
  shopState = {
    enable: asList(stored.shops_enable),
    disable: asList(stored.shops_disable)
  };
}

function collect() {
  const patch = {};
  for (const key of PATH_KEYS.concat(NUMBER_KEYS, TEXT_KEYS)) {
    const value = String($(key).value || '').trim();
    patch[key] = value;
  }
  return patch;
}

function fill(detail) {
  if (!detail) return;
  const lines = [];
  if (detail.engine_dir) lines.push('engine: ' + detail.engine_dir);
  if (detail.python) lines.push('python: ' + detail.python);
  if (detail.config_file) lines.push('config: ' + detail.config_file);
  const overrides = (detail.overrides && detail.overrides.applied) || [];
  if (overrides.length) lines.push('overrides in effect: ' + overrides.join(', '));

  if (detail.search) {
    const s = detail.search;
    lines.push('market: ' + s.user_country + ' · winners: ' + s.winners_count +
      ' · max shops: ' + (s.max_sites || 'no cap') + ' · pages/shop: ' + s.pages_per_site +
      ' · rounds: ' + s.max_rounds);
    lines.push('enabled shops (' + (s.enabled_sites || []).length + '): ' + (s.enabled_sites || []).join(', '));
  }
  if (detail.llm) {
    const l = detail.llm;
    lines.push('model mode: ' + l.mode + ' · local: ' + (l.primary_endpoint || 'none') +
      (l.primary_model ? ' (' + l.primary_model + ')' : ''));
    const clouds = (l.api_fallback || []).map(function (c) {
      return c.provider + (c.key_set ? ' key set' : ' no key');
    });
    if (clouds.length) lines.push('cloud: ' + clouds.join(', '));
  }
  if (detail.browser) {
    lines.push('browser: ' + (detail.browser.browser_id || 'auto') +
      ' · ' + (detail.browser.headless ? 'hidden' : 'visible') +
      ' · cdp ' + detail.browser.cdp_endpoint);
  }
  if (detail.database) {
    lines.push('stored deals: ' + detail.database.deals + ' · runs: ' + detail.database.runs +
      ' · newest: ' + (detail.database.newest_seen || '—'));
    const bySite = detail.database.by_site || {};
    const parts = Object.keys(bySite).map(function (k) { return k + ' ' + bySite[k]; });
    if (parts.length) lines.push('by site: ' + parts.join(', '));
  }
  if (Array.isArray(detail.browsers)) {
    const found = detail.browsers.filter(function (b) { return b.installed; })
      .map(function (b) { return (b.name || b.id) + (b.path ? '' : ''); });
    lines.push('browsers found: ' + (found.length ? found.join(', ') : 'none'));
  }
  if (Array.isArray(detail.providers)) {
    for (const provider of detail.providers) {
      lines.push(provider.provider + ' (' + provider.kind + '): ' + provider.status +
        (provider.model ? ' — ' + provider.model : '') +
        (provider.hint ? '\nhint: ' + provider.hint : ''));
    }
  }
  $('detail').textContent = lines.join('\n');
}

/**
 * Ask main.js to run one bridge call on this page's behalf.
 * @param {string} action "status", "health" or "sites"
 * @param {number} timeoutMs how long to wait
 * @returns {Promise<object|null>}
 */
function ask(action, timeoutMs) {
  return new Promise(function (resolve) {
    const reqId = 'settings-' + Math.random().toString(36).slice(2);
    const onMessage = function (event) {
      const msg = event.data;
      if (msg && msg.type === 'settings-response' && msg.reqId === reqId) {
        channel.removeEventListener('message', onMessage);
        clearTimeout(timer);
        resolve(msg);
      }
    };
    channel.addEventListener('message', onMessage);
    const timer = setTimeout(function () {
      channel.removeEventListener('message', onMessage);
      resolve(null);
    }, timeoutMs || 60000);
    channel.postMessage({ type: 'settings-request', reqId: reqId, action: action });
    try {
      fetch('cindy-ghost://deal-hunter/wake').catch(function () { /* retries are not needed */ });
    } catch (_) {
      /* ignore */
    }
  });
}

function renderShops(sites, enabled) {
  const container = $('shops');
  container.innerHTML = '';
  const configured = sites.filter(function (site) { return site.configured && site.enabled !== undefined; });
  const catalogue = sites.filter(function (site) { return site.configured; });
  const list = catalogue.length ? catalogue : configured;
  if (!list.length) {
    $('shopnote').textContent = 'The engine reports no configured shops. Add them to config.yaml.';
    return;
  }
  $('shopnote').textContent = list.length + ' configured shops · ' + enabled.length + ' active for this plugin.';
  for (const site of list) {
    const label = document.createElement('label');
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = enabled.indexOf(site.id) !== -1;
    box.dataset.id = site.id;
    box.addEventListener('change', function () {
      const id = site.id;
      if (box.checked) {
        shopState.enable = shopState.enable.filter(function (x) { return x !== id; }).concat([id]);
        shopState.disable = shopState.disable.filter(function (x) { return x !== id; });
      } else {
        shopState.disable = shopState.disable.filter(function (x) { return x !== id; }).concat([id]);
        shopState.enable = shopState.enable.filter(function (x) { return x !== id; });
      }
      label.className = box.checked ? '' : 'off';
      flash('Changed ' + id + ' — press Save all.');
    });
    label.className = box.checked ? '' : 'off';
    label.appendChild(box);
    const text = document.createElement('span');
    text.textContent = site.id + (site.status && site.status !== 'working' ? ' (' + site.status + ')' : '');
    label.appendChild(text);
    container.appendChild(label);
  }
}

$('save').addEventListener('click', async function () {
  try {
    const patch = collect();
    for (const key of Object.keys(patch)) {
      if (patch[key] === '') delete patch[key];
    }
    const current = await readKv();
    const next = Object.assign({}, current, patch);
    if (shopState) {
      if (shopState.enable.length) next.shops_enable = shopState.enable;
      else delete next.shops_enable;
      if (shopState.disable.length) next.shops_disable = shopState.disable;
      else delete next.shops_disable;
    }
    await writeKv(next);
    flash('Saved.');
    if (!$('detail').textContent) setResult('Saved. Press Check engine to verify.', 'ok');
  } catch (err) {
    setResult(err.message || 'Save failed.', 'bad');
  }
});

$('reset').addEventListener('click', async function () {
  try {
    const current = await readKv();
    for (const key of ALL_KEYS) delete current[key];
    await writeKv(current);
    for (const key of ALL_KEYS) {
      if ($(key) && $(key).tagName !== 'DIV') $(key).value = '';
    }
    shopState = { enable: [], disable: [] };
    $('shops').innerHTML = '';
    $('shopnote').textContent = 'Plugin settings cleared; the engine values apply again.';
    flash('Reset.');
  } catch (err) {
    setResult(err.message || 'Reset failed.', 'bad');
  }
});

$('check').addEventListener('click', async function () {
  setResult('Checking the engine…', '');
  const answer = await ask('status', 90000);
  if (!answer) {
    setResult('The engine did not answer in time.', 'bad',
      'Check the engine folder and the Python path, then try again.');
    return;
  }
  if (!answer.ok) {
    setResult(answer.message || 'The engine reported a failure.', 'bad', answer.hint || '');
    return;
  }
  setResult('Engine reachable.', 'ok');
  fill(answer.status);
  await refreshShops();
});

async function refreshShops() {
  const answer = await ask('sites', 90000);
  if (!answer || !answer.ok) return;
  const sites = (answer.status && answer.status.sites) || [];
  const enabledAnswer = await ask('status', 90000);
  const enabled = (enabledAnswer && enabledAnswer.ok && enabledAnswer.status.search)
    ? enabledAnswer.status.search.enabled_sites || []
    : [];
  renderShops(sites, enabled);
}

$('loadshops').addEventListener('click', async function () {
  $('shopnote').textContent = 'Loading the catalogue…';
  await refreshShops();
});

$('health').addEventListener('click', async function () {
  setResult('Probing models and the browser — a local model that is still loading can take a minute…', '');
  const answer = await ask('health', 300000);
  if (!answer) {
    setResult('No answer in time.', 'bad', 'A local model that is still loading can take this long.');
    return;
  }
  if (!answer.ok) {
    setResult(answer.message || 'The probe failed.', 'bad', answer.hint || '');
    return;
  }
  const healthy = (answer.status && answer.status.healthy_count) || 0;
  setResult(
    healthy > 0
      ? 'Search is ready: ' + healthy + ' model backend(s) answered.'
      : 'No model backend answered. Searches still run, but listings cannot be judged.',
    healthy > 0 ? 'ok' : 'bad'
  );
  fill(answer.status);
});

load().catch(function () { /* the form still works with blanks */ });
