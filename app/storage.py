"""File bytes behind a tiny interface: local disk in dev, S3 in prod.

Keys are random (never derived from user filenames), so uploads can't overwrite each other or
escape the storage directory.
"""

import secrets
from pathlib import Path
from typing import Protocol

from app.config import Settings


class Storage(Protocol):
    def put(self, data: bytes, content_type: str) -> str: ...
    def get(self, key: str) -> bytes: ...


def new_key() -> str:
    return secrets.token_hex(24)


class LocalStorage:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        if not key.isalnum():
            raise ValueError("invalid storage key")
        return self.root / key

    def put(self, data: bytes, content_type: str) -> str:
        key = new_key()
        self._path(key).write_bytes(data)
        return key

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()


class S3Storage:
    def __init__(self, bucket: str, prefix: str = "attachments/") -> None:
        import boto3

        self._s3 = boto3.client("s3")
        self.bucket, self.prefix = bucket, prefix

    def put(self, data: bytes, content_type: str) -> str:
        key = new_key()
        self._s3.put_object(Bucket=self.bucket, Key=self.prefix + key, Body=data,
                            ContentType=content_type, ServerSideEncryption="AES256")
        return key

    def get(self, key: str) -> bytes:
        return self._s3.get_object(Bucket=self.bucket, Key=self.prefix + key)["Body"].read()


def make_storage(settings: Settings) -> Storage:
    if settings.s3_bucket:
        return S3Storage(settings.s3_bucket)
    return LocalStorage(settings.upload_dir)
