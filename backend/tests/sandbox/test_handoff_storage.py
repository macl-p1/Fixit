"""Phase 6.3 S3: the workspace-archive storage backends.

Local (dev): files in SHARED_WORKSPACE_DIR, described by streaming SHA-256 and size.
S3 (prod): a versioned bucket. Uploads ask S3 for a SHA-256 checksum and SSE-KMS; metadata
comes from that checksum and the object's version; download URLs are presigned for 10 minutes
and pinned to that version, so a later overwrite of the key can't change the bytes behind a
URL. Tested with botocore's Stubber: no network, no AWS account.
"""

import base64
import hashlib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from botocore.config import Config
from botocore.stub import ANY, Stubber
from django.test import override_settings

from apps.sandbox_service.handoff import (
    ArchiveInfo,
    ArchiveUnavailable,
    LocalStorage,
    S3Storage,
    get_storage,
)

DATA = b"tar bytes for the test" * 10
SHA = hashlib.sha256(DATA).hexdigest()
SHA_B64 = base64.b64encode(hashlib.sha256(DATA).digest()).decode()


@pytest.fixture
def shared(tmp_path: Path) -> Any:
    with override_settings(SHARED_WORKSPACE_DIR=str(tmp_path / "shared")):
        (tmp_path / "shared" / "inv-1-run-1").mkdir(parents=True)
        yield tmp_path / "shared"


class TestLocal:
    def test_describe(self, shared: Path) -> None:
        (shared / "inv-1-run-1" / "a.tar").write_bytes(DATA)
        info = LocalStorage().describe("inv-1-run-1/a.tar")
        assert info == ArchiveInfo(sha256=SHA, size=len(DATA))

    def test_missing_is_unavailable(self, shared: Path) -> None:
        with pytest.raises(ArchiveUnavailable):
            LocalStorage().describe("inv-1-run-1/nope.tar")

    @pytest.mark.parametrize("name", ["../etc/passwd", "/etc/passwd", ""])
    def test_unsafe_names_are_unavailable(self, shared: Path, name: str) -> None:
        with pytest.raises(ArchiveUnavailable):
            LocalStorage().describe(name)

    def test_too_large_is_unavailable(self, shared: Path) -> None:
        (shared / "inv-1-run-1" / "a.tar").write_bytes(DATA)
        with (
            override_settings(SANDBOX_ARCHIVE_MAX_BYTES=len(DATA) - 1),
            pytest.raises(ArchiveUnavailable, match="larger"),
        ):
            LocalStorage().describe("inv-1-run-1/a.tar")

    def test_put_and_delete(self, shared: Path) -> None:
        path = shared / "inv-1-run-1" / "a.tar"
        path.write_bytes(DATA)
        storage = LocalStorage()
        storage.put("inv-1-run-1/a.tar", path)  # already in place: nothing to do
        assert path.exists()
        storage.delete("inv-1-run-1/a.tar")
        assert not path.exists()
        storage.delete("inv-1-run-1/a.tar")  # twice is fine
        storage.delete("../escape")  # never touches anything outside

    def test_default_storage_is_local(self) -> None:
        assert isinstance(get_storage(), LocalStorage)


def s3_storage() -> tuple[S3Storage, Stubber]:
    client = boto3.client(
        "s3",
        region_name="eu-west-1",
        aws_access_key_id="AKIATESTTESTTESTTEST",
        aws_secret_access_key="test-secret",
        config=Config(signature_version="s3v4"),
    )
    stubber = Stubber(client)
    return S3Storage(
        bucket="buildfix-handoff", prefix="handoff/", kms_key_id="kms-1", client=client
    ), stubber


class TestS3:
    def test_put_asks_for_a_checksum_and_kms(self, tmp_path: Path) -> None:
        storage, stub = s3_storage()
        path = tmp_path / "a.tar"
        path.write_bytes(DATA)
        stub.add_response(
            "put_object",
            {"VersionId": "v1"},
            {
                "Bucket": "buildfix-handoff",
                "Key": "handoff/inv-1-run-1/a.tar",
                "Body": ANY,
                "ChecksumAlgorithm": "SHA256",
                "ChecksumSHA256": SHA_B64,
                "ServerSideEncryption": "aws:kms",
                "SSEKMSKeyId": "kms-1",
                "ContentType": "application/x-tar",
            },
        )
        with stub:
            storage.put("inv-1-run-1/a.tar", path)
        stub.assert_no_pending_responses()

    def test_describe_uses_the_s3_checksum_and_version(self) -> None:
        storage, stub = s3_storage()
        stub.add_response(
            "head_object",
            {"ContentLength": len(DATA), "ChecksumSHA256": SHA_B64, "VersionId": "v7"},
            {
                "Bucket": "buildfix-handoff",
                "Key": "handoff/inv-1-run-1/a.tar",
                "ChecksumMode": "ENABLED",
            },
        )
        with stub:
            info = storage.describe("inv-1-run-1/a.tar")
        assert info == ArchiveInfo(sha256=SHA, size=len(DATA), version="v7")

    @pytest.mark.parametrize(
        "head",
        [
            {"ContentLength": 10, "VersionId": "v1"},  # no checksum
            {"ContentLength": 10, "ChecksumSHA256": SHA_B64},  # unversioned bucket
            {"ContentLength": 10, "ChecksumSHA256": SHA_B64, "VersionId": "null"},
            {"ContentLength": 10, "ChecksumSHA256": "bm90LWEtc2hhMjU2", "VersionId": "v1"},
            {"ChecksumSHA256": SHA_B64, "VersionId": "v1"},  # no size
        ],
    )
    def test_describe_fails_closed(self, head: dict[str, Any]) -> None:
        storage, stub = s3_storage()
        stub.add_response("head_object", head)
        with stub, pytest.raises(ArchiveUnavailable):
            storage.describe("inv-1-run-1/a.tar")

    def test_missing_object_is_unavailable(self) -> None:
        storage, stub = s3_storage()
        stub.add_client_error("head_object", service_error_code="404", http_status_code=404)
        with stub, pytest.raises(ArchiveUnavailable):
            storage.describe("inv-1-run-1/a.tar")

    def test_too_large_is_unavailable(self) -> None:
        storage, stub = s3_storage()
        stub.add_response(
            "head_object", {"ContentLength": 10**12, "ChecksumSHA256": SHA_B64, "VersionId": "v1"}
        )
        with stub, pytest.raises(ArchiveUnavailable, match="larger"):
            storage.describe("inv-1-run-1/a.tar")

    @pytest.mark.parametrize("name", ["../x.tar", "/x.tar", ""])
    def test_unsafe_names_never_reach_s3(self, name: str) -> None:
        storage, stub = s3_storage()
        with stub, pytest.raises(ArchiveUnavailable):
            storage.describe(name)

    def test_download_url_is_presigned_pinned_and_short_lived(self) -> None:
        storage, _ = s3_storage()
        url = storage.download_url(
            "inv-1-run-1/a.tar", ArchiveInfo(SHA, len(DATA), "v7"), run=None, base_url=""
        )
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        assert parts.scheme == "https"
        assert parts.netloc.startswith("buildfix-handoff.s3")
        assert parts.path == "/handoff/inv-1-run-1/a.tar"
        assert query["versionId"] == ["v7"]
        assert query["X-Amz-Expires"] == ["600"]
        assert "X-Amz-Signature" in query

    def test_download_url_needs_a_version(self) -> None:
        storage, _ = s3_storage()
        with pytest.raises(ArchiveUnavailable):
            storage.download_url(
                "inv-1-run-1/a.tar", ArchiveInfo(SHA, len(DATA), ""), run=None, base_url=""
            )

    def test_delete_removes_every_version(self) -> None:
        storage, stub = s3_storage()
        key = "handoff/inv-1-run-1/a.tar"
        stub.add_response(
            "list_object_versions",
            {
                "Versions": [
                    {"Key": key, "VersionId": "v1"},
                    {"Key": key + ".x", "VersionId": "v9"},
                ],
                "DeleteMarkers": [{"Key": key, "VersionId": "d1"}],
            },
            {"Bucket": "buildfix-handoff", "Prefix": key},
        )
        stub.add_response(
            "delete_objects",
            {},
            {
                "Bucket": "buildfix-handoff",
                "Delete": {
                    "Objects": [{"Key": key, "VersionId": "v1"}, {"Key": key, "VersionId": "d1"}],
                    "Quiet": True,
                },
            },
        )
        with stub:
            storage.delete("inv-1-run-1/a.tar")
        stub.assert_no_pending_responses()

    def test_s3_needs_runner_dispatch(self) -> None:
        with override_settings(
            SANDBOX_ARCHIVE_STORAGE="s3", SANDBOX_DISPATCH="celery", SANDBOX_ARCHIVE_BUCKET="b"
        ):
            from django.core.exceptions import ImproperlyConfigured

            with pytest.raises(ImproperlyConfigured):
                get_storage()
