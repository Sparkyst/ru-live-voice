#!/usr/bin/env python3
"""Local neural Russian TTS for RU Live Voice.

Uses the torch-free Silero v5.6 Russian model (five voices, 48 kHz, CPU).
Adds punctuation-aware emphasis and SSML prosody so the read-out is lively
instead of the old flat SAPI voice.

Endpoints (loopback only):
  GET  /health
  POST /synthesize  {"text": "...", "voice": "baya", "rate": 1.05, "emotion": 2}
  GET  /synthesize?text=...&voice=baya&rate=1.05&emotion=2   (handy for testing)
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from collections import OrderedDict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.sax.saxutils import escape

import numpy as np
import soundfile as sf

APP_DIR = Path(__file__).resolve().parent
HOME_DIR = Path(os.environ.get('RULIVE_HOME', str(APP_DIR.parent)))
VENDOR = APP_DIR / 'vendor' / 'silero-tts-onnx'
if VENDOR.is_dir() and str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))
from silero_onnx import SileroTTS

ROOT = APP_DIR
MODEL_DIR = Path(os.environ.get('SILERO_TTS_MODEL_DIR', str(HOME_DIR / 'models' / 'silero' / 'v5_6_ru')))
HOST = '127.0.0.1'
PORT = int(os.environ.get('LIVE_TTS_PORT', '48766'))
SAMPLE_RATE = 48000
VOICES = ('baya', 'xenia', 'kseniya', 'eugene', 'aidar')
VOICE_LABELS = {
    'baya': 'Baya — энергичная, живая (женский)',
    'xenia': 'Xenia — выразительная, с вопросами (женский)',
    'kseniya': 'Kseniya — мягкая, тёплая (женский)',
    'aidar': 'Aidar — спокойный, дикторский (мужской)',
    'eugene': 'Eugene — ровный, разговорный (мужской)',
}
DEFAULT_VOICE = 'baya'
CACHE_MAX = 160
MIN_RATE = 0.8
MAX_RATE = 1.5


def log(*args):
    print(datetime.now().strftime('[%H:%M:%S]'), *args, flush=True)


# Words which usually carry sentence stress in a lively Russian delivery.
EMPHASIS_WORDS = re.compile(
    r'(?i)\b(важн[оыа]|главн[оыа]|невозможно|невероятно|потрясающе|удивительно|'
    r'бесплатно|внимание|смотрите|давайте|лучше|лучший|лучшая|лучшее|самый|самая|самое|'
    r'никогда|всегда|реально|круто|здорово|классно|интересно|'
    r'огромный|огромная|сильно|быстро|готовы|поехали)\b'
)

SMALL_WORDS = {
    'и', 'а', 'но', 'да', 'нет', 'не', 'ни', 'в', 'во', 'на', 'с', 'со', 'к', 'ко', 'у', 'о', 'об',
    'от', 'до', 'по', 'за', 'под', 'над', 'при', 'про', 'для', 'без', 'из', 'через', 'между',
    'что', 'чтобы', 'как', 'кто', 'где', 'когда', 'куда', 'зачем', 'почему', 'какой', 'какая',
    'какие', 'какое', 'сколько', 'это', 'этот', 'эта', 'эти', 'то', 'тот', 'та', 'те', 'все', 'всё',
    'он', 'она', 'оно', 'они', 'мы', 'вы', 'ты', 'я', 'его', 'её', 'их', 'мой', 'моя', 'твой',
    'ваш', 'наш', 'себя', 'себе', 'так', 'там', 'тут', 'здесь', 'вот', 'уже', 'ещё', 'еще',
    'быть', 'был', 'была', 'было', 'были', 'будет', 'будут', 'есть', 'может', 'можно', 'нужно',
    'надо', 'ли', 'же', 'бы', 'ведь', 'даже', 'только', 'или', 'либо', 'если', 'чем', 'того',
    'потому', 'поэтому', 'когда', 'чтобы', 'который', 'которая', 'которые', 'которое', 'которых',
    'этого', 'этой', 'этом', 'этому', 'своего', 'своей', 'свои', 'своих', 'свою', 'своим',
    'весь', 'вся', 'ещe', 'итак', 'будто', 'словно', 'точно', 'правда', 'вообще', 'несколько',
    'можешь', 'будем', 'буду', 'будут', 'была', 'были', 'было', 'был', 'эту', 'эти', 'этот',
}


def clean_text(text: str) -> str:
    text = str(text or '').replace('*', '').replace('<', '').replace('>', '')
    text = re.sub(r'\s+', ' ', text).strip()
    # Remove machine-translation trailing conjunctions like "и?" for smoother prosody.
    text = re.sub(r'\s+и\s*([.!?…])$', r'\1', text)
    return text[:1200]


def emphasize_sentence(sentence: str, level: int) -> str:
    """Mark one or two words for a distinct expression level.

    Level 1 ("Мягко") gives a single word soft focus with intensity 1.
    Level 2 ("Живо") emphasizes one word with double stars and intensity 2.
    Level 3 ("Драматично") emphasizes up to two words with intensity 3.
    Level 0 is the unmarked plain text (handled in expressive_text).
    """
    if level <= 0 or '*' in sentence:
        return sentence
    stripped = sentence.strip()
    if not stripped:
        return sentence
    matches = list(re.finditer(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9-]+", stripped))
    if not matches:
        return sentence
    candidates = [m for m in matches
                  if len(m.group(0)) >= 3 and m.group(0).lower() not in SMALL_WORDS]
    chosen = []

    # Prefer semantically strong words from the small emphasis dictionary.
    found = sorted(EMPHASIS_WORDS.finditer(stripped),
                   key=lambda item: (-len(item.group(0)), -item.start()))
    for item in found:
        if all(item.span() != taken.span() for taken in chosen):
            chosen.append(item)
        if len(chosen) >= (2 if level >= 3 else 1):
            break

    # Otherwise stress the longest meaningful word. This guarantees that every
    # non-empty sentence changes for levels 1–3 (including neutral statements
    # and short questions), so no two expression levels produce identical SSML.
    pool = candidates or matches
    if not chosen:
        chosen.append(max(pool, key=lambda item: (len(item.group(0)), item.start())))
    if level >= 3:
        rest = [m for m in pool if all(m.span() != taken.span() for taken in chosen)]
        if rest:
            chosen.append(max(rest, key=lambda item: (len(item.group(0)), item.start())))

    marker = '*' if level == 1 else '**'
    out = stripped
    for m in sorted(chosen, key=lambda item: item.start(), reverse=True):
        start, end = m.span()
        out = out[:start] + marker + out[start:end] + marker + out[end:]
    return out


def expressive_text(text: str, level: int) -> str:
    if level <= 0:
        return text
    # Split into sentences while retaining their punctuation.
    parts = re.split(r'(?<=[.!?…])\s+', text)
    return ' '.join(emphasize_sentence(p, level) for p in parts if p.strip())


class Synthesizer:
    def __init__(self):
        self.lock = threading.Lock()
        self.cache_lock = threading.Lock()
        self.cache: OrderedDict[str, bytes] = OrderedDict()
        self.tts = None

    def load(self):
        t = time.time()
        log('Loading Silero v5.6 model from', MODEL_DIR)
        self.tts = SileroTTS(model_dir=str(MODEL_DIR), version='v5_6_ru')
        log('Silero ready in %.1fs; voices: %s' % (time.time() - t, ', '.join(self.tts.speakers)))

    def synthesize(self, text: str, voice: str = DEFAULT_VOICE, rate: float = 1.05, emotion: float = 2.0):
        if self.tts is None:
            raise RuntimeError('Silero model is not loaded')
        voice = voice if voice in VOICES else DEFAULT_VOICE
        rate = float(rate) if rate else 1.05
        rate = min(MAX_RATE, max(MIN_RATE, rate))
        level = int(round(float(emotion) if emotion is not None else 2.0))
        level = min(3, max(0, level))

        clean = clean_text(text)
        if not clean:
            raise ValueError('empty text')
        marked = expressive_text(clean, level)
        key = (clean, voice, round(rate, 2), level)
        with self.cache_lock:
            cached = self.cache.get(key)
            if cached is not None:
                self.cache.move_to_end(key)
                return cached, {'cached': True, 'voice': voice, 'emotion': level, 'rate': round(rate, 2)}

        t = time.time()
        with self.lock:
            # SSML gives us whole-utterance tempo plus the model-native
            # question/exclamation intonation. **word** adds local emphasis.
            inner = escape(marked, {'"': '&quot;', "'": '&apos;'})
            inner = f'<prosody rate="{int(round(rate * 100))}%">{inner}</prosody>'
            if level > 0 and '*' in marked:
                inner = f'<intensity={level}>{inner}</intensity>'
            ssml = f'<speak>{inner}</speak>'
            try:
                audio, _dur = self.tts.synthesize(ssml, speaker=voice, ssml=True)
            except Exception:
                log('SSML synthesis failed; falling back to plain text:', flush=True)
                audio, _dur = self.tts.synthesize(marked or clean, speaker=voice)
            audio = np.asarray(audio, dtype=np.float32).reshape(-1)
            # Defensive short fades around the edges to remove tiny clicks.
            n = len(audio)
            fi = min(n // 2, 96)
            if fi > 1:
                ramp = np.linspace(0.0, 1.0, fi, dtype=np.float32)
                audio[:fi] *= ramp
                audio[-fi:] *= ramp[::-1]
            peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
            if peak > 0.965:
                audio = audio * (0.965 / peak)
            buf = io.BytesIO()
            sf.write(buf, audio, SAMPLE_RATE, format='WAV', subtype='PCM_16')
            wav = buf.getvalue()

        with self.cache_lock:
            self.cache[key] = wav
            while len(self.cache) > CACHE_MAX:
                self.cache.popitem(last=False)
        info = {
            'cached': False, 'voice': voice, 'emotion': level, 'rate': round(rate, 2),
            'audio_seconds': round(len(audio) / SAMPLE_RATE, 2),
            'synth_seconds': round(time.time() - t, 2),
            'marked': marked,
        }
        return wav, info


SYNTH = Synthesizer()


class Handler(BaseHTTPRequestHandler):
    server_version = 'RULiveVoiceTTS/1.0'

    def log_message(self, fmt, *args):
        return

    def send_body(self, body: bytes, content_type: str, code: int = 200):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == '/health':
            data = {'ok': SYNTH.tts is not None, 'model': 'v5_6_ru', 'voices': list(VOICES),
                    'voice_labels': VOICE_LABELS, 'default_voice': DEFAULT_VOICE,
                    'sample_rate': SAMPLE_RATE}
            self.send_body(json.dumps(data, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
            return
        if parsed.path == '/synthesize':
            q = urllib.parse.parse_qs(parsed.query)
            try:
                wav, info = SYNTH.synthesize(q.get('text', [''])[0],
                                             q.get('voice', [DEFAULT_VOICE])[0],
                                             float(q.get('rate', ['1.05'])[0]),
                                             float(q.get('emotion', ['2'])[0]))
                log('SYNTH', json.dumps(info, ensure_ascii=False))
                self.send_body(wav, 'audio/wav')
            except Exception as e:
                log('SYNTH error', type(e).__name__, e)
                self.send_body(json.dumps({'error': str(e)}, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8', 400)
            return
        self.send_body(b'Not found', 'text/plain; charset=utf-8', 404)

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != '/synthesize':
            self.send_body(b'Not found', 'text/plain; charset=utf-8', 404)
            return
        try:
            n = int(self.headers.get('Content-Length', '0'))
            if n <= 0 or n > 50000:
                raise ValueError('bad request size')
            body = json.loads(self.rfile.read(n).decode('utf-8'))
            wav, info = SYNTH.synthesize(body.get('text', ''), body.get('voice', DEFAULT_VOICE),
                                          float(body.get('rate', 1.05)), float(body.get('emotion', 2)))
            log('SYNTH', json.dumps(info, ensure_ascii=False))
            self.send_body(wav, 'audio/wav')
        except Exception as e:
            log('SYNTH error', type(e).__name__, e)
            self.send_body(json.dumps({'error': str(e)}, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8', 400)


def main():
    log('Starting RU Live Voice neural TTS on', f'http://{HOST}:{PORT}')
    SYNTH.load()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    log('Ready. Voices:', ', '.join(VOICES))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        log('Stopped')


if __name__ == '__main__':
    main()
