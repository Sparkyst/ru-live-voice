"""Command-line interface for Silero ONNX TTS.

Argument parsing, terminal formatting, examples and process exit handling
live here; model resolution and synthesis remain in the runtime package.
"""
import argparse
import sys

from . import env
from .engine import SileroTTS
from .errors import SileroError, ModelNotFoundError
from . import model_download
from .frontend import load_speaker_map
from .languages.fixed import Language_Fixed, language_for
from .model_paths import resolve_model_dir
from .models import ModelRegistry
from .versions import DEFAULT_VERSION

__all__ = ["main", "examples_text", "ColorHelpFormatter"]


def _use_color():
    """ANSI colors only for live terminals that allow them."""
    return env.colors_enabled()


def _paint(code, s):
    return f"\033[{code}m{s}\033[0m" if _use_color() else s


class ColorHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """argparse help with section/flag coloring (tty only, via _paint)."""

    def format_help(self):
        import re
        text = super().format_help()
        if not _use_color():
            return text
        text = re.sub(r"(?m)^usage:", "\033[33musage:\033[0m", text)
        text = re.sub(r"(?m)^(positional arguments|options|examples):",
                      "\033[33m\\1:\033[0m", text)
        text = re.sub(r"(--[a-z-]+)", "\033[32m\\1\033[0m", text)
        text = re.sub(r"\"[^\"]*\"", lambda m: "\033[36m" + m.group(0)
                      + "\033[0m", text)
        return text


# Quoted payloads for examples_text(): plain strings (no f-string
# backslash escapes) so the module parses on Python 3.10+. Every
# payload is self-describing: the spoken text itself demonstrates or
# narrates the feature of its example (no legend comments needed).
_EX_00 = '"Привет! Меня зовут Ксения."'
_EX_01 = '"Это версия по умолчанию. Вот слово с нажимом: **важно**."'
_EX_02 = '"Классическая версия: **звёздочки** здесь не работают."'
_EX_03 = '"Сначала с нажимом: **важно**. Потом без нажима: важно."'
_EX_04 = '"Сначала в фокусе: *важно*. Потом без фокуса: важно."'
_EX_05 = '"<intensity=1>Фокус слабее: *важно*.</intensity>"'
_EX_06 = '"<intensity=3>Фокус сильнее: *важно*.</intensity>"'
_EX_07 = '"Так звучит этот голос."'
_EX_08 = '"З+амок был открыт."'
_EX_09 = '"Зам+ок был открыт."'
_EX_10 = '"Подожди... Продолжаю."'
_EX_11 = '"Он — молодец."'
_EX_12 = '"<speak>Сейчас будет пауза. <break time=\'500ms\'/> Вот она была.</speak>"'
_EX_13 = '"<speak>Сейчас будет пауза. <break time=\'2s\'/> Вот она была.</speak>"'
_EX_14 = '"<speak>Сейчас будет пауза. <break strength=\'weak\'/> Вот она была.</speak>"'
_EX_15 = '"<speak>Первая часть. <break strength=\'x-strong\'/> Вторая часть после очень длинной паузы.</speak>"'
_EX_16 = '"<speak>Раз. <break time=\'250ms\'/> Два. <break strength=\'strong\'/> Три.</speak>"'
_EX_17 = '"<speak><prosody rate=\'fast\'>Я говорю быстро-быстро!</prosody> <prosody rate=\'slow\'>А теперь медленно и размеренно.</prosody>А теперь как обычно.</speak>"'
_EX_18 = '"<speak><prosody pitch=\'high\'>Здесь я говорю высоко.</prosody> <prosody pitch=\'low\'>А здесь низко.</prosody></speak>"'
_EX_19 = '"<speak><prosody rate=\'slow\' pitch=\'low\'>Говорю медленно и низко.</prosody></speak>"'
_EX_20 = '"<speak><prosody rate=\'slow\'>Говорю медленно, <prosody pitch=\'high\'>а это слово высоко</prosody> и снова ровно.</prosody></speak>"'
_EX_21 = '"<speak><s>Это конец первого предложения.</s><s>А это начало второго.</s></speak>"'
_EX_22 = '"Привет из указанной папки моделей!"'


def examples_text():
    """Structured, color-aware usage examples (see --examples)."""
    c = _use_color()

    def H(s):  # yellow: section headers
        return f"\033[33m{s}\033[0m" if c else s

    def F(s):  # green: flags
        return f"\033[32m{s}\033[0m" if c else s

    def Q(s):  # cyan: quoted text
        return f"\033[36m{s}\033[0m" if c else s

    def G(s):  # gray: group labels
        return f"\033[90m{s}\033[0m" if c else s

    def W(s):  # red: notes
        return f"\033[31m{s}\033[0m" if c else s

    return "\n".join([
        H("📌 Basic"),
        f"  silero-onnx {Q(_EX_00)} "
        f"{F('-o')} out.wav",
        "",
        H("🎯 Versions (default is v5_6_ru)"),
        f"  silero-onnx {Q(_EX_01)} "
        f"{F('-o')} v56.wav",
        f"  silero-onnx {F('--model-version')} v5_ru {Q(_EX_02)} "
        f"{F('-o')} v5.wav",
        f"  silero-onnx {F('--model-list')}",
        "",
        H("✨ Emphasis (**word** emphasized, *word* focused, "
          "<intensity=0..3> strength)"),
        f"  silero-onnx {Q(_EX_03)} "
        f"{F('-o')} emph.wav",
        f"  silero-onnx {Q(_EX_04)} "
        f"{F('-o')} focus.wav",
        f"  silero-onnx {Q(_EX_05)} "
        f"{F('-o')} focus1.wav",
        f"  silero-onnx {Q(_EX_06)} "
        f"{F('-o')} focus3.wav",
        "",
        H("🎙️ Voices"),
        f"  silero-onnx {F('--speaker-list')}",
        f"  silero-onnx {Q(_EX_07)} "
        f"{F('-o')} voice-baya.wav {F('--speaker')} baya",
        "",
        H("✍️ Stress marks (+) go BEFORE the stressed vowel and win"),
        f"  silero-onnx {Q(_EX_08)} "
        f"{F('-o')} castle.wav {F('--speaker')} baya",
        f"  silero-onnx {Q(_EX_09)} "
        f"{F('-o')} lock.wav {F('--speaker')} baya",
        "",
        H("⏱️ Punctuation shapes delivery (measured, not decorative: "
          "'...' resculpts phrasing, '—' adds a beat)"),
        f"  silero-onnx {Q(_EX_10)} "
        f"{F('-o')} dots.wav",
        f"  silero-onnx {Q(_EX_11)} "
        f"{F('-o')} dash.wav",
        "",
        H("⚡ SSML (needs --ssml; <speak> root is mandatory)"),
        f"  {G('<break> — exact pauses (ms, whole seconds, strength):')}",
        f"  silero-onnx {F('--ssml')} "
        f"{Q(_EX_12)} "
        f"{F('-o')} pause-500ms.wav",
        f"  silero-onnx {F('--ssml')} "
        f"{Q(_EX_13)} "
        f"{F('-o')} pause-2s.wav",
        f"  silero-onnx {F('--ssml')} "
        f"{Q(_EX_14)} "
        f"{F('-o')} pause-weak.wav",
        f"  silero-onnx {F('--ssml')} "
        f"{Q(_EX_15)} "
        f"{F('-o')} pause-x-strong.wav",
        f"  silero-onnx {F('--ssml')} "
        f"{Q(_EX_16)} "
        f"{F('-o')} pause-mixed.wav",
        f"  {G('<prosody> — the speech announces itself:')}",
        f"  silero-onnx {F('--ssml')} "
        f"{Q(_EX_17)} "
        f"{F('-o')} rate.wav",
        f"  silero-onnx {F('--ssml')} "
        f"{Q(_EX_18)} "
        f"{F('-o')} pitch.wav",
        f"  silero-onnx {F('--ssml')} "
        f"{Q(_EX_19)} "
        f"{F('-o')} slow-low.wav",
        f"  silero-onnx {F('--ssml')} "
        f"{Q(_EX_20)} "
        f"{F('-o')} nested.wav",
        f"  {G('<p> and <s> — paragraph/sentence breaks (x-strong/strong):')}",
        f"  silero-onnx {F('--ssml')} "
        f"{Q(_EX_21)} "
        f"{F('-o')} sentences.wav",
        W("  NOTE: without --ssml, tags are plain text — <break .../> gets "
          "vocalized (numbers inside expand), it never pauses."),
        W("  NOTE: <intensity> and **/ * markers are v5_6_ru only."),
        "",
        H("📁 Custom models"),
        f"  silero-onnx {F('--models-dir')} D:\\models\\silero\\onnx "
        f"{Q(_EX_22)} {F('-o')} models-dir.wav",
    ])


def _models_main(argv):
    parser = argparse.ArgumentParser(prog="silero-onnx models",
                                     description="Manage local ONNX model bundles")
    sub = parser.add_subparsers(dest="command", required=True)
    download = sub.add_parser("download", help="download and verify a checkpoint")
    download.add_argument("checkpoint", choices=ModelRegistry.list())
    download.add_argument("--models-dir", metavar="ROOT",
                          help="bundle root (default: user model directory)")
    sub.add_parser("list", help="list installed checkpoints (offline)")
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            for checkpoint, directory in model_download.installed_models().items():
                print(f"{checkpoint}  {directory}")
        else:
            print(model_download.download_model(args.checkpoint, root=args.models_dir))
    except (SileroError, ValueError, OSError) as error:
        parser.exit(1, f"silero-onnx: error: {error}\n")


def main(argv=None):
    # Examples contain Cyrillic: force UTF-8 so --help never dies on a
    # cp1252 console (same hardening as scripts/_common.py).
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8")
        except Exception:
            pass
    del _s
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) > 1 and argv[0] == "models" and argv[1] in {"download", "list", "--help", "-h"}:
        return _models_main(argv[1:])
    ap = argparse.ArgumentParser(
        prog="silero-onnx",
        usage="%(prog)s [options] [text]",
        description="Torch-free Silero TTS (48 kHz)",
        epilog="run `silero-onnx --examples` for examples or `silero-onnx models --help` to manage models",
        formatter_class=ColorHelpFormatter)
    ap.add_argument("text", nargs="?", help="text to synthesize")
    ap.add_argument("-o", "--output", default="out.wav", help="output WAV path")
    ap.add_argument("--speaker", metavar="SPEAKER_NAME",
                    help="voice name (see --speaker-list)")
    ap.add_argument("--models-dir", metavar="MODELS_DIR", default=None,
                    help="dir with the self-contained .onnx model files")
    ap.add_argument("--model-version", metavar="VERSION",
                    default=DEFAULT_VERSION, choices=ModelRegistry.list(),
                    help="checkpoint to use (see --model-list)")
    ap.add_argument("--language", "--lang", help="language of the voice (see --language-list)")
    ap.add_argument("--language-list", action="store_true", help="list languages for this checkpoint")
    ap.add_argument("--speaker-list", action="store_true",
                    help="list voices for this checkpoint")
    ap.add_argument("--model-list", action="store_true",
                    help="list model versions and exit (no models needed)")
    ap.add_argument("--ssml", action="store_true",
                    help="parse text as SSML (<speak>, break/prosody/p/s)")
    ap.add_argument("--examples", action="store_true",
                    help="print usage examples and exit")
    ap.add_argument("--download", action="store_true",
                    help="download the selected checkpoint if missing (user directory)")
    a = ap.parse_args(argv)
    if a.examples:
        print(examples_text())
        return
    if a.model_list:
        print(" ".join(ModelRegistry.list()))
        return
    fixed = ModelRegistry.get(a.model_version).spec.frontend_id == "fixed"
    try:
        model_dir = resolve_model_dir(a.model_version, a.models_dir)
        if a.download and (a.text or (fixed and (a.language_list or a.speaker_list))):
            if not model_download.is_complete_bundle(model_dir, a.model_version):
                if a.models_dir is not None or env.models_dir():
                    raise ModelNotFoundError("Explicit model directory is incomplete; fix the path or download into a bundle root first")
                print(f"Downloading {a.model_version}...", file=sys.stderr)
                model_dir = str(model_download.download_model(a.model_version))
        if fixed:
            language = Language_Fixed(models_dir=model_dir or None)
            if language.bundle_id != a.model_version:
                ap.error(f"expected {a.model_version}, found {language.bundle_id}")
            voices = {voice: language_for(voice, a.model_version)
                      for voice in language.get_speakers()}
        else:
            voices = dict.fromkeys(load_speaker_map(), "ru")
        if a.language_list:
            print(" ".join(sorted(set(voices.values()))))
            return
        choices = sorted(v for v in voices if not a.language or voices[v] == a.language)
        if not choices:
            ap.error(f"no voices for language {a.language!r} in {a.model_version}")
        if a.speaker_list:
            print(" ".join(choices))
            return
        speaker = a.speaker or (choices[0] if fixed else "xenia")
        if speaker not in choices:
            ap.error(f"unknown speaker '{speaker}' for this selection (see --speaker-list)")
        if not a.text:
            ap.error("no text given (see --help)")
        tts = SileroTTS(model_dir=model_dir, version=a.model_version)
        kwargs = {"lang": voices[speaker]} if fixed else {}
        tts.synthesize_to_file(a.text, a.output, speaker, ssml=a.ssml, **kwargs)
    except (SileroError, ValueError, OSError, KeyError) as e:
        raise SystemExit(f"silero-onnx: error: {e}") from e
    import soundfile as sf
    info = sf.info(a.output)
    print(_paint("32", f"saved {a.output}: {info.duration:.2f}s, {speaker}"))


if __name__ == "__main__":
    main()
