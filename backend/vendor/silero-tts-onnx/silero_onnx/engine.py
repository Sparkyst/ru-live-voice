"""Engine factory and orchestration for torch-free Silero TTS.

Layer contract:
  EngineFactory.create_engine(language_id, version_id, model_dir)
    -> LanguageRegistry / ModelRegistry
    -> capability checks (stress, SSML)
    -> TextFrontend (language injected via DI)
    -> ONNX sessions for the version
    -> Strategy_* (sessions + frontend injected via DI)

Inference lives in ``strategies/`` and text rules in ``languages/`` +
``frontend/``. Console handling belongs to ``cli.py``.
"""
import os

from . import env
from .errors import ModelNotFoundError, ModelLoadError
from .model_paths import resolve_model_dir
from .frontend import FrontendRegistry, TextFrontend
from .languages import LanguageRegistry
from .models import ModelRegistry
from .languages.fixed import language_for
from .ort import create_session
from .strategies import StrategyFactory
from .versions import DEFAULT_VERSION


# ---------------------------------------------------------------------
# Orchestrator / factory
# ---------------------------------------------------------------------

class TTSEngine:
    """A fully assembled engine: language + frontend + sessions + strategy."""

    def __init__(self, language, version, frontend, sessions, strategy):
        self.language = language
        self.version = version
        self.frontend = frontend
        self.sessions = sessions
        self.strategy = strategy

    @property
    def speakers(self):
        return self.strategy.speakers

    def synthesize(self, *args, **kwargs):
        return self.strategy.synthesize(*args, **kwargs)

    def synthesize_to_file(self, *args, **kwargs):
        return self.strategy.synthesize_to_file(*args, **kwargs)


class EngineFactory:
    """Abstract Factory: builds an engine from (language, model version)."""

    @classmethod
    def create_engine(cls, language_id=None, version_id=DEFAULT_VERSION,
                      model_dir=None, data_dir=None, lower_memory=False):
        # Resolve the selected model path before constructing its frontend.
        version = ModelRegistry.get(version_id)
        language_id = language_id or version.spec.frontend_id
        model_dir = resolve_model_dir(version_id, model_dir,
                                      model_files=version.model_files())
        if language_id == "fixed" and model_dir is None:
            raise ModelNotFoundError(f"No model bundle found for '{version_id}'; "
                                     f"pass model_dir explicitly or set {env.MODELS_DIR_VAR}")
        try:
            language = LanguageRegistry.get(language_id,
                                            models_dir=model_dir,
                                            data_dir=data_dir)
        except FileNotFoundError as e:
            if language_id == "fixed":
                raise ModelNotFoundError(f"Missing frontend data: {e}") from e
            raise ModelLoadError(f"Cannot load frontend data: {e}") from e
        except (OSError, KeyError) as e:
            raise ModelLoadError(f"Cannot load frontend data for '{language_id}': {e}") from e
        allowed = getattr(version, "frontend_ids", ())
        if allowed and language_id not in allowed:
            raise ValueError(f"Version '{version_id}' requires frontend {sorted(allowed)}")
        bundle_id = getattr(language, "bundle_id", None)
        if bundle_id is not None and bundle_id != version_id:
            raise ValueError(f"Frontend bundle '{bundle_id}' does not match version '{version_id}'")
        if language.requires_stress and not version.supports_stress:
            raise ValueError(
                f"Language '{language_id}' requires stress, but version "
                f"'{version_id}' does not support it")
        if version_id not in StrategyFactory.list():
            raise ValueError(f"no strategy for version {version_id}")

        # 2. Require the resolved bundle before creating sessions.
        if model_dir is None or not os.path.isdir(model_dir):
            raise ModelNotFoundError(
                f"No ONNX models found for '{version_id}' in {model_dir!r}; "
                f"expected {', '.join(version.model_files().values())}. "
                f"Pass model_dir explicitly or set {env.MODELS_DIR_VAR}. "
                f"Export with python scripts/export.py --{version_id}.")
        data_dir = data_dir or _dev_data_dir()

        # 3. Inject the language and the version's pitch capability into
        #    the frontend. The registry makes language-specific frontends
        #    additive; the generic frontend is the fallback.
        frontend = FrontendRegistry.get(
            language_id, default=TextFrontend, language=language,
            data_dir=data_dir, supports_pitch=version.supports_pitch)

        # 4. Open the version's sessions with the shared ORT policy.
        sessions = {}
        for key, fname in version.model_files().items():
            path = os.path.join(model_dir, fname)
            if not os.path.isfile(path):
                raise ModelNotFoundError(
                    f"missing model file {path} "
                    f"(version '{version_id}' needs: "
                    f"{', '.join(version.model_files().values())})")
            try:
                basic = key in version.spec.model_set.basic_optimization_models
                if lower_memory or basic:
                    sessions[key] = create_session(path, lower_memory=lower_memory,
                                                   basic_optimization=basic)
                else:
                    sessions[key] = create_session(path)
            except Exception as e:
                raise ModelLoadError(f"cannot load {path}: {e}") from e

        # 5. Inject frontend/sessions/version into the strategy.
        strategy = StrategyFactory.create(
            version_id, model_dir, data_dir, sessions, frontend,
            version=version, language=language)
        return TTSEngine(language, version, frontend, sessions, strategy)


class SileroTTS:
    """Version- and language-selected facade (defaults: ru, v5_6_ru)."""

    def __init__(self, model_dir=None, data_dir=None,
                 version=DEFAULT_VERSION, language=None, lower_memory=False):
        self._engine = EngineFactory.create_engine(
            language_id=language, version_id=version,
            model_dir=model_dir, data_dir=data_dir, lower_memory=lower_memory)

    @property
    def version(self):
        return self._engine.version.version_id

    @property
    def language(self):
        return self._engine.language.language_id

    @property
    def speakers(self):
        return self._engine.speakers

    @property
    def languages(self):
        """Language codes available for this checkpoint's voices."""
        if self._engine.version.spec.frontend_id == "fixed":
            return sorted({language_for(voice, self.version) for voice in self.speakers})
        return [self.language]

    def speakers_for(self, language):
        """Fixed voices for a language, or an empty list for an unknown code."""
        if self._engine.version.spec.frontend_id == "fixed":
            return [v for v in self.speakers if language_for(v, self.version) == language]
        return self.speakers if language == self.language else []

    def synthesize(self, *args, **kwargs):
        return self._engine.synthesize(*args, **kwargs)

    def synthesize_to_file(self, *args, **kwargs):
        return self._engine.synthesize_to_file(*args, **kwargs)


# ---------------------------------------------------------------------
# Paths / discovery
# ---------------------------------------------------------------------

def _dev_data_dir():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


# Compatibility with callers of the historical CLI entry point. The runtime
# never imports the CLI during engine construction or synthesis.
def __getattr__(name):
    if name in {"main", "examples_text", "ColorHelpFormatter"}:
        from . import cli
        return getattr(cli, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    from .cli import main
    main()
