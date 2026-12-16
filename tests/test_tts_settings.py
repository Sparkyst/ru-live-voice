"""Stage 0 tests: TTS rate/expression settings without model or network.

Run from the repository root:
    python -m unittest tests.test_tts_settings -v
"""
import importlib.util
import types
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('rulv_tts_stage0', ROOT / 'backend' / 'tts_server.py')
tts = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tts)


class FakeTTS:
    """Small deterministic stand-in for SileroTTS (no model, no audio files)."""

    def __init__(self):
        self.calls = []

    def synthesize(self, text, speaker='xenia', ssml=False):
        self.calls.append({'text': text, 'speaker': speaker, 'ssml': ssml})
        # Different SSML produces different bytes; no real model is needed.
        seed = sum((i + 1) * ord(ch) for i, ch in enumerate(text)) % 9973
        freq = 180.0 + (seed % 100)
        samples = np.sin(np.arange(4800, dtype=np.float32) * (2.0 * np.pi * freq / 48000.0)) * 0.25
        return samples.astype(np.float32), 0.1


def make_synth():
    synth = tts.Synthesizer()
    fake = FakeTTS()
    synth.tts = fake
    return synth, fake


class ExpressionLevels(unittest.TestCase):
    SAMPLES = [
        'Сегодня мы создадим небольшой фильм.',
        'Что дальше?',
        'Это действительно работает!',
        'Да.',
    ]

    def test_all_four_levels_produce_four_distinct_ssml(self):
        for text in self.SAMPLES:
            with self.subTest(text=text):
                synth, fake = make_synth()
                ssml_by_level = []
                for level in range(4):
                    _wav, info = synth.synthesize(text, 'baya', 1.05, level)
                    self.assertEqual(info['emotion'], level)
                    ssml_by_level.append(fake.calls[-1]['text'])
                self.assertEqual(len(set(ssml_by_level)), 4, ssml_by_level)
                self.assertNotIn('<intensity=', ssml_by_level[0])
                for level in range(1, 4):
                    self.assertIn(f'<intensity={level}>', ssml_by_level[level])
                    self.assertTrue(fake.calls[level]['ssml'])

    def test_level_markup_is_distinct(self):
        text = 'Сегодня мы создадим небольшой фильм.'
        plain = tts.expressive_text(text, 0)
        soft = tts.expressive_text(text, 1)
        lively = tts.expressive_text(text, 2)
        dramatic = tts.expressive_text(text, 3)
        self.assertEqual(plain, text)
        self.assertNotEqual(plain, soft)
        self.assertNotEqual(soft, lively)
        self.assertNotEqual(lively, dramatic)
        self.assertIn('*', soft)
        self.assertNotIn('**', soft)
        self.assertIn('**', lively)
        self.assertIn('**', dramatic)

    def test_cache_separates_expression_levels(self):
        synth, fake = make_synth()
        text = 'Это короткая проверка кэша.'
        _wav1, info1 = synth.synthesize(text, 'baya', 1.05, 2)
        _wav2, info2 = synth.synthesize(text, 'baya', 1.05, 2)
        _wav3, info3 = synth.synthesize(text, 'baya', 1.05, 3)
        _wav4, info4 = synth.synthesize(text, 'baya', 1.05, 2)
        self.assertFalse(info1['cached'])
        self.assertTrue(info2['cached'])
        self.assertFalse(info3['cached'])
        self.assertTrue(info4['cached'])
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fake.calls[0]['text'] != fake.calls[1]['text'], True)


class RateScale(unittest.TestCase):
    def test_rate_scale_is_0_8_to_1_5_and_reaches_server(self):
        cases = [(0.5, 0.8), (0.8, 0.8), (1.05, 1.05), (1.45, 1.45), (1.5, 1.5), (2.0, 1.5)]
        for requested, expected in cases:
            with self.subTest(requested=requested):
                synth, fake = make_synth()
                _wav, info = synth.synthesize('Проверка скорости.', 'baya', requested, 0)
                ssml = fake.calls[-1]['text']
                self.assertEqual(info['rate'], expected)
                self.assertIn(f'<prosody rate="{int(round(expected * 100))}%">', ssml)


if __name__ == '__main__':
    unittest.main(verbosity=2)
