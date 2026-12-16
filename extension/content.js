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

function rulvVodPlaybackRate(ttsDuration, slot) {
  const duration = Number(ttsDuration);
  const slotSeconds = Number(slot);
  if (!Number.isFinite(duration) || !Number.isFinite(slotSeconds)
      || duration <= 0 || slotSeconds <= 0) return 1;
  return Math.min(1.35, Math.max(1, duration / slotSeconds));
}

(() => {
  'use strict';

  // Fallback for older local bridges that did not expose state.videoId yet.
  // A current bridge supplies the real target ID dynamically in /api/state.
  const FALLBACK_VIDEO_ID = '38f14vHSCFo';
  const POLL_MS = 650;
  const MIN_RATE = 0.8;
  const MAX_RATE = 1.5;
  const VOD_PRELOAD_SEC = 20;
  const VOD_TICK_MS = 100;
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
  let bridgeMode = '';
  let notice = '';
  let pageMode = ''; // 'live' | 'vod'
  let pageAudioContext = null;
  let pageOriginalGain = null;
  let pagePcmNode = null;
  let pagePcmSink = null;
  let pageAudioSource = null;
  let pageAudioSourceVideo = null;
  const pageMediaSources = new WeakMap();
  let pageAudioAttached = false;
  let pageAudioStarting = false;
  let pageAudioArmed = false;
  let pageAudioFailures = 0;
  let pageAudioHint = '';
  let pageCaptureVideoId = '';
  let pageOriginalMuted = false;
  let pageUserVolume = 1;
  let pageUserMuted = false;
  let pagePcmChunk = new Int16Array(8000);
  let pagePcmFill = 0;
  let pagePcmConnected = false;
  let pageHlsFallback = false;
  let engineStoppedByUser = false;
  let vodVideoId = null;
  let vodSegments = [];
  let vodRecords = new Map();
  let vodPlayed = new Set();
  let vodActive = null;
  let vodInFlight = 0;
  let vodTimer = 0;
  let vodLastSeq = null;
  let vodHookedVideo = null;
  let vodDuckVideo = null;
  let vodDuckBase = null;
  let vodDuckApplied = null;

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
    if (pageMode === 'page') return true;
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
    if (pageMode === 'page' && pageAudioHint) {
      if (!settings.showSubtitles) {
        if (overlay) overlay.classList.add('rulv-hidden');
        return;
      }
      if (!ensureOverlay()) return;
      ruEl.textContent = pageAudioHint;
      enEl.textContent = '';
      enEl.style.display = 'none';
      overlay.classList.remove('rulv-hidden');
      attachOverlay();
      return;
    }
    if (!settings.translateVod && !isLivePage() && pageMode !== 'page') {
      if (overlay) overlay.classList.add('rulv-hidden');
      return;
    }
    if (notice && settings.showSubtitles && (pageMode === 'page' || currentVideoId())
        && (isLivePage() || isTargetPage())) {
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
    refreshPageGain();
  }

  function fallbackSystemVoice(text, generation) {
    // Emergency fallback only: if the local neural TTS is unreachable, keep
    // the captions usable with the browser's built-in Russian voice.
    try {
      if (!window.speechSynthesis) { speaking = false; refreshPageGain(); return; }
      const volume = currentVolume();
      if (volume <= 0) { speaking = false; refreshPageGain(); return; }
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
        refreshPageGain();
        setTimeout(speakNext, 80);
      };
      utterance.onerror = () => {
        if (generation !== speechGeneration) return;
        speaking = false;
        refreshPageGain();
        setTimeout(speakNext, 100);
      };
      window.speechSynthesis.speak(utterance);
    } catch (error) {
      console.warn('[RU Live Voice] fallback voice failed:', error);
      speaking = false;
      refreshPageGain();
    }
  }

  function speakNext() {
    if (speaking || pageMode === 'vod' || !settings.voiceEnabled || currentVolume() <= 0 || !isTargetPage() || isVideoPaused()) return;
    const next = speechQueue.shift();
    if (!next || !next.ru) return;

    speaking = true;
    refreshPageGain();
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
          refreshPageGain();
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
            refreshPageGain();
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
          refreshPageGain();
          setTimeout(speakNext, 100);
        }
      });
    } catch (error) {
      if (generation !== speechGeneration) return;
      console.warn('[RU Live Voice] message to TTS worker failed:', error);
      fallbackSystemVoice(next.ru, generation);
    }
  }

  // ---------- VOD (normal YouTube videos) -------------------------------

  function releaseVodRecord(rec) {
    if (!rec) return;
    if (rec.url) {
      try { URL.revokeObjectURL(rec.url); } catch (_) {}
    }
    rec.url = null;
    rec.audio = null;
  }

  function clearVodRecords(keepActive) {
    for (const [id, rec] of Array.from(vodRecords.entries())) {
      if (keepActive && vodActive && id === vodActive.id) continue;
      releaseVodRecord(rec);
      vodRecords.delete(id);
    }
  }

  function stopVodActive(removeRecord) {
    const active = vodActive;
    if (active) {
      vodActive = null;
      try {
        active.audio.onended = null;
        active.audio.onerror = null;
        active.audio.pause();
      } catch (_) {}
      if (removeRecord) {
        const rec = vodRecords.get(active.id);
        if (rec) {
          releaseVodRecord(rec);
          vodRecords.delete(active.id);
        }
      }
    }
    restoreVodDucking();
  }

  function restoreVodDucking() {
    const video = vodDuckVideo;
    if (video) {
      try {
        // If the value is no longer ours, the user changed it manually —
        // do not overwrite their setting.
        if (vodDuckApplied !== null && Math.abs(video.volume - vodDuckApplied) <= 0.01) {
          video.volume = vodDuckBase;
        }
      } catch (_) {}
    }
    vodDuckVideo = null;
    vodDuckBase = null;
    vodDuckApplied = null;
  }

  function refreshVodDucking() {
    const shouldDuck = pageMode === 'vod' && !!vodActive && settings.voiceEnabled
      && settings.muteOriginal && currentVolume() > 0;
    if (!shouldDuck) {
      restoreVodDucking();
      return;
    }
    const video = getVideo();
    if (!video) return;
    if (vodDuckVideo && vodDuckVideo !== video) restoreVodDucking();
    if (vodDuckApplied === null || !vodDuckVideo) {
      vodDuckVideo = video;
      vodDuckBase = Math.min(1, Math.max(0, Number(video.volume)));
    } else if (Math.abs(video.volume - vodDuckApplied) > 0.01) {
      // The user moved the player volume while a phrase was ducked.
      vodDuckBase = Math.min(1, Math.max(0, Number(video.volume)));
    }
    if (!Number.isFinite(vodDuckBase)) vodDuckBase = 1;
    const target = vodDuckBase * 0.15;
    try { video.volume = target; } catch (_) {}
    vodDuckApplied = target;
  }

  function hookVideo(video) {
    if (!video || video === vodHookedVideo) return;
    vodHookedVideo = video;
    video.addEventListener('seeked', onVideoSeeked);
    video.addEventListener('pause', onVideoPause);
    video.addEventListener('play', onVideoPlay);
    video.addEventListener('volumechange', onVideoVolumeChange);
  }

  function onVideoSeeked() {
    if (pageMode === 'page') {
      resetPagePhrase();
      speechQueue = [];
      stopSpeech();
      latest = null;
      renderOverlay();
      return;
    }
    if (pageMode !== 'vod') return;
    stopVodActive(true);
    clearVodRecords(false);
    vodPlayed.clear();
    vodSegments = [];
    latest = null;
    if (overlay) overlay.classList.add('rulv-hidden');
    vodTick();
  }

  function onVideoPause() {
    if (pageMode === 'page') {
      resetPagePhrase();
      speechQueue = [];
      stopSpeech();
      return;
    }
    if (pageMode !== 'vod' || !vodActive) return;
    try { vodActive.audio.pause(); } catch (_) {}
  }

  function onVideoPlay() {
    if (pageMode === 'page') {
      void ensurePageAudio();
      return;
    }
    if (pageMode !== 'vod' || !vodActive || !settings.voiceEnabled) return;
    playVodAudio(vodActive.audio);
  }

  function playVodAudio(audio) {
    try {
      const played = audio.play();
      if (played && typeof played.catch === 'function') {
        played.catch((error) => {
          if (pageMode === 'vod' && vodActive && vodActive.audio === audio) {
            console.warn('[RU Live Voice] VOD audio.play rejected:', error && error.name);
          }
        });
      }
    } catch (_) {}
  }

  function resetVodPlayback(hide) {
    stopVodActive(true);
    clearVodRecords(false);
    vodSegments = [];
    vodPlayed.clear();
    latest = null;
    if (hide !== false && overlay) overlay.classList.add('rulv-hidden');
  }

  function suspendVod() {
    resetVodPlayback(true);
    vodLastSeq = null;
  }

  function invalidateVodPreloads() {
    clearVodRecords(true);
  }

  function leaveVodMode() {
    if (vodTimer) {
      clearInterval(vodTimer);
      vodTimer = 0;
    }
    resetVodPlayback(true);
    vodLastSeq = null;
    vodVideoId = null;
    pageMode = '';
  }

  function releaseLiveOriginalMute() {
    if (!mutedByUs) return;
    const video = getVideo();
    if (originalMuted === false && video) video.muted = false;
    mutedByUs = false;
    originalMuted = null;
  }

  function enterVodMode(id) {
    if (pageMode === 'live') {
      speechQueue = [];
      stopSpeech();
      latest = null;
      wasTarget = false;
      pauseHandled = false;
    }
    releaseLiveOriginalMute();
    pageMode = 'vod';
    vodVideoId = id;
    vodLastSeq = null;
    resetVodPlayback(true);
    if (!vodTimer) vodTimer = setInterval(vodTick, VOD_TICK_MS);
    hookVideo(getVideo());
  }

  function vodFindDue(t) {
    for (const seg of vodSegments) {
      if (typeof seg.start !== 'number' || typeof seg.end !== 'number') continue;
      if (vodPlayed.has(seg.id)) continue;
      if (t < seg.start) break;
      if (t >= seg.end) {
        vodPlayed.add(seg.id);
        continue;
      }
      const rec = vodRecords.get(seg.id);
      if (rec && rec.state === 'ready') return { seg, rec };
      if (rec && rec.state === 'error') {
        vodPlayed.add(seg.id);
        continue;
      }
      return null;
    }
    return null;
  }

  function nextVodSegment(seg) {
    let next = null;
    for (const candidate of vodSegments) {
      if (candidate.id === seg.id || typeof candidate.start !== 'number') continue;
      if (candidate.start > seg.start + 0.01 && (!next || candidate.start < next.start)) {
        next = candidate;
      }
    }
    return next;
  }

  function finishVodActive(id) {
    if (!vodActive || vodActive.id !== id) return;
    const active = vodActive;
    vodActive = null;
    try {
      active.audio.onended = null;
      active.audio.onerror = null;
      active.audio.pause();
    } catch (_) {}
    const rec = vodRecords.get(id);
    if (rec) {
      releaseVodRecord(rec);
      vodRecords.delete(id);
    }
    restoreVodDucking();
    vodTick();
  }

  function vodStartPlayback(seg, rec) {
    const audio = rec.audio;
    if (!audio) return;
    const next = nextVodSegment(seg);
    let slot = next ? next.start - seg.start : (Number(seg.end) - Number(seg.start) + 0.4);
    if (!(slot > 0)) slot = Math.max(0.1, Number(seg.end) - Number(seg.start) + 0.4);
    const duration = Number(rec.duration) || Number(audio.duration) || 0;
    audio.playbackRate = rulvVodPlaybackRate(duration, slot);
    audio.preservesPitch = true;
    if ('webkitPreservesPitch' in audio) audio.webkitPreservesPitch = true;
    audio.volume = currentVolume();
    try { audio.currentTime = 0; } catch (_) {}
    vodActive = { id: seg.id, audio, record: rec };
    vodPlayed.add(seg.id);
    audio.onended = () => {
      if (!vodActive || vodActive.id !== seg.id) return;
      finishVodActive(seg.id);
    };
    audio.onerror = () => {
      if (!vodActive || vodActive.id !== seg.id) return;
      console.warn('[RU Live Voice] VOD TTS playback error');
      finishVodActive(seg.id);
    };
    refreshVodDucking();
    playVodAudio(audio);
  }

  function vodRequestTTS(seg) {
    if (vodRecords.has(seg.id) || vodInFlight >= 2) return false;
    const rec = { id: seg.id, state: 'loading', url: null, audio: null, duration: 0 };
    vodRecords.set(seg.id, rec);
    vodInFlight += 1;
    let settled = false;
    const settle = () => {
      if (settled) return;
      settled = true;
      vodInFlight = Math.max(0, vodInFlight - 1);
    };
    try {
      chrome.runtime.sendMessage({
        type: 'synthesize',
        body: {
          text: seg.ru,
          voice: settings.voice || DEFAULTS.voice,
          rate: Number(currentRate().toFixed(2)),
          emotion: Number(settings.emotion) || 0
        }
      }, (response) => {
        settle();
        if (vodRecords.get(seg.id) !== rec) return;
        const lastError = chrome.runtime.lastError;
        if (lastError || !response || !response.ok || !response.audio) {
          rec.state = 'error';
          if (pageMode === 'vod') vodTick();
          return;
        }
        try {
          const blob = base64ToBlob(response.audio, 'audio/wav');
          const url = URL.createObjectURL(blob);
          const audio = new Audio(url);
          rec.url = url;
          rec.audio = audio;
          const ready = () => {
            if (vodRecords.get(seg.id) !== rec) return;
            rec.duration = Number(audio.duration) || 0;
            rec.state = 'ready';
            vodTick();
          };
          audio.addEventListener('loadedmetadata', ready, { once: true });
          audio.onerror = () => {
            if (vodRecords.get(seg.id) !== rec) return;
            rec.state = 'error';
            vodTick();
          };
          audio.load();
          if (audio.readyState >= 1 && Number.isFinite(audio.duration) && audio.duration > 0) {
            ready();
          }
        } catch (_) {
          rec.state = 'error';
          if (pageMode === 'vod') vodTick();
        }
      });
    } catch (_) {
      settle();
      rec.state = 'error';
    }
    return true;
  }

  function vodPrefetch(video) {
    if (vodInFlight >= 2) return;
    const t = Number(video.currentTime) || 0;
    for (const seg of vodSegments) {
      if (typeof seg.start !== 'number' || typeof seg.end !== 'number') continue;
      if (seg.start > t + VOD_PRELOAD_SEC) break;
      if (seg.end < t) continue;
      if (vodPlayed.has(seg.id) || (vodActive && vodActive.id === seg.id)) continue;
      if (vodRecords.has(seg.id)) continue;
      if (vodInFlight >= 2) break;
      vodRequestTTS(seg);
    }
  }

  function vodTick() {
    if (pageMode !== 'vod' || !settings.translateVod) return;
    const video = getVideo();
    if (!video) return;
    hookVideo(video);
    const id = currentVideoId();
    if (!id || id !== vodVideoId) {
      if (vodActive) stopVodActive(true);
      if (latest) {
        latest = null;
        renderOverlay();
      }
      return;
    }
    const t = Number(video.currentTime) || 0;
    const playing = !video.paused;
    if (!settings.voiceEnabled) {
      if (vodActive) stopVodActive(true);
    } else if (vodActive) {
      if (!playing) {
        if (!vodActive.audio.paused) {
          try { vodActive.audio.pause(); } catch (_) {}
        }
      } else if (vodActive.audio.paused && !vodActive.audio.ended) {
        playVodAudio(vodActive.audio);
      }
    }
    if (!vodActive && playing && settings.voiceEnabled && currentVolume() > 0) {
      const due = vodFindDue(t);
      if (due) vodStartPlayback(due.seg, due.rec);
    }
    if (settings.voiceEnabled && currentVolume() > 0) vodPrefetch(video);
    let caption = null;
    for (const seg of vodSegments) {
      if (seg.start <= t && t <= seg.end + 1) caption = seg;
    }
    latest = caption;
    renderOverlay();
    refreshVodDucking();
  }

  function onVodState(state) {
    if (!settings.translateVod) {
      if (pageMode === 'live') {
        speechQueue = [];
        stopSpeech();
        latest = null;
        wasTarget = false;
        pauseHandled = false;
        releaseLiveOriginalMute();
        pageMode = '';
      } else if (pageMode === 'vod') {
        suspendVod();
      } else {
        latest = null;
        if (overlay) overlay.classList.add('rulv-hidden');
      }
      return;
    }
    const id = currentVideoId();
    if (!id || state.videoId !== id) return;
    if (pageMode !== 'vod' || vodVideoId !== id) enterVodMode(id);
    if (vodLastSeq !== null && state.seq < vodLastSeq) resetVodPlayback(true);
    vodLastSeq = state.seq;
    const incoming = Array.isArray(state.segments) ? state.segments : [];
    vodSegments = incoming
      .filter((s) => s && typeof s.start === 'number' && typeof s.end === 'number' && s.ru)
      .slice()
      .sort((a, b) => a.start - b.start);
    if (vodActive && !vodSegments.some((s) => s.id === vodActive.id)) {
      stopVodActive(true);
    }
    vodTick();
  }

  // ---------- in-page audio capture (page mode) -------------------------

  function sendPagePcmMessage(body) {
    try {
      chrome.runtime.sendMessage({ type: 'pagePcm', body }, () => {
        void chrome.runtime.lastError;
      });
    } catch (_) {}
  }

  function resetPagePcmBuffer() {
    pagePcmChunk = new Int16Array(8000);
    pagePcmFill = 0;
  }

  function resetPagePhrase() {
    resetPagePcmBuffer();
    if (pageMode !== 'page') return;
    const videoId = currentVideoId();
    if (!videoId) return;
    const video = getVideo();
    const t = video ? Number(video.currentTime) || 0 : 0;
    sendPagePcmMessage({ videoId, t, reset: true });
  }

  function pageInt16ToBase64(samples) {
    const bytes = new Uint8Array(samples.buffer);
    let binary = '';
    const step = 0x8000;
    for (let i = 0; i < bytes.length; i += step) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
    }
    return btoa(binary);
  }

  function sendPageChunk(samples) {
    if (pageMode !== 'page' || !pageAudioArmed) return;
    const videoId = currentVideoId();
    const video = getVideo();
    if (!videoId || !video || video.paused) return;
    sendPagePcmMessage({
      videoId,
      t: Number(video.currentTime) || 0,
      pcm: pageInt16ToBase64(samples)
    });
  }

  function resampleTo16k(input, inputRate) {
    if (inputRate === 16000) return input;
    const ratio = inputRate / 16000;
    const length = Math.max(1, Math.floor(input.length / ratio));
    const output = new Float32Array(length);
    for (let i = 0; i < length; i++) {
      output[i] = input[Math.min(input.length - 1, Math.floor(i * ratio))];
    }
    return output;
  }

  function pageAddAudioBlock(block) {
    if (pageMode !== 'page' || !pageAudioArmed) return;
    const video = getVideo();
    if (!video || video.paused) return;
    const samples = resampleTo16k(block, pageAudioContext.sampleRate);
    let offset = 0;
    while (offset < samples.length) {
      const take = Math.min(pagePcmChunk.length - pagePcmFill, samples.length - offset);
      for (let i = 0; i < take; i++) {
        let value = samples[offset + i];
        if (!Number.isFinite(value)) value = 0;
        value = Math.max(-1, Math.min(1, value));
        pagePcmChunk[pagePcmFill + i] = value < 0
          ? Math.round(value * 0x8000)
          : Math.round(value * 0x7fff);
      }
      pagePcmFill += take;
      offset += take;
      if (pagePcmFill === pagePcmChunk.length) {
        const chunk = pagePcmChunk;
        pagePcmChunk = new Int16Array(8000);
        pagePcmFill = 0;
        sendPageChunk(chunk);
      }
    }
  }

  async function setupPagePcmNode(ctx) {
    if (pagePcmNode) return;
    let node = null;
    if (ctx.audioWorklet && typeof AudioWorkletNode === 'function') {
      try {
        await ctx.audioWorklet.addModule(chrome.runtime.getURL('pcm-worklet.js'));
        node = new AudioWorkletNode(ctx, 'rulv-pcm', {
          numberOfInputs: 1, numberOfOutputs: 1,
          channelCount: 1, channelCountMode: 'explicit'
        });
        node.port.onmessage = (event) => {
          if (event.data) pageAddAudioBlock(event.data);
        };
      } catch (error) {
        console.warn('[RU Live Voice] AudioWorklet unavailable, using ScriptProcessor:', error);
        node = null;
      }
    }
    if (!node) {
      node = ctx.createScriptProcessor(4096, 1, 1);
      node.onaudioprocess = (event) => {
        const input = event.inputBuffer.getChannelData(0);
        pageAddAudioBlock(new Float32Array(input));
      };
    }
    node.connect(pagePcmSink);
    pagePcmNode = node;
  }

  function armPageAudio(video) {
    pageUserVolume = Math.min(1, Math.max(0, Number(video.volume)));
    pageUserMuted = !!video.muted;
    if (video.volume !== 1) video.volume = 1;
    if (video.muted) video.muted = false;
    pageAudioSourceVideo = video;
    pageAudioArmed = true;
    refreshPageGain();
  }

  function refreshPageGain() {
    if (!pageOriginalGain) return;
    if (pageMode !== 'page' || !pageAudioArmed) {
      pageOriginalGain.gain.value = 1;
      return;
    }
    const base = pageUserMuted ? 0 : pageUserVolume;
    const duck = (speaking && settings.voiceEnabled && settings.muteOriginal && currentVolume() > 0)
      ? 0.15 : 1;
    pageOriginalGain.gain.value = base * duck;
  }

  function onVideoVolumeChange() {
    if (pageMode !== 'page' || !pageAudioArmed) return;
    const video = pageAudioSourceVideo;
    if (!video) return;
    if (Math.abs(video.volume - 1) < 0.0001 && !video.muted) return;
    pageUserVolume = Math.min(1, Math.max(0, Number(video.volume) || 0));
    pageUserMuted = !!video.muted;
    if (video.volume !== 1) video.volume = 1;
    if (video.muted) video.muted = false;
    refreshPageGain();
  }

  async function ensurePageAudio() {
    if (pageMode !== 'page' || pageAudioStarting) return false;
    const video = getVideo();
    if (!video || video.paused || video.ended) return false;
    hookVideo(video);
    if (pageAudioAttached && pageAudioContext && pageAudioContext.state === 'running'
        && pageAudioSourceVideo === video) {
      if (!pageAudioArmed) armPageAudio(video);
      return true;
    }
    pageAudioStarting = true;
    try {
      if (!pageAudioContext) {
        const AudioContextCtor = window.AudioContext || window.webkitAudioContext;
        if (!AudioContextCtor || typeof AudioContextCtor.prototype.createMediaElementSource !== 'function') {
          pageHlsFallback = true;
          leavePageMode(true);
          return false;
        }
        // Native sample rate: the user's original audio also flows through this
        // context, so forcing 16 kHz would muffle it. PCM is resampled to 16 kHz
        // in resampleTo16k() before it goes to the engine.
        pageAudioContext = new AudioContextCtor();
      }
      if (pageAudioContext.state !== 'running') {
        try { await pageAudioContext.resume(); } catch (_) {}
      }
      if (pageAudioContext.state !== 'running') {
        pageAudioFailures += 1;
        pageAudioHint = 'Нажмите на видео, чтобы включить перевод звука';
        renderOverlay();
        if (pageAudioFailures >= 20) {
          pageAudioFailures = 0;
          pageHlsFallback = true;
          pageAudioHint = '';
          leavePageMode(true);
        }
        return false;
      }
      if (!pageOriginalGain) {
        pageOriginalGain = pageAudioContext.createGain();
        pageOriginalGain.gain.value = 1;
        pageOriginalGain.connect(pageAudioContext.destination);
        pagePcmSink = pageAudioContext.createGain();
        pagePcmSink.gain.value = 0;
        pagePcmSink.connect(pageAudioContext.destination);
      }
      if (!pagePcmNode) await setupPagePcmNode(pageAudioContext);
      let source = pageMediaSources.get(video);
      if (!source) {
        source = pageAudioContext.createMediaElementSource(video);
        pageMediaSources.set(video, source);
      }
      if (pageAudioSource !== source) {
        if (pageAudioSource) {
          try { pageAudioSource.disconnect(); } catch (_) {}
        }
        source.connect(pageOriginalGain);
        source.connect(pagePcmNode);
        pageAudioSource = source;
      }
      pageAudioAttached = true;
      pageAudioSourceVideo = video;
      pageAudioFailures = 0;
      pageAudioHint = '';
      armPageAudio(video);
      renderOverlay();
      return true;
    } catch (error) {
      console.warn('[RU Live Voice] page audio capture failed:', error);
      pageAudioFailures += 1;
      pageAudioHint = 'Нажмите на видео, чтобы включить перевод звука';
      renderOverlay();
      return false;
    } finally {
      pageAudioStarting = false;
    }
  }

  function disarmPageAudio() {
    if (!pageAudioArmed) return;
    const video = pageAudioSourceVideo;
    if (video) {
      video.volume = pageUserVolume;
      video.muted = pageUserMuted;
    }
    pageAudioArmed = false;
    if (pageOriginalGain) pageOriginalGain.gain.value = 1;
  }

  function enterPageMode() {
    if (pageMode === 'vod') leaveVodMode();
    if (pageMode === 'live') {
      speechQueue = [];
      stopSpeech();
    }
    if (pageMode === 'page') return;
    releaseLiveOriginalMute();
    speechQueue = [];
    stopSpeech();
    latest = null;
    wasTarget = false;
    pauseHandled = false;
    lastSeq = null;
    lastSpokenId = 0;
    pageMode = 'page';
    pageCaptureVideoId = currentVideoId();
    resetPagePcmBuffer();
    void ensurePageAudio();
    renderOverlay();
  }

  function leavePageMode(sendStop) {
    if (pageMode !== 'page') return;
    speechQueue = [];
    stopSpeech();
    latest = null;
    wasTarget = false;
    pauseHandled = false;
    lastSeq = null;
    lastSpokenId = 0;
    pageAudioHint = '';
    resetPagePcmBuffer();
    if (sendStop) sendPagePcmMessage({ stop: true });
    disarmPageAudio();
    pageCaptureVideoId = '';
    pageMode = '';
    if (overlay) overlay.classList.add('rulv-hidden');
  }

  function syncPageCaptureMode() {
    if (engineStoppedByUser) return;
    const live = isLivePage();
    const videoId = currentVideoId();
    if (pageMode === 'page' && pageCaptureVideoId && videoId
        && videoId !== pageCaptureVideoId) {
      leavePageMode(true);
    }
    if (live && !pageHlsFallback && pageMode !== 'page') {
      enterPageMode();
    }
    if (pageMode === 'page') {
      void ensurePageAudio();
    }
  }

  // ---------- original audio ducking ------------------------------------

  function applyMute() {
    const video = getVideo();
    if (!video) return;
    if (pageMode === 'vod' || pageMode === 'page') return;
    const wantMuted = isTargetPage() && settings.voiceEnabled && settings.muteOriginal && currentVolume() > 0;
    if (wantMuted) {
      if (!mutedByUs) {
        originalMuted = video.muted;
        mutedByUs = true;
      }
      if (!video.muted) video.muted = true;
    } else {
      releaseLiveOriginalMute();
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
  //  watch - follow the video in this tab (visible tab; the focused window wins),
  //  alive - playback is running here, keep an auto-started engine running,
  //  live  - playback is allowed to start the engine automatically
  //          (live, or VOD when "Переводить обычные видео" is enabled),
  //  t     - current VOD media time in seconds.
  function pollInfo() {
    const info = { watch: '', focus: false, alive: false, live: false, t: null, paused: true, vod: false };
    try {
      if (pageMode === 'page' || (isLivePage() && !pageHlsFallback)) {
        const playing = !isVideoPaused();
        info.alive = playing;
        info.live = playing;
        info.paused = !playing;
        return info;
      }
      const id = currentVideoId();
      if (!/^[A-Za-z0-9_-]{11}$/.test(id)) return info;
      const playing = !isVideoPaused();
      const knownMode = bridgeVideoId === id && (bridgeMode === 'live' || bridgeMode === 'vod');
      const live = knownMode ? bridgeMode === 'live' : isLivePage();
      const vod = !live;
      const auto = live || (vod && settings.translateVod);
      const focus = document.hasFocus();
      info.vod = vod;
      info.paused = !playing;
      if (auto) {
        if (document.visibilityState === 'visible' && (focus || playing)) {
          info.watch = id;
          info.focus = focus;
        }
        info.alive = playing;
        info.live = playing;
      }
      if (vod && settings.translateVod && (info.watch || id === bridgeVideoId)) {
        const video = getVideo();
        const currentTime = video ? Number(video.currentTime) : NaN;
        if (Number.isFinite(currentTime)) info.t = Math.max(0, currentTime);
      }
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
    // A live page already uses in-page capture before the engine has seen the
    // first PCM chunk and switched its state to 'page'. Ignore the old live
    // snapshot until then; the page state takes over on the following poll.
    if (state.mode !== 'page' && pageMode === 'page' && !pageHlsFallback) return;
    if (typeof state.videoId === 'string') {
      if (state.videoId !== bridgeVideoId) bridgeMode = '';
      bridgeVideoId = state.videoId;
    }
    if (state.mode === 'live' || state.mode === 'vod' || state.mode === 'page') {
      bridgeMode = state.mode;
    }

    if (state.mode === 'vod') {
      onVodState(state);
      return;
    }
    if (state.mode === 'page') {
      if (state.videoId && currentVideoId() && state.videoId !== currentVideoId()) return;
      if (pageMode !== 'page') enterPageMode();
      if (pageMode !== 'page') return;
    } else {
      if (pageMode === 'vod') leaveVodMode();
      if (pageMode === 'page') leavePageMode(true);
      pageMode = 'live';
    }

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
    syncPageCaptureMode();
    const response = await sendGetState();
    if (response && response.ok && response.state) {
      engineStoppedByUser = false;
      const st = response.state;
      // Short hint until the first phrase of this stream arrives.
      notice = (isTargetPage() && !(st.segments && st.segments.length) && st.level !== 'ok')
        ? 'RU Live Voice: ' + (st.status || 'подключаюсь…') : '';
      onState(st);
    } else {
      if (response && response.stoppedByUser) {
        engineStoppedByUser = true;
        notice = '';
        speechQueue = [];
        stopSpeech();
        latest = null;
        lastSeq = null;
        lastSpokenId = 0;
        wasTarget = false;
        pauseHandled = false;
        if (pageMode === 'vod') leaveVodMode();
        else if (pageMode === 'page') leavePageMode(false);
        if (overlay) overlay.classList.add('rulv-hidden');
        renderOverlay();
        setTimeout(pollState, POLL_MS);
        return;
      }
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
      emotion: Number.isFinite(emotion) ? clamp(Math.round(emotion), 0, 3) : DEFAULTS.emotion,
      translateVod: raw.translateVod !== false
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

    if (pageMode === 'page') {
      if (currentAudio) {
        try { currentAudio.volume = volumeNow; } catch (_) {}
      }
      if (Number(previous.volume) > 0 && volumeNow <= 0) speechQueue = [];
      if (previous.voiceEnabled && !settings.voiceEnabled) {
        speechQueue = [];
        stopSpeech();
      } else if (!previous.voiceEnabled && settings.voiceEnabled) {
        lastSpokenId = lastSeq === null ? 0 : lastSeq;
        speakNext();
      }
      refreshPageGain();
      renderOverlay();
      if (settings.voiceEnabled && volumeNow > 0) speakNext();
      return;
    }

    if (pageMode === 'vod') {
      if (vodActive) {
        try { vodActive.audio.volume = volumeNow; } catch (_) {}
      }
      if ('voice' in changes || 'rate' in changes || 'emotion' in changes) {
        invalidateVodPreloads();
      }
      if (!settings.voiceEnabled) {
        stopVodActive(true);
      }
      if (!settings.translateVod) {
        suspendVod();
      }
      if (settings.translateVod) vodTick();
      refreshVodDucking();
      renderOverlay();
      return;
    }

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

  document.addEventListener('click', () => {
    if (pageMode === 'page') void ensurePageAudio();
  }, true);

  window.addEventListener('pagehide', () => {
    speechQueue = [];
    stopSpeech();
    stopVodActive(true);
    clearVodRecords(false);
  });
})();
