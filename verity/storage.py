"""Blob storage behind one interface: a local folder (development), Google Cloud Storage, Amazon S3.

Used for raw client sources (`<bucket>/<engagement_id>/<file>`) and for uploads waiting for the ingestion worker.
"""
from __future__ import annotations

import re
import shutil
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path

from .config import settings

ENGAGEMENT_ID = re.compile(r"^[a-z0-9-]{3,64}$")


def parse_uri(uri: str) -> tuple[str, str, str]:
    """gs://bucket/some/key -> ("gs", "bucket", "some/key")."""
    m = re.match(r"^(gs|s3)://([^/]+)/?(.*)$", uri)
    if not m:
        raise ValueError(f"not a gs:// or s3:// URI: {uri}")
    return m.group(1), m.group(2), m.group(3)


def is_remote(uri: str) -> bool:
    return uri.startswith(("gs://", "s3://"))


def engagement_from_object(name: str) -> str | None:
    """Engagement of an object named <engagement_id>/<file>, or None when the name does not follow the convention."""
    head, sep, rest = name.partition("/")
    return head if sep and rest and ENGAGEMENT_ID.match(head) else None


def is_file_key(key: str) -> bool:
    return bool(Path(key).suffix) and not key.endswith("/")


def folder(key: str) -> str:
    """Prefix for listing a folder. The trailing slash matters: without it "acme" also lists "acme-other/..."."""
    return key if not key or key.endswith("/") else key + "/"


class BlobStore(ABC):
    @abstractmethod
    def put(self, uri: str, data: bytes) -> None: ...

    @abstractmethod
    def fetch(self, uri: str, into: Path) -> dict[str, str]:
        """Copy one file, or every file directly below a folder, into a directory. {file name: original URI}"""

    @abstractmethod
    def delete_folder(self, uri: str) -> int:
        """Delete everything below a folder, including old object versions. Returns the number of objects."""


class LocalStore(BlobStore):
    def put(self, uri: str, data: bytes) -> None:
        path = Path(uri)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def fetch(self, uri: str, into: Path) -> dict[str, str]:
        src = Path(uri)
        files = [p for p in sorted(src.iterdir()) if p.is_file()] if src.is_dir() else [src]
        for p in files:
            shutil.copyfile(p, into / p.name)
        return {p.name: str(p) for p in files}

    def delete_folder(self, uri: str) -> int:
        n = sum(1 for p in Path(uri).rglob("*") if p.is_file()) if Path(uri).exists() else 0
        shutil.rmtree(uri, ignore_errors=True)
        return n


class GCSStore(BlobStore):
    def __init__(self) -> None:
        from google.cloud import storage  # type: ignore[attr-defined]  # optional extra: verity[gcp]

        self._client = storage.Client()

    def put(self, uri: str, data: bytes) -> None:
        _, bucket, key = parse_uri(uri)
        self._client.bucket(bucket).blob(key).upload_from_string(data, content_type="application/octet-stream")

    def fetch(self, uri: str, into: Path) -> dict[str, str]:
        _, name, key = parse_uri(uri)
        bucket = self._client.bucket(name)
        blobs = [bucket.blob(key)] if is_file_key(key) else \
            [b for b in self._client.list_blobs(bucket, prefix=folder(key), delimiter="/") if not b.name.endswith("/")]
        out = {}
        for b in blobs:
            file = Path(b.name).name
            b.download_to_filename(into / file)
            out[file] = f"gs://{name}/{b.name}"
        return out

    def delete_folder(self, uri: str) -> int:
        _, name, key = parse_uri(uri)
        if not key:
            raise ValueError("refusing to empty a whole bucket")
        # versions=True: the raw bucket keeps noncurrent versions, which a plain delete would leave behind
        blobs = list(self._client.list_blobs(name, prefix=folder(key), versions=True))
        for b in blobs:
            b.delete()
        return len(blobs)


class S3Store(BlobStore):
    """Needs `pip install verity[aws]`; credentials come from the default AWS chain (IAM role, profile)."""

    def __init__(self) -> None:
        import boto3

        self._s3 = boto3.client("s3", region_name=settings.aws_region)

    def put(self, uri: str, data: bytes) -> None:
        _, bucket, key = parse_uri(uri)
        self._s3.put_object(Bucket=bucket, Key=key, Body=data)

    def fetch(self, uri: str, into: Path) -> dict[str, str]:
        _, bucket, key = parse_uri(uri)
        if is_file_key(key):
            keys = [key]
        else:
            pages = self._s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=folder(key),
                                                                       Delimiter="/")
            keys = [o["Key"] for page in pages for o in page.get("Contents", []) if not o["Key"].endswith("/")]
        out = {}
        for k in keys:
            file = Path(k).name
            self._s3.download_file(bucket, k, str(into / file))
            out[file] = f"s3://{bucket}/{k}"
        return out

    def delete_folder(self, uri: str) -> int:
        _, bucket, key = parse_uri(uri)
        if not key:
            raise ValueError("refusing to empty a whole bucket")
        n = 0
        for page in self._s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=folder(key)):
            batch = [{"Key": v["Key"], "VersionId": v["VersionId"]}
                     for v in page.get("Versions", []) + page.get("DeleteMarkers", [])]
            if batch:
                self._s3.delete_objects(Bucket=bucket, Delete={"Objects": batch, "Quiet": True})
                n += len(batch)
        return n


def store_for(uri: str) -> BlobStore:
    if uri.startswith("gs://"):
        return GCSStore()
    if uri.startswith("s3://"):
        return S3Store()
    return LocalStore()


def join(base: str, *parts: str) -> str:
    if is_remote(base):
        return "/".join([base.rstrip("/"), *parts])
    return str(Path(base).joinpath(*parts))


def fetch_to_temp(uri: str) -> tuple[Path, dict[str, str]]:
    """Download into a fresh temporary directory, which the caller removes."""
    tmp = Path(tempfile.mkdtemp(prefix="verity-"))
    try:
        return tmp, store_for(uri).fetch(uri, tmp)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
