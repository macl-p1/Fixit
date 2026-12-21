"""The internal sandbox job API: /api/internal/sandbox/ (Phase 6.3, SPEC §3.6).

Only a sandbox runner key gets in (no session, no CSRF), the views are left out of the public
OpenAPI schema. With no runner keys (`manage.py runner_key`) nothing can use them.
"""

import hashlib
import json
import tempfile
from collections.abc import Mapping
from typing import IO, Any

from django.conf import settings
from django.core import signing
from django.http import FileResponse, Http404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, ParseError, PermissionDenied
from rest_framework.parsers import BaseParser
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from . import leases
from .handoff import SIGNING_SALT, ArchiveUnavailable, LocalStorage, get_storage
from .models import RunStatus, SandboxRun, SandboxRunnerKey
from .result_schema import MAX_RESULT_BYTES, InvalidResult, parse_result
from .runner_auth import IsRunner, RunnerKeyAuthentication

MAX_BODY = 4096  # claim and heartbeat bodies are tiny


class BodyTooLarge(APIException):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    default_detail = "Request body too large."


class CappedJSONParser(BaseParser):
    """JSON from the request stream, never more than the view's cap. (DRF's JSONParser goes
    through request.body, which applies Django's 2.5 MB DATA_UPLOAD_MAX_MEMORY_SIZE; results
    may be larger, and only these views get a larger cap.)"""

    media_type = "application/json"

    def parse(
        self,
        stream: IO[Any] | None,
        media_type: str | None = None,
        parser_context: Mapping[str, Any] | None = None,
    ) -> Any:
        if stream is None:
            return {}
        view = (parser_context or {}).get("view")
        limit = getattr(view, "max_body", MAX_BODY)
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise BodyTooLarge
        try:
            return json.loads(raw) if raw else {}
        except (ValueError, UnicodeDecodeError) as exc:
            raise ParseError("Malformed JSON.") from exc


class HeartbeatSerializer(serializers.Serializer[Any]):
    run_id = serializers.IntegerField(min_value=1)
    lease = serializers.CharField(min_length=1, max_length=128)


class ResultEnvelopeSerializer(HeartbeatSerializer):
    result = serializers.JSONField()  # checked by result_schema.parse_result


class RunnerView(APIView):
    authentication_classes = (RunnerKeyAuthentication,)
    parser_classes = (CappedJSONParser,)
    permission_classes = (IsRunner,)
    throttle_scope = "sandbox_runner"
    http_method_names = ["post"]  # noqa: RUF012 - Django declares it as a plain list
    max_body = MAX_BODY

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        length = request.META.get("CONTENT_LENGTH") or "0"
        if not length.isdigit() or int(length) > self.max_body:
            raise BodyTooLarge
        super().initial(request, *args, **kwargs)

    def runner_key(self, request: Request) -> SandboxRunnerKey:
        if not isinstance(request.auth, SandboxRunnerKey):  # IsRunner already checked this
            raise PermissionDenied
        return request.auth


@extend_schema(exclude=True)
class ClaimView(RunnerView):
    def post(self, request: Request) -> Response:
        base_url = settings.SANDBOX_ARCHIVE_BASE_URL or request.build_absolute_uri("/")
        claim = leases.claim_next(self.runner_key(request), base_url=base_url)
        if claim is None:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(claim)


@extend_schema(exclude=True)
class HeartbeatView(RunnerView):
    def post(self, request: Request) -> Response:
        body = HeartbeatSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            data = body.validated_data
            expires = leases.heartbeat(self.runner_key(request), data["run_id"], data["lease"])
        except leases.LeaseExpired:
            return Response({"detail": "Lease expired."}, status=status.HTTP_410_GONE)
        except leases.LeaseConflict:
            return Response({"detail": "Not your lease."}, status=status.HTTP_409_CONFLICT)
        return Response({"lease_expires_at": expires})


@extend_schema(exclude=True)
class ReleaseView(RunnerView):
    """M2: a stopping runner hands its run back to the queue (without spending a claim). Only
    the key holding the lease, with that lease; 409 otherwise, 410 once it has expired."""

    def post(self, request: Request) -> Response:
        body = HeartbeatSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        try:
            leases.release(self.runner_key(request), data["run_id"], data["lease"])
        except leases.LeaseExpired:
            return Response({"detail": "Lease expired."}, status=status.HTTP_410_GONE)
        except leases.LeaseConflict:
            return Response({"detail": "Not your lease."}, status=status.HTTP_409_CONFLICT)
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(exclude=True)
class ResultView(RunnerView):
    max_body = MAX_RESULT_BYTES

    def post(self, request: Request) -> Response:
        if not isinstance(request.data, dict) or not isinstance(request.data.get("run_id"), int):
            return Response({"detail": "Malformed request."}, status=status.HTTP_400_BAD_REQUEST)
        body = ResultEnvelopeSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        try:
            result = parse_result(data["result"])
        except InvalidResult as exc:
            return Response({"detail": str(exc)[:300]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            run = leases.accept_result(
                self.runner_key(request), data["run_id"], data["lease"], result
            )
        except leases.LeaseExpired:
            return Response({"detail": "Lease expired."}, status=status.HTTP_410_GONE)
        except leases.LeaseConflict:
            return Response({"detail": "Not your lease."}, status=status.HTTP_409_CONFLICT)
        return Response({"status": run.status})


_FORBIDDEN = {"detail": "Archive link invalid or expired."}


@extend_schema(exclude=True)
class ArchiveView(APIView):
    """GET a claimed run's archive in dev (LocalStorage; production must use S3, enforced in
    prod.py). The signed token in ``?t=`` is the credential. Request lines that carry it are
    logged with ``t=<redacted>`` (apps.core.log_filters, on the dev server's logger); any other
    access log in front of this view would need the same treatment.
    It is refused unless the signature is valid and under SANDBOX_ARCHIVE_URL_SECONDS old,
    and the run is still running under that very lease-holding key, with the same archive,
    digest and size. The file is hashed into a private copy and only that copy is served,
    so the bytes sent are the bytes checked; any change after the claim gets 409."""

    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_scope = "sandbox_runner"
    http_method_names = ["get"]  # noqa: RUF012 - Django declares it as a plain list

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if not isinstance(get_storage(), LocalStorage):
            raise Http404  # S3 URLs point at S3, never here
        super().initial(request, *args, **kwargs)

    def get(self, request: Request) -> Any:
        token = request.query_params.get("t", "")
        try:
            claim = signing.loads(
                token[:2048], salt=SIGNING_SALT, max_age=settings.SANDBOX_ARCHIVE_URL_SECONDS
            )
        except signing.BadSignature:  # includes SignatureExpired
            return Response(_FORBIDDEN, status=status.HTTP_403_FORBIDDEN)
        if not isinstance(claim, dict) or not all(
            isinstance(claim.get(k), t)
            for k, t in (("r", int), ("n", str), ("s", str), ("z", int), ("k", str))
        ):
            return Response(_FORBIDDEN, status=status.HTTP_403_FORBIDDEN)
        run = (
            SandboxRun.objects.filter(
                pk=claim["r"],
                status=RunStatus.RUNNING,
                archive=claim["n"],
                archive_sha256=claim["s"],
                archive_size=claim["z"],
                leased_by__key_id=claim["k"],
                leased_by__revoked_at__isnull=True,
                lease_expires_at__gt=timezone.now(),
            )
            .exclude(lease_hash="")
            .first()
        )
        if run is None or run.archive_size is None:
            return Response(_FORBIDDEN, status=status.HTTP_403_FORBIDDEN)
        size = run.archive_size
        changed = Response(
            {"detail": "Archive changed since the claim."}, status=status.HTTP_409_CONFLICT
        )
        spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)  # noqa: SIM115
        try:
            digest = hashlib.sha256()
            copied = 0
            with LocalStorage().path(run.archive).open("rb") as src:
                while chunk := src.read(64 * 1024):
                    copied += len(chunk)
                    if copied > size:
                        spool.close()
                        return changed
                    digest.update(chunk)
                    spool.write(chunk)
        except (OSError, ArchiveUnavailable):
            spool.close()
            return changed
        if copied != size or digest.hexdigest() != run.archive_sha256:
            spool.close()
            return changed
        spool.seek(0)
        response = FileResponse(spool, content_type="application/x-tar")
        response["Content-Length"] = str(copied)
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response
