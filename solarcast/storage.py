"""Storage abstraction: the same code reads/writes a local folder or a Cloud Storage bucket.

Serverless containers (Cloud Run Jobs) lose their local disk after every run, so in the
cloud all state (forecast archive, ground data, corrections, outputs) lives in a bucket.
"""
from __future__ import annotations

import io
from pathlib import Path

import pandas as pd


class Storage:
    def list(self, prefix: str) -> list[str]:
        raise NotImplementedError

    def read_bytes(self, path: str) -> bytes:
        raise NotImplementedError

    def write_bytes(self, path: str, data: bytes) -> None:
        raise NotImplementedError

    def exists(self, path: str) -> bool:
        raise NotImplementedError

    # Convenience helpers
    def read_csv(self, path: str, **kwargs) -> pd.DataFrame:
        return pd.read_csv(io.BytesIO(self.read_bytes(path)), **kwargs)

    def write_csv(self, path: str, df: pd.DataFrame, **kwargs) -> None:
        kwargs.setdefault("index", False)
        self.write_bytes(path, df.to_csv(**kwargs).encode("utf-8"))

    def read_text(self, path: str) -> str:
        return self.read_bytes(path).decode("utf-8")

    def write_text(self, path: str, text: str) -> None:
        self.write_bytes(path, text.encode("utf-8"))


class LocalStorage(Storage):
    def __init__(self, root: str):
        self.root = Path(root)

    def _p(self, path: str) -> Path:
        return self.root / path

    def list(self, prefix: str) -> list[str]:
        base = self._p(prefix)
        if not base.exists():
            return []
        return sorted(str(p.relative_to(self.root)).replace("\\", "/") for p in base.rglob("*") if p.is_file())

    def read_bytes(self, path: str) -> bytes:
        return self._p(path).read_bytes()

    def write_bytes(self, path: str, data: bytes) -> None:
        p = self._p(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def exists(self, path: str) -> bool:
        return self._p(path).exists()

    def __repr__(self) -> str:
        return f"LocalStorage({self.root})"


class GCSStorage(Storage):
    def __init__(self, url: str):
        from google.cloud import storage as gcs  # imported lazily; only needed in the cloud

        without_scheme = url[len("gs://"):]
        bucket, _, prefix = without_scheme.partition("/")
        self.prefix = prefix.strip("/")
        self.bucket = gcs.Client().bucket(bucket)

    def _key(self, path: str) -> str:
        return f"{self.prefix}/{path}" if self.prefix else path

    def list(self, prefix: str) -> list[str]:
        strip = len(self.prefix) + 1 if self.prefix else 0
        return sorted(b.name[strip:] for b in self.bucket.list_blobs(prefix=self._key(prefix)))

    def read_bytes(self, path: str) -> bytes:
        return self.bucket.blob(self._key(path)).download_as_bytes()

    def write_bytes(self, path: str, data: bytes) -> None:
        self.bucket.blob(self._key(path)).upload_from_string(data)

    def exists(self, path: str) -> bool:
        return self.bucket.blob(self._key(path)).exists()

    def __repr__(self) -> str:
        return f"GCSStorage(gs://{self.bucket.name}/{self.prefix})"


def get_storage(root: str) -> Storage:
    if str(root).startswith("gs://"):
        return GCSStorage(root)
    return LocalStorage(root)


# Folder layout inside the storage root
RAW_FORECAST_DIR = "raw_forecast"      # every Open-Meteo download (archive)
GROUND_RAW_DIR = "ground/raw"          # daily 1-minute sensor files as uploaded
GROUND_HOURLY_DIR = "ground/hourly"    # island-average hourly observations
CORRECTIONS_DIR = "corrections"        # weekly correction tables + models
OUTPUT_DIR = "output"                  # day-ahead forecasts
METRICS_DIR = "metrics"                # evaluation results
ACCURACY_DIR = "accuracy"              # accuracy check of published forecasts vs ground
