"""Model-version layer: declarative specs + registry."""
from .registry import ModelRegistry
from .spec import (MODEL_SPECS, ModelSet, ModelSpec, get_spec,
                   list_versions)
from .versions import AbstractModelVersion, Version_V5Ru, Version_V56
from .fixed import CHECKPOINTS, Version_Fixed

for _checkpoint in CHECKPOINTS:
    ModelRegistry.register(Version_Fixed(_checkpoint))
del _checkpoint

__all__ = [
    "ModelSpec", "ModelSet", "MODEL_SPECS", "get_spec", "list_versions",
    "AbstractModelVersion", "Version_V5Ru", "Version_V56", "Version_Fixed", "ModelRegistry",
    # Future exports: "Version_V3", "Version_V4",
]
