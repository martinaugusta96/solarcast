"""GCSStorage tested against an in-memory fake of the google-cloud-storage client."""
import sys
import types

import pandas as pd
import pytest


class FakeBlob:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def download_as_bytes(self):
        return self.store[self.name]

    def upload_from_string(self, data):
        self.store[self.name] = data

    def exists(self):
        return self.name in self.store


class FakeBucket:
    def __init__(self, name):
        self.name, self.store = name, {}

    def blob(self, name):
        return FakeBlob(self.store, name)

    def list_blobs(self, prefix):
        return [FakeBlob(self.store, k) for k in sorted(self.store) if k.startswith(prefix)]


@pytest.fixture
def gcs(monkeypatch):
    bucket = FakeBucket("my-bucket")
    fake_storage = types.SimpleNamespace(Client=lambda: types.SimpleNamespace(bucket=lambda name: bucket))
    google = types.ModuleType("google")
    cloud = types.ModuleType("google.cloud")
    cloud.storage = fake_storage
    google.cloud = cloud
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    from solarcast.storage import get_storage
    return get_storage("gs://my-bucket/solarcast"), bucket


def test_gcs_roundtrip_and_prefix(gcs):
    st, bucket = gcs
    st.write_csv("output/a.csv", pd.DataFrame({"x": [1, 2]}))
    assert "solarcast/output/a.csv" in bucket.store
    assert st.list("output") == ["output/a.csv"]
    assert st.exists("output/a.csv") and not st.exists("output/b.csv")
    assert st.read_csv("output/a.csv")["x"].tolist() == [1, 2]
