// Service worker for RU Live Voice.
// The YouTube content script cannot directly access loopback services, so the
// worker proxies both the subtitle state (48765) and the neural TTS audio
// (48766). Audio comes back as base64 WAV and is played from a Blob URL.
const STATE_URL = 'http://127.0.0.1:48765/api/state';
const TTS_URL = 'http://127.0.0.1:48766/synthesize';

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
    const watch = typeof message.watch === 'string' && /^[A-Za-z0-9_-]{11}$/.test(message.watch)
      ? '&watch=' + message.watch : '';
    fetch(STATE_URL + '?t=' + Date.now() + watch, { cache: 'no-store', headers: { 'X-RULV': '1' } })
      .then((response) => {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.json();
      })
      .then((state) => sendResponse({ ok: true, state }))
      .catch((error) => sendResponse({ ok: false, error: String((error && error.message) || error) }));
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

  return undefined;
});
