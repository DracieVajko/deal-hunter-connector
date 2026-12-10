/*
 * Deal Hunter — Node worker.
 *
 * The host starts this file once per plugin (on demand) and speaks JSON-RPC 2.0
 * over stdio, one object per line. Every request spawns the Python bridge, which
 * is the only thing that knows about the Auto Deal Researcher engine.
 *
 * Contract with main.js:
 *   method "bridge/call"
 *   params { tool: string, args: object, settings: { engine_dir, python_exe, config_file } }
 *   reply  { jsonrpc, id, result: { ok: true, tool, data } }        on success
 *          { jsonrpc, id, result: { ok: false, error: {code, message} } }  on a bridge error
 *          { jsonrpc, id, error: { code, message } }               on a transport error
 *
 * stdout carries protocol lines only. Everything the engine prints — rich
 * tables, warnings, stack traces — goes to stderr and is forwarded to the host
 * as progress notifications, which also keeps the call alive while a long
 * search keeps talking.
 */

'use strict';

const readline = require('node:readline');
const path = require('node:path');
const fs = require('node:fs');
const { spawn } = require('node:child_process');

/* The bridge ships inside the package next to node/, so it resolves one level
 * up. The second candidate is the repository layout, where bridge/ sits beside
 * plugin/ and the package is assembled by tools/sync_payload.py; running from a
 * checkout keeps working without that copy.
 */
const BRIDGE_CANDIDATES = [
  path.resolve(__dirname, '..', 'bridge', 'deal_hunter_bridge.py'),
  path.resolve(__dirname, '..', '..', 'bridge', 'deal_hunter_bridge.py'),
];
const BRIDGE_PATH = BRIDGE_CANDIDATES.find((candidate) => fs.existsSync(candidate)) || BRIDGE_CANDIDATES[0];
const MAX_STDOUT_BYTES = 16 * 1024 * 1024;
const MAX_STDERR_LINE = 4000;
const PROGRESS_INTERVAL_MS = 1000;

const pending = new Map();
let stdinClosed = false;
let progressMark = { at: 0, count: 0 };

/* The host keeps stdin open for the worker's whole life. A closed stdin means
 * no further requests will arrive, but in-flight ones still owe a reply, so the
 * process drains them and then exits instead of killing their children. */
function exitWhenDrained() {
  if (stdinClosed && pending.size === 0) process.exit(0);
}

function send(message) {
  process.stdout.write(JSON.stringify(message) + '\n');
}

function reply(id, result) {
  send({ jsonrpc: '2.0', id: id, result: result });
}

function fail(id, code, message) {
  reply(id, { ok: false, error: { code: code, message: message } });
}

function transportError(id, code, message) {
  send({ jsonrpc: '2.0', id: id, error: { code: code, message: message } });
}

/* Progress is best effort: at most one notification per second so a chatty
 * engine cannot flood the host, and never with a line big enough to break the
 * one-megabyte stdout frame limit. */
function progress(line) {
  const now = Date.now();
  if (now - progressMark.at < PROGRESS_INTERVAL_MS) return;
  progressMark.at = now;
  progressMark.count += 1;
  let text = String(line || '').trim();
  if (text.length > MAX_STDERR_LINE) text = text.slice(0, MAX_STDERR_LINE);
  if (!text) return;
  send({
    jsonrpc: '2.0',
    method: 'progress',
    params: { phase: 'engine', count: progressMark.count, line: text }
  });
}

function pythonCommand(settings) {
  const explicit = (settings && settings.python_exe) || '';
  if (explicit) return explicit;
  return process.platform === 'win32' ? 'python' : 'python3';
}

function classify(stderrTail) {
  if (/ModuleNotFoundError|ImportError: No module named/i.test(stderrTail)) {
    return {
      code: 'PYTHON_IMPORT_ERROR',
      message: 'The engine is missing Python packages: ' + firstMatch(stderrTail, /No module named '([^']+)'/i)
    };
  }
  if (/ENGINE_NOT_FOUND/.test(stderrTail)) {
    return { code: 'ENGINE_NOT_FOUND', message: 'The engine folder was not found.' };
  }
  return null;
}

function firstMatch(text, pattern) {
  const match = text.match(pattern);
  return match ? match[1] : 'unknown module';
}

/** Parse the bridge's single JSON line, tolerating stray output before it. */
function parsePayload(stdout) {
  const trimmed = stdout.trim();
  if (!trimmed) return null;
  const lines = trimmed.split(/\r?\n/);
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    const line = lines[index].trim();
    if (!line.startsWith('{')) continue;
    try {
      const parsed = JSON.parse(line);
      if (parsed && typeof parsed === 'object' && 'ok' in parsed) return parsed;
    } catch (_) {
      /* keep looking upwards */
    }
  }
  return null;
}

function runBridge(id, params) {
  const settings = (params && params.settings) || {};
  const tool = (params && params.tool) || '';
  const args = (params && params.args) || {};

  if (!tool) {
    fail(id, 'BAD_REQUEST', 'bridge/call needs a tool name.');
    return;
  }

  const argv = [BRIDGE_PATH];
  if (settings.engine_dir) argv.push('--engine-dir', settings.engine_dir);
  if (settings.overrides && Object.keys(settings.overrides).length) {
    argv.push('--overrides', JSON.stringify(settings.overrides));
  }
  argv.push(tool, '--json', JSON.stringify(args));

  const env = Object.assign({}, process.env, {
    PYTHONIOENCODING: 'utf-8',
    PYTHONUTF8: '1',
    PYTHONUNBUFFERED: '1'
  });
  if (settings.config_file) env.DEAL_HUNTER_CONFIG = settings.config_file;
  if (settings.log_level) env.DEAL_HUNTER_LOG = String(settings.log_level);

  let child;
  try {
    child = spawn(pythonCommand(settings), argv, {
      cwd: __dirname,
      env: env,
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe']
    });
  } catch (err) {
    fail(id, 'PYTHON_NOT_FOUND', 'Could not start ' + pythonCommand(settings) + ': ' + err.message);
    return;
  }

  pending.set(id, child);

  let stdout = '';
  let stdoutBytes = 0;
  let stderrTail = '';
  let stderrBuffer = '';
  let settled = false;

  const finish = (payload) => {
    if (settled) return;
    settled = true;
    pending.delete(id);
    if (payload) reply(id, payload);
    exitWhenDrained();
  };

  child.on('error', (err) => {
    const missing = err && err.code === 'ENOENT';
    finish({
      ok: false,
      error: {
        code: missing ? 'PYTHON_NOT_FOUND' : 'PYTHON_START_FAILED',
        message: missing
          ? 'Python was not found on PATH. Set the interpreter path in settings.'
          : 'Starting Python failed: ' + (err && err.message ? err.message : 'unknown error')
      }
    });
  });

  child.stdout.on('data', (chunk) => {
    stdoutBytes += chunk.length;
    if (stdoutBytes > MAX_STDOUT_BYTES) {
      try {
        child.kill('SIGKILL');
      } catch (_) {
        /* already gone */
      }
      finish({
        ok: false,
        error: { code: 'OUTPUT_TOO_LARGE', message: 'The engine returned more than 16 MB of JSON.' }
      });
      return;
    }
    stdout += chunk.toString('utf8');
  });

  child.stderr.on('data', (chunk) => {
    const text = chunk.toString('utf8');
    stderrTail = (stderrTail + text).slice(-8000);
    stderrBuffer += text;
    const parts = stderrBuffer.split(/\r?\n/);
    stderrBuffer = parts.pop() || '';
    for (const line of parts) {
      if (line && !/^\s*$/.test(line)) progress(line);
    }
  });

  child.on('close', (code, signal) => {
    if (settled) return;
    const payload = parsePayload(stdout);
    if (payload) {
      finish(payload);
      return;
    }
    const classified = classify(stderrTail);
    if (classified) {
      finish({ ok: false, error: classified });
      return;
    }
    if (signal === 'SIGKILL' || signal === 'SIGTERM') {
      finish({ ok: false, error: { code: 'CANCELLED', message: 'The engine process was stopped.' } });
      return;
    }
    const tail = stderrTail.trim().split(/\r?\n/).slice(-6).join('\n');
    finish({
      ok: false,
      error: {
        code: 'ENGINE_CRASHED',
        message: 'The engine exited with code ' + code + ' and printed no result.\n' + tail
      }
    });
  });
}

/* A cancelled or dying worker must not leave a Playwright browser behind. */
function killAll() {
  for (const child of pending.values()) {
    try {
      child.kill('SIGTERM');
    } catch (_) {
      /* ignore */
    }
  }
  pending.clear();
}

process.on('SIGTERM', () => {
  killAll();
  process.exit(0);
});
process.on('SIGINT', () => {
  killAll();
  process.exit(0);
});
process.on('exit', killAll);

function handle(request) {
  const id = request && request.id;
  const method = request && request.method;

  if (method === 'bridge/call') {
    runBridge(id, request.params || {});
    return;
  }
  if (method === 'ping') {
    reply(id, { ok: true, pong: true, pid: process.pid, bridge: BRIDGE_PATH });
    return;
  }
  send({
    jsonrpc: '2.0',
    id: id,
    error: { code: -32601, message: 'Method not found: ' + method }
  });
}

const rl = readline.createInterface({ input: process.stdin });
let queue = Promise.resolve();

rl.on('line', (line) => {
  const text = line.trim();
  if (!text) return;
  let request;
  try {
    request = JSON.parse(text);
  } catch (err) {
    transportError(null, -32700, 'Invalid JSON on stdin.');
    return;
  }
  // Requests are independent processes, so they may run concurrently; the
  // queue only keeps a parsing error from interleaving with a reply.
  queue = queue.then(() => handle(request)).catch((err) => {
    transportError(request && request.id, -32603, String((err && err.message) || err));
  });
});

rl.on('close', () => {
  stdinClosed = true;
  exitWhenDrained();
});
