"""Stage 1 VOD engine tests. No network: yt-dlp/status/ffmpeg are substituted.

Run from the repository root:
    python -m unittest tests.test_vod_engine -v
"""
import importlib.util
import base64
import io
import json
import math
import os
import queue
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import contextlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIVE_PATH = ROOT / 'backend' / 'live_translate.py'
SAMPLE_RATE = 16000
FRAME_BYTES = 640


def load_lt(name, env):
    """Load a fresh engine module with a private copy of all globals."""
    old = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        spec = importlib.util.spec_from_file_location(name, LIVE_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def pcm_for(spec):
    """Build signed-16-bit mono PCM; spec is [(seconds, 'tone'|'silence'), ...]."""
    chunks = []
    for seconds, kind in spec:
        frames = int(round(seconds * SAMPLE_RATE))
        if kind == 'tone':
            samples = [int(12000 * math.sin(2 * math.pi * 440 * i / SAMPLE_RATE))
                       for i in range(frames)]
        else:
            samples = [0] * frames
        chunks.extend(samples)
    return b''.join(int(v).to_bytes(2, 'little', signed=True) for v in chunks)


def fake_audio_pcm():
    # 200 ms silence, 600 ms tone, then long silence => one 1.28 s phrase
    # (pre-roll starts at 0.00 s) is complete inside a 1.5 s lookahead.
    piece = [(0.2, 'silence'), (0.6, 'tone'), (0.8, 'silence'),
             (0.2, 'silence'), (0.6, 'tone'), (0.8, 'silence')]
    return pcm_for(piece * 3)


class UnitVodState(unittest.TestCase):
    def setUp(self):
        self.lt = load_lt('rulv_lt_unit_' + self._testMethodName,
                          {'RULIVE_VOD_LOOKAHEAD': '1.5', 'RULIVE_FFMPEG': sys.executable})

    def tearDown(self):
        self.lt.STOP.set()

    def test_read_vod_audio_stamps_media_time(self):
        lt = self.lt
        gen = lt.TARGET.get()[1]
        epoch = lt.VOD.begin(gen, 0.0)
        lt.VOD.lookahead = 100.0
        pcm = pcm_for([(0.6, 'silence'), (0.8, 'tone'), (0.8, 'silence')])
        items = queue.Queue()
        lt.read_vod_audio(io.BytesIO(pcm), items, gen, epoch, 0.0)
        got = []
        while not items.empty():
            got.append(items.get_nowait())
        self.assertEqual(len(got), 1, 'one utterance expected')
        item = got[0]
        self.assertTrue(item['vod'])
        self.assertAlmostEqual(item['start'], 0.30, delta=0.021)
        self.assertAlmostEqual(item['end'], 1.88, delta=0.021)
        self.assertAlmostEqual(item['end'] - item['start'], len(item['pcm']) / 32000.0, places=3)
        processed, _playhead = lt.VOD.get_processed()
        self.assertAlmostEqual(processed, len(pcm) / 32000.0, delta=0.02)

    def test_read_vod_audio_stops_at_lookahead_and_resumes(self):
        lt = self.lt
        gen = lt.TARGET.get()[1]
        epoch = lt.VOD.begin(gen, 0.0)
        lt.VOD.lookahead = 1.0
        lt.VOD.set_playhead(0.0)
        pcm = b'\0\0' * (SAMPLE_RATE * 4)  # 4 seconds of silence
        t = threading.Thread(target=lt.read_vod_audio,
                             args=(io.BytesIO(pcm), queue.Queue(), gen, epoch, 0.0), daemon=True)
        t.start()
        time.sleep(0.25)
        processed, _ = lt.VOD.get_processed()
        self.assertTrue(t.is_alive(), 'reader must wait at the lookahead boundary')
        self.assertLessEqual(processed, 1.01)
        self.assertGreaterEqual(processed, 0.80)
        lt.VOD.set_playhead(2.0)
        deadline = time.time() + 3
        while time.time() < deadline:
            processed, _ = lt.VOD.get_processed()
            if processed >= 2.99:
                break
            time.sleep(0.05)
        self.assertGreaterEqual(processed, 2.99, 'reader resumes when the playhead catches up')
        self.assertLessEqual(processed, 3.01)
        lt.STOP.set()
        t.join(2)
        self.assertFalse(t.is_alive())

    def test_seek_request_and_segment_drop(self):
        lt = self.lt
        state = lt.State()
        state.set_mode('vod')
        state.add_vod('a', 'A', 0, 2)
        state.add_vod('b', 'B', 8, 10)
        state.add_vod('c', 'C', 20, 22)
        state.add_vod('d', 'D', 40, 42)
        state.drop_vod_after(20)
        with state.lock:
            self.assertEqual([s['start'] for s in state.segments], [0, 8])
        state.add_vod('e', 'E', 20, 22)
        snap = state.snapshot(20)
        self.assertEqual(snap['mode'], 'vod')
        self.assertEqual([s['start'] for s in snap['segments']], [20], 'VOD window is t-10 .. t+lookahead')
        # Live snapshots are unchanged.
        live = lt.State()
        live.add('Hello.', 'Привет.', 1.0, 0.1)
        self.assertEqual(live.snapshot()['segments'][0]['en'], 'Hello.')

        vod = lt.VodState(1.5)
        epoch = vod.begin(7, 10.0)
        vod.mark_processed(7, epoch, 40.0)
        self.assertIsNone(vod.request_seek(30.0, 7), 'seek inside the coverage needs no restart')
        self.assertEqual(vod.request_seek(50.0, 7), 49.0)
        self.assertFalse(vod.is_epoch_valid(7, epoch), 'pending seek invalidates old queued items')
        self.assertEqual(vod.consume_pending(7), 49.0)
        new_epoch = vod.begin(7, 49.0)
        self.assertNotEqual(new_epoch, epoch)
        self.assertTrue(vod.is_epoch_valid(7, new_epoch))
        self.assertEqual(vod.request_seek(48.0, 7), None)

    def test_vod_queue_backpressure_keeps_all_ten_phrases(self):
        lt = self.lt
        lt.VOD.lookahead = 100.0
        lt.VOD.set_playhead(0.0)
        gen = lt.TARGET.get()[1]
        epoch = lt.VOD.begin(gen, 0.0)
        lt.translate_ru = lambda text: 'Привет.'

        class SlowFirstWorker:
            def __init__(self):
                self.calls = 0

            def transcribe(self, pcm):
                self.calls += 1
                if self.calls == 1:
                    # Longer than the old 3 s queue.put timeout: the old
                    # reader would drop a phrase; the new one must wait.
                    time.sleep(3.2)
                return {'text': 'Hello, queue.', 'inferenceSeconds': 0.01}

            def restart(self):
                pass

        pcm = pcm_for([(0.2, 'silence'), (0.6, 'tone'), (0.8, 'silence')] * 10)
        items = queue.Queue(maxsize=2)
        processor = threading.Thread(target=lt.processor, args=(items, SlowFirstWorker()), daemon=True)
        processor.start()
        reader = threading.Thread(target=lt.read_vod_audio,
                                  args=(io.BytesIO(pcm), items, gen, epoch, 0.0), daemon=True)
        try:
            reader.start()
            reader.join(8)
            self.assertFalse(reader.is_alive(), 'reader should finish once the processor drains the queue')
            deadline = time.time() + 4
            segments = []
            while time.time() < deadline:
                with lt.STATE.lock:
                    segments = list(lt.STATE.segments)
                if len(segments) >= 10:
                    break
                time.sleep(0.03)
            self.assertEqual(len(segments), 10, 'queue maxsize=2 must not lose any of 10 VOD phrases')
            starts = [segment['start'] for segment in segments]
            self.assertEqual(starts, sorted(starts), 'processor must receive phrases in media start order')
            self.assertEqual(len(set(starts)), 10)
        finally:
            lt.STOP.set()
            reader.join(1)
            items.put(None)
            processor.join(2)

    def test_status_uses_last_translated_phrase_end(self):
        lt = self.lt
        gen = lt.TARGET.get()[1]
        epoch = lt.VOD.begin(gen, 0.0)
        # Pretend the reader is 50 s ahead. The status must still use the end
        # of the translated phrase (1.28 s), not the processed audio (50 s).
        lt.VOD.mark_processed(gen, epoch, 50.0)
        lt.translate_ru = lambda text: 'Привет.'

        class Worker:
            def transcribe(self, pcm):
                return {'text': 'Hello.', 'inferenceSeconds': 0.01}

            def restart(self):
                pass

        items = queue.Queue(maxsize=2)
        items.put({'pcm': b'\0\0' * 16000, 'cut_at': time.time(),
                   'speech_started': time.time(), 'gen': gen, 'epoch': epoch,
                   'vod': True, 'start': 0.0, 'end': 1.28})
        processor = threading.Thread(target=lt.processor, args=(items, Worker()), daemon=True)
        processor.start()
        try:
            deadline = time.time() + 2
            while time.time() < deadline:
                with lt.STATE.lock:
                    done = bool(lt.STATE.segments) and lt.STATE.status.startswith('Перевод готов')
                if done:
                    break
                time.sleep(0.02)
            self.assertTrue(done, 'processor must add the phrase')
            self.assertEqual(lt.STATE.status, 'Перевод готов на 1 с вперёд')
        finally:
            items.put(None)
            processor.join(2)

    def test_live_capture_still_produces_plain_segments(self):
        lt = load_lt('rulv_lt_live_regression', {
            'RULIVE_FFMPEG': sys.executable,
            'YT_LIVE_URL': 'https://www.youtube.com/watch?v=BBBBBBBBBBB',
        })
        pcm = pcm_for([(0.2, 'silence'), (0.6, 'tone'), (0.8, 'silence')])

        class FakePopen:
            def __init__(self, *args, **kwargs):
                self.stdout = io.BytesIO(pcm)
                self.stderr = io.BytesIO(b'')
                self.returncode = None

            def terminate(self):
                self.returncode = 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                self.returncode = -1

        class FakeSubprocess:
            DEVNULL = -3
            PIPE = -1

            @staticmethod
            def Popen(*args, **kwargs):
                return FakePopen(*args, **kwargs)

        lt.subprocess = FakeSubprocess
        lt.live_status = lambda url: 'is_live'
        lt.get_audio_manifest = lambda url: 'fake-live-manifest'
        lt.translate_ru = lambda text: 'Привет.'

        class FakeWorker:
            def transcribe(self, pcm):
                return {'text': 'Hello live.', 'inferenceSeconds': 0.01}

            def restart(self):
                pass

        items = queue.Queue(maxsize=24)
        processor = threading.Thread(target=lt.processor, args=(items, FakeWorker()), daemon=True)
        processor.start()
        capture = threading.Thread(target=lt.capture_loop, args=(items,), daemon=True)
        capture.start()
        try:
            deadline = time.time() + 4
            segments = []
            while time.time() < deadline:
                with lt.STATE.lock:
                    segments = list(lt.STATE.segments)
                if segments:
                    break
                time.sleep(0.03)
            self.assertTrue(segments, 'live capture must still produce segments')
            self.assertEqual(lt.STATE.mode, 'live')
            self.assertEqual(segments[0]['en'], 'Hello live.')
            self.assertEqual(segments[0]['ru'], 'Привет.')
            self.assertNotIn('start', segments[0], 'live segments keep their old shape')
        finally:
            lt.STOP.set()
            capture.join(3)
            try:
                items.put_nowait(None)
            except queue.Full:
                pass
            processor.join(2)

    def test_live_end_is_not_switched_to_vod(self):
        lt = load_lt('rulv_lt_live_end', {
            'RULIVE_FFMPEG': sys.executable,
            'YT_LIVE_URL': 'https://www.youtube.com/watch?v=CCCCCCCCCCC',
        })
        pcm = pcm_for([(0.2, 'silence'), (0.6, 'tone'), (0.8, 'silence')])
        popens = []
        vod_manifest_calls = []

        class FakePopen:
            def __init__(self, *args, **kwargs):
                popens.append(args)
                self.stdout = io.BytesIO(pcm)
                self.stderr = io.BytesIO(b'')
                self.returncode = None

            def terminate(self):
                self.returncode = 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                self.returncode = -1

        class FakeSubprocess:
            DEVNULL = -3
            PIPE = -1

            @staticmethod
            def Popen(*args, **kwargs):
                return FakePopen(*args, **kwargs)

        states = iter(['is_live', 'was_live'])
        lt.subprocess = FakeSubprocess
        lt.live_status = lambda url: next(states, 'was_live')
        lt.get_audio_manifest = lambda url: 'fake-live-manifest'
        lt.get_vod_audio_manifest = lambda url: vod_manifest_calls.append(url) or 'must-not-be-used'
        lt.translate_ru = lambda text: 'Привет.'

        class FakeWorker:
            def transcribe(self, pcm):
                return {'text': 'Hello live.', 'inferenceSeconds': 0.01}

            def restart(self):
                pass

        items = queue.Queue(maxsize=24)
        processor = threading.Thread(target=lt.processor, args=(items, FakeWorker()), daemon=True)
        processor.start()
        capture = threading.Thread(target=lt.capture_loop, args=(items,), daemon=True)
        capture.start()
        try:
            deadline = time.time() + 4
            while time.time() < deadline:
                if lt.STATE.status == 'Эфир закончился. Спасибо за просмотр!':
                    break
                time.sleep(0.03)
            self.assertEqual(lt.STATE.status, 'Эфир закончился. Спасибо за просмотр!')
            self.assertEqual(lt.STATE.mode, 'live', 'ended live capture must not enter VOD mode')
            self.assertEqual(len(popens), 1, 'only the live ffmpeg capture should have started')
            self.assertEqual(vod_manifest_calls, [], 'VOD capture must not start after a live ends')
            self.assertIsNone(lt.VOD.get_session(lt.TARGET.get()[1]))
        finally:
            lt.STOP.set()
            capture.join(3)
            items.put(None)
            processor.join(2)

    def test_live_status_logs_stderr_and_detects_bot_check(self):
        lt = self.lt
        result = type('Result', (), {})()
        result.stdout = ''
        result.stderr = ('ERROR: [youtube] abc: Sign in to confirm you’re not a bot. '
                         'Use --cookies-from-browser or --cookies for the authentication. ' + 'x' * 500)
        lt.stdout_probe = lambda *args, **kwargs: result
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            status = lt.live_status('https://www.youtube.com/watch?v=AAAAAAAAAAA')
        self.assertEqual(status, lt.YTDLP_BOT_CHECK)
        output = buffer.getvalue()
        self.assertIn('yt-dlp live_status stderr:', output)
        self.assertIn('Sign in to confirm', output)
        stderr_lines = [line for line in output.splitlines() if 'live_status stderr:' in line]
        self.assertTrue(stderr_lines)
        self.assertLess(len(stderr_lines[0].split('stderr:', 1)[1]), 340,
                        'stderr log should contain only about 300 characters')

        result.stderr = 'ERROR: some other yt-dlp failure ' + 'y' * 500
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            status = lt.live_status('https://www.youtube.com/watch?v=AAAAAAAAAAA')
        self.assertEqual(status, '')
        self.assertIn('some other yt-dlp failure', buffer.getvalue())

    def test_capture_loop_shows_bot_check_message(self):
        lt = load_lt('rulv_lt_bot_status', {
            'RULIVE_FFMPEG': sys.executable,
            'YT_LIVE_URL': 'https://www.youtube.com/watch?v=DDDDDDDDDDD',
        })
        lt.live_status = lambda url: lt.YTDLP_BOT_CHECK
        thread = threading.Thread(target=lt.capture_loop, args=(queue.Queue(),), daemon=True)
        thread.start()
        try:
            deadline = time.time() + 3
            while time.time() < deadline:
                if lt.STATE.status.startswith('YouTube временно заблокировал'):
                    break
                time.sleep(0.02)
            self.assertEqual(lt.STATE.status,
                             'YouTube временно заблокировал загрузку звука (проверка на бота). '
                             'Выключите VPN или подождите — либо включите перевод звука вкладки')
            self.assertEqual(lt.STATE.level, 'error')
        finally:
            lt.STOP.set()
            thread.join(2)

    def test_page_pcm_http_synthetic_pcm_and_reset(self):
        port = free_port()
        video_id = 'PAGEVIDEO01'
        lt = load_lt('rulv_lt_page_pcm', {
            'LIVE_TRANSLATE_PORT': str(port),
            'YT_LIVE_URL': 'https://www.youtube.com/watch?v=' + video_id,
            'RULIVE_FFMPEG': sys.executable,
        })
        lt.translate_ru = lambda text: 'Привет.'

        class Worker:
            def transcribe(self, pcm):
                return {'text': 'Hello page.', 'inferenceSeconds': 0.01}

            def restart(self):
                pass

        items = queue.Queue(maxsize=24)
        processor = threading.Thread(target=lt.processor, args=(items, Worker()), daemon=True)
        page_reader = threading.Thread(target=lt.page_capture_loop, args=(items,), daemon=True)
        processor.start()
        page_reader.start()
        server = lt.start_http()
        try:
            base = 'http://127.0.0.1:{}'.format(port)

            def post(payload, trusted=True):
                headers = {'Content-Type': 'application/json'}
                if trusted:
                    headers['X-RULV'] = '1'
                req = urllib.request.Request(base + '/api/pcm',
                                             data=json.dumps(payload).encode('utf-8'),
                                             headers=headers, method='POST')
                with urllib.request.urlopen(req, timeout=3) as response:
                    return response.status

            all_pcm = fake_audio_pcm()
            for i in range(3):
                part = all_pcm[i * 16000:(i + 1) * 16000]
                self.assertEqual(len(part), 16000)
                self.assertEqual(post({'videoId': video_id, 't': (i + 1) * 0.5,
                                       'pcm': base64.b64encode(part).decode('ascii')}), 200)

            deadline = time.time() + 3
            segments = []
            while time.time() < deadline:
                with lt.STATE.lock:
                    segments = list(lt.STATE.segments)
                if segments:
                    break
                time.sleep(0.03)
            self.assertEqual(len(segments), 1, 'synthetic page PCM must produce a live-like segment')
            seg = segments[0]
            self.assertEqual(lt.STATE.mode, 'page')
            self.assertEqual(lt.STATE.video_id, video_id)
            self.assertEqual(seg['en'], 'Hello page.')
            self.assertEqual(seg['ru'], 'Привет.')
            self.assertAlmostEqual(seg['start'], 0.0, delta=0.05)
            self.assertAlmostEqual(seg['sec'], 1.3, delta=0.1)

            req = urllib.request.Request(base + '/api/pcm',
                                         data=json.dumps({'videoId': video_id, 't': 0, 'pcm': ''}).encode(),
                                         headers={'Content-Type': 'application/json'}, method='POST')
            with self.assertRaises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(denied.exception.code, 403, 'X-RULV is mandatory for PCM')

            tone = pcm_for([(0.5, 'tone')])
            self.assertEqual(post({'videoId': video_id, 't': 5.0,
                                   'pcm': base64.b64encode(tone).decode('ascii')}), 200)
            self.assertEqual(post({'videoId': video_id, 't': 5.0, 'reset': True}), 200)
            time.sleep(0.4)
            with lt.STATE.lock:
                self.assertEqual(len(lt.STATE.segments), 1,
                                 'seek reset must discard the unfinished page phrase')
        finally:
            lt.STOP.set()
            lt.PAGE_AUDIO.stop()
            try:
                items.put_nowait(None)
            except queue.Full:
                pass
            processor.join(2)
            page_reader.join(2)
            server.shutdown()
            server.server_close()

    def test_vod_bot_check_falls_back_to_page(self):
        lt = load_lt('rulv_lt_page_fallback', {
            'RULIVE_FFMPEG': sys.executable,
            'YT_LIVE_URL': 'https://www.youtube.com/watch?v=EEEEEEEEEEE',
        })
        lt.STATE.set_mode('vod')
        lt.live_status = lambda url: lt.YTDLP_BOT_CHECK
        thread = threading.Thread(target=lt.capture_loop, args=(queue.Queue(),), daemon=True)
        thread.start()
        try:
            deadline = time.time() + 3
            while time.time() < deadline:
                if lt.STATE.mode == 'page':
                    break
                time.sleep(0.02)
            self.assertEqual(lt.STATE.mode, 'page')
            self.assertEqual(lt.STATE.status,
                             'YouTube ограничил загрузку — перевожу звук со страницы (голос с задержкой)')
        finally:
            lt.STOP.set()
            thread.join(2)

    def test_ytdlp_error_backoff_schedule(self):
        lt = load_lt('rulv_lt_backoff', {
            'RULIVE_FFMPEG': sys.executable,
            'YT_LIVE_URL': 'https://www.youtube.com/watch?v=FFFFFFFFFFF',
        })
        self.assertEqual([lt.ytdlp_backoff_delay(i) for i in range(1, 7)],
                         [5, 15, 45, 120, 300, 300])
        waits = []
        lt.live_status = lambda url: lt.YTDLP_BOT_CHECK

        def fake_wait(gen, timeout=None):
            waits.append(timeout)
            if len(waits) >= 5:
                lt.STOP.set()
            return False

        lt.TARGET.wait_change = fake_wait
        lt.capture_loop(queue.Queue())
        self.assertEqual(waits, [5, 15, 45, 120, 300])
        self.assertEqual(lt.STATE.status, lt.YOUTUBE_BOT_MESSAGE)

    def test_ytdlp_extra_args_deno_and_optional_cookies(self):
        lt = self.lt
        old_deno = os.environ.pop('RULIVE_DENO', None)
        old_cookies = os.environ.pop('RULIVE_COOKIES_FROM_BROWSER', None)
        old_config = dict(lt.CONFIG)
        try:
            with tempfile.TemporaryDirectory() as td:
                fake_deno = Path(td) / 'deno.exe'
                fake_deno.write_bytes(b'fake')
                os.environ['RULIVE_DENO'] = str(fake_deno)
                args = lt.ytdlp_extra_args()
                self.assertIn('--js-runtimes', args)
                self.assertIn('deno:' + str(fake_deno), args)
                self.assertNotIn('--cookies-from-browser', args, 'cookies are off by default')
                os.environ['RULIVE_COOKIES_FROM_BROWSER'] = 'chrome:Default'
                args = lt.ytdlp_extra_args()
                self.assertIn('--cookies-from-browser', args)
                self.assertIn('chrome:Default', args)
                os.environ.pop('RULIVE_COOKIES_FROM_BROWSER', None)
                lt.CONFIG['cookies_from_browser'] = 'firefox'
                self.assertIn('firefox', lt.ytdlp_extra_args())
        finally:
            lt.CONFIG.clear()
            lt.CONFIG.update(old_config)
            if old_deno is None:
                os.environ.pop('RULIVE_DENO', None)
            else:
                os.environ['RULIVE_DENO'] = old_deno
            if old_cookies is None:
                os.environ.pop('RULIVE_COOKIES_FROM_BROWSER', None)
            else:
                os.environ['RULIVE_COOKIES_FROM_BROWSER'] = old_cookies


class VodIntegration(unittest.TestCase):
    """Fake ffmpeg script + fake STT/translation on a private HTTP port."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='rulv-vod-test-')
        tmp = Path(cls.tmp.name)
        cls.pcm_path = tmp / 'fake.pcm'
        cls.log_path = tmp / 'ffmpeg.log'
        cls.pcm_path.write_bytes(fake_audio_pcm())
        cls.log_path.write_text('', encoding='utf-8')

        # Cross-platform fake ffmpeg: the engine's FFMPEG may be an argv prefix
        # [python, script], so this works on Windows, macOS and Linux alike.
        cls.fake_script = tmp / 'fake_ffmpeg.py'
        cls.fake_script.write_text(
            'import os, sys\n'
            'with open(os.environ["RULIVE_FAKE_LOG"], "a", encoding="utf-8") as f:\n'
            '    f.write("\\t".join(sys.argv[1:]) + "\\n")\n'
            'with open(os.environ["RULIVE_FAKE_PCM"], "rb") as f:\n'
            '    sys.stdout.buffer.write(f.read())\n',
            encoding='ascii'
        )
        cls.port = free_port()
        cls.video_id = 'AAAAAAAAAAA'
        env = {
            'LIVE_TRANSLATE_PORT': str(cls.port),
            'YT_LIVE_URL': 'https://www.youtube.com/watch?v=' + cls.video_id,
            'RULIVE_FFMPEG': sys.executable,
            'RULIVE_VOD_LOOKAHEAD': '1.5',
            'RULIVE_FAKE_LOG': str(cls.log_path),
            'RULIVE_FAKE_PCM': str(cls.pcm_path),
            'RULIVE_AUTOSTOP_SEC': '0',
        }
        cls.lt = load_lt('rulv_lt_integration', env)
        cls.saved_env = {key: os.environ.get(key) for key in env}
        os.environ.update(env)  # fake child processes need the log/PCM paths too
        lt = cls.lt
        lt.FFMPEG = [sys.executable, str(cls.fake_script)]
        lt.live_status = lambda url: 'not_live'
        lt.get_vod_audio_manifest = lambda url: 'fake-manifest'
        lt.translate_ru = lambda text: 'Привет.'

        class FakeWorker:
            def transcribe(self, pcm):
                return {'text': 'Hello from the fake video.', 'inferenceSeconds': 0.01}

            def restart(self):
                pass

        cls.items = queue.Queue(maxsize=24)
        cls.processor = threading.Thread(target=lt.processor, args=(cls.items, FakeWorker()), daemon=True)
        cls.processor.start()
        cls.server = lt.start_http()
        cls.capture = threading.Thread(target=lt.capture_loop, args=(cls.items,), daemon=True)
        cls.capture.start()

    @classmethod
    def tearDownClass(cls):
        lt = cls.lt
        lt.STOP.set()
        try:
            with lt.TARGET.lock:
                proc = lt.TARGET.proc
            if proc is not None:
                proc.terminate()
        except Exception:
            pass
        cls.capture.join(3)
        try:
            cls.items.put_nowait(None)
        except queue.Full:
            pass
        cls.processor.join(2)
        try:
            cls.server.shutdown()
            cls.server.server_close()
        except Exception:
            pass
        for key, value in cls.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def get_state(self, t):
        query = ('api/state?watch={}&vod=1&t={:.3f}'.format(self.video_id, t))
        req = urllib.request.Request('http://127.0.0.1:{}/{}'.format(self.port, query),
                                     headers={'X-RULV': '1'})
        with urllib.request.urlopen(req, timeout=3) as response:
            return json.loads(response.read().decode('utf-8'))

    def wait_for(self, predicate, t, timeout=8):
        end = time.time() + timeout
        last = None
        while time.time() < end:
            last = self.get_state(t)
            if predicate(last):
                return last
            time.sleep(0.08)
        self.fail('timed out waiting for VOD state; last={}'.format(last))

    def test_vod_capture_media_times_and_seek(self):
        first = self.wait_for(lambda s: len(s['segments']) > 0, 0.0, timeout=8)
        self.assertEqual(first['mode'], 'vod')
        self.assertEqual(first['segments'][0]['en'], 'Hello from the fake video.')
        self.assertEqual(first['segments'][0]['ru'], 'Привет.')
        seg = first['segments'][0]
        self.assertAlmostEqual(seg['start'], 0.0, delta=0.05)
        self.assertAlmostEqual(seg['end'], 1.28, delta=0.05)
        processed, playhead = self.lt.VOD.get_processed()
        self.assertLessEqual(processed, 1.51, 'reader must not pass lookahead')
        self.assertEqual(playhead, 0.0)

        # Seek far forward: handler sets pending seek and kills old ffmpeg.
        before = len(self.log_path.read_text(encoding='utf-8').splitlines())
        self.get_state(30.0)
        deadline = time.time() + 8
        result = None
        while time.time() < deadline:
            result = self.get_state(30.0)
            newer = [s for s in result['segments'] if s.get('start', -1) >= 29.0]
            if newer:
                break
            time.sleep(0.08)
        else:
            self.fail('no segment after seek; last={}'.format(result))
        new_seg = newer[0]
        self.assertAlmostEqual(new_seg['start'], 29.0, delta=0.05)
        self.assertAlmostEqual(new_seg['end'], 30.28, delta=0.05)
        self.assertGreater(new_seg['id'], seg['id'])
        with self.lt.STATE.lock:
            starts = sorted(s['start'] for s in self.lt.STATE.segments)
        self.assertIn(0.0, starts, 'segments before new P must be kept')
        self.assertIn(29.0, starts)
        self.assertNotIn(1.0, [round(v) for v in starts])
        after = self.log_path.read_text(encoding='utf-8').splitlines()
        self.assertGreater(len(after), before)
        calls = [line.split('\t') for line in after]
        self.assertTrue(any('-ss' in args and '0.000' in args for args in calls))
        self.assertTrue(any('-ss' in args and '29.000' in args for args in calls))
        self.assertEqual(result['mode'], 'vod')


if __name__ == '__main__':
    unittest.main(verbosity=2)
