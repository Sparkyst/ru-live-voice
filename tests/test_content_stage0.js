'use strict';
// Stage 0 settings + Stage 1 VOD content-script tests in a fake DOM/chrome. Run:
//   node tests/test_content_stage0.js
// No browser/network is used.
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const ROOT = path.resolve(__dirname, '..');
const SOURCE = fs.readFileSync(path.join(ROOT, 'extension', 'content.js'), 'utf8');
const flush = () => new Promise((resolve) => setImmediate(resolve));

class ClassList {
  constructor() { this.values = new Set(); }
  add(...names) { names.forEach((name) => this.values.add(name)); }
  remove(...names) { names.forEach((name) => this.values.delete(name)); }
  contains(name) { return this.values.has(name); }
}

class Elem {
  constructor(tag) {
    this.tagName = String(tag || 'div').toUpperCase();
    this.id = '';
    this.className = '';
    this.textContent = '';
    this.style = {};
    this.children = [];
    this.parentElement = null;
    this.isConnected = false;
    this.attributes = {};
    this.listeners = Object.create(null);
    this.classList = new ClassList();
  }
  appendChild(child) {
    if (child.parentElement) child.parentElement.children = child.parentElement.children.filter((c) => c !== child);
    child.parentElement = this;
    child.isConnected = true;
    this.children.push(child);
    return child;
  }
  insertBefore() {}
  setAttribute(name, value) { this.attributes[name] = String(value); }
  removeAttribute(name) { delete this[name]; }
  addEventListener(type, fn) { (this.listeners[type] || (this.listeners[type] = [])).push(fn); }
  querySelector(selector) { return findById(this, String(selector).replace(/^#/, '')) || null; }
  pause() { this.paused = true; }
  load() {}
}

function findById(root, id) {
  if (root.id === id) return root;
  for (const child of root.children || []) {
    const found = findById(child, id);
    if (found) return found;
  }
  return null;
}

class FakeAudio {
  constructor(src) {
    this.src = src;
    this.volume = 1;
    this.played = false;
    this.paused = false;
    this.ended = false;
    this.currentTime = 0;
    this.playbackRate = 1;
    this.preservesPitch = false;
    this.duration = FakeAudio.defaultDuration;
    this.readyState = Number.isFinite(this.duration) ? 1 : 0;
    this.listeners = Object.create(null);
    this.onended = null;
    this.onerror = null;
    FakeAudio.instances.push(this);
  }
  addEventListener(type, fn) { (this.listeners[type] || (this.listeners[type] = [])).push(fn); }
  emit(type) { for (const fn of this.listeners[type] || []) fn({ type, target: this }); }
  play() { this.played = true; this.paused = false; return Promise.resolve(); }
  pause() { this.paused = true; }
  removeAttribute() {}
  load() {
    this.readyState = Math.max(this.readyState, Number.isFinite(this.duration) ? 1 : 0);
    if (this.readyState >= 1 && Number.isFinite(this.duration)) this.emit('loadedmetadata');
  }
}
FakeAudio.instances = [];
FakeAudio.defaultDuration = 4.0;

class FakeGainNode {
  constructor() {
    this.gain = { value: 1 };
    this.destinations = [];
  }
  connect(destination) { this.destinations.push(destination); }
}

class FakeAudioSourceNode {
  constructor(video) { this.video = video; this.destinations = []; }
  connect(destination) { this.destinations.push(destination); }
  disconnect() { this.destinations = []; }
}

class FakeScriptNode {
  constructor() { this.onaudioprocess = null; this.destinations = []; }
  connect(destination) { this.destinations.push(destination); }
}

class FakeAudioContext {
  constructor(options) {
    this.sampleRate = (options && options.sampleRate) || 16000;
    this.state = FakeAudioContext.startState;
    this.destination = {};
    this.createdSources = 0;
    this.gains = [];
    this.scripts = [];
    this.resumeCalls = 0;
    FakeAudioContext.instances.push(this);
  }
  createGain() { const gain = new FakeGainNode(); this.gains.push(gain); return gain; }
  createMediaElementSource(video) { this.createdSources += 1; return new FakeAudioSourceNode(video); }
  createScriptProcessor() { const node = new FakeScriptNode(); this.scripts.push(node); return node; }
  async resume() {
    this.resumeCalls += 1;
    if (FakeAudioContext.allowResume) this.state = 'running';
  }
}
FakeAudioContext.instances = [];
FakeAudioContext.startState = 'running';
FakeAudioContext.allowResume = true;

function makeHarness(initialStored, initialState, options = {}) {
  const timers = [];
  const stateQueue = [];
  let lastState = initialState || { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok' };
  const synthRequests = [];
  const pageMessages = [];
  const getStateMessages = [];
  const storageListeners = [];
  const stored = { ...initialStored };
  FakeAudio.instances = [];

  const body = new Elem('body');
  body.isConnected = true;
  const doc = new Elem('html');
  doc.appendChild(body);
  const video = {
    paused: false, muted: options.videoMuted === true, volume: options.videoVolume ?? 1, currentTime: 0,
    ended: false, listeners: Object.create(null),
    addEventListener(type, fn) { (this.listeners[type] || (this.listeners[type] = [])).push(fn); }
  };
  const player = {
    classList: { contains: (name) => options.live === true && name === 'ytp-live' },
    querySelector: () => null
  };
  const document = {
    body, documentElement: doc, fullscreenElement: null, visibilityState: 'visible',
    readyState: 'complete',
    hasFocus: () => true,
    createElement: (tag) => new Elem(tag),
    getElementById: (id) => id === 'movie_player' ? player : findById(body, id),
    querySelector: (selector) => String(selector).includes('video') ? video : null,
    addEventListener() {}
  };
  const synth = { getVoices: () => [], speak() {}, cancel() {}, pause() {}, resume() {} };
  function setTimeoutStub(fn, ms) { timers.push({ fn, ms }); return timers.length; }
  const intervals = [];
  let nextIntervalId = 1;
  function setIntervalStub(fn, ms) {
    const entry = { id: nextIntervalId++, fn, ms, active: true };
    intervals.push(entry);
    return entry.id;
  }
  function clearIntervalStub(id) {
    const entry = intervals.find((item) => item.id === id);
    if (entry) entry.active = false;
  }
  const chrome = {
    runtime: {
      id: 'test-extension',
      lastError: undefined,
      sendMessage(message, callback) {
        if (message.type === 'getState') {
          getStateMessages.push(message);
          const state = stateQueue.length ? stateQueue.shift() : lastState;
          if (state && state.__getStateResponse) {
            callback && callback(state.__getStateResponse);
            return;
          }
          lastState = state;
          callback && callback({ ok: true, state });
          return;
        }
        if (message.type === 'synthesize') {
          synthRequests.push({ message, callback });
          return;
        }
        if (message.type === 'pagePcm') {
          pageMessages.push(message.body);
          callback && callback({ ok: true, data: { ok: true } });
          return;
        }
        callback && callback({ ok: false, error: 'unknown message' });
      }
    },
    storage: {
      local: {
        get(_defaults, callback) { callback({ ...stored }); },
        set() {}
      },
      onChanged: { addListener(fn) { storageListeners.push(fn); } }
    }
  };
  const sandbox = {
    console, document, chrome, location: { href: 'https://www.youtube.com/watch?v=38f14vHSCFo' },
    URL, URLSearchParams, Blob, atob, btoa, Promise, setTimeout: setTimeoutStub, clearTimeout() {},
    setInterval: setIntervalStub, clearInterval: clearIntervalStub, Audio: FakeAudio,
    AudioContext: options.AudioContext,
    AudioWorkletNode: options.AudioWorkletNode,
    speechSynthesis: synth, SpeechSynthesisUtterance: class {},
    addEventListener() {}
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox, { filename: 'content.js' });

  async function nextPoll(state) {
    if (state) stateQueue.push(state);
    assert(timers.length > 0, 'poll timer expected');
    const timer = timers.shift();
    assert.strictEqual(timer.ms, 650, 'poll interval');
    timer.fn();
    await flush();
  }
  function changeStorage(changes) {
    assert(storageListeners.length === 1, 'storage listener expected');
    storageListeners[0](changes, 'local');
  }
  function respondSynth(index, ok) {
    const request = synthRequests[index];
    assert(request, 'no synth request #' + index);
    if (ok === false) request.callback({ ok: false, error: 'fake error' });
    else request.callback({ ok: true, audio: Buffer.from('fake wav bytes').toString('base64') });
  }
  function state(seq, segments, mode = 'live') {
    return { seq, videoId: '38f14vHSCFo', segments: segments || [], level: 'ok', status: 'ok', mode };
  }
  function emitVideo(type) {
    for (const fn of video.listeners[type] || []) fn({ type, target: video });
  }
  return { chrome, document, video, sandbox, timers, intervals, stateQueue, synthRequests, pageMessages, getStateMessages, changeStorage, respondSynth, nextPoll, emitVideo, state, stored };
}

async function testVolumeZeroAndImmediateChange() {
  const h = makeHarness({ volume: 0, rate: 1.5, emotion: 2 }, { seq: 5, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok' });
  await flush(); // initial getState -> baseline
  assert.strictEqual(h.timers.length, 1);
  assert.strictEqual(h.synthRequests.length, 0);

  const first = [{ id: 6, ru: 'Привет, это субтитр.', en: 'Hello.' }];
  await h.nextPoll(h.state(6, first));
  assert.strictEqual(h.synthRequests.length, 0, 'volume=0: must not request TTS');
  const overlay = findById(h.document.body, 'rulv-caption');
  assert(overlay, 'overlay should exist');
  assert(!overlay.classList.contains('rulv-hidden'), 'subtitles must stay visible at volume 0');
  assert.strictEqual(findById(overlay, 'rulv-ru').textContent, first[0].ru);

  // Raising volume does not replay the phrase missed while muted.
  h.changeStorage({ volume: { oldValue: 0, newValue: 0.4 } });
  await flush();
  assert.strictEqual(h.synthRequests.length, 0, 'old phrase must not be replayed');

  await h.nextPoll(h.state(7, [{ id: 7, ru: 'Второй субтитр.', en: 'Second.' }]));
  assert.strictEqual(h.synthRequests.length, 1, 'new phrase should request TTS after unmute');
  assert.deepStrictEqual(JSON.parse(JSON.stringify(h.synthRequests[0].message.body)), {
    text: 'Второй субтитр.', voice: 'baya', rate: 1.5, emotion: 2
  });
  h.respondSynth(0);
  await flush();
  assert.strictEqual(FakeAudio.instances.length, 1);
  const audio = FakeAudio.instances[0];
  assert.strictEqual(audio.volume, 0.4);

  // Changing volume while a phrase is playing updates that Audio immediately.
  h.changeStorage({ volume: { oldValue: 0.4, newValue: 0.25 } });
  assert.strictEqual(audio.volume, 0.25, 'current audio volume changed immediately');
  h.changeStorage({ volume: { oldValue: 0.25, newValue: 0 } });
  assert.strictEqual(audio.volume, 0, 'current audio muted immediately');
  assert.strictEqual(h.synthRequests.length, 1);

  // New captions at zero volume are still rendered, but no new TTS request is made.
  await h.nextPoll(h.state(8, [{ id: 8, ru: 'Третий субтитр.', en: 'Third.' }]));
  assert.strictEqual(h.synthRequests.length, 1, 'no TTS requests after volume becomes zero');
  assert.strictEqual(findById(h.document.body, 'rulv-ru').textContent, 'Третий субтитр.');
}

async function testVolumeZeroDoesNotMuteOriginalAndRestoresImmediately() {
  const h = makeHarness(
    { volume: 0, voiceEnabled: true, muteOriginal: true, rate: 1.05, emotion: 2 },
    { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok' },
    { videoMuted: false }
  );
  await flush();
  assert.strictEqual(h.video.muted, false, 'voice volume 0 must not mute the original audio');

  h.changeStorage({ volume: { oldValue: 0, newValue: 0.5 } });
  assert.strictEqual(h.video.muted, true, 'volume >0 + muteOriginal must mute original immediately');

  h.changeStorage({ volume: { oldValue: 0.5, newValue: 0 } });
  assert.strictEqual(h.video.muted, false, 'volume 0 must restore original immediately');

  h.changeStorage({ volume: { oldValue: 0, newValue: 0.2 } });
  assert.strictEqual(h.video.muted, true, 'volume >0 must mute original again');
}

async function testNoBacklogBoostForNonLive() {
  const h = makeHarness({ volume: 1, rate: 1.05, emotion: 0 }, { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok' });
  await flush();
  await h.nextPoll(h.state(2, [
    { id: 2, ru: 'Первый.', en: 'First.' },
    { id: 3, ru: 'Второй.', en: 'Second.' },
    { id: 4, ru: 'Третий.', en: 'Third.' }
  ]));
  assert.strictEqual(h.synthRequests.length, 1);
  assert.strictEqual(h.synthRequests[0].message.body.rate, 1.05, 'VOD/non-live must not apply live backlog boost');
  h.respondSynth(0);
  await flush();
  // First queued phrase finishes -> the next one must still use the selected rate.
  const firstAudio = FakeAudio.instances[0];
  firstAudio.onended && firstAudio.onended();
  const nextTimer = h.timers.findIndex((timer) => timer.ms === 60);
  assert(nextTimer >= 0, 'speakNext timer expected');
  h.timers.splice(nextTimer, 1)[0].fn();
  await flush();
  assert.strictEqual(h.synthRequests.length, 2);
  assert.strictEqual(h.synthRequests[1].message.body.rate, 1.05, 'no hidden backlog boost on non-live');
}

async function testLiveBacklogBoost() {
  const initial = { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok' };
  const h = makeHarness({ volume: 1, rate: 1.05, emotion: 0 }, initial, { live: true });
  await flush();
  await h.nextPoll(h.state(2, [
    { id: 2, ru: 'Первый.', en: 'First.' },
    { id: 3, ru: 'Второй.', en: 'Second.' },
    { id: 4, ru: 'Третий.', en: 'Third.' }
  ]));
  // Queue max 2; one phrase is taken for playback, one remains waiting (backlog=1).
  assert.strictEqual(h.synthRequests.length, 1);
  assert.strictEqual(h.synthRequests[0].message.body.rate, 1.16, 'live backlog 1 => 1.05×1.1');

  h.respondSynth(0);
  await flush();
  const firstAudio = FakeAudio.instances[0];
  firstAudio.onended && firstAudio.onended();
  const nextTimer = h.timers.findIndex((timer) => timer.ms === 60);
  assert(nextTimer >= 0, 'speakNext timer expected');
  h.timers.splice(nextTimer, 1)[0].fn();
  await flush();
  assert.strictEqual(h.synthRequests.length, 2);
  assert.strictEqual(h.synthRequests[1].message.body.rate, 1.05, 'no waiting phrase => selected rate');

  // The >=2 branch is covered directly: the popup queue itself is capped at 2,
  // so with one current phrase only backlog 1 is reachable via a live poll.
  const rate = h.sandbox.rulvLiveCatchupRate;
  assert.strictEqual(typeof rate, 'function', 'live catch-up helper should be testable');
  assert.ok(Math.abs(rate(1.05, 1, true, 1.5) - 1.155) < 1e-9);
  assert.ok(Math.abs(rate(1.05, 2, true, 1.5) - 1.26) < 1e-9);
  assert.strictEqual(rate(1.45, 2, true, 1.5), 1.5, 'backlog boost must cap at MAX_RATE');
  assert.strictEqual(rate(1.05, 2, false, 1.5), 1.05, 'no boost outside live');
}

async function testRateClampAndFallback() {
  const h = makeHarness({ volume: 1, rate: 9, emotion: 2 }, { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok' });
  await flush();
  await h.nextPoll(h.state(2, [{ id: 2, ru: 'Проверка.', en: 'Test.' }]));
  assert.strictEqual(h.synthRequests.length, 1);
  assert.strictEqual(h.synthRequests[0].message.body.rate, 1.5, 'invalid high rate clamps to 1.5');
}

async function testVodPreloadsPlaybackPauseAndSeek() {
  FakeAudio.defaultDuration = 4.0;
  const initial = { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok', mode: 'vod' };
  const h = makeHarness(
    { volume: 1, rate: 1.05, emotion: 2, translateVod: true },
    initial,
    { videoMuted: false }
  );
  await flush();
  assert.strictEqual(h.intervals.filter((item) => item.active && item.ms === 100).length, 1, 'VOD 100ms timer');
  assert.strictEqual(h.getStateMessages[0].vod, true);
  assert.strictEqual(h.getStateMessages[0].live, true, 'VOD autostart flag when toggle is on');
  assert.strictEqual(h.getStateMessages[0].watch, '38f14vHSCFo');
  assert.strictEqual(h.getStateMessages[0].t, 0);
  assert.strictEqual(h.video.muted, false, 'VOD must not full-mute the original');

  const segments = [
    { id: 10, start: 0, end: 2, en: 'First.', ru: 'Первая фраза.' },
    { id: 11, start: 2, end: 4, en: 'Second.', ru: 'Вторая фраза.' },
    { id: 12, start: 4, end: 6, en: 'Third.', ru: 'Третья фраза.' },
    { id: 13, start: 30, end: 32, en: 'Later.', ru: 'Позже.' }
  ];
  await h.nextPoll(h.state(2, segments, 'vod'));
  assert.strictEqual(h.synthRequests.length, 2, 'preload only first two segments (concurrency 2)');
  assert.strictEqual(h.synthRequests[0].message.body.text, 'Первая фраза.');
  assert.strictEqual(h.synthRequests[1].message.body.text, 'Вторая фраза.');
  assert.strictEqual(h.synthRequests[0].message.body.rate, 1.05, 'VOD TTS uses selected rate, no live boost');
  const tick = h.intervals.find((item) => item.active && item.ms === 100).fn;
  tick();
  await flush();
  assert.strictEqual(h.synthRequests.length, 2, 'never more than two TTS requests in flight');
  assert.strictEqual(findById(h.document.body, 'rulv-ru').textContent, 'Первая фраза.', 'captions independent of TTS readiness');
  assert.strictEqual(findById(h.document.body, 'rulv-caption').classList.contains('rulv-hidden'), false);

  h.respondSynth(0);
  await flush();
  assert.strictEqual(FakeAudio.instances.length, 1, 'first TTS starts immediately at its media time');
  const first = FakeAudio.instances[0];
  assert.strictEqual(first.played, true);
  assert.strictEqual(first.preservesPitch, true);
  assert.strictEqual(first.playbackRate, 1.35, 'duration 4s / slot 2s clamps to 1.35');
  assert.strictEqual(h.video.volume, 0.15, 'original is ducked to 15% during a VOD phrase');
  assert.strictEqual(h.video.muted, false);
  assert.strictEqual(h.synthRequests.length, 3, 'the next window segment is prefetched after a slot frees');

  h.video.currentTime = 2;
  first.onended();
  await flush();
  assert.strictEqual(FakeAudio.instances.length, 1, 'second phrase waits for its TTS');
  assert.strictEqual(Math.round(h.video.volume * 100) / 100, 1, 'original volume restored while no Russian voice plays');
  h.respondSynth(1);
  await flush();
  assert.strictEqual(FakeAudio.instances.length, 2);
  const second = FakeAudio.instances[1];
  assert.strictEqual(second.playbackRate, 1.35);
  assert.strictEqual(h.video.volume, 0.15);

  h.respondSynth(2);
  await flush();
  assert.strictEqual(h.synthRequests.length, 3, 'ready prefetched segment makes no extra request');

  h.video.paused = true;
  h.emitVideo('pause');
  await flush();
  assert.strictEqual(second.paused, true, 'video pause pauses Russian voice immediately');
  h.video.paused = false;
  h.emitVideo('play');
  await flush();
  assert.strictEqual(second.paused, false, 'video play resumes the same voice phrase');
  assert.strictEqual(second.played, true);

  h.video.currentTime = 30;
  h.emitVideo('seeked');
  await flush();
  assert.strictEqual(second.paused, true, 'seek stops the old audio');
  assert.strictEqual(h.video.volume, 1, 'seek restores original volume to the user level');
  assert.strictEqual(findById(h.document.body, 'rulv-caption').classList.contains('rulv-hidden'), true);

  const afterSeek = [
    { id: 20, start: 29, end: 31, en: 'New.', ru: 'Новая фраза.' },
    { id: 21, start: 31, end: 33, en: 'Next.', ru: 'Следующая.' }
  ];
  await h.nextPoll(h.state(5, afterSeek, 'vod'));
  assert.strictEqual(h.synthRequests.length, 5, 'seek clears cache and prefetches the new window');
  assert.strictEqual(h.synthRequests[3].message.body.text, 'Новая фраза.');
  assert.strictEqual(h.synthRequests[4].message.body.text, 'Следующая.');
  assert.strictEqual(findById(h.document.body, 'rulv-ru').textContent, 'Новая фраза.');
  assert.strictEqual(findById(h.document.body, 'rulv-caption').classList.contains('rulv-hidden'), false);
  h.respondSynth(3);
  await flush();
  const third = FakeAudio.instances[FakeAudio.instances.length - 1];
  assert.strictEqual(third.playbackRate, 1.35, 'new phrase after seek plays with its own fit');
  assert.strictEqual(h.video.volume, 0.15);
}

async function testVodLateTtsIsSkipped() {
  FakeAudio.defaultDuration = 4.0;
  const initial = { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok', mode: 'vod' };
  const h = makeHarness({ volume: 1, translateVod: true }, initial);
  await flush();
  await h.nextPoll(h.state(2, [{ id: 4, start: 0, end: 1, en: 'Late.', ru: 'Опоздала.' }], 'vod'));
  assert.strictEqual(h.synthRequests.length, 1);
  h.video.currentTime = 2;
  const tick = h.intervals.find((item) => item.active && item.ms === 100).fn;
  tick();
  await flush();
  h.respondSynth(0);
  await flush();
  assert(FakeAudio.instances.length <= 1);
  assert.strictEqual(FakeAudio.instances.every((audio) => !audio.played), true,
    'TTS ready after end+1 must be skipped, not played');
}

async function testVodVolumeZeroKeepsCaptionsAndSkipsTts() {
  const initial = { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok', mode: 'vod' };
  const h = makeHarness({ volume: 0, translateVod: true }, initial);
  await flush();
  await h.nextPoll(h.state(2, [{ id: 6, start: 0, end: 2, en: 'Caption.', ru: 'Только субтитр.' }], 'vod'));
  assert.strictEqual(h.synthRequests.length, 0, 'volume 0: no VOD TTS request');
  assert.strictEqual(findById(h.document.body, 'rulv-ru').textContent, 'Только субтитр.');
  assert.strictEqual(findById(h.document.body, 'rulv-caption').classList.contains('rulv-hidden'), false);
  h.changeStorage({ volume: { oldValue: 0, newValue: 0.5 } });
  await flush();
  assert.strictEqual(h.synthRequests.length, 1, 'volume above 0 starts TTS preloading');
  h.respondSynth(0);
  await flush();
  assert.strictEqual(FakeAudio.instances[0].volume, 0.5);
  assert.strictEqual(h.video.volume, 0.15);
}

async function testVodToggleAndPurePlaybackRate() {
  const initial = { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok', mode: 'vod' };
  const h = makeHarness({ volume: 1, translateVod: false }, initial);
  await flush();
  const m = h.getStateMessages[0];
  assert.strictEqual(m.vod, true);
  assert.strictEqual(m.live, false, 'translateVod=false disables VOD autostart');
  assert.strictEqual(m.watch, '');
  assert.strictEqual(m.alive, false);
  assert.strictEqual(m.t, null);
  await h.nextPoll(h.state(2, [{ id: 9, start: 0, end: 2, en: 'No.', ru: 'Не переводить.' }], 'vod'));
  assert.strictEqual(h.synthRequests.length, 0);
  assert.strictEqual(findById(h.document.body, 'rulv-caption').classList.contains('rulv-hidden'), true);

  const rate = h.sandbox.rulvVodPlaybackRate;
  assert.strictEqual(typeof rate, 'function');
  assert.strictEqual(rate(4, 2), 1.35);
  assert.strictEqual(rate(1, 5), 1);
  assert.strictEqual(rate(3, 2), 1.35);
  assert.strictEqual(rate(2.5, 2.5), 1);
  assert.strictEqual(rate(0, 2), 1);
}

async function testPageAudioGraphAndGainDucking() {
  FakeAudio.instances = [];
  FakeAudio.defaultDuration = 4.0;
  FakeAudioContext.instances = [];
  FakeAudioContext.startState = 'running';
  FakeAudioContext.allowResume = true;
  const initial = { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok', mode: 'live' };
  const h = makeHarness(
    { volume: 0.8, voiceEnabled: true, muteOriginal: true, translateVod: true },
    initial,
    { live: true, videoVolume: 0.6, AudioContext: FakeAudioContext }
  );
  await flush();
  assert.strictEqual(FakeAudioContext.instances.length, 1, 'one AudioContext is enough');
  const ctx = FakeAudioContext.instances[0];
  assert.strictEqual(ctx.createdSources, 1, 'source->gain->destination is built once');
  assert.strictEqual(h.video.volume, 1, 'the media element is kept at full scale');
  assert.strictEqual(h.video.muted, false, 'muted would silence the captured source');
  assert.strictEqual(ctx.gains.length, 2, 'originalGain + zero-gain PCM sink');
  assert.ok(Math.abs(ctx.gains[0].gain.value - 0.6) < 1e-9,
    'originalGain reflects the user volume captured before interception; actual=' +
    ctx.gains[0].gain.value + ' state=' + ctx.state + ' videoVol=' + h.video.volume);
  assert.strictEqual(h.getStateMessages[0].watch, '', 'live page mode does not use yt-dlp');
  assert.strictEqual(h.getStateMessages[0].live, true);
  assert.strictEqual(h.getStateMessages[0].alive, true);

  await h.nextPoll(h.state(2, [], 'page'));
  await h.nextPoll(h.state(2, [], 'page'));
  assert.strictEqual(FakeAudioContext.instances.length, 1);
  assert.strictEqual(ctx.createdSources, 1, 'polling must not create a second MediaElementAudioSourceNode');
  assert.strictEqual(ctx.gains.length, 2);

  await h.nextPoll(h.state(3, [{ id: 3, en: 'Hello.', ru: 'Привет.' }], 'page'));
  assert.strictEqual(h.synthRequests.length, 1);
  assert.ok(Math.abs(ctx.gains[0].gain.value - 0.6 * 0.15) < 1e-9,
    'originalGain ducks to 15% while Russian speech is active');
  h.respondSynth(0);
  await flush();
  assert.strictEqual(FakeAudio.instances.length, 1);
  assert.strictEqual(FakeAudio.instances[0].played, true);

  h.video.volume = 0.3;
  h.emitVideo('volumechange');
  await flush();
  assert.strictEqual(h.video.volume, 1, 'user volume is mirrored through gain, not element volume');
  assert.ok(Math.abs(ctx.gains[0].gain.value - 0.3 * 0.15) < 1e-9);
  FakeAudio.instances[0].onended();
  await flush();
  assert.ok(Math.abs(ctx.gains[0].gain.value - 0.3) < 1e-9,
    'originalGain returns to the user volume after the phrase');
  assert.strictEqual(h.video.muted, false, 'ducking never uses video.muted');
  assert.strictEqual(FakeAudioContext.instances.length, 1);
  assert.strictEqual(ctx.createdSources, 1);
}

async function testPageAudioSuspendedDoesNotIntercept() {
  FakeAudioContext.instances = [];
  FakeAudioContext.startState = 'suspended';
  FakeAudioContext.allowResume = false;
  const initial = { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok', mode: 'live' };
  const h = makeHarness(
    { volume: 0.8, voiceEnabled: true, muteOriginal: true, translateVod: true },
    initial,
    { live: true, videoVolume: 0.6, videoMuted: true, AudioContext: FakeAudioContext }
  );
  await flush();
  const ctx = FakeAudioContext.instances[0];
  assert(ctx, 'AudioContext is created to try resume');
  assert.strictEqual(ctx.state, 'suspended');
  assert.strictEqual(ctx.createdSources, 0, 'do not route the video until the context is running');
  assert.strictEqual(h.video.volume, 0.6, 'no interception while context is suspended');
  assert.strictEqual(h.video.muted, true);
  assert.strictEqual(findById(h.document.body, 'rulv-ru').textContent,
    'Нажмите на видео, чтобы включить перевод звука');

  FakeAudioContext.allowResume = true;
  await h.nextPoll(h.state(2, [], 'live'));
  await flush();
  assert.strictEqual(ctx.state, 'running');
  assert.strictEqual(ctx.createdSources, 1, 'retry after a user gesture can intercept');
  assert.strictEqual(h.video.volume, 1);
  assert.strictEqual(h.video.muted, false);
  assert.strictEqual(ctx.gains[0].gain.value, 0,
    'the user had muted the original: capture works, listening stays silent via gain');
}

async function testStoppedByUserHidesOverlayAndAllowsRestart() {
  FakeAudioContext.instances = [];
  FakeAudioContext.startState = 'running';
  FakeAudioContext.allowResume = true;
  const initial = { seq: 1, videoId: '38f14vHSCFo', segments: [], level: 'ok', status: 'ok', mode: 'live' };
  const h = makeHarness(
    { volume: 1, voiceEnabled: true, muteOriginal: true, translateVod: true },
    initial,
    { live: true, AudioContext: FakeAudioContext }
  );
  await flush();
  await h.nextPoll(h.state(2, [], 'page'));
  await h.nextPoll(h.state(3, [{ id: 3, en: 'Hello.', ru: 'Привет.' }], 'page'));
  assert.strictEqual(findById(h.document.body, 'rulv-caption').classList.contains('rulv-hidden'), false);
  assert.strictEqual(findById(h.document.body, 'rulv-ru').textContent, 'Привет.');

  await h.nextPoll({ __getStateResponse: {
    ok: false, error: 'Failed to fetch', engine: { ok: false, stoppedByUser: true }, stoppedByUser: true
  } });
  assert.strictEqual(findById(h.document.body, 'rulv-caption').classList.contains('rulv-hidden'), true,
    'stopped-by-user engine error must hide the video overlay');

  await h.nextPoll(h.state(4, [], 'page'));
  await h.nextPoll(h.state(5, [{ id: 5, en: 'Again.', ru: 'Снова.' }], 'page'));
  assert.strictEqual(findById(h.document.body, 'rulv-caption').classList.contains('rulv-hidden'), false,
    'after a successful state response the overlay works again');
  assert.strictEqual(findById(h.document.body, 'rulv-ru').textContent, 'Снова.');
}

(async () => {
  await testVolumeZeroAndImmediateChange();
  await testVolumeZeroDoesNotMuteOriginalAndRestoresImmediately();
  await testNoBacklogBoostForNonLive();
  await testLiveBacklogBoost();
  await testRateClampAndFallback();
  await testVodPreloadsPlaybackPauseAndSeek();
  await testVodLateTtsIsSkipped();
  await testVodVolumeZeroKeepsCaptionsAndSkipsTts();
  await testVodToggleAndPurePlaybackRate();
  await testPageAudioGraphAndGainDucking();
  await testPageAudioSuspendedDoesNotIntercept();
  await testStoppedByUserHidesOverlayAndAllowsRestart();
  console.log('OK: content.js settings + VOD tests passed');
})().catch((error) => {
  console.error(error && error.stack || error);
  process.exitCode = 1;
});
