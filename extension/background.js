// Service worker for RU Live Voice.
// The YouTube content script cannot directly access loopback services, so the
// worker proxies both the subtitle state (48765) and the neural TTS audio
// (48766). Audio comes back as base64 WAV and is played from a Blob URL.
const STATE_URL = 'http://127.0.0.1:48765/api/state';
const TTS_URL = 'http://127.0.0.1:48766/synthesize';
const PCM_URL = 'http://127.0.0.1:48765/api/pcm';
const NATIVE_HOST = 'com.rulivevoice.launcher';
const START_THROTTLE_MS = 30000;
let lastStartAt = 0;

// Ask the native helper (registered by the installer) to start/stop the local engine.
function nativeCommand(cmd) {
  return new Promise((resolve) => {
    try {
      chrome.runtime.sendNativeMessage(NATIVE_HOST, { cmd }, (reply) => {
        const err = chrome.runtime.lastError;
        if (err) resolve({ ok: false, noHost: true, error: err.message });
        else resolve(reply || { ok: false, error: 'empty reply' });
      });
    } catch (error) {
      resolve({ ok: false, noHost: true, error: String(error) });
    }
  });
}

async function maybeStartEngine() {
  try {
    const stored = await chrome.storage.local.get({ engineStoppedByUser: false });
    if (stored && stored.engineStoppedByUser === true) {
      return { ok: false, stoppedByUser: true, error: 'engine stopped by user' };
    }
  } catch (_) {}
  const now = Date.now();
  if (now - lastStartAt < START_THROTTLE_MS) return Promise.resolve({ ok: true, starting: true, throttled: true });
  lastStartAt = now;
  return nativeCommand('start');
}

async function arrayBufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  const chunk = 0x8000;
  let binary = '';
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message) return undefined;

  if (message.type === 'getState') {
    let extra = '';
    if (typeof message.watch === 'string' && /^[A-Za-z0-9_-]{11}$/.test(message.watch)) {
      extra += '&watch=' + message.watch + (message.focus ? '&focus=1' : '');
    }
    if (message.alive) extra += '&alive=1';
    if (message.vod) extra += '&vod=1';
    if (message.paused) extra += '&paused=1';
    if (typeof message.t === 'number' && Number.isFinite(message.t)) {
      extra += '&t=' + Math.max(0, message.t).toFixed(3);
    }
    // `_ts` is only a cache buster; `t` is the VOD media playhead.
    fetch(STATE_URL + '?_ts=' + Date.now() + extra, { cache: 'no-store', headers: { 'X-RULV': '1' } })
      .then((response) => {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.json();
      })
      .then((state) => sendResponse({ ok: true, state }))
      .catch(async (error) => {
        // Engine is not running. If a live stream is playing, start it automatically.
        const engine = message.live ? await maybeStartEngine() : null;
        let stoppedByUser = false;
        try {
          const stored = await chrome.storage.local.get({ engineStoppedByUser: false });
          stoppedByUser = !!stored && stored.engineStoppedByUser === true;
        } catch (_) {}
        sendResponse({ ok: false, error: String((error && error.message) || error), engine, stoppedByUser });
      });
    return true;
  }

  if (message.type === 'native') {
    const cmd = ['start', 'stop', 'status'].includes(message.cmd) ? message.cmd : 'status';
    (async () => {
      if (cmd === 'start') {
        lastStartAt = Date.now();
        await chrome.storage.local.set({ engineStoppedByUser: false });
      } else if (cmd === 'stop') {
        await chrome.storage.local.set({ engineStoppedByUser: true });
      }
      sendResponse(await nativeCommand(cmd));
    })();
    return true;
  }

  if (message.type === 'synthesize') {
    const payload = message.body || {};
    fetch(TTS_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text: payload.text,
        voice: payload.voice,
        rate: payload.rate,
        emotion: payload.emotion
      })
    })
      .then(async (response) => {
        if (!response.ok) {
          let detail = '';
          try { detail = (await response.text()).slice(0, 300); } catch (_) {}
          throw new Error('HTTP ' + response.status + (detail ? ' ' + detail : ''));
        }
        return response.arrayBuffer();
      })
      .then(async (buffer) => {
        const audio = await arrayBufferToBase64(buffer);
        sendResponse({ ok: true, audio });
      })
      .catch((error) => sendResponse({ ok: false, error: String((error && error.message) || error) }));
    return true;
  }

  if (message.type === 'pagePcm') {
    fetch(PCM_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-RULV': '1' },
      body: JSON.stringify(message.body || {})
    })
      .then(async (response) => {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.json();
      })
      .then((data) => sendResponse({ ok: true, data }))
      .catch((error) => sendResponse({ ok: false, error: String((error && error.message) || error) }));
    return true;
  }

  return undefined;
});
