"""
Sales Assistant — where uploaded photos and PDFs are kept.

The problem: a deploy that deletes every product photo
------------------------------------------------------
On a laptop, saving uploads to a folder is fine. In production the backend
runs in a container, and a container's own disk is thrown away when a new
version is deployed. A shop that uploaded 200 saree photos would find them
gone after the next deploy.

So there is one small interface with two homes for the bytes:

    local   a folder on this machine (development; the default)
    s3      an S3 bucket (production), which survives deploys

Production refuses `local` uploads outright rather than losing them later.

Files never get a public URL. To send one on WhatsApp, outbound.py uploads it
to Meta and uses the media id Meta returns (decision D5).

Uploads are checked by their first bytes, not their name: a file called
"price.pdf" that is really something else is refused.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.config import get_settings

# Meta's limits for what it will deliver (checked 16 Dec 2026).
IMAGE_MAX_BYTES = 5 * 1024 * 1024
DOCUMENT_MAX_BYTES = 100 * 1024 * 1024
# Ours, to keep a dashboard upload sensible.
UPLOAD_MAX_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class Sniffed:
    kind: str  # image | document
    mime_type: str
    extension: str


def sniff(data: bytes) -> Sniffed | None:
    """What a file really is, from its first bytes. None if not allowed."""
    if data.startswith(b"\xff\xd8\xff"):
        return Sniffed("image", "image/jpeg", "jpg")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return Sniffed("image", "image/png", "png")
    if data.startswith(b"%PDF-"):
        return Sniffed("document", "application/pdf", "pdf")
    return None


def check_upload(data: bytes) -> Sniffed:
    """Raises ValueError with a sentence an owner can act on."""
    if not data:
        raise ValueError("The file is empty.")
    if len(data) > UPLOAD_MAX_BYTES:
        raise ValueError("The file is larger than 20 MB.")
    kind = sniff(data)
    if kind is None:
        raise ValueError("Only JPEG or PNG photos and PDF documents can be uploaded.")
    if kind.kind == "image" and len(data) > IMAGE_MAX_BYTES:
        raise ValueError("WhatsApp accepts photos up to 5 MB.")
    return kind


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_KEY_RE = re.compile(r"^agents/[0-9a-f-]{36}/[0-9a-f-]{36}\.(?:jpg|png|pdf)$")


def key_for(agent_id, media_id, extension: str) -> str:
    # The business's id is part of every path, so a key cannot point into
    # another business's files.
    return check_key(f"agents/{agent_id}/{media_id}.{extension}")


def check_key(key: str) -> str:
    """Every key has exactly one shape: agents/<business id>/<file id>.<ext>.
    Anything else ("../", a leading "/", another folder) is refused before
    any storage is touched."""
    if not isinstance(key, str) or not _KEY_RE.match(key):
        raise ValueError("Bad storage key.")
    return key


class Storage(Protocol):
    name: str

    async def put(self, key: str, data: bytes, mime_type: str) -> None: ...
    async def get(self, key: str) -> bytes: ...
    async def delete(self, key: str) -> None: ...


class LocalStorage:
    name = "local"

    def __init__(self, root: str | os.PathLike) -> None:
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        path = (self.root / check_key(key)).resolve()
        if self.root not in path.parents:
            raise ValueError("Bad storage key.")
        return path

    async def put(self, key: str, data: bytes, mime_type: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".part")
        await asyncio.to_thread(tmp.write_bytes, data)
        await asyncio.to_thread(os.replace, tmp, path)

    async def get(self, key: str) -> bytes:
        return await asyncio.to_thread(self._path(key).read_bytes)

    async def delete(self, key: str) -> None:
        path = self._path(key)
        if path.exists():
            await asyncio.to_thread(path.unlink)


class S3Storage:
    """
    An S3 bucket. Credentials come from the server's IAM role (or the usual
    AWS environment variables), never from code or the database. boto3 is
    imported only when this is used, so development needs nothing extra.

    Objects are written with no ACL, so they stay private (the bucket also
    blocks public access, see Product_SD/16_sales_s3_setup.md), and encrypted
    at rest. The app reads a file back itself and gives it only to a
    signed-in owner, or uploads it to WhatsApp. No public or pre-signed
    link is ever made.
    """

    name = "s3"

    def __init__(self, bucket: str, prefix: str = "", region: str | None = None, client=None) -> None:
        if not bucket:
            raise ValueError("SALES_S3_BUCKET is not set.")
        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self._client = client
        self._region = region

    def _c(self):
        if self._client is None:
            import boto3  # noqa: PLC0415 — only needed in production
            from botocore.config import Config  # noqa: PLC0415

            self._client = boto3.client(
                "s3", region_name=self._region or None,
                config=Config(retries={"mode": "standard", "max_attempts": 3},
                              connect_timeout=5, read_timeout=30),
            )
        return self._client

    def _key(self, key: str) -> str:
        return self.prefix + check_key(key)

    async def put(self, key: str, data: bytes, mime_type: str) -> None:
        await asyncio.to_thread(
            self._c().put_object, Bucket=self.bucket, Key=self._key(key), Body=data,
            ContentType=mime_type, ServerSideEncryption="AES256",
        )

    async def get(self, key: str) -> bytes:
        full = self._key(key)
        try:
            obj = await asyncio.to_thread(self._c().get_object, Bucket=self.bucket, Key=full)
        except Exception as exc:  # noqa: BLE001 — botocore's ClientError, without importing it here
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404", "NotFound"):
                raise FileNotFoundError(full) from None
            raise
        return await asyncio.to_thread(obj["Body"].read)

    async def delete(self, key: str) -> None:
        # Deleting a key that is already gone is not an error in S3.
        await asyncio.to_thread(self._c().delete_object, Bucket=self.bucket, Key=self._key(key))


_storage: Storage | None = None


def get_storage() -> Storage:
    global _storage
    if _storage is None:
        s = get_settings()
        if s.SALES_STORAGE_BACKEND == "s3":
            _storage = S3Storage(s.SALES_S3_BUCKET, s.SALES_S3_PREFIX, s.SALES_S3_REGION or None)
        else:
            _storage = LocalStorage(s.SALES_MEDIA_DIR)
    return _storage


def set_storage(storage: Storage | None) -> None:
    """For tests: put a different storage in place (None resets)."""
    global _storage
    _storage = storage


def uploads_allowed() -> tuple[bool, str]:
    s = get_settings()
    if s.is_production and s.SALES_STORAGE_BACKEND != "s3":
        return False, ("Uploads are switched off: production must store files in S3 "
                       "(SALES_STORAGE_BACKEND=s3), or they would be lost on the next deploy.")
    return True, ""
