"""Configuration loading."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config.yaml"


def load_config(path: str | os.PathLike | None = None) -> dict:
    path = Path(path or os.environ.get("SOLARCAST_CONFIG", DEFAULT_CONFIG))
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    root = os.environ.get("SOLARCAST_STORAGE_ROOT")
    if root:
        cfg["storage_root"] = root
    elif not str(cfg["storage_root"]).startswith("gs://"):
        # Relative local roots are resolved next to the config file.
        cfg["storage_root"] = str((path.parent / cfg["storage_root"]).resolve())
    return cfg
