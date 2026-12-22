"""GitHub App install flow, installations API and webhook receiver (SPEC §6, PLAN Phase 4)."""

import json
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.db import IntegrityError, transaction
from django.http import HttpResponseRedirect
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.accounts.request import current_user
from apps.organizations.models import Organization, OrganizationMember
from apps.organizations.scoping import OrgScopedReadOnlyViewSet, int_param
from apps.organizations.services import ADMIN_ROLES

from . import services, webhooks
from .client import GitHubError
from .models import GitHubInstallation, WebhookDelivery
from .serializers import AvailableRepositorySerializer, GitHubInstallationSerializer


def _error(exc: services.InstallError) -> Response:
    return Response({"detail": str(exc)}, status=exc.status)


def _redirect_to_frontend(request: Request) -> bool:
    """Browsers coming back from GitHub go to the UI; `?format=json` keeps the API response."""
    return bool(settings.FRONTEND_URL) and request.query_params.get("format") != "json"


def _frontend_redirect(params: dict[str, str]) -> HttpResponseRedirect:
    # Only fixed values go in the query (see InstallError.code), never message text.
    base = settings.FRONTEND_URL.rstrip("/")
    return HttpResponseRedirect(f"{base}/settings?{urlencode(params)}")


def _target_org(user: User, org_id: int | None) -> Organization | None:
    memberships = OrganizationMember.objects.filter(user=user).select_related("organization")
    if org_id is not None:
        member = memberships.filter(organization_id=org_id).first()
        return member.organization if member else None
    member = memberships.filter(role__in=ADMIN_ROLES).first() or memberships.first()
    return member.organization if member else None


class InstallView(APIView):
    throttle_scope = "github"

    @extend_schema(
        parameters=[OpenApiParameter("organization", int, required=False)],
        responses={302: None},
    )
    def get(self, request: Request) -> Response | HttpResponseRedirect:
        """Redirect to GitHub to install the App for one of your organizations."""
        user = current_user(request)
        org = _target_org(user, int_param(request, "organization"))
        if org is None:
            return Response({"detail": "Organization not found."}, status=403)
        try:
            return HttpResponseRedirect(services.install_url(user, org, request.session))
        except services.InstallError as exc:
            return _error(exc)


class CallbackView(APIView):
    throttle_scope = "github"

    @extend_schema(
        parameters=[
            OpenApiParameter("installation_id", int, required=False),
            OpenApiParameter("setup_action", str, required=False),
            OpenApiParameter("code", str, required=False),
            OpenApiParameter("state", str),
        ],
        responses={201: GitHubInstallationSerializer, 202: None},
    )
    def get(self, request: Request) -> Response | HttpResponseRedirect:
        """GitHub redirects here after the install; links the installation to the org."""
        user = current_user(request)
        try:
            installation = services.complete_install(
                user,
                state=request.query_params.get("state", ""),
                session=request.session,
                installation_id=int_param(request, "installation_id"),
                code=request.query_params.get("code", ""),
                setup_action=request.query_params.get("setup_action", ""),
            )
        except services.InstallError as exc:
            if _redirect_to_frontend(request):
                return _frontend_redirect({"github_error": exc.code})
            return _error(exc)
        if installation is None:
            if _redirect_to_frontend(request):
                return _frontend_redirect({"github": "requested"})
            return Response(
                {"detail": "Install requested; waiting for a GitHub organization owner."},
                status=status.HTTP_202_ACCEPTED,
            )
        if _redirect_to_frontend(request):
            return _frontend_redirect({"github": "installed"})
        return Response(
            GitHubInstallationSerializer(installation).data, status=status.HTTP_201_CREATED
        )


class InstallationViewSet(OrgScopedReadOnlyViewSet[GitHubInstallation]):
    base_queryset = GitHubInstallation.objects.all()
    org_path = "organization"
    serializer_class = GitHubInstallationSerializer

    def get_throttles(self) -> list[BaseThrottle]:
        if self.action in ("repositories",):
            self.throttle_scope = "github"
        return super().get_throttles()

    @extend_schema(responses=AvailableRepositorySerializer(many=True))
    @action(detail=True, methods=["get"], pagination_class=None)
    def repositories(self, request: Request, pk: str | None = None) -> Response:
        """Repositories this installation can access, and whether each is connected."""
        installation = self.get_object()
        try:
            data = services.available_repositories(installation)
        except services.InstallError as exc:
            return _error(exc)
        except GitHubError as exc:
            raise NotFound(f"GitHub could not list repositories: {exc}") from exc
        return Response(AvailableRepositorySerializer(data, many=True).data)  # type: ignore[arg-type]


class GitHubWebhookView(APIView):
    """GitHub sends events here. Authenticated by the HMAC signature, not a session."""

    authentication_classes = ()  # no session, so no CSRF; the signature is the auth
    permission_classes = (AllowAny,)
    throttle_scope = "webhook"

    @extend_schema(request=None, responses={200: None, 202: None})
    def post(self, request: Request) -> Response:
        secret = str(settings.GITHUB_WEBHOOK_SECRET)
        if not secret:
            return Response({"detail": "Webhook secret is not configured."}, status=503)
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > settings.WEBHOOK_MAX_BYTES:
            return Response({"detail": "Payload too large."}, status=413)
        try:
            body = request.body
        except RequestDataTooBig:
            return Response({"detail": "Payload too large."}, status=413)
        if len(body) > settings.WEBHOOK_MAX_BYTES:
            return Response({"detail": "Payload too large."}, status=413)
        if not webhooks.signature_valid(
            secret, body, request.META.get("HTTP_X_HUB_SIGNATURE_256", "")
        ):
            return Response({"detail": "Invalid signature."}, status=401)

        delivery_id = request.META.get("HTTP_X_GITHUB_DELIVERY", "")
        event = request.META.get("HTTP_X_GITHUB_EVENT", "")[:50]
        if not delivery_id or len(delivery_id) > 64 or not event:
            return Response({"detail": "Missing delivery ID or event."}, status=400)
        try:
            payload = json.loads(body)
        except ValueError:
            return Response({"detail": "Invalid JSON."}, status=400)
        if not isinstance(payload, dict):
            return Response({"detail": "Invalid JSON."}, status=400)

        with transaction.atomic():
            # Only a repeated delivery ID is a duplicate. Any other error while handling rolls
            # the whole delivery back and returns 500, so GitHub redelivers it (audit_1 L5).
            try:
                with transaction.atomic():
                    delivery = WebhookDelivery.objects.create(
                        delivery_id=delivery_id,
                        event=event,
                        action=str(payload.get("action", ""))[:50],
                    )
            except IntegrityError:
                return Response({"detail": "duplicate delivery"}, status=200)
            outcome, queued = webhooks.handle(event, payload)
            delivery.outcome = outcome[:200]
            delivery.save(update_fields=["outcome"])
        return Response(
            {"detail": outcome}, status=status.HTTP_202_ACCEPTED if queued else status.HTTP_200_OK
        )
