'use strict';
// Stage 0 extension tests. Run: node tests/test_extension_stage0.js
// No browser is launched: popup.js runs in a small fake DOM/storage.
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const ROOT = path.resolve(__dirname, '..');
const EXT = path.join(ROOT, 'extension');
const html = fs.readFileSync(path.join(EXT, 'popup.html'), 'utf8');
const popupSource = fs.readFileSync(path.join(EXT, 'popup.js'), 'utf8');

class FakeElement {
  constructor(tag) {
    this.tagName = String(tag || 'div').toUpperCase();
    this.id = '';
    this.className = '';
    this.textContent = '';
    this.value = '';
    this.checked = false;
    this.hidden = false;
    this.disabled = false;
    this.children = [];
    this.listeners = Object.create(null);
    this.style = {};
    this.classList = {
      _set: new Set(),
      add: (...names) => names.forEach((name) => this.classList._set.add(name)),
      remove: (...names) => names.forEach((name) => this.classList._set.delete(name)),
      contains: (name) => this.classList._set.has(name)
    };
  }
  addEventListener(type, fn) {
    (this.listeners[type] || (this.listeners[type] = [])).push(fn);
  }
  dispatch(type) {
    for (const fn of this.listeners[type] || []) fn({ target: this, type });
  }
  replaceChildren() { this.children = []; }
  appendChild(child) { this.children.push(child); return child; }
  setAttribute() {}
}

function inputMin(id) {
  const start = html.indexOf('id="' + id + '"');
  assert(start >= 0, 'missing input #' + id);
  const tagStart = html.lastIndexOf('<', start);
  const tagEnd = html.indexOf('>', start);
  const tag = html.slice(tagStart, tagEnd + 1);
  const match = /min="([^"]+)"/.exec(tag);
  return match ? match[1] : null;
}

function makePopup(stored, fetchImpl) {
  const els = {};
  for (const match of html.matchAll(/\bid="([^"]+)"/g)) els[match[1]] = new FakeElement('div');
  const store = { ...stored };
  const setCalls = [];
  const chrome = {
    storage: {
      local: {
        get(_defaults, callback) { callback({ ...store }); },
        set(patch) { setCalls.push({ ...patch }); Object.assign(store, patch); }
      }
    }
  };
  class AudioStub {
    constructor(src) {
      this.src = src;
      this.volume = 1;
      this.paused = false;
      AudioStub.instances.push(this);
    }
    play() { this.played = true; return Promise.resolve(); }
    pause() { this.paused = true; }
  }
  AudioStub.instances = [];
  const context = {
    console,
    chrome,
    Audio: AudioStub,
    URLSearchParams,
    fetch: typeof fetchImpl === 'function' ? fetchImpl : (() => new Promise(() => {})),
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => 0,
    document: {
      readyState: 'complete',
      getElementById: (id) => els[id] || null,
      createElement: (tag) => new FakeElement(tag)
    }
  };
  vm.createContext(context);
  vm.runInContext(popupSource, context, { filename: 'popup.js' });
  return { els, store, setCalls, AudioStub };
}

function testPopup() {
  assert.strictEqual(inputMin('rate'), '0.8', 'rate slider min');
  assert.strictEqual(inputMin('rate'), '0.8', 'rate slider min check');
  // Check max via the actual HTML tag.
  const rateTag = html.slice(html.indexOf('id="rate"'), html.indexOf('>', html.indexOf('id="rate"')) + 1);
  assert.match(rateTag, /max="1\.5"/, 'rate slider must reach 1.5');
  assert.strictEqual(inputMin('volume'), '0', 'volume slider must allow zero');

  let popup = makePopup({ volume: 0, rate: 1.5, emotion: 3 });
  assert.strictEqual(popup.els.volumeValue.textContent, '0%', 'saved volume=0 must stay 0%');
  assert.strictEqual(popup.els.volume.value, '0');
  assert.strictEqual(popup.els.rateValue.textContent, '1.5×', 'rate label must show real 1.5×');
  assert.strictEqual(popup.els.rate.value, '1.5');
  assert.strictEqual(popup.els.emotionValue.textContent, 'Драматично');

  popup.els.testVoice.dispatch('click');
  assert.strictEqual(popup.AudioStub.instances.length, 0, 'volume 0: test must not request TTS');
  assert.match(popup.els.voiceHint.textContent, /Громкость 0%/);

  // Slider changes must be stored synchronously (no 120 ms debounce).
  popup.els.volume.value = '0.4';
  popup.els.volume.dispatch('input');
  assert.strictEqual(popup.store.volume, 0.4);
  assert.deepStrictEqual(popup.setCalls[popup.setCalls.length - 1], { volume: 0.4 });
  popup.els.rate.value = '1.5';
  popup.els.rate.dispatch('input');
  assert.deepStrictEqual(popup.setCalls[popup.setCalls.length - 1], { rate: 1.5 });
  popup.els.emotion.value = '3';
  popup.els.emotion.dispatch('input');
  assert.deepStrictEqual(popup.setCalls[popup.setCalls.length - 1], { emotion: 3 });

  popup.els.testVoice.dispatch('click');
  assert.strictEqual(popup.AudioStub.instances.length, 1, 'test voice should request TTS above zero');
  const audio = popup.AudioStub.instances[0];
  assert.strictEqual(audio.volume, 0.4);
  assert.match(audio.src, /[?&]rate=1\.5(?:&|$)/);
  assert.match(audio.src, /[?&]emotion=3(?:&|$)/);
  popup.els.volume.value = '0';
  popup.els.volume.dispatch('input');
  assert.strictEqual(audio.volume, 0, 'test audio must mute immediately');
  assert.strictEqual(popup.store.volume, 0);

  // Volume zero from saved storage stays exactly zero (no || fallback).
  popup = makePopup({ volume: '0', rate: '2', emotion: '9' });
  assert.strictEqual(popup.els.volumeValue.textContent, '0%');
  assert.strictEqual(popup.els.rateValue.textContent, '1.5×');
  assert.strictEqual(popup.els.emotionValue.textContent, 'Драматично');

  // Defaults still work when storage is empty.
  popup = makePopup({});
  assert.strictEqual(popup.els.volumeValue.textContent, '100%');
  assert.strictEqual(popup.els.rateValue.textContent, '1.05×');
  assert.strictEqual(popup.els.emotionValue.textContent, 'Живо');
  assert.strictEqual(popup.els.translateVod.checked, true, 'VOD translation is on by default');
  popup.els.translateVod.checked = false;
  popup.els.translateVod.dispatch('change');
  assert.deepStrictEqual(popup.setCalls[popup.setCalls.length - 1], { translateVod: false });
  assert.strictEqual(popup.store.translateVod, false);

  popup = makePopup({ translateVod: false });
  assert.strictEqual(popup.els.translateVod.checked, false, 'saved VOD toggle is restored');
}

async function testStoppedByUserPopup() {
  const popup = makePopup({ engineStoppedByUser: true },
    () => Promise.reject(new Error('offline')));
  await new Promise((resolve) => setImmediate(resolve));
  assert.strictEqual(popup.els.status.textContent,
    'Переводчик выключен. Нажмите «Запустить переводчик», чтобы включить снова');
  assert.strictEqual(popup.els.engineStart.hidden, false);
  assert.strictEqual(popup.els.engineStop.hidden, true);
}

(async () => {
  testPopup();
  await testStoppedByUserPopup();
  console.log('OK: popup stage 0 tests passed');
})().catch((error) => {
  console.error(error && error.stack || error);
  process.exitCode = 1;
});
