"""Download verified model bundles from this project's GitHub Releases.

No network access occurs during ordinary runtime imports or synthesis.
"""
import hashlib
from http.client import HTTPException
import json
from pathlib import Path
import re
import shutil
import stat
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile, BadZipFile

from . import env
from .errors import ModelDownloadError
from .model_paths import resolve_model_dir, user_models_dir
from .models import ModelRegistry

# Compatibility snapshot of built-ins; runtime queries use the registry.
SUPPORTED = tuple(ModelRegistry.list())

_METADATA = {"MODEL-LICENSE.txt", "ATTRIBUTION.md", "SOURCE.json"}
_TIMEOUT = 60


def required_files(checkpoint):
    return set(ModelRegistry.get(checkpoint).spec.bundle_files)


def is_complete_bundle(directory, checkpoint):
    if directory is None:
        return False
    directory = Path(directory)
    if not all((directory / name).is_file() and (directory / name).stat().st_size
               for name in required_files(checkpoint)):
        return False
    if ModelRegistry.get(checkpoint).spec.frontend_id == "fixed":
        try:
            from .languages.fixed import Language_Fixed
            return Language_Fixed(models_dir=directory).bundle_id == checkpoint
        except (OSError, ValueError, KeyError, TypeError):
            return False
    return True


def installed_models():
    return {checkpoint: directory for checkpoint in ModelRegistry.list()
            if (directory := resolve_model_dir(checkpoint))
            and is_complete_bundle(directory, checkpoint)}


def _request(url):
    return urlopen(Request(url, headers={"User-Agent": "silero-onnx-tts",
                                        "Accept": "application/vnd.github+json"}), timeout=_TIMEOUT)


def _repository():
    repository = env.models_repository()
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repository)
            or repository.split("/")[1] in {".", ".."}):
        raise ModelDownloadError(
            f"{env.MODELS_REPOSITORY_VAR} must be a GitHub owner/repo, not a URL")
    return repository


def _asset(checkpoint, repository):
    releases_url = f"https://github.com/{repository}/releases"
    latest_api = f"https://api.github.com/repos/{repository}/releases/latest"
    name = ModelRegistry.get(checkpoint).spec.archive_name
    try:
        with _request(latest_api) as response:
            release = json.load(response)
    except HTTPError as error:
        if error.code == 404:
            raise ModelDownloadError(f"No stable release is published. See {releases_url}.") from error
        raise
    for asset in release.get("assets", []):
        if asset.get("name") == name:
            return asset
    tag = release.get("tag_name", "unknown")
    raise ModelDownloadError(
        f"No published archive for '{checkpoint}' in the latest stable release ({tag}). "
        f"Expected {name}. See {releases_url} or export with scripts/export.py --{checkpoint}.")


def _download(asset, destination, repository):
    url = asset.get("browser_download_url", "")
    digest = asset.get("digest") or ""
    size = asset.get("size")
    expected_prefix = f"https://github.com/{repository}/releases/download/"
    if (not url.lower().startswith(expected_prefix.lower())
            or not digest.startswith("sha256:") or len(digest) != 71
            or not isinstance(size, int) or size <= 0):
        raise ModelDownloadError("Release asset lacks trusted URL, SHA-256 or size")
    expected = digest.removeprefix("sha256:").lower()
    if any(c not in "0123456789abcdef" for c in expected):
        raise ModelDownloadError("Invalid release asset SHA-256")
    checksum = hashlib.sha256()
    written = 0
    with _request(url) as response, destination.open("wb") as stream:
        while chunk := response.read(1024 * 1024):
            written += len(chunk)
            if written > size:
                raise ModelDownloadError("Downloaded archive exceeds the published size")
            checksum.update(chunk)
            stream.write(chunk)
    if written != size or checksum.hexdigest() != expected:
        raise ModelDownloadError("Downloaded archive size or SHA-256 mismatch")


def _unpack(archive, directory, checkpoint):
    needed = required_files(checkpoint)
    manifest_name = ModelRegistry.get(checkpoint).spec.manifest_name
    with ZipFile(archive) as bundle:
        entries = {}
        for member in bundle.infolist():
            name = member.filename
            # Bundles are flat. Never trust paths or links from the archive.
            if (not name or name in {".", ".."} or "/" in name or "\\" in name
                    or ":" in name or member.is_dir()
                    or stat.S_ISLNK(member.external_attr >> 16)
                    or name in entries):
                raise ModelDownloadError(f"Unsafe or duplicate ZIP entry: {name!r}")
            entries[name] = member
        if not needed <= entries.keys():
            raise ModelDownloadError("Missing model files: " + ", ".join(sorted(needed - entries.keys())))
        for name in sorted(needed | ((_METADATA | {manifest_name}) & entries.keys())):
            with bundle.open(entries[name]) as source, (directory / name).open("wb") as target:
                shutil.copyfileobj(source, target)
    manifest_path = directory / manifest_name
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (manifest["format"] != 1 or manifest["checkpoint"] != checkpoint
                or manifest["sample_rate"] != 48000 or set(manifest["files"]) != needed):
            raise ModelDownloadError("Invalid bundle manifest")
        for name, record in manifest["files"].items():
            path = directory / name
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if record["sha256"] != digest or record["bytes"] != path.stat().st_size:
                raise ModelDownloadError(f"Bundle file hash/size mismatch: {name}")
    if not is_complete_bundle(directory, checkpoint):
        raise ModelDownloadError(f"Invalid model bundle for '{checkpoint}'")


def download_model(checkpoint, *, root=None):
    """Install one verified checkpoint into root/checkpoint, without overwriting.

    The default root is the platform-specific user model directory.
    An existing complete bundle is reused without accessing the network.
    """
    required_files(checkpoint)  # Reject unknown IDs before touching disk.
    root = Path(root).expanduser() if root is not None else user_models_dir()
    target = root / checkpoint
    try:
        if is_complete_bundle(target, checkpoint):
            return target
        if target.exists() or target.is_symlink():
            raise ModelDownloadError(f"Refusing to overwrite incomplete model directory: {target}")
        root.mkdir(parents=True, exist_ok=True)
        repository = _repository()
        asset = _asset(checkpoint, repository)
        with tempfile.TemporaryDirectory(prefix=f".{checkpoint}-", dir=root) as temp:
            temporary = Path(temp)
            archive = temporary / "model.zip"
            staged = temporary / "bundle"
            staged.mkdir()
            _download(asset, archive, repository)
            _unpack(archive, staged, checkpoint)
            # Publish only a fully validated directory, on the same filesystem.
            try:
                staged.rename(target)
            except OSError:
                if not is_complete_bundle(target, checkpoint):
                    raise
        return target
    except (OSError, ValueError, KeyError, TypeError, BadZipFile, RuntimeError, HTTPException) as error:
        raise ModelDownloadError(f"Cannot download '{checkpoint}': {error}") from error
