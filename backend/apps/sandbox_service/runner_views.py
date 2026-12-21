"""The internal sandbox job API: /api/internal/sandbox/ (Phase 6.3, SPEC §3.6).

Only a sandbox runner key gets in (no session, no CSRF), the views are left out of the public
OpenAPI schema, and they answer 404 unless SANDBOX_DISPATCH is "runner".
"""

import json
from collections.abc import Mapping
from typing import IO, Any

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, ParseError, PermissionDenied
from rest_framework.parsers import BaseParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from . import leases
from .models import SandboxRunnerKey
from .result_schema import MAX_RESULT_BYTES, InvalidResult, parse_result
from .runner_auth import IsRunner, RunnerKeyAuthentication, require_runner_dispatch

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
        require_runner_dispatch()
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
        claim = leases.claim_next(self.runner_key(request))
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
