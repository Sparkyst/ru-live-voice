"""Fixed-voice model version backed by the common model specifications."""
from .spec import MODEL_SPECS
from .versions import AbstractModelVersion

# Compatibility view, not an independently maintained checkpoint inventory.
CHECKPOINTS = tuple(key for key, spec in MODEL_SPECS.items() if spec.frontend_id == "fixed")


class Version_Fixed(AbstractModelVersion):
    frontend_ids = frozenset({"fixed"})

    def __init__(self, checkpoint):
        if checkpoint not in CHECKPOINTS:
            raise ValueError("Unknown fixed checkpoint: " + checkpoint)
        self.version_id = checkpoint
        self._spec = MODEL_SPECS[checkpoint]

    @property
    def spec(self):
        return self._spec
