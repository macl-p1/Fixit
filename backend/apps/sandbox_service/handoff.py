"""Where workspace archives live between the agent and a sandbox runner (Phase 6.3 S3).

The app is the only writer. A runner gets a short-lived download URL for the one archive of
the run it has claimed, plus that archive's SHA-256 and size, and never any storage
credentials. Views don't talk to boto3: they use ``get_storage()``.

- ``LocalStorage`` (dev, and the Celery sandbox worker): files in SHARED_WORKSPACE_DIR. Its
  URLs point at the app's /api/internal/sandbox/archive/ with a signed token bound to the run,
  the archive name, its digest and size, and the key holding the lease; the view serves the
  file only while that lease is live and only if the bytes still hash to the claim.
- ``S3Storage`` (production): a versioned bucket. Uploads carry an S3-verified SHA-256
  checksum and SSE-KMS. ``describe`` reads that checksum and the object version; URLs are
  presigned GETs pinned to that version, so overwriting the key later can't change the bytes
  behind a URL. ``delete`` removes every version.
"""

import base64
import binascii
import contextlib
import hashlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import urlencode

from django.conf import settings
from django.core import signing
from django.core.exceptions import ImproperlyConfigured
from django.urls import reverse

SIGNING_SALT = "buildfix.sandbox.archive.v1"


class ArchiveUnavailable(Exception):
    """The archive is missing, unreadable, too large, or its metadata can't be trusted."""


@dataclass(frozen=True)
class ArchiveInfo:
    sha256: str
    size: int
    version: str = ""  # S3 object version the URL is pinned to


class HandoffStorage(Protocol):
    def put(self, name: str, path: Path) -> None: ...
    def describe(self, name: str) -> ArchiveInfo: ...
    def download_url(self, name: str, info: ArchiveInfo, *, run: Any, base_url: str) -> str: ...
    def delete(self, name: str) -> None: ...


def safe_name(name: str) -> PurePosixPath:
    pure = PurePosixPath(name)
    if not name or pure.is_absolute() or ".." in pure.parts:
        raise ArchiveUnavailable("unsafe archive name")
    return pure


def _check_size(size: int) -> None:
    if size > settings.SANDBOX_ARCHIVE_MAX_BYTES:
        raise ArchiveUnavailable(f"archive is larger than SANDBOX_ARCHIVE_MAX_BYTES ({size} bytes)")


class LocalStorage:
    def path(self, name: str) -> Path:
        return Path(settings.SHARED_WORKSPACE_DIR) / safe_name(name)

    def put(self, name: str, path: Path) -> None:
        if path.resolve() != self.path(name).resolve():  # write_archive writes it in place
            raise ArchiveUnavailable("local archives are written in place")

    def describe(self, name: str) -> ArchiveInfo:
        path = self.path(name)
        try:
            with path.open("rb") as fh:
                size = path.stat().st_size
                _check_size(size)
                digest = hashlib.file_digest(fh, "sha256").hexdigest()
        except OSError as exc:
            raise ArchiveUnavailable(f"archive unreadable: {type(exc).__name__}") from None
        return ArchiveInfo(sha256=digest, size=size)

    def download_url(self, name: str, info: ArchiveInfo, *, run: Any, base_url: str) -> str:
        token = signing.dumps(
            {
                "r": run.pk,
                "n": name,
                "s": info.sha256,
                "z": info.size,
                "k": run.leased_by.key_id,
            },
            salt=SIGNING_SALT,
        )
        return f"{base_url.rstrip('/')}{reverse('sandbox-archive')}?{urlencode({'t': token})}"

    def delete(self, name: str) -> None:
        with contextlib.suppress(ArchiveUnavailable):  # an unsafe name was never written
            self.path(name).unlink(missing_ok=True)


class S3Storage:
    def __init__(
        self,
        *,
        bucket: str,
        prefix: str = "",
        kms_key_id: str = "",
        region: str = "",
        client: Any = None,
    ) -> None:
        self.bucket = bucket
        self.prefix = prefix
        self.kms_key_id = kms_key_id
        if client is None:
            import boto3
            from botocore.config import Config

            # SigV4 is required for SSE-KMS objects and gives X-Amz-Expires on URLs.
            client = boto3.client(
                "s3", region_name=region or None, config=Config(signature_version="s3v4")
            )
        self.client = client

    def key(self, name: str) -> str:
        return f"{self.prefix}{safe_name(name)}"

    def put(self, name: str, path: Path) -> None:
        data = path.read_bytes()
        params: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": self.key(name),
            "Body": data,
            "ChecksumAlgorithm": "SHA256",
            "ChecksumSHA256": base64.b64encode(hashlib.sha256(data).digest()).decode(),
            "ContentType": "application/x-tar",
        }
        if self.kms_key_id:
            params |= {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self.kms_key_id}
        self.client.put_object(**params)

    def describe(self, name: str) -> ArchiveInfo:
        key = self.key(name)
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            head = self.client.head_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
        except (ClientError, BotoCoreError) as exc:
            raise ArchiveUnavailable(f"archive unavailable: {type(exc).__name__}") from None
        size, checksum, version = (
            head.get("ContentLength"),
            head.get("ChecksumSHA256"),
            head.get("VersionId"),
        )
        if not isinstance(size, int):
            raise ArchiveUnavailable("archive has no size")
        _check_size(size)
        if not version or version == "null":
            raise ArchiveUnavailable("archive bucket must be versioned")
        try:
            raw = base64.b64decode(checksum or "", validate=True)
        except (binascii.Error, ValueError):
            raw = b""
        if len(raw) != 32:
            raise ArchiveUnavailable("archive has no SHA-256 checksum")
        return ArchiveInfo(sha256=raw.hex(), size=size, version=version)

    def download_url(self, name: str, info: ArchiveInfo, *, run: Any, base_url: str) -> str:
        if not info.version:
            raise ArchiveUnavailable("an archive URL must be pinned to an object version")
        url: str = self.client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": self.key(name), "VersionId": info.version},
            ExpiresIn=settings.SANDBOX_ARCHIVE_URL_SECONDS,
            HttpMethod="GET",
        )
        return url

    def delete(self, name: str) -> None:
        try:
            key = self.key(name)
        except ArchiveUnavailable:
            return
        listing = self.client.list_object_versions(Bucket=self.bucket, Prefix=key)
        objects = [
            {"Key": v["Key"], "VersionId": v["VersionId"]}
            for v in [*listing.get("Versions", []), *listing.get("DeleteMarkers", [])]
            if v.get("Key") == key  # the prefix may match longer keys
        ]
        if objects:
            self.client.delete_objects(
                Bucket=self.bucket, Delete={"Objects": objects, "Quiet": True}
            )


def get_storage() -> HandoffStorage:
    if settings.SANDBOX_ARCHIVE_STORAGE == "s3":
        if settings.SANDBOX_DISPATCH != "runner" or not settings.SANDBOX_ARCHIVE_BUCKET:
            raise ImproperlyConfigured(
                "SANDBOX_ARCHIVE_STORAGE=s3 needs SANDBOX_DISPATCH=runner and a bucket"
            )
        return S3Storage(
            bucket=settings.SANDBOX_ARCHIVE_BUCKET,
            prefix=settings.SANDBOX_ARCHIVE_PREFIX,
            kms_key_id=settings.SANDBOX_ARCHIVE_KMS_KEY_ID,
            region=settings.SANDBOX_ARCHIVE_REGION,
        )
    return LocalStorage()
