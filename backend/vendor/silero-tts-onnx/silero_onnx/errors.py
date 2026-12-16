"""Public exceptions; the Python API never exits the calling process."""

class SileroError(Exception):
    """Base class for library-specific errors."""


class ModelNotFoundError(SileroError, FileNotFoundError):
    """A required model bundle or artifact is absent."""


class ModelLoadError(SileroError):
    """Model or frontend data could not be loaded."""


class SynthesisError(SileroError, ValueError):
    """Invalid synthesis request or failure writing the output."""


class ModelDownloadError(SileroError):
    """A model bundle could not be downloaded or verified."""
