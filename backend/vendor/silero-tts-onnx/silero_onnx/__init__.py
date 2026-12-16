"""silero_onnx: torch-free Silero TTS (text -> ONNX -> WAV).

Public API is intentionally small::

    from silero_onnx import SileroTTS
    tts = SileroTTS(model_dir="path/to/models", version="v5_ru")
    audio, _dur = tts.synthesize("Привет, мир!", speaker="xenia")
"""
from .engine import EngineFactory, SileroTTS
from .multilingual import register_multilingual as _register_multilingual

# Complete built-in runtime registration before exposing the public API.
# Registration imports neither model files nor PyTorch and opens no sessions.
_register_multilingual()
del _register_multilingual

from .errors import (SileroError, ModelNotFoundError, ModelLoadError,
                     SynthesisError, ModelDownloadError)

__all__ = ["SileroTTS", "EngineFactory", "main", "SileroError",
           "ModelNotFoundError", "ModelLoadError", "SynthesisError", "ModelDownloadError"]


def __getattr__(name):
    if name == "main":
        from .cli import main
        return main
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
