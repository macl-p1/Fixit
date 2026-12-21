"""The internal sandbox job API: /api/internal/sandbox/ (Phase 6.3, SPEC §3.6).

Only a sandbox runner key gets in (no session, no CSRF), the views are left out of the public
OpenAPI schema, and they answer 404 unless SANDBOX_DISPATCH is "runner". S1 has claim and
heartbeat; the result call (strict validation, save, resume the agent) is S2.
"""

from typing import Any

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from . import leases
from .models import SandboxRunnerKey
from .runner_auth import IsRunner, RunnerKeyAuthentication, require_runner_dispatch

MAX_BODY = 4096  # claim and heartbeat bodies are tiny


class BodyTooLarge(APIException):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    default_detail = "Request body too large."


class HeartbeatSerializer(serializers.Serializer[Any]):
    run_id = serializers.IntegerField(min_value=1)
    lease = serializers.CharField(min_length=1, max_length=128)


class RunnerView(APIView):
    authentication_classes = (RunnerKeyAuthentication,)
    permission_classes = (IsRunner,)
    throttle_scope = "sandbox_runner"
    http_method_names = ["post"]  # noqa: RUF012 - Django declares it as a plain list

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        require_runner_dispatch()
        length = request.META.get("CONTENT_LENGTH") or "0"
        if not length.isdigit() or int(length) > MAX_BODY:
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
