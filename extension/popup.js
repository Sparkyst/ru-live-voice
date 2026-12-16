'use strict';

const STATE_URL = 'http://127.0.0.1:48765/api/state';
const TTS_URL = 'http://127.0.0.1:48766/synthesize';
const DEFAULTS = Object.freeze({
  voiceEnabled: true,
  muteOriginal: true,
  showSubtitles: true,
  rate: 1.05,
  volume: 1.0,
  voice: 'baya',
  emotion: 2,
  translateVod: true
});
const VOICES = Object.freeze([
  { id: 'baya', label: 'Baya — энергичная, живая (женский)' },
  { id: 'xenia', label: 'Xenia — выразительная, с вопросами (женский)' },
  { id: 'kseniya', label: 'Kseniya — мягкая, тёплая (женский)' },
  { id: 'aidar', label: 'Aidar — спокойный, дикторский (мужской)' },
  { id: 'eugene', label: 'Eugene — ровный, разговорный (мужской)' }
]);
const EMOTION_LABELS = ['Ровно', 'Мягко', 'Живо', 'Драматично'];
const MIN_RATE = 0.8;
const MAX_RATE = 1.5;

const $ = (id) => document.getElementById(id);
let settings = { ...DEFAULTS };
let testAudio = null;

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

function clampRate(value) {
  const number = Number(value);
  return Number.isFinite(number) ? clamp(number, MIN_RATE, MAX_RATE) : DEFAULTS.rate;
}

function clampVolume(value) {
  const number = Number(value);
  return Number.isFinite(number) ? clamp(number, 0, 1) : DEFAULTS.volume;
}

function clampEmotion(value) {
  const number = Number(value);
  return Number.isFinite(number) ? clamp(Math.round(number), 0, 3) : DEFAULTS.emotion;
}

function showValues() {
  $('rateValue').textContent = Number(settings.rate).toFixed(2).replace(/0$/, '') + '×';
  $('volumeValue').textContent = Math.round(Number(settings.volume) * 100) + '%';
  const level = Math.min(3, Math.max(0, Math.round(Number(settings.emotion) || 0)));
  $('emotionValue').textContent = EMOTION_LABELS[level];
  $('rate').value = String(settings.rate);
  $('volume').value = String(settings.volume);
  $('emotion').value = String(level);
}

function putSettings(patch) {
  Object.assign(settings, patch);
  chrome.storage.local.set(patch);
}

function refreshVoiceOptions() {
  const select = $('voice');
  select.replaceChildren();
  for (const voice of VOICES) {
    const option = document.createElement('option');
    option.value = voice.id;
    option.textContent = voice.label;
    select.appendChild(option);
  }
  if (!VOICES.some((v) => v.id === settings.voice)) settings.voice = DEFAULTS.voice;
  select.value = settings.voice;
}

function resetTestButton() {
  const button = $('testVoice');
  button.disabled = false;
  button.textContent = 'Проверить голос';
}

function testNeuralVoice() {
  if (testAudio) {
    try { testAudio.pause(); } catch (_) {}
    testAudio = null;
  }
  const button = $('testVoice');
  $('voiceHint').textContent = '';
  const volume = clampVolume(settings.volume);
  if (volume <= 0) {
    $('voiceHint').textContent = 'Громкость 0% — звук выключен. Увеличьте громкость, чтобы проверить голос.';
    resetTestButton();
    return;
  }
  button.disabled = true;
  button.textContent = 'Генерирую нейроголос…';

  const text = 'Неужели это действительно работает? Отлично! Вот это совсем другой уровень — живой, выразительный голос!';
  const params = new URLSearchParams({
    text,
    voice: settings.voice,
    rate: String(clampRate(settings.rate)),
    emotion: String(clampEmotion(settings.emotion))
  });
  const audio = new Audio(TTS_URL + '?' + params.toString());
  audio.volume = volume;
  testAudio = audio;
  audio.onended = resetTestButton;
  audio.onerror = () => {
    $('voiceHint').textContent = 'Нейроголос не отвечает. Проверь, что локальный TTS-сервер запущен.';
    resetTestButton();
  };
  audio.play().then(() => {
    button.textContent = 'Произношу…';
  }).catch((error) => {
    $('voiceHint').textContent = 'Не удалось воспроизвести: ' + (error && error.name ? error.name : 'ошибка звука');
    resetTestButton();
  });
}

function onReady() {
  chrome.storage.local.get({ ...DEFAULTS, engineStoppedByUser: false }, (items) => {
    engineStoppedByUser = items && items.engineStoppedByUser === true;
    settings = { ...DEFAULTS, ...(items || {}) };
    settings.rate = clampRate(settings.rate);
    settings.volume = clampVolume(settings.volume);
    settings.emotion = clampEmotion(settings.emotion);
    settings.voice = VOICES.some((v) => v.id === settings.voice) ? settings.voice : DEFAULTS.voice;
    settings.voiceEnabled = settings.voiceEnabled !== false;
    settings.muteOriginal = settings.muteOriginal !== false;
    settings.showSubtitles = settings.showSubtitles !== false;
    settings.translateVod = settings.translateVod !== false;

    $('voiceEnabled').checked = settings.voiceEnabled;
    $('muteOriginal').checked = settings.muteOriginal;
    $('showSubtitles').checked = settings.showSubtitles;
    $('translateVod').checked = settings.translateVod;
    showValues();
    refreshVoiceOptions();

    $('voiceEnabled').addEventListener('change', (event) => putSettings({ voiceEnabled: event.target.checked }));
    $('muteOriginal').addEventListener('change', (event) => putSettings({ muteOriginal: event.target.checked }));
    $('showSubtitles').addEventListener('change', (event) => putSettings({ showSubtitles: event.target.checked }));
    $('translateVod').addEventListener('change', (event) => putSettings({ translateVod: event.target.checked }));

    $('voice').addEventListener('change', (event) => {
      putSettings({ voice: event.target.value });
    });

    $('emotion').addEventListener('input', (event) => {
      putSettings({ emotion: clampEmotion(event.target.value) });
      showValues();
    });

    $('rate').addEventListener('input', (event) => {
      putSettings({ rate: clampRate(event.target.value) });
      showValues();
    });

    $('volume').addEventListener('input', (event) => {
      putSettings({ volume: clampVolume(event.target.value) });
      if (testAudio) {
        try { testAudio.volume = settings.volume; } catch (_) {}
      }
      if (settings.volume > 0) $('voiceHint').textContent = '';
      showValues();
    });

    $('testVoice').addEventListener('click', testNeuralVoice);
    $('engineStart').addEventListener('click', () => engineCommand('start'));
    $('engineStop').addEventListener('click', () => engineCommand('stop'));

    if (chrome.storage.onChanged && chrome.storage.onChanged.addListener) {
      chrome.storage.onChanged.addListener((changes, area) => {
        if (area === 'local' && Object.prototype.hasOwnProperty.call(changes, 'engineStoppedByUser')) {
          engineStoppedByUser = changes.engineStoppedByUser.newValue === true;
        }
      });
    }

    pollBridge();
    setInterval(pollBridge, 1000);
  });
}

let engineNote = '';
let engineStoppedByUser = false;

function engineCommand(cmd) {
  engineStoppedByUser = cmd === 'stop';
  chrome.storage.local.set({ engineStoppedByUser });
  engineNote = cmd === 'start' ? 'Запускаю переводчик… (до минуты)' : 'Останавливаю…';
  $('status').textContent = engineNote;
  $('status').className = 'status loading';
  chrome.runtime.sendMessage({ type: 'native', cmd }, (reply) => {
    const err = chrome.runtime.lastError;
    if (err || !reply || !reply.ok) {
      const noHost = !reply || reply.noHost;
      engineNote = noHost
        ? 'Автозапуск недоступен: запустите ярлык «RU Live Voice - запустить переводчик» или переустановите RU Live Voice.'
        : 'Не удалось: ' + ((reply && reply.error) || (err && err.message) || 'нет ответа');
    } else if (cmd === 'stop') {
      engineNote = 'Переводчик остановлен.';
    }
    pollBridge();
  });
}

async function pollBridge() {
  const status = $('status');
  try {
    const response = await fetch(STATE_URL + '?_ts=' + Date.now(), { cache: 'no-store' });
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const state = await response.json();
    if (engineStoppedByUser) {
      $('engineStart').hidden = false;
      $('engineStop').hidden = true;
      status.textContent = 'Переводчик выключен. Нажмите «Запустить переводчик», чтобы включить снова';
      status.className = 'status ended';
      $('nowRu').textContent = '—';
      $('nowEn').textContent = '';
      return;
    }
    engineNote = '';
    $('engineStart').hidden = true;
    $('engineStop').hidden = false;
    status.textContent = state.status || 'Переводчик на связи';
    status.className = 'status ' + (state.level === 'ok' ? 'ok' : state.level === 'ended' ? 'ended' : state.level === 'error' ? 'error' : 'loading');

    const segments = Array.isArray(state.segments) ? state.segments : [];
    const last = segments.length ? segments[segments.length - 1] : null;
    $('nowRu').textContent = last ? (last.ru || '—') : 'Новых реплик пока нет';
    $('nowEn').textContent = last && last.en ? last.en : '';
  } catch (_) {
    $('engineStart').hidden = false;
    $('engineStop').hidden = true;
    status.textContent = engineStoppedByUser
      ? 'Переводчик выключен. Нажмите «Запустить переводчик», чтобы включить снова'
      : (engineNote || 'Переводчик выключен. Он запустится сам, когда вы откроете прямой эфир YouTube.');
    status.className = 'status ' + (engineNote ? 'loading' : 'ended');
    $('nowRu').textContent = '—';
    $('nowEn').textContent = '';
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', onReady);
} else {
  onReady();
}
