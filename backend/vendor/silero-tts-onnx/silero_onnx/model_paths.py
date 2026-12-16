"""One model directory policy for the CLI and Python API."""
import json
import os
from pathlib import Path
import sys

from . import env
from .models import ModelRegistry
from .versions import DEFAULT_VERSION


def user_models_dir():
    if sys.platform == "win32":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return root / "silero-onnx" / "models"


def _bundle_at(root, version, files, *, explicit=False):
    root = Path(root).expanduser()
    spec = ModelRegistry.get(version).spec
    # Prefer the per-checkpoint layout. Explicit paths remain authoritative
    # even when incomplete; auto-discovery skips partial or foreign bundles.
    for candidate in (root / version, root):
        if "frontend.json" in spec.sidecar_files:
            frontend = candidate / "frontend.json"
            if not frontend.is_file():
                continue
            if explicit:
                return candidate
            try:
                if json.loads(frontend.read_text(encoding="utf-8")).get("id") != version:
                    continue
            except (OSError, ValueError, AttributeError):
                continue
        elif not files.get("acoustic") or not (candidate / files["acoustic"]).is_file():
            continue
        if explicit or all((candidate / name).is_file()
                           for name in (*files.values(), *spec.sidecar_files)):
            return candidate
    return None


def resolve_model_dir(version=DEFAULT_VERSION, model_dir=None, *, model_files=None):
    """Explicit path > environment > user storage > checkout/working directory.

    Explicit paths and environment overrides are authoritative, even if wrong:
    the caller will report missing artifacts instead of silently falling back.
    """
    files = model_files if model_files is not None else ModelRegistry.get(version).model_files()
    configured = model_dir if model_dir is not None else env.models_dir()
    if configured:
        root = Path(configured).expanduser()
        return str(_bundle_at(root, version, files, explicit=True) or root)
    roots = (user_models_dir(), Path.cwd() / "models" / "onnx",
             Path(__file__).resolve().parents[1] / "models" / "onnx")
    for root in roots:
        match = _bundle_at(root, version, files)
        if match is not None:
            return str(match)
    return None
