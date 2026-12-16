#!/usr/bin/env python3
"""Portable live English -> Russian subtitle bridge for a public YouTube live stream.

Pipeline: yt-dlp HLS audio -> ffmpeg PCM -> energy-based endpointing -> local
SenseVoice recognizer (sherpa-onnx) -> Google translate web endpoint
(MyMemory fallback) -> local HTTP subtitle board.
"""
from __future__ import annotations

import array
import base64
import json
import math
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
HOME_DIR = Path(os.environ.get('RULIVE_HOME', str(APP_DIR.parent)))
CONFIG_PATH = APP_DIR / 'config.json'


def load_config():
    try:
        return json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
    except Exception:
        return {}


CONFIG = load_config()


def extract_video_id(value: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(value)
        if 'youtu.be' in parsed.netloc:
            return parsed.path.strip('/').split('/')[0]
        if parsed.path.startswith('/live/'):
            return parsed.path.split('/')[2]
        return (urllib.parse.parse_qs(parsed.query).get('v') or [''])[0]
    except Exception:
        return ''


VIDEO_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')


def watch_url(video_id: str) -> str:
    return 'https://www.youtube.com/watch?v=' + video_id if video_id else ''


# Optional pinned start stream (env or config). Without it the translator idles
# until the extension reports the live stream that is open in the active tab.
_PINNED = os.environ.get('YT_LIVE_URL') or CONFIG.get('youtube_url') or ''
VIDEO_ID = extract_video_id(_PINNED) if _PINNED else ''
if not VIDEO_ID_RE.match(VIDEO_ID or ''):
    VIDEO_ID = ''
URL = watch_url(VIDEO_ID)
HOST = '127.0.0.1'
PORT = int(os.environ.get('LIVE_TRANSLATE_PORT') or CONFIG.get('translate_port') or 48765)
SENSEVOICE_DIR = Path(os.environ.get('RULIVE_SENSEVOICE_DIR') or (HOME_DIR / 'models' / 'sensevoice'))
SENSEVOICE_MODEL = SENSEVOICE_DIR / 'model.int8.onnx'
SENSEVOICE_TOKENS = SENSEVOICE_DIR / 'tokens.txt'
SAMPLE_RATE = 16000
FRAME_BYTES = 640                 # 20 ms, mono, signed 16-bit
VOICE_START_RMS = float(os.environ.get('LIVE_VOICE_START_RMS', '110'))  # stream noise floor is ~10-20
MIN_VOICED_FRAMES = 8             # ignore clicks shorter than 160 ms
SILENCE_END_FRAMES = 24           # 480 ms pause closes the utterance
PRE_ROLL_FRAMES = 16              # keep 320 ms before speech onset
MAX_UTTERANCE_FRAMES = int(os.environ.get('LIVE_MAX_UTTERANCE_FRAMES', '270'))  # 5.4 s max: lower latency
MAX_HISTORY = 24
VOD_LOOKAHEAD_SEC = float(os.environ.get('RULIVE_VOD_LOOKAHEAD', '75'))
VOD_MAX_SEGMENTS = 600
YTDLP_BOT_CHECK = 'ytdlp_bot_check'
YTDLP_BACKOFF_SECONDS = (5, 15, 45, 120, 300)
YOUTUBE_BOT_MESSAGE = ('YouTube временно заблокировал загрузку звука (проверка на бота). '
                       'Выключите VPN или подождите — либо включите перевод звука вкладки')
USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
STOP = threading.Event()


def log(*a):
    print(datetime.now().strftime('[%H:%M:%S]'), *a, flush=True)


def ytdlp_backoff_delay(failures):
    """5 -> 15 -> 45 -> 120 -> 300 seconds for consecutive failures."""
    return YTDLP_BACKOFF_SECONDS[min(max(int(failures), 1) - 1,
                                     len(YTDLP_BACKOFF_SECONDS) - 1)]


YTDLP_CMD = [sys.executable, '-m', 'yt_dlp']


class YtdlpBlocked(RuntimeError):
    """yt-dlp hit YouTube's 'Sign in to confirm you're not a bot' challenge."""


def resolve_deno():
    """Return the bundled Deno executable path if it is installed."""
    configured = os.environ.get('RULIVE_DENO', '').strip()
    if configured and Path(configured).is_file():
        return configured
    exe = 'deno.exe' if os.name == 'nt' else 'deno'
    for candidate in (HOME_DIR / 'bin' / exe, APP_DIR / 'bin' / exe):
        if candidate.is_file():
            return str(candidate)
    return shutil.which('deno') or ''


def configured_cookies_from_browser():
    """Optional, off by default: config.json or RULIVE_COOKIES_FROM_BROWSER."""
    raw = os.environ.get('RULIVE_COOKIES_FROM_BROWSER')
    if raw is None:
        raw = CONFIG.get('cookies_from_browser', '')
    if isinstance(raw, bool):
        return 'chrome' if raw else ''
    return str(raw or '').strip()


def ytdlp_extra_args():
    args = []
    deno = resolve_deno()
    if deno:
        args += ['--js-runtimes', 'deno:' + deno]
    cookies = configured_cookies_from_browser()
    if cookies:
        args += ['--cookies-from-browser', cookies]
    return args


def resolve_ffmpeg() -> str:
    configured = os.environ.get('RULIVE_FFMPEG')
    if configured and Path(configured).exists():
        return configured
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    found = shutil.which('ffmpeg')
    if found:
        return found
    raise FileNotFoundError('ffmpeg (pip install imageio-ffmpeg)')


FFMPEG = resolve_ffmpeg()


def ffmpeg_command():
    """FFmpeg executable path, or an argv prefix (tests use [python, fake.py])."""
    return list(FFMPEG) if isinstance(FFMPEG, (list, tuple)) else [FFMPEG]


def canonical_wav(pcm: bytes) -> bytes:
    """Build a canonical 16 kHz mono PCM16 RIFF WAV recording."""
    import struct
    return struct.pack('<4sI4s4sIHHIIHH4sI', b'RIFF', len(pcm) + 36, b'WAVE', b'fmt ',
                       16, 1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16, b'data', len(pcm)) + pcm


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.status = 'Запуск…'
        self.level = 'warn'
        self.segments = []
        self.seq = 0
        self.started = time.time()
        self.last_segment_at = None
        self.video_id = VIDEO_ID
        self.mode = 'live'

    def reset(self, video_id):
        with self.lock:
            self.segments = []
            self.video_id = video_id
            self.last_segment_at = None
            self.status = 'Подключаюсь к видео…'
            self.level = 'warn'

    def set_status(self, text, level='warn'):
        with self.lock:
            self.status = text
            self.level = level
        log('STATUS', text)

    def set_mode(self, mode):
        with self.lock:
            self.mode = mode

    def begin_page(self, video_id, fallback=False):
        with self.lock:
            self.segments = []
            self.video_id = video_id
            self.last_segment_at = None
            self.status = ('YouTube ограничил загрузку — перевожу звук со страницы '
                           '(голос с задержкой)' if fallback else
                           'Слушаю звук страницы • русский перевод идёт')
            self.level = 'ok'
            self.mode = 'page'

    def add(self, en, ru, seconds, latency, start=None):
        with self.lock:
            self.seq += 1
            item = {
                'id': self.seq,
                'en': en,
                'ru': ru,
                'at': datetime.now().strftime('%H:%M:%S'),
                'sec': round(seconds, 1),
                'latency': round(latency, 1),
            }
            if start is not None:
                item['start'] = round(float(start), 2)
            self.segments.append(item)
            if len(self.segments) > MAX_HISTORY:
                self.segments = self.segments[-MAX_HISTORY:]
            self.last_segment_at = time.time()
        log('SEG', json.dumps(item, ensure_ascii=False))

    def add_vod(self, en, ru, start, end, latency=0.0):
        with self.lock:
            self.seq += 1
            item = {
                'id': self.seq,
                'en': en,
                'ru': ru,
                'start': round(float(start), 2),
                'end': round(float(end), 2),
                'at': datetime.now().strftime('%H:%M:%S'),
                'sec': round(float(end) - float(start), 1),
                'latency': round(latency, 1),
            }
            self.segments.append(item)
            if len(self.segments) > VOD_MAX_SEGMENTS:
                self.segments = self.segments[-VOD_MAX_SEGMENTS:]
            self.last_segment_at = time.time()
        log('VOD SEG', json.dumps(item, ensure_ascii=False))

    def vod_translated_end(self):
        """Media end of the furthest already translated VOD phrase."""
        with self.lock:
            ends = [s.get('end') for s in self.segments
                    if isinstance(s.get('end'), (int, float))]
            return max(ends) if ends else 0.0

    def drop_vod_after(self, start):
        """Remove VOD phrases whose media start is at or after a new run point."""
        with self.lock:
            self.segments = [s for s in self.segments
                             if not ('start' in s and s['start'] >= start)]

    def snapshot(self, t=None):
        with self.lock:
            segments = list(self.segments)
            mode = self.mode
            if mode == 'vod':
                if t is None:
                    t = 0.0
                lo = max(0.0, float(t) - 10.0)
                hi = float(t) + VOD_LOOKAHEAD_SEC
                segments = [s for s in segments
                            if isinstance(s.get('start'), (int, float))
                            and lo <= s['start'] <= hi]
                segments.sort(key=lambda s: s['start'])
            return {'status': self.status, 'level': self.level,
                    'segments': segments, 'seq': self.seq,
                    'uptime': int(time.time() - self.started),
                    'videoId': self.video_id, 'videoUrl': watch_url(self.video_id),
                    'mode': mode}


class VodState:
    """Shared state of the normal-video (VOD) capture session."""

    def __init__(self, lookahead):
        self.lock = threading.Lock()
        self.lookahead = float(lookahead)
        self.playhead = 0.0
        self.playhead_at = 0.0
        self.gen = None
        self.epoch = 0
        self.run_from = 0.0
        self.processed_until = 0.0
        self.pending = None

    def clear(self):
        with self.lock:
            self.gen = None
            self.pending = None
            self.run_from = 0.0
            self.processed_until = 0.0

    def set_playhead(self, seconds):
        with self.lock:
            self.playhead = max(0.0, float(seconds))
            self.playhead_at = time.time()

    def get_playhead(self):
        with self.lock:
            return self.playhead

    def begin(self, gen, start):
        with self.lock:
            self.gen = gen
            self.epoch += 1
            self.run_from = float(start)
            self.processed_until = float(start)
            self.pending = None
            return self.epoch

    def get_session(self, gen):
        with self.lock:
            if self.gen != gen:
                return None
            return self.epoch, self.run_from

    def mark_processed(self, gen, epoch, until):
        with self.lock:
            if self.gen == gen and self.epoch == epoch and self.pending is None:
                if until > self.processed_until:
                    self.processed_until = float(until)

    def request_seek(self, t, gen):
        with self.lock:
            if self.gen != gen or self.pending is not None:
                return None
            if t < self.run_from - 2.0 or t > self.processed_until + 5.0:
                self.pending = max(0.0, float(t) - 1.0)
                return self.pending
            return None

    def consume_pending(self, gen):
        with self.lock:
            if self.gen != gen or self.pending is None:
                return None
            start = self.pending
            self.pending = None
            return start

    def has_pending(self, gen):
        with self.lock:
            return self.gen == gen and self.pending is not None

    def is_epoch_valid(self, gen, epoch):
        with self.lock:
            return self.gen == gen and self.epoch == epoch and self.pending is None

    def should_abort(self, gen, epoch):
        return not self.is_epoch_valid(gen, epoch)

    def get_processed(self):
        with self.lock:
            return self.processed_until, self.playhead


class PageStream:
    """Blocking PCM stream with a media timestamp for every 20 ms frame."""

    def __init__(self):
        self.cond = threading.Condition()
        self.buffer = bytearray()
        self.frame_times = deque()
        self.closed = False

    def write(self, data, t_end):
        count = len(data) // FRAME_BYTES
        if count <= 0:
            return True
        usable = data[:count * FRAME_BYTES]
        base = float(t_end) - count * 0.020
        with self.cond:
            if self.closed:
                return False
            self.buffer.extend(usable)
            for k in range(count):
                self.frame_times.append(base + k * 0.020)
            self.cond.notify_all()
            return True

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def read_frame(self):
        with self.cond:
            while (len(self.buffer) < FRAME_BYTES and not self.closed
                   and not STOP.is_set()):
                self.cond.wait(0.5)
            if len(self.buffer) >= FRAME_BYTES:
                out = bytes(self.buffer[:FRAME_BYTES])
                del self.buffer[:FRAME_BYTES]
                return out, self.frame_times.popleft()
            return b'', None


class PageController:
    """Owns the current page-capture stream and wakes the page reader."""

    def __init__(self):
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.stream = None
        self.gen = None
        self.video_id = None
        self.token = 0

    def active(self):
        with self.cond:
            return self.stream is not None

    def start(self, gen, video_id):
        with self.cond:
            self.token += 1
            self.stream = PageStream()
            self.gen = gen
            self.video_id = video_id
            self.cond.notify_all()
            return self.token, self.stream

    def write(self, data, t_end):
        with self.cond:
            stream = self.stream
        return bool(stream and stream.write(data, t_end))

    def reset(self):
        with self.cond:
            stream = self.stream
            self.stream = None
            self.cond.notify_all()
        if stream is not None:
            stream.close()

    def stop(self):
        with self.cond:
            stream = self.stream
            self.stream = None
            self.gen = None
            self.video_id = None
            self.cond.notify_all()
        if stream is not None:
            stream.close()

    def wait_session(self, after_token):
        with self.cond:
            while not STOP.is_set():
                if self.stream is not None and self.token > after_token:
                    return self.token, self.stream, self.gen
                self.cond.wait(0.5)
            return None


class Target:
    """Which live stream to capture. Follows the active YouTube tab."""

    def __init__(self, video_id):
        self.lock = threading.Lock()
        self.video_id = video_id
        self.gen = 0
        self.proc = None
        self.last_focus_at = 0.0

    def get(self):
        with self.lock:
            return self.video_id, self.gen

    def request(self, video_id: str, focus: bool = True) -> bool:
        if not VIDEO_ID_RE.match(video_id or ''):
            return False
        with self.lock:
            now = time.time()
            if focus:
                self.last_focus_at = now
            elif now - self.last_focus_at < 10:
                return False  # a focused window spoke recently: it wins
            if video_id == self.video_id:
                return False
            self.video_id = video_id
            self.gen += 1
            proc = self.proc
        log('Switching to stream', video_id)
        STATE.reset(video_id)
        VOD.clear()
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        return True

    def wait_change(self, gen, timeout=None):
        """Block until the target changes (True), timeout or stop (False)."""
        end = None if timeout is None else time.time() + timeout
        while not STOP.is_set():
            with self.lock:
                if self.gen != gen:
                    return True
            if end is not None and time.time() >= end:
                return False
            time.sleep(0.3)
        return False


STATE = State()
VOD = VodState(VOD_LOOKAHEAD_SEC)
PAGE_AUDIO = PageController()
TARGET = Target(VIDEO_ID)

# Started from the browser (native messaging): stop when nobody watches.
AUTOSTOP_SEC = float(os.environ.get('RULIVE_AUTOSTOP_SEC') or 0)
LAST_ALIVE = [time.time()]


def enter_page_fallback(gen, video_id):
    """VOD yt-dlp failed: stop it and ask the extension for page PCM instead."""
    with TARGET.lock:
        if TARGET.gen != gen:
            return False
        TARGET.gen += 1
        proc = TARGET.proc
        STATE.begin_page(video_id, fallback=True)
    if proc is not None:
        try:
            proc.terminate()
        except Exception:
            pass
    log('Switched to page audio capture after yt-dlp failure')
    return True


def autostop_watchdog():
    while not STOP.is_set():
        time.sleep(5)
        idle = time.time() - LAST_ALIVE[0]
        if idle > AUTOSTOP_SEC:
            log('No live stream playing for %ds - stopping (engine was started from the browser)' % idle)
            STATE.set_status('Переводчик выключен: эфир не смотрят', 'ended')
            STOP.set()
            with TARGET.lock:
                proc = TARGET.proc
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            return


class SpeechWorker:
    """Standalone SenseVoice recognizer via sherpa-onnx."""

    def __init__(self):
        self.recognizer = None

    def start(self):
        if not SENSEVOICE_MODEL.is_file() or not SENSEVOICE_TOKENS.is_file():
            raise FileNotFoundError('SenseVoice model not found: ' + str(SENSEVOICE_DIR))
        import sherpa_onnx
        log('Loading SenseVoice (sherpa-onnx) from', SENSEVOICE_DIR)
        t = time.time()
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(SENSEVOICE_MODEL), tokens=str(SENSEVOICE_TOKENS),
            num_threads=4, language='en', use_itn=True, debug=False, provider='cpu')
        log('SenseVoice ready in %.1fs' % (time.time() - t))

    def transcribe(self, pcm: bytes) -> dict:
        if self.recognizer is None:
            raise RuntimeError('SenseVoice recognizer is not loaded')
        import numpy as np
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
        t = time.time()
        stream = self.recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples)
        self.recognizer.decode_stream(stream)
        return {'text': (stream.result.text or '').strip(), 'inferenceSeconds': round(time.time() - t, 2)}

    def restart(self):
        self.stop()
        time.sleep(0.3)
        self.start()

    def stop(self):
        self.recognizer = None


def clean_english(text: str) -> str:
    text = ' '.join((text or '').split())
    text = re.sub(r'\s+([,.!?;:])', r'\1', text)
    text = re.sub(r'(?:\.\s*){2,}', '. ', text)
    text = re.sub(r'\s{2,}', ' ', text).strip(' ,;:')
    if len(re.sub(r'[^A-Za-z]', '', text)) < 2:
        return ''
    if text and text[0].islower():
        text = text[0].upper() + text[1:]
    return text


def translate_ru(text: str) -> str:
    encoded = urllib.parse.quote(text, safe='')
    # Lightweight public endpoint used by Chrome's dictionary extension. It is fast
    # enough for live captions and returns the whole translation as one string.
    url = ('https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl=en&tl=ru&q='
           + encoded)
    try:
        req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as res:
            data = json.loads(res.read().decode('utf-8'))
        if isinstance(data, list) and data and isinstance(data[0], str):
            return data[0].strip()
    except Exception as e:
        log('clients5 translation failed:', type(e).__name__, e)
    # Fallback: MyMemory's public translation API.
    try:
        url = ('https://api.mymemory.translated.net/get?q=' + encoded + '&langpair=en|ru')
        req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as res:
            data = json.loads(res.read().decode('utf-8'))
        return (data.get('responseData') or {}).get('translatedText', '').strip()
    except Exception as e:
        log('MyMemory translation failed:', type(e).__name__, e)
    return ''


def pcm_rms(frame: bytes) -> float:
    a = array.array('h')
    a.frombytes(frame)
    if not a:
        return 0.0
    # Avoid overflow in sum of squares on narrow platforms.
    return (sum(float(x) * float(x) for x in a) / len(a)) ** 0.5


def read_audio(stream, items: queue.Queue, gen: int = 0):
    """Endpoint the PCM stream and enqueue utterances for transcription."""
    pre = deque(maxlen=PRE_ROLL_FRAMES)
    seg = []
    voiced = 0
    silence = 0
    speaking = False
    speech_started = 0.0
    while not STOP.is_set():
        frame = stream.read(FRAME_BYTES)
        if not frame:
            break
        if len(frame) < FRAME_BYTES:
            continue
        rms = pcm_rms(frame)
        if not speaking:
            pre.append(frame)
            if rms >= VOICE_START_RMS:
                seg = list(pre)
                voiced = 1
                silence = 0
                speaking = True
                speech_started = time.time() - len(pre) * 0.020
            continue
        seg.append(frame)
        if rms >= VOICE_START_RMS:
            voiced += 1
            silence = 0
        else:
            silence += 1
        ending = (silence >= SILENCE_END_FRAMES or len(seg) >= MAX_UTTERANCE_FRAMES)
        if ending:
            if voiced >= MIN_VOICED_FRAMES:
                pcm = b''.join(seg)
                reason = 'pause' if silence >= SILENCE_END_FRAMES else 'maxlen'
                item = {'pcm': pcm, 'cut_at': time.time(), 'speech_started': speech_started, 'gen': gen}
                log('ENDPOINT reason=%s sec=%.1f voiced=%d frames=%d' % (reason, len(pcm) / 32000, voiced, len(seg)))
                try:
                    items.put(item, timeout=3)
                except queue.Full:
                    log('Processor backlog: dropping an utterance')
            speaking = False
            seg = []
            voiced = 0
            silence = 0
            pre.clear()
    # Flush a tail when the broadcast ends while a sentence is in progress.
    if speaking and voiced >= MIN_VOICED_FRAMES:
        try:
            items.put({'pcm': b''.join(seg), 'cut_at': time.time(), 'speech_started': speech_started, 'gen': gen}, timeout=3)
        except queue.Full:
            pass


def put_vod_item(items, item, gen, epoch):
    """Never drop a VOD phrase: wait for queue space while the epoch is valid."""
    while not STOP.is_set():
        if TARGET.get()[1] != gen or VOD.should_abort(gen, epoch):
            return False
        try:
            items.put(item, timeout=0.5)
            return True
        except queue.Full:
            continue
    return False


def read_vod_audio(stream, items, gen, epoch, run_from):
    """Endpoint fast VOD PCM and stamp every phrase with media seconds.

    Reading is throttled only when the reader reaches playhead + LOOKAHEAD.
    At that point it simply stops reading stdout (ffmpeg blocks on the full
    pipe) until the playhead advances or a seek makes the epoch stale.
    """
    pre = deque(maxlen=PRE_ROLL_FRAMES)
    seg = []
    voiced = 0
    silence = 0
    speaking = False
    frame_index = 0
    segment_start_index = 0
    while not STOP.is_set():
        if VOD.should_abort(gen, epoch) or TARGET.get()[1] != gen:
            break
        # Lookahead boundary: stop consuming stdout until the user's playhead
        # catches up (or a seek/stop invalidates this epoch).
        while not STOP.is_set():
            if VOD.should_abort(gen, epoch) or TARGET.get()[1] != gen:
                break
            if run_from + frame_index * 0.020 < VOD.get_playhead() + VOD.lookahead:
                break
            time.sleep(0.05)
        if STOP.is_set() or VOD.should_abort(gen, epoch) or TARGET.get()[1] != gen:
            break
        frame = stream.read(FRAME_BYTES)
        if not frame or len(frame) < FRAME_BYTES:
            break
        rms = pcm_rms(frame)
        if not speaking:
            pre.append((frame, frame_index))
            if rms >= VOICE_START_RMS:
                seg = list(pre)
                voiced = 1
                silence = 0
                speaking = True
                segment_start_index = seg[0][1]
            frame_index += 1
            if frame_index % 10 == 0:
                VOD.mark_processed(gen, epoch, run_from + frame_index * 0.020)
            continue
        seg.append((frame, frame_index))
        if rms >= VOICE_START_RMS:
            voiced += 1
            silence = 0
        else:
            silence += 1
        ending = silence >= SILENCE_END_FRAMES or len(seg) >= MAX_UTTERANCE_FRAMES
        if ending:
            if voiced >= MIN_VOICED_FRAMES:
                pcm = b''.join(frame for frame, _ in seg)
                reason = 'pause' if silence >= SILENCE_END_FRAMES else 'maxlen'
                start = run_from + segment_start_index * 0.020
                end = run_from + (frame_index + 1) * 0.020
                item = {'pcm': pcm, 'cut_at': time.time(), 'speech_started': time.time(),
                        'gen': gen, 'epoch': epoch, 'vod': True,
                        'start': start, 'end': end}
                log('VOD ENDPOINT reason=%s start=%.2f end=%.2f voiced=%d frames=%d' %
                    (reason, start, end, voiced, len(seg)))
                if not put_vod_item(items, item, gen, epoch):
                    log('VOD phrase not queued: seek/stop invalidated the capture epoch')
            speaking = False
            seg = []
            voiced = 0
            silence = 0
            pre.clear()
        frame_index += 1
        if frame_index % 10 == 0:
            VOD.mark_processed(gen, epoch, run_from + frame_index * 0.020)
    if (speaking and voiced >= MIN_VOICED_FRAMES and not STOP.is_set()
            and TARGET.get()[1] == gen and VOD.is_epoch_valid(gen, epoch)):
        start = run_from + segment_start_index * 0.020
        end = run_from + frame_index * 0.020
        put_vod_item(items, {'pcm': b''.join(frame for frame, _ in seg), 'cut_at': time.time(),
                             'speech_started': time.time(), 'gen': gen, 'epoch': epoch,
                             'vod': True, 'start': start, 'end': end}, gen, epoch)
    VOD.mark_processed(gen, epoch, run_from + frame_index * 0.020)


def read_page_audio(stream, items, gen):
    """Endpoint page-captured PCM; every phrase is stamped with video time."""
    pre = deque(maxlen=PRE_ROLL_FRAMES)
    seg = []
    voiced = 0
    silence = 0
    speaking = False
    start_time = 0.0
    while not STOP.is_set():
        frame, frame_time = stream.read_frame()
        if not frame:
            break
        rms = pcm_rms(frame)
        if not speaking:
            pre.append((frame, frame_time))
            if rms >= VOICE_START_RMS:
                seg = list(pre)
                voiced = 1
                silence = 0
                speaking = True
                start_time = seg[0][1]
            continue
        seg.append((frame, frame_time))
        if rms >= VOICE_START_RMS:
            voiced += 1
            silence = 0
        else:
            silence += 1
        ending = silence >= SILENCE_END_FRAMES or len(seg) >= MAX_UTTERANCE_FRAMES
        if ending:
            if voiced >= MIN_VOICED_FRAMES:
                pcm = b''.join(frame for frame, _ in seg)
                item = {'pcm': pcm, 'cut_at': time.time(),
                        'speech_started': time.time() - len(pcm) / 32000.0,
                        'gen': gen, 'page': True,
                        'start': start_time, 'end': frame_time + 0.020}
                try:
                    items.put(item, timeout=3)
                except queue.Full:
                    log('Processor backlog: dropping a page utterance')
            speaking = False
            seg = []
            voiced = 0
            silence = 0
            pre.clear()
    # A page stream ends on seek/reset or navigation: do not flush a partial
    # interrupted phrase. Completed phrases are already queued.


def page_capture_loop(items: queue.Queue):
    last_token = 0
    while not STOP.is_set():
        session = PAGE_AUDIO.wait_session(last_token)
        if not session:
            return
        last_token, stream, gen = session
        log('Page audio capture started')
        read_page_audio(stream, items, gen)
        log('Page audio capture stopped (reset/stop)')


def processor(items: queue.Queue, worker: SpeechWorker):
    while True:
        item = items.get()
        if item is None:
            return
        try:
            if item.get('gen', 0) != TARGET.get()[1]:
                continue  # phrase from a stream the user has already left
            if item.get('vod') and not VOD.is_epoch_valid(item['gen'], item.get('epoch', -1)):
                continue  # phrase from before a seek / old capture run
            pcm = item['pcm']
            seconds = len(pcm) / (SAMPLE_RATE * 2)
            t0 = time.time()
            try:
                result = worker.transcribe(pcm)
            except Exception as e:
                log('STT failed, restarting worker:', type(e).__name__, e)
                worker.restart()
                result = worker.transcribe(pcm)
            raw_text = result.get('text', '')
            en = clean_english(raw_text)
            if not en:
                log('Empty recognition, skipped', round(seconds, 1))
                continue
            ru = translate_ru(en)
            if not ru:
                log('Translation missing for:', en)
                continue
            if item.get('gen', 0) != TARGET.get()[1]:
                continue
            if item.get('vod') and not VOD.is_epoch_valid(item['gen'], item.get('epoch', -1)):
                continue
            now = time.time()
            if item.get('vod'):
                STATE.add_vod(en, ru, item['start'], item['end'], now - item['speech_started'])
                playhead = VOD.get_playhead()
                ahead = max(0.0, STATE.vod_translated_end() - playhead)
                STATE.set_status('Перевод готов на %d с вперёд' % int(round(ahead)), 'ok')
            elif item.get('page'):
                STATE.add(en, ru, seconds, now - item['speech_started'], start=item.get('start'))
            else:
                STATE.add(en, ru, seconds, now - item['speech_started'])
            log('PROCESSING detail stt=%.2fs total=%.2fs' % (result.get('inferenceSeconds', 0), now - t0))
        except Exception as e:
            log('Processor error:', type(e).__name__, e)


def stdout_probe(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                          timeout=kw.pop('timeout', 120), **kw)


def get_audio_manifest(url):
    log('Resolving live audio manifest with yt-dlp')
    # 234 is YouTube's high-quality live audio-only HLS rendition (better for STT).
    p = stdout_probe([*YTDLP_CMD, '-q', '--no-warnings', '--no-playlist',
                      *ytdlp_extra_args(), '-f', '234/bestaudio', '-g', url], timeout=120)
    urls = [line.strip() for line in p.stdout.splitlines() if line.strip().startswith('http')]
    stderr = ' '.join((p.stderr or '').split())
    if 'sign in to confirm' in stderr.lower():
        log('yt-dlp stderr:', stderr[:300])
        raise YtdlpBlocked(YOUTUBE_BOT_MESSAGE)
    if p.returncode != 0:
        if stderr:
            log('yt-dlp stderr:', stderr[:300])
        raise RuntimeError((stderr or p.stdout or 'yt-dlp failed')[:1000])
    if not urls:
        if stderr:
            log('yt-dlp stderr:', stderr[:300])
        raise RuntimeError('yt-dlp returned no audio manifest (broadcast may have ended)')
    return urls[0]


def get_vod_audio_manifest(url):
    """Resolve the best audio-only URL for a normal (recorded) YouTube video."""
    log('Resolving VOD audio manifest with yt-dlp')
    p = stdout_probe([*YTDLP_CMD, '-q', '--no-warnings', '--no-playlist',
                      *ytdlp_extra_args(), '-f', 'bestaudio', '-g', url], timeout=120)
    urls = [line.strip() for line in p.stdout.splitlines() if line.strip().startswith('http')]
    stderr = ' '.join((p.stderr or '').split())
    if 'sign in to confirm' in stderr.lower():
        log('yt-dlp stderr:', stderr[:300])
        raise YtdlpBlocked(YOUTUBE_BOT_MESSAGE)
    if p.returncode != 0:
        if stderr:
            log('yt-dlp stderr:', stderr[:300])
        raise RuntimeError((stderr or p.stdout or 'yt-dlp failed')[:1000])
    if not urls:
        if stderr:
            log('yt-dlp stderr:', stderr[:300])
        raise RuntimeError('yt-dlp returned no audio URL for this video')
    return urls[0]


def live_status(url) -> str:
    """yt-dlp live_status: is_live / is_upcoming / was_live / not_live ... ('' on error)."""
    try:
        p = stdout_probe([*YTDLP_CMD, '--skip-download', '--no-warnings', '--no-playlist',
                          *ytdlp_extra_args(), '--print', 'live_status', url], timeout=60)
        status = p.stdout.strip().splitlines()[-1].strip() if p.stdout.strip() else ''
        stderr = ' '.join((p.stderr or '').split())
        if not status and stderr:
            log('yt-dlp live_status stderr:', stderr[:300])
        if 'sign in to confirm' in stderr.lower():
            log('yt-dlp live_status =', YTDLP_BOT_CHECK, '(Sign in to confirm)')
            return YTDLP_BOT_CHECK
        log('yt-dlp live_status =', status or '?')
        return status
    except Exception as e:
        log('Could not check live status:', type(e).__name__, e)
        return ''


def stream_is_live(url) -> bool:
    return live_status(url) == 'is_live'


def vod_capture_loop(url, gen, items: queue.Queue):
    """Capture a normal video ahead of playback and service seeks."""
    STATE.set_mode('vod')
    initialized = False
    attempt = 0
    failures = 0
    while not STOP.is_set() and TARGET.get()[1] == gen:
        if not initialized:
            pending = max(0.0, VOD.get_playhead() - 1.0)
            initialized = True
        else:
            pending = VOD.consume_pending(gen)
        if pending is not None:
            STATE.drop_vod_after(pending)
            VOD.begin(gen, pending)
            attempt = 0
            failures = 0
        session = VOD.get_session(gen)
        if session is None:
            start = max(0.0, VOD.get_playhead() - 1.0)
            STATE.drop_vod_after(start)
            VOD.begin(gen, start)
            session = VOD.get_session(gen)
        epoch, run_from = session
        STATE.set_status('Готовлю перевод…', 'warn')
        attempt += 1
        proc = None
        try:
            manifest = get_vod_audio_manifest(url)
            if TARGET.get()[1] != gen or not VOD.is_epoch_valid(gen, epoch):
                continue
            args = [*ffmpeg_command(), '-hide_banner', '-nostdin', '-loglevel', 'warning',
                    '-ss', f'{run_from:.3f}', '-i', manifest,
                    '-vn', '-f', 's16le', '-ac', '1', '-ar', str(SAMPLE_RATE), '-']
            log('Starting ffmpeg VOD capture for', url, 'from', round(run_from, 2),
                'attempt', attempt)
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, bufsize=0)
            with TARGET.lock:
                switched = TARGET.gen != gen or not VOD.is_epoch_valid(gen, epoch)
                if not switched:
                    TARGET.proc = proc
            if switched:
                continue

            def drain_stderr(pr):
                try:
                    for line in iter(pr.stderr.readline, b''):
                        if line.strip():
                            log('ffmpeg:', line.decode('utf-8', 'replace').strip()[:500])
                except Exception:
                    pass
            threading.Thread(target=drain_stderr, args=(proc,), daemon=True).start()
            read_vod_audio(proc.stdout, items, gen, epoch, run_from)
            log('VOD audio stream ended')
            if STOP.is_set():
                break
            if TARGET.get()[1] != gen:
                return
            if VOD.has_pending(gen):
                continue
            processed, playhead = VOD.get_processed()
            if processed <= run_from + 0.05:
                if enter_page_fallback(gen, TARGET.get()[0]):
                    return
                continue
            failures = 0
            ahead = max(0.0, STATE.vod_translated_end() - playhead)
            STATE.set_status('Перевод готов на %d с вперёд' % int(round(ahead)), 'ok')
            # The file has ended (or this run was exhausted). Keep the HTTP
            # board alive; a seek or another video wakes the loop.
            while (not STOP.is_set() and TARGET.get()[1] == gen
                   and not VOD.has_pending(gen)):
                time.sleep(0.2)
        except YtdlpBlocked:
            log('VOD yt-dlp manifest is blocked by YouTube bot-check')
            if TARGET.get()[1] == gen and not STOP.is_set():
                if enter_page_fallback(gen, TARGET.get()[0]):
                    return
        except Exception as e:
            log('VOD capture error:', type(e).__name__, e)
            if TARGET.get()[1] == gen and not STOP.is_set():
                if enter_page_fallback(gen, TARGET.get()[0]):
                    return
        finally:
            with TARGET.lock:
                if TARGET.proc is proc:
                    TARGET.proc = None
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                for stream in (proc.stdout, proc.stderr):
                    try:
                        if stream is not None:
                            stream.close()
                    except Exception:
                        pass
        if attempt >= 25 and TARGET.get()[1] == gen:
            STATE.set_status('Не удалось загрузить видео. Проверьте соединение и обновите страницу', 'error')
            while (not STOP.is_set() and TARGET.get()[1] == gen
                   and not VOD.has_pending(gen)):
                time.sleep(0.2)


def capture_loop(items: queue.Queue):
    attempt = 0
    checked_gen = None
    backoff_gen = None
    ytdlp_failures = 0
    while not STOP.is_set():
        if STATE.mode == 'page':
            while not STOP.is_set() and STATE.mode == 'page':
                time.sleep(0.2)
            continue
        video_id, gen = TARGET.get()
        if backoff_gen != gen:
            backoff_gen = gen
            ytdlp_failures = 0
        if not video_id:
            STATE.set_status('Откройте видео YouTube — перевод подключится сам', 'warn')
            TARGET.wait_change(gen)
            continue
        url = watch_url(video_id)
        if checked_gen != gen:
            attempt = 0
            STATE.set_status('Проверяю видео…', 'warn')
            status = live_status(url)
            if TARGET.get()[1] != gen:
                continue
            if status == YTDLP_BOT_CHECK:
                if STATE.mode == 'vod':
                    enter_page_fallback(gen, video_id)
                    continue
                ytdlp_failures += 1
                delay = ytdlp_backoff_delay(ytdlp_failures)
                STATE.set_status(YOUTUBE_BOT_MESSAGE, 'error')
                log('yt-dlp backoff after bot-check: %d s' % delay)
                TARGET.wait_change(gen, delay)
                continue
            if status == 'is_upcoming':
                ytdlp_failures = 0
                STATE.set_status('Эфир ещё не начался — жду начала', 'warn')
                TARGET.wait_change(gen, 30)
                continue
            if status in ('was_live', 'not_live', 'post_live'):
                ytdlp_failures = 0
                STATE.set_mode('vod')
                vod_capture_loop(url, gen, items)
                continue
            if status != 'is_live':
                if STATE.mode == 'vod':
                    enter_page_fallback(gen, video_id)
                    continue
                ytdlp_failures += 1
                delay = ytdlp_backoff_delay(ytdlp_failures)
                STATE.set_status('Не удалось проверить видео — пробую снова через %d с…' % delay, 'error')
                log('yt-dlp backoff after status error: %d s' % delay)
                TARGET.wait_change(gen, delay)
                continue
            ytdlp_failures = 0
            STATE.set_mode('live')
            checked_gen = gen
        attempt += 1
        proc = None
        try:
            STATE.set_status('Подключаюсь к прямому эфиру…', 'warn')
            manifest = get_audio_manifest(url)
            if TARGET.get()[1] != gen:
                continue
            args = [*ffmpeg_command(), '-hide_banner', '-nostdin', '-loglevel', 'warning',
                    '-live_start_index', '-1', '-i', manifest,
                    '-vn', '-f', 's16le', '-ac', '1', '-ar', str(SAMPLE_RATE), '-']
            log('Starting ffmpeg live capture for', video_id, 'attempt', attempt)
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, bufsize=0)
            with TARGET.lock:
                switched = TARGET.gen != gen
                if not switched:
                    TARGET.proc = proc
            if switched:
                continue
            # Drain stderr in the background to prevent pipe blocking.
            def drain_stderr(pr):
                try:
                    for line in iter(pr.stderr.readline, b''):
                        if line.strip():
                            log('ffmpeg:', line.decode('utf-8', 'replace').strip()[:500])
                except Exception:
                    pass
            threading.Thread(target=drain_stderr, args=(proc,), daemon=True).start()
            STATE.set_status('Слушаю эфир • русский перевод идёт', 'ok')
            ytdlp_failures = 0
            read_audio(proc.stdout, items, gen)
            log('Audio stream ended')
            if STOP.is_set():
                break
            if TARGET.get()[1] != gen:
                continue
            if not stream_is_live(url):
                STATE.set_status('Эфир закончился. Спасибо за просмотр!', 'ended')
                TARGET.wait_change(gen)
                continue
            STATE.set_status('Поток переподключается…', 'warn')
            time.sleep(1.5)
        except YtdlpBlocked:
            log('yt-dlp manifest is blocked by YouTube bot-check')
            if TARGET.get()[1] == gen:
                ytdlp_failures += 1
                delay = ytdlp_backoff_delay(ytdlp_failures)
                STATE.set_status(YOUTUBE_BOT_MESSAGE, 'error')
                log('yt-dlp backoff after blocked manifest: %d s' % delay)
                TARGET.wait_change(gen, delay)
        except Exception as e:
            log('Capture error:', type(e).__name__, e)
            if TARGET.get()[1] == gen:
                ytdlp_failures += 1
                delay = ytdlp_backoff_delay(ytdlp_failures)
                STATE.set_status('Нет соединения с эфиром — пробую снова через %d с…' % delay, 'error')
                log('capture backoff: %d s' % delay)
                TARGET.wait_change(gen, delay)
        finally:
            with TARGET.lock:
                if TARGET.proc is proc:
                    TARGET.proc = None
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                for stream in (proc.stdout, proc.stderr):
                    try:
                        if stream is not None:
                            stream.close()
                    except Exception:
                        pass
        if attempt >= 25 and TARGET.get()[1] == gen:
            STATE.set_status('Не удалось удержать соединение с эфиром. Обновите вкладку с эфиром', 'error')
            TARGET.wait_change(gen)


PAGE = r'''<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Живой перевод эфира</title>
<style>
  :root { color-scheme: dark; --bg:#0b0f16; --panel:#121927; --edge:#253148; --text:#f4f7fb; --muted:#94a3b8; --green:#5ee39c; --amber:#ffca6b; --red:#ff7f7f; }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body { background: radial-gradient(1100px 600px at 50% -20%, #19345a 0%, var(--bg) 60%); color: var(--text); font-family: "Segoe UI", system-ui, -apple-system, sans-serif; display: flex; flex-direction: column; overflow: hidden; }
  header { flex: 0 0 auto; padding: 14px 18px 10px; display: flex; align-items: center; gap: 10px; border-bottom: 1px solid var(--edge); background: rgba(11,15,22,.72); backdrop-filter: blur(10px); }
  #dot { width: 10px; height: 10px; border-radius: 50%; background: var(--amber); box-shadow: 0 0 0 3px rgba(255,202,107,.15); flex: 0 0 auto; }
  #dot.ok { background: var(--green); box-shadow: 0 0 0 3px rgba(94,227,156,.15); }
  #dot.error { background: var(--red); }
  #dot.ended { background: var(--muted); }
  #status { font-weight: 650; font-size: 15px; line-height: 1.25; }
  header small { display: block; color: var(--muted); font-weight: 400; font-size: 12px; margin-top: 2px; }
  #feed { flex: 1 1 auto; overflow-y: auto; padding: 12px 18px 4px; scrollbar-width: thin; scrollbar-color: #33425f transparent; }
  .row { border-left: 2px solid #29416d; padding: 2px 0 10px 12px; margin: 0 0 11px; }
  .row .ru { font-size: 17px; line-height: 1.35; }
  .row .en { font-size: 12.5px; line-height: 1.35; color: var(--muted); margin-top: 3px; }
  .row .time { font-size: 11px; color: #65758f; float: right; margin-left: 8px; }
  #empty { color: var(--muted); font-size: 14px; line-height: 1.5; padding: 10px 2px; }
  #caption { flex: 0 0 auto; padding: 14px 18px 18px; margin: 0 10px 10px; border-radius: 16px; background: rgba(18,25,39,.93); border: 1px solid var(--edge); box-shadow: 0 -12px 35px rgba(0,0,0,.3); }
  #live-label { font: 700 11px/1.2 "Segoe UI", sans-serif; letter-spacing: .12em; color: var(--green); text-transform: uppercase; margin-bottom: 7px; }
  #ru-main { font-size: clamp(23px, 3.25vmin, 44px); line-height: 1.23; font-weight: 650; letter-spacing: -.005em; overflow-wrap: anywhere; }
  #en-main { font-size: clamp(12px, 1.35vmin, 17px); line-height: 1.4; color: var(--muted); margin-top: 9px; min-height: 1.4em; }
  #caption.pending #ru-main { color: var(--muted); font-weight: 450; font-size: clamp(18px, 2.2vmin, 28px); }
  @media (max-width: 620px) { header { padding: 12px 12px 9px; } #feed { padding: 10px 12px 4px; } #caption { margin: 0 6px 6px; padding: 12px 12px 14px; } .row .ru { font-size: 16px; } }
</style>
</head>
<body>
<header>
  <span id="dot"></span>
  <div><span id="status">Подключаюсь…</span><small>EN → RU · живые субтитры · задержка около 10–15 секунд от речи в эфире</small></div>
</header>
<div id="feed"><div id="empty">Перевод появится здесь, как только в эфире зазвучит речь.</div></div>
<footer id="caption" class="pending">
  <div id="live-label">Перевод эфира</div>
  <div id="ru-main">Слушаю…</div>
  <div id="en-main"></div>
</footer>
<script>
let seen = new Set();
let newestId = 0;
const $ = id => document.getElementById(id);
const feed = $('feed'), dot = $('dot'), caption = $('caption');
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
function addRow(s) {
  const row = el('div', 'row'); row.dataset.id = String(s.id);
  const time = el('span', 'time', s.at || '');
  const ru = el('div', 'ru', s.ru || ''); ru.prepend(time);
  const en = el('div', 'en', s.en || '');
  row.append(ru, en); feed.appendChild(row);
}
function render(data) {
  $('status').textContent = data.status || '';
  dot.className = data.level === 'ok' ? 'ok' : (data.level === 'error' ? 'error' : (data.level === 'ended' ? 'ended' : ''));
  const segs = data.segments || [];
  if ((data.seq || 0) < newestId) { seen.clear(); newestId = 0; feed.replaceChildren(); }
  if (segs.length) {
    $('empty')?.remove();
    for (const s of segs) if (!seen.has(s.id)) { seen.add(s.id); addRow(s); }
    while (feed.querySelectorAll('.row').length > 16) feed.querySelector('.row')?.remove();
    const newest = segs[segs.length - 1];
    if (newest.id !== newestId) {
      newestId = newest.id;
      $('ru-main').textContent = newest.ru || '…';
      $('en-main').textContent = newest.en || '';
      caption.classList.remove('pending');
      feed.scrollTop = feed.scrollHeight;
    }
  }
}
async function poll() {
  try {
    const r = await fetch('/api/state', {cache:'no-store'});
    if (r.ok) render(await r.json());
  } catch (e) { $('status').textContent = 'Нет связи с переводчиком…'; }
  setTimeout(poll, 650);
}
poll();
</script>
</body>
</html>
'''


class Handler(BaseHTTPRequestHandler):
    server_version = 'LiveTranslate/1.0'

    def log_message(self, fmt, *args):  # keep stdout mine only
        return

    def send_body(self, body: bytes, ctype: str, code: int = 200):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path != '/api/pcm':
            self.send_body(b'Not found', 'text/plain; charset=utf-8', 404)
            return
        if self.headers.get('X-RULV') != '1':
            self.send_body(b'Forbidden', 'text/plain; charset=utf-8', 403)
            return
        try:
            length = int(self.headers.get('Content-Length') or '0')
            if length <= 0 or length > 2 * 1024 * 1024:
                raise ValueError('bad content length')
            data = json.loads(self.rfile.read(length).decode('utf-8'))
        except Exception:
            self.send_body(b'Bad request', 'text/plain; charset=utf-8', 400)
            return

        ok_body = json.dumps({'ok': True}).encode('utf-8')
        if data.get('stop'):
            PAGE_AUDIO.stop()
            with TARGET.lock:
                TARGET.gen += 1
                TARGET.video_id = ''
                proc = TARGET.proc
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            STATE.reset('')
            STATE.set_mode('live')
            STATE.set_status('Ожидаю видео…', 'warn')
            self.send_body(ok_body, 'application/json; charset=utf-8')
            return

        video_id = str(data.get('videoId') or '')
        if not VIDEO_ID_RE.match(video_id):
            self.send_body(b'Bad videoId', 'text/plain; charset=utf-8', 400)
            return
        if data.get('reset'):
            PAGE_AUDIO.reset()
        pcm_text = data.get('pcm') or ''
        if not pcm_text:
            self.send_body(ok_body, 'application/json; charset=utf-8')
            return
        try:
            pcm = base64.b64decode(pcm_text, validate=True)
            t_end = float(data.get('t'))
            if not math.isfinite(t_end):
                raise ValueError('t is not finite')
        except Exception:
            self.send_body(b'Bad PCM payload', 'text/plain; charset=utf-8', 400)
            return

        if (not PAGE_AUDIO.active()) or PAGE_AUDIO.video_id != video_id:
            if PAGE_AUDIO.active():
                PAGE_AUDIO.stop()
            if STATE.mode == 'page' and STATE.video_id == video_id:
                # VOD fallback already set the state/status; create the first
                # page stream without losing the user-facing fallback message.
                PAGE_AUDIO.start(TARGET.get()[1], video_id)
            else:
                with TARGET.lock:
                    TARGET.gen += 1
                    gen = TARGET.gen
                    proc = TARGET.proc
                    STATE.begin_page(video_id, fallback=False)
                    PAGE_AUDIO.start(gen, video_id)
                if proc is not None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
        if not PAGE_AUDIO.write(pcm, t_end):
            self.send_body(b'Page capture is not active', 'text/plain; charset=utf-8', 409)
            return
        LAST_ALIVE[0] = time.time()
        self.send_body(ok_body, 'application/json; charset=utf-8')

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path == '/':
            self.send_body(PAGE.encode('utf-8'), 'text/html; charset=utf-8')
        elif path == '/api/state':
            # Only the extension may switch streams: a custom header cannot be sent
            # cross-origin by ordinary web pages without a CORS preflight we never allow.
            q = urllib.parse.parse_qs(parts.query)
            t_val = None
            try:
                candidate = float((q.get('t') or [''])[0])
                if math.isfinite(candidate):
                    t_val = max(0.0, candidate)
            except (TypeError, ValueError):
                pass
            trusted = self.headers.get('X-RULV') == '1'
            if not trusted or not q.get('vod'):
                t_val = None
            if trusted:
                if q.get('alive'):
                    LAST_ALIVE[0] = time.time()
                watch = (q.get('watch') or [''])[0]
                if STATE.mode != 'page':
                    if watch:
                        switched = TARGET.request(watch, focus=bool(q.get('focus')))
                        if switched:
                            STATE.set_mode('vod' if q.get('vod') else 'live')
                    if t_val is not None:
                        VOD.set_playhead(t_val)
                        gen = TARGET.get()[1]
                        pending = None
                        if STATE.mode == 'vod':
                            pending = VOD.request_seek(t_val, gen)
                        if pending is not None:
                            STATE.drop_vod_after(pending)
                            with TARGET.lock:
                                proc = TARGET.proc if TARGET.gen == gen else None
                            if proc is not None:
                                try:
                                    proc.terminate()
                                except Exception:
                                    pass
            snap_t = t_val
            if snap_t is None and STATE.mode == 'vod':
                snap_t = VOD.get_playhead()
            self.send_body(json.dumps(STATE.snapshot(snap_t), ensure_ascii=False).encode('utf-8'),
                           'application/json; charset=utf-8')
        elif path == '/health':
            self.send_body(json.dumps({'ok': True, 'status': STATE.status}, ensure_ascii=False).encode('utf-8'),
                           'application/json; charset=utf-8')
        else:
            self.send_body(b'Not found', 'text/plain; charset=utf-8', 404)


def start_http():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name='subtitles-http', daemon=True).start()
    return server


def main():
    log('Starting live translator for', URL or 'the live stream open in the browser tab')
    log('Board:', f'http://{HOST}:{PORT}/')
    server = start_http()
    if AUTOSTOP_SEC > 0:
        log('Auto-stop after %ds without a playing live stream' % AUTOSTOP_SEC)
        threading.Thread(target=autostop_watchdog, name='autostop', daemon=True).start()
    worker = SpeechWorker()
    try:
        try:
            worker.start()
        except Exception as e:
            STATE.set_status('Локальное распознавание не запустилось', 'error')
            log('Worker start failed:', type(e).__name__, e)
            raise
        items = queue.Queue(maxsize=24)
        threading.Thread(target=processor, args=(items, worker), name='subtitles-processor', daemon=True).start()
        threading.Thread(target=page_capture_loop, args=(items,), name='page-capture', daemon=True).start()
        capture_loop(items)
        items.put(None)
        # Let the last utterance finish and reach the page.
        time.sleep(3)
    except KeyboardInterrupt:
        log('Interrupted')
    except Exception as e:
        log('Fatal:', type(e).__name__, e)
        STATE.set_status('Ошибка перевода: ' + str(e)[:200], 'error')
        time.sleep(2)
    finally:
        STOP.set()
        try:
            PAGE_AUDIO.stop()
        except Exception:
            pass
        worker.stop()
        server.shutdown()
        server.server_close()
        STATE.set_status('Перевод остановлен', 'ended')
        log('Stopped')


if __name__ == '__main__':
    fatal = threading.Event()

    def on_signal(signum, frame):
        STOP.set()
        raise KeyboardInterrupt
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, on_signal)
        except Exception:
            pass
    main()
