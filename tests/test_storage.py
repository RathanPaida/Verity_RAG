"""Cloud Storage and S3 adapters against stand-in clients: what we ask for, and that it stays inside one folder."""
import sys
from types import SimpleNamespace

import pytest

from verity import storage
from verity.ingest import pipeline

OBJECTS = {"acme/a.md": b"# A\n\nalpha", "acme/b.csv": b"k,v\nx,1\n", "acme/": b"", "acme/old/c.md": b"# nested",
           "acme-other/secret.md": b"# Another client"}


class FakeS3:
    def __init__(self, objects):
        self.objects = dict(objects)

    def put_object(self, Bucket, Key, Body):
        self.objects[Key] = Body

    def download_file(self, bucket, key, path):
        with open(path, "wb") as f:
            f.write(self.objects[key])

    def get_paginator(self, operation):
        def paginate(Bucket, Prefix, Delimiter=None):
            keys = [k for k in self.objects if k.startswith(Prefix)]
            if operation == "list_object_versions":
                yield {"Versions": [{"Key": k, "VersionId": v} for k in keys for v in ("v1", "v2")]}
            else:
                yield {"Contents": [{"Key": k} for k in keys if "/" not in k[len(Prefix):]]}
        return SimpleNamespace(paginate=paginate)

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.objects.pop(o["Key"], None)


class FakeGCS:
    def __init__(self, objects):
        self.objects = dict(objects)

    def bucket(self, name):
        return SimpleNamespace(name=name, blob=self._blob)

    def _blob(self, name):
        def download(path):
            with open(path, "wb") as f:
                f.write(self.objects[name])
        return SimpleNamespace(name=name, download_to_filename=download, delete=lambda: self.objects.pop(name, None),
                               upload_from_string=lambda data, content_type: self.objects.update({name: data}))

    def list_blobs(self, _bucket, prefix, delimiter=None, versions=False):
        names = [k for k in self.objects if k.startswith(prefix)]
        return [self._blob(n) for n in names if not delimiter or delimiter not in n[len(prefix):]]


@pytest.fixture(params=["s3", "gs"])
def cloud(request, monkeypatch):
    if request.param == "s3":
        fake = FakeS3(OBJECTS)
        monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda *a, **k: fake))
    else:
        from google.cloud import storage as gcs

        fake = FakeGCS(OBJECTS)
        monkeypatch.setattr(gcs, "Client", lambda: fake)
    return request.param, fake


def test_importing_a_folder_stays_inside_it(cloud, mdb):
    """Regression: the prefix "acme" also matches "acme-other/...", i.e. another client's files."""
    scheme, _ = cloud
    results = pipeline.ingest_path(f"{scheme}://raw/acme", "acme")
    assert [r["source_id"] for r in results] == ["acme:a@v1", "acme:b@v1"]
    assert mdb["sources"].find_one({"_id": "acme:a@v1"})["uri"] == f"{scheme}://raw/acme/a.md"


def test_single_object_put_and_delete(cloud, tmp_path):
    scheme, fake = cloud
    store = storage.store_for(f"{scheme}://raw")
    assert store.fetch(f"{scheme}://raw/acme/a.md", tmp_path) == {"a.md": f"{scheme}://raw/acme/a.md"}
    assert (tmp_path / "a.md").read_bytes() == OBJECTS["acme/a.md"]
    store.put(f"{scheme}://raw/new/x.md", b"x")
    assert fake.objects["new/x.md"] == b"x"
    assert store.delete_folder(f"{scheme}://raw/acme") >= 4
    assert set(fake.objects) == {"acme-other/secret.md", "new/x.md"}
    with pytest.raises(ValueError, match="whole bucket"):
        store.delete_folder(f"{scheme}://raw")


def test_object_names_map_to_engagements():
    assert storage.engagement_from_object("acme-payments/x.md") == "acme-payments"
    for name in ("x.md", "/x.md", "_staging/x.md", "Acme/x.md", "../x.md", "acme-payments/"):
        assert storage.engagement_from_object(name) is None
    with pytest.raises(ValueError):
        storage.parse_uri("https://example.com/x")
