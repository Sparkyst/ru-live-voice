/* RU Live Voice content script (Silero neural voice edition).
 *
 * Runs on YouTube. Polls the local translation bridge through the extension's
 * background service worker, displays Russian captions over the player and
 * asks the local Silero v5.6 TTS server for expressive 48 kHz speech for every
 * new Russian phrase. The returned WAV is played from a Blob URL.
 */

// Pure helper: live streams only. A non-zero `backlog` is the number of
// phrases still waiting *after* the current phrase was taken from the queue.
function rulvLiveCatchupRate(baseRate, backlog, live, maxRate) {
  if (!live || backlog <= 0) return baseRate;
  const factor = backlog >= 2 ? 1.2 : 1.1;
  return Math.min(maxRate, baseRate * factor);
}

(() => {
  'use strict';

  // Fallback for older local bridges that did not expose state.videoId yet.
  // A current bridge supplies the real target ID dynamically in /api/state.
  const FALLBACK_VIDEO_ID = '38f14vHSCFo';
  const POLL_MS = 650;
  const MIN_RATE = 0.8;
  const MAX_RATE = 1.5;
  const DEFAULTS = Object.freeze({
    voiceEnabled: true,
    muteOriginal: true,
    showSubtitles: true,
    rate: 1.05,
    volume: 1.0,
    voice: 'baya',
    emotion: 2
  });

  let settings = { ...DEFAULTS };
  let overlay = null;
  let ruEl = null;
  let enEl = null;
  let latest = null;
  let lastSeq = null;
  let lastSpokenId = 0;
  let speechQueue = [];
  let speaking = false;
  let speechGeneration = 0;
  let currentAudio = null;
  let currentBlobUrl = null;
  let wasTarget = false;
  let pauseHandled = false;
  let mutedByUs = false;
  let originalMuted = null;
  let bridgeVideoId = null;
  let notice = '';

  // ---------- page recognition -------------------------------------------

  function currentVideoId() {
    try {
      const url = new URL(location.href);
      if (url.hostname !== 'www.youtube.com') return '';
      return url.searchParams.get('v') ||
        (url.pathname.startsWith('/live/') ? url.pathname.split('/')[2] || '' : '');
    } catch (_) {
      return '';
    }
  }

  function isTargetPage() {
    try {
      const videoId = currentVideoId();
      const target = bridgeVideoId === null ? FALLBACK_VIDEO_ID : bridgeVideoId;
      return !!videoId && videoId === target;
    } catch (_) {
      return false;
    }
  }

  function getVideo() {
    return document.querySelector('video.html5-main-video') ||
      document.querySelector('#movie_player video') ||
      document.querySelector('video');
  }

  function isVideoPaused() {
    const video = getVideo();
    return !video || video.paused;
  }

  // ---------- caption overlay --------------------------------------------

  function attachOverlay() {
    if (!overlay) return;
    const host = document.fullscreenElement || document.body || document.documentElement;
    if (host && overlay.parentElement !== host) host.appendChild(overlay);
  }

  function ensureOverlay() {
    if (overlay && overlay.isConnected) return overlay;
    if (!document.body) return null;
    overlay = document.getElementById('rulv-caption');
    if (!overlay) {
      overlay = document.createElement('div');
      overlay.id = 'rulv-caption';
      overlay.className = 'rulv-hidden';
      overlay.setAttribute('aria-live', 'polite');
      overlay.setAttribute('aria-atomic', 'true');
    }
    ruEl = overlay.querySelector('#rulv-ru') || document.createElement('div');
    enEl = overlay.querySelector('#rulv-en') || document.createElement('div');
    ruEl.id = 'rulv-ru';
    enEl.id = 'rulv-en';
    if (!ruEl.parentElement) overlay.appendChild(ruEl);
    if (!enEl.parentElement) overlay.appendChild(enEl);
    attachOverlay();
    return overlay;
  }

  function renderOverlay() {
    if (notice && settings.showSubtitles && currentVideoId() && (isLivePage() || isTargetPage())) {
      if (!ensureOverlay()) return;
      ruEl.textContent = notice;
      enEl.textContent = '';
      enEl.style.display = 'none';
      overlay.classList.remove('rulv-hidden');
      attachOverlay();
      return;
    }
    if (!isTargetPage() || !settings.showSubtitles || !latest) {
      if (overlay) overlay.classList.add('rulv-hidden');
      return;
    }
    if (!ensureOverlay()) return;
    ruEl.textContent = latest.ru || '';
    enEl.textContent = latest.en || '';
    enEl.style.display = latest.en ? '' : 'none';
    overlay.classList.remove('rulv-hidden');
    attachOverlay();
  }

  // ---------- neural TTS playback ---------------------------------------

  function clamp(value, min, max) {
    return Math.min(max, Math.max(min, value));
  }

  function currentVolume() {
    const volume = Number(settings.volume);
    return Number.isFinite(volume) ? clamp(volume, 0, 1) : DEFAULTS.volume;
  }

  function currentRate() {
    const rate = Number(settings.rate);
    return Number.isFinite(rate) ? clamp(rate, MIN_RATE, MAX_RATE) : DEFAULTS.rate;
  }

  function base64ToBlob(base64, type) {
    const binary = atob(base64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    return new Blob([bytes], { type });
  }

  function cleanupAudio() {
    if (currentAudio) {
      try {
        currentAudio.onended = null;
        currentAudio.onerror = null;
        currentAudio.pause();
        currentAudio.removeAttribute('src');
        currentAudio.load();
      } catch (_) {}
      currentAudio = null;
    }
    if (currentBlobUrl) {
      try { URL.revokeObjectURL(currentBlobUrl); } catch (_) {}
      currentBlobUrl = null;
    }
  }

  function stopSpeech() {
    speechGeneration++;
    speaking = false;
    cleanupAudio();
  }

  function fallbackSystemVoice(text, generation) {
    // Emergency fallback only: if the local neural TTS is unreachable, keep
    // the captions usable with the browser's built-in Russian voice.
    try {
      if (!window.speechSynthesis) { speaking = false; return; }
      const volume = currentVolume();
      if (volume <= 0) { speaking = false; return; }
      const utterance = new SpeechSynthesisUtterance(text);
      utterance.lang = 'ru-RU';
      utterance.rate = currentRate();
      utterance.volume = volume;
      const voices = window.speechSynthesis.getVoices() || [];
      const russian = voices.find((v) => /^ru([-_]|$)/i.test(v.lang || '') && v.localService) ||
        voices.find((v) => /^ru([-_]|$)/i.test(v.lang || ''));
      if (russian) utterance.voice = russian;
      utterance.onend = () => {
        if (generation !== speechGeneration) return;
        speaking = false;
        setTimeout(speakNext, 80);
      };
      utterance.onerror = () => {
        if (generation !== speechGeneration) return;
        speaking = false;
        setTimeout(speakNext, 100);
      };
      window.speechSynthesis.speak(utterance);
    } catch (error) {
      console.warn('[RU Live Voice] fallback voice failed:', error);
      speaking = false;
    }
  }

  function speakNext() {
    if (speaking || !settings.voiceEnabled || currentVolume() <= 0 || !isTargetPage() || isVideoPaused()) return;
    const next = speechQueue.shift();
    if (!next || !next.ru) return;

    speaking = true;
    const generation = speechGeneration;
    // On a live stream only, catch up when more phrases are already waiting
    // behind this one. VOD uses playbackRate alignment instead (no boost).
    const rate = rulvLiveCatchupRate(currentRate(), speechQueue.length, isLivePage(), MAX_RATE);

    const request = {
      type: 'synthesize',
      body: {
        text: next.ru,
        voice: settings.voice || 'baya',
        rate: Number(rate.toFixed(2)),
        emotion: Number(settings.emotion) || 0
      }
    };

    try {
      chrome.runtime.sendMessage(request, (response) => {
        const lastError = chrome.runtime.lastError;
        if (generation !== speechGeneration) return;
        if (currentVolume() <= 0) {
          // Volume was set to zero while the TTS request was in flight.
          speaking = false;
          return;
        }
        if (lastError || !response || !response.ok || !response.audio) {
          console.warn('[RU Live Voice] neural TTS unavailable:', (lastError && lastError.message) || (response && response.error));
          fallbackSystemVoice(next.ru, generation);
          return;
        }
        try {
          const blob = base64ToBlob(response.audio, 'audio/wav');
          const url = URL.createObjectURL(blob);
          currentBlobUrl = url;
          const audio = new Audio(url);
          currentAudio = audio;
          audio.volume = currentVolume();

          const finish = () => {
            if (generation !== speechGeneration) return;
            cleanupAudio();
            speaking = false;
            setTimeout(speakNext, 60);
          };
          audio.onended = finish;
          audio.onerror = () => {
            if (generation !== speechGeneration) return;
            console.warn('[RU Live Voice] neural audio playback error; using fallback voice');
            cleanupAudio();
            fallbackSystemVoice(next.ru, generation);
          };
          const played = audio.play();
          if (played && typeof played.catch === 'function') {
            played.catch((error) => {
              if (generation !== speechGeneration) return;
              console.warn('[RU Live Voice] audio.play rejected:', error && error.name);
              cleanupAudio();
              fallbackSystemVoice(next.ru, generation);
            });
          }
        } catch (error) {
          if (generation !== speechGeneration) return;
          console.warn('[RU Live Voice] could not start neural audio:', error);
          speaking = false;
          setTimeout(speakNext, 100);
        }
      });
    } catch (error) {
      if (generation !== speechGeneration) return;
      console.warn('[RU Live Voice] message to TTS worker failed:', error);
      fallbackSystemVoice(next.ru, generation);
    }
  }

  // ---------- original audio ducking ------------------------------------

  function applyMute() {
    const video = getVideo();
    if (!video) return;
    const wantMuted = isTargetPage() && settings.voiceEnabled && settings.muteOriginal && currentVolume() > 0;
    if (wantMuted) {
      if (!mutedByUs) {
        originalMuted = video.muted;
        mutedByUs = true;
      }
      if (!video.muted) video.muted = true;
    } else if (mutedByUs) {
      if (originalMuted === false) video.muted = false;
      mutedByUs = false;
      originalMuted = null;
    }
  }

  // ---------- state polling ---------------------------------------------

  // YouTube marks live broadcasts in the player; the engine double-checks with yt-dlp.
  function isLivePage() {
    try {
      const player = document.getElementById('movie_player');
      if (player && player.classList.contains('ytp-live')) return true;
      const badge = document.querySelector('.ytp-live-badge');
      return !!(badge && badge.offsetParent !== null);
    } catch (_) {
      return false;
    }
  }

  // What this tab tells the engine on every poll:
  //  watch - follow the stream in this tab (visible tab; the focused window wins),
  //  alive - a live stream is playing here, keep an auto-started engine running,
  //  live  - a live stream is playing and the engine may be started automatically.
  function pollInfo() {
    const info = { watch: '', focus: false, alive: false, live: false };
    try {
      const id = currentVideoId();
      if (!/^[A-Za-z0-9_-]{11}$/.test(id)) return info;
      const playing = !isVideoPaused();
      const live = isLivePage();
      const focus = document.hasFocus();
      if (document.visibilityState === 'visible' && (focus || playing)) {
        info.watch = id;
        info.focus = focus;
      }
      info.alive = playing && (live || id === bridgeVideoId);
      info.live = playing && live;
    } catch (_) {}
    return info;
  }

  function sendGetState() {
    return new Promise((resolve) => {
      try {
        if (!chrome.runtime || !chrome.runtime.id) {
          resolve({ ok: false, error: 'Контекст расширения обновляется — перезагрузи страницу.' });
          return;
        }
        chrome.runtime.sendMessage({ type: 'getState', ...pollInfo() }, (response) => {
          const lastError = chrome.runtime.lastError;
          if (lastError) resolve({ ok: false, error: lastError.message });
          else resolve(response || { ok: false, error: 'Нет ответа от фоновой службы' });
        });
      } catch (error) {
        resolve({ ok: false, error: String(error) });
      }
    });
  }

  function onState(state) {
    if (!state || typeof state.seq !== 'number') return;
    if (typeof state.videoId === 'string') bridgeVideoId = state.videoId;

    if (!isTargetPage()) {
      if (wasTarget) {
        wasTarget = false;
        lastSeq = null;
        lastSpokenId = 0;
        latest = null;
        speechQueue = [];
        stopSpeech();
        applyMute();
        renderOverlay();
      } else if (overlay) {
        overlay.classList.add('rulv-hidden');
      }
      return;
    }
    if (!wasTarget) {
      wasTarget = true;
      lastSeq = null;
      lastSpokenId = 0;
      latest = null;
      pauseHandled = false;
    }

    const segments = Array.isArray(state.segments) ? state.segments : [];
    if (segments.length) latest = segments[segments.length - 1];

    // If the video is paused, stop narrating. Captions arriving during the
    // pause only advance the baseline; after resume we narrate future phrases
    // instead of reading a stale backlog.
    if (isVideoPaused()) {
      if (!pauseHandled) {
        pauseHandled = true;
        speechQueue = [];
        stopSpeech();
      }
    } else {
      pauseHandled = false;
      speakNext();
    }

    if (lastSeq === null) {
      // First look at the bridge: never replay history that was already
      // spoken before this page or the updated extension was opened.
      lastSeq = state.seq;
      lastSpokenId = state.seq;
    } else if (state.seq < lastSeq) {
      // The local translator restarted and its sequence reset.
      speechQueue = [];
      stopSpeech();
      lastSeq = state.seq;
      lastSpokenId = state.seq;
    } else if (state.seq > lastSeq) {
      const paused = isVideoPaused();
      if (settings.voiceEnabled && currentVolume() > 0 && !paused) {
        const fresh = segments
          .filter((segment) => segment.id > lastSpokenId && segment.ru)
          .sort((a, b) => a.id - b.id);
        for (const segment of fresh) speechQueue.push(segment);
        // Stay close to live: never keep a long stale queue of old phrases.
        while (speechQueue.length > 2) speechQueue.shift();
      }
      lastSeq = state.seq;
      lastSpokenId = state.seq;
      speakNext();
    }

    applyMute();
    renderOverlay();
  }

  async function pollState() {
    const response = await sendGetState();
    if (response && response.ok && response.state) {
      const st = response.state;
      // Short hint until the first phrase of this stream arrives.
      notice = (isTargetPage() && !(st.segments && st.segments.length) && st.level !== 'ok')
        ? 'RU Live Voice: ' + (st.status || 'подключаюсь…') : '';
      onState(st);
    } else {
      const engine = response && response.engine;
      if (engine && engine.ok && (engine.starting || engine.running)) {
        notice = 'RU Live Voice: запускаю переводчик… (первый запуск — до минуты)';
      } else if (engine && !engine.ok && !engine.noHost && engine.error) {
        notice = 'RU Live Voice: ' + engine.error;
      } else {
        notice = '';
      }
      renderOverlay();
    }

    setTimeout(pollState, POLL_MS);
  }

  // ---------- settings --------------------------------------------------

  function clampSettings(raw) {
    const rate = Number(raw.rate);
    const volume = Number(raw.volume);
    const emotion = Number(raw.emotion);
    const allowedVoices = ['baya', 'xenia', 'kseniya', 'eugene', 'aidar'];
    return {
      voiceEnabled: raw.voiceEnabled !== false,
      muteOriginal: raw.muteOriginal !== false,
      showSubtitles: raw.showSubtitles !== false,
      rate: Number.isFinite(rate) ? clamp(rate, MIN_RATE, MAX_RATE) : DEFAULTS.rate,
      volume: Number.isFinite(volume) ? clamp(volume, 0, 1) : DEFAULTS.volume,
      voice: allowedVoices.includes(raw.voice) ? raw.voice : DEFAULTS.voice,
      emotion: Number.isFinite(emotion) ? clamp(Math.round(emotion), 0, 3) : DEFAULTS.emotion
    };
  }

  chrome.storage.local.get(DEFAULTS, (items) => {
    settings = clampSettings({ ...DEFAULTS, ...(items || {}) });
    ensureOverlay();
    attachOverlay();
    applyMute();
    renderOverlay();
    pollState();
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local') return;
    const previous = settings;
    const next = { ...settings };
    for (const [key, change] of Object.entries(changes)) {
      if (key in DEFAULTS) next[key] = change.newValue;
    }
    settings = clampSettings(next);
    const volumeNow = currentVolume();
    if (currentAudio) {
      try { currentAudio.volume = volumeNow; } catch (_) {}
    }
    if (Number(previous.volume) > 0 && volumeNow <= 0) {
      speechQueue = [];
    }

    if (previous.voiceEnabled && !settings.voiceEnabled) {
      speechQueue = [];
      stopSpeech();
    } else if (!previous.voiceEnabled && settings.voiceEnabled) {
      // Do not read old captions when narration is switched back on.
      lastSpokenId = lastSeq === null ? 0 : lastSeq;
      speakNext();
    }
    // Called for every settings change, including volume 0↔>0, so the
    // original audio is unmuted at volume 0 and muted again when voice returns.
    applyMute();
    renderOverlay();
    if (settings.voiceEnabled && volumeNow > 0) speakNext();
  });

  document.addEventListener('fullscreenchange', () => {
    attachOverlay();
    renderOverlay();
  });

  window.addEventListener('pagehide', () => {
    speechQueue = [];
    stopSpeech();
  });
})();
