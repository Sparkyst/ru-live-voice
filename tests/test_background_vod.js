'use strict';
// VOD query forwarding and auto-start checks for the MV3 service worker.
// Run: node tests/test_background_vod.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const SOURCE = fs.readFileSync(path.resolve(__dirname, '../extension/background.js'), 'utf8');

function makeWorker() {
  let onMessage;
  let fetchedUrl = null;
  let fetchOptions = null;
  let shouldFail = false;
  const nativeCalls = [];
  const context = {
    console,
    Date,
    Promise,
    setTimeout,
    clearTimeout,
    Uint8Array,
    btoa,
    URLSearchParams,
    fetch(url, options) {
      fetchedUrl = url;
      fetchOptions = options;
      if (shouldFail) return Promise.reject(new Error('offline'));
      return Promise.resolve({ ok: true, json: async () => ({ seq: 1, segments: [], mode: 'vod' }) });
    },
    chrome: {
      runtime: {
        lastError: undefined,
        onMessage: { addListener(fn) { onMessage = fn; } },
        sendNativeMessage(host, message, callback) {
          nativeCalls.push({ host, message });
          callback({ ok: true, starting: true });
        }
      }
    }
  };
  vm.createContext(context);
  vm.runInContext(SOURCE, context, { filename: 'background.js' });
  return {
    get onMessage() { return onMessage; },
    get fetchedUrl() { return fetchedUrl; },
    get fetchOptions() { return fetchOptions; },
    nativeCalls,
    setOffline(value) { shouldFail = value; }
  };
}

function send(worker, message) {
  return new Promise((resolve) => {
    const keepOpen = worker.onMessage(message, {}, resolve);
    assert.strictEqual(keepOpen, true);
  });
}

(async () => {
  const worker = makeWorker();
  const response = await send(worker, {
    type: 'getState', watch: '38f14vHSCFo', focus: true, alive: true,
    live: true, vod: true, paused: false, t: 12.3456
  });
  assert.strictEqual(response.ok, true);
  const url = new URL(worker.fetchedUrl);
  assert.strictEqual(url.searchParams.get('watch'), '38f14vHSCFo');
  assert.strictEqual(url.searchParams.get('focus'), '1');
  assert.strictEqual(url.searchParams.get('alive'), '1');
  assert.strictEqual(url.searchParams.get('vod'), '1');
  assert.strictEqual(url.searchParams.get('paused'), null, 'playing=false is not sent');
  assert.strictEqual(url.searchParams.get('t'), '12.346', 'media time is rounded to milliseconds');
  assert.ok(url.searchParams.get('_ts'), 'cache buster must not use the t parameter');
  assert.strictEqual(worker.fetchOptions.headers['X-RULV'], '1');
  assert.strictEqual(worker.nativeCalls.length, 0);

  // A failed poll while playing an allowed VOD must request the native autostart.
  worker.setOffline(true);
  const started = await send(worker, {
    type: 'getState', watch: '38f14vHSCFo', focus: true, alive: true,
    live: true, vod: true, paused: false, t: 4
  });
  assert.strictEqual(started.ok, false);
  assert.strictEqual(started.engine.ok, true);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(worker.nativeCalls.map((entry) => entry.message))), [{ cmd: 'start' }]);

  // With the VOD switch off the content script sends live=false: no autostart.
  const second = makeWorker();
  second.setOffline(true);
  const denied = await send(second, {
    type: 'getState', watch: '', focus: false, alive: false, live: false, vod: true, paused: false
  });
  assert.strictEqual(denied.ok, false);
  assert.strictEqual(denied.engine, null);
  assert.strictEqual(second.nativeCalls.length, 0);
  assert.strictEqual(new URL(second.fetchedUrl).searchParams.get('t'), null);

  console.log('OK: background VOD query/autostart tests passed');
})().catch((error) => {
  console.error(error && error.stack || error);
  process.exitCode = 1;
});
