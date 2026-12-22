"""Bring-your-own OpenAI keys API (Settings). Write-only: no response ever carries a key.

GET    /api/llm-keys/             my individual key + my organizations' keys
POST   /api/llm-keys/             save or replace (checked with OpenAI first)
DELETE /api/llm-keys/<id>/        remove
POST   /api/llm-keys/<id>/check/  check the stored key again

Individual keys: only their owner. Organization keys: visible to members, changed by owners and
admins. Keys of organizations you're not in don't exist for you (404). Saving and checking are
throttled (``llm_key``), so this can't be used to test stolen keys at volume.
"""

from typing import Any

from django.conf import settings
from django.db.models import Q, QuerySet
from drf_spectacular.utils import extend_schema, extend_schema_field, inline_serializer
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle, ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.organizations.models import Organization, OrganizationMember
from apps.organizations.services import ADMIN_ROLES, organization_ids_for

from . import services
from .models import KeyScope, LLMKey, Provider


class OrganizationRefSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField()
    name = serializers.CharField()


class LLMKeySerializer(serializers.ModelSerializer[LLMKey]):
    organization = serializers.SerializerMethodField()
    display = serializers.CharField(read_only=True)
    created_by = serializers.SerializerMethodField()
    can_manage = serializers.SerializerMethodField()

    class Meta:
        model = LLMKey
        fields = (
            "id",
            "scope",
            "organization",
            "provider",
            "model",
            "strong_model",
            "display",
            "created_by",
            "created_at",
            "updated_at",
            "last_checked_at",
            "last_error",
            "can_manage",
        )
        read_only_fields = fields

    @extend_schema_field(OrganizationRefSerializer(allow_null=True))
    def get_organization(self, row: LLMKey) -> dict[str, Any] | None:
        if row.organization is None:
            return None
        return {"id": row.organization.pk, "name": row.organization.name}

    def get_created_by(self, row: LLMKey) -> str:
        return row.created_by.email if row.created_by else ""

    def get_can_manage(self, row: LLMKey) -> bool:
        manageable: set[int] = self.context.get("admin_org_ids", set())
        if row.scope == KeyScope.PERSONAL:
            return bool(row.user_id == self.context["user_id"])
        return row.organization_id in manageable


class SaveKeySerializer(serializers.Serializer[Any]):
    scope = serializers.ChoiceField(choices=KeyScope.choices)
    organization = serializers.IntegerField(required=False, allow_null=True)
    api_key = serializers.CharField(
        write_only=True, max_length=400, trim_whitespace=True, style={"input_type": "password"}
    )
    provider = serializers.ChoiceField(choices=Provider.choices, default=Provider.OPENAI)
    model = serializers.CharField(
        max_length=200,
        required=False,
        allow_blank=True,
        help_text="OpenRouter only: the model ID, e.g. z-ai/glm-5.3:free (default).",
    )
    strong_model = serializers.CharField(
        max_length=200,
        required=False,
        allow_blank=True,
        help_text="Optional stronger model for root cause and patch.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        org = attrs.get("organization")
        if attrs["scope"] == KeyScope.ORGANIZATION and org is None:
            raise serializers.ValidationError({"organization": "Choose an organization."})
        if attrs["scope"] == KeyScope.PERSONAL and org is not None:
            raise serializers.ValidationError(
                {"organization": "An individual key doesn't belong to an organization."}
            )
        return attrs


KeyListSerializer = inline_serializer(
    "LLMKeyList",
    {
        "keys": LLMKeySerializer(many=True),
        "platform_key_available": serializers.BooleanField(),
    },
)


def _admin_org_ids(user: User) -> set[int]:
    return set(
        OrganizationMember.objects.filter(user=user, role__in=ADMIN_ROLES).values_list(
            "organization_id", flat=True
        )
    )


def _visible(user: User) -> QuerySet[LLMKey]:
    return LLMKey.objects.filter(
        Q(scope=KeyScope.PERSONAL, user=user)
        | Q(scope=KeyScope.ORGANIZATION, organization_id__in=organization_ids_for(user))
    ).select_related("organization", "created_by")


def _context(user: User) -> dict[str, Any]:
    return {"user_id": user.pk, "admin_org_ids": _admin_org_ids(user)}


class _KeyView(APIView):
    permission_classes = (IsAuthenticated,)

    def get_throttles(self) -> list[BaseThrottle]:
        if self.request.method == "POST":
            self.throttle_scope = "llm_key"
            return [ScopedRateThrottle()]
        return super().get_throttles()

    def user(self, request: Request) -> User:
        user = request.user
        assert isinstance(user, User)  # noqa: S101 - IsAuthenticated
        return user

    def managed_row(self, request: Request, pk: int) -> LLMKey | Response:
        user = self.user(request)
        row = _visible(user).filter(pk=pk).first()
        if row is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if not LLMKeySerializer(row, context=_context(user)).data["can_manage"]:
            return Response(
                {"detail": "Only the organization's owners and admins can change its key."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return row


class LLMKeyListView(_KeyView):
    @extend_schema(responses=KeyListSerializer)
    def get(self, request: Request) -> Response:
        user = self.user(request)
        rows = _visible(user).order_by("scope", "organization__name")
        return Response(
            {
                "keys": LLMKeySerializer(rows, many=True, context=_context(user)).data,
                "platform_key_available": bool(settings.OPENAI_API_KEY),
            }
        )

    @extend_schema(request=SaveKeySerializer, responses={201: LLMKeySerializer})
    def post(self, request: Request) -> Response:
        user = self.user(request)
        body = SaveKeySerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        organization = None
        if data["scope"] == KeyScope.ORGANIZATION:
            organization = Organization.objects.filter(
                pk=data["organization"], pk__in=organization_ids_for(user)
            ).first()
            if organization is None:
                return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
            if organization.pk not in _admin_org_ids(user):
                return Response(
                    {"detail": "Only the organization's owners and admins can set its key."},
                    status=status.HTTP_403_FORBIDDEN,
                )
        try:
            row = services.save_key(
                actor=user,
                scope=data["scope"],
                organization=organization,
                api_key=data["api_key"],
                provider=data["provider"],
                model=data.get("model", ""),
                strong_model=data.get("strong_model", ""),
            )
        except services.InvalidKey as exc:
            return Response({"detail": str(exc), "code": "invalid_key"}, status=400)
        except services.KeyCheckFailed as exc:
            return Response({"detail": str(exc), "code": "key_rejected"}, status=400)
        except services.KeyUnverified as exc:
            return Response({"detail": str(exc), "code": "key_unverified"}, status=503)
        row = _visible(user).get(pk=row.pk)
        return Response(
            LLMKeySerializer(row, context=_context(user)).data, status=status.HTTP_201_CREATED
        )


class LLMKeyDetailView(_KeyView):
    @extend_schema(responses={204: None})
    def delete(self, request: Request, pk: int) -> Response:
        row = self.managed_row(request, pk)
        if isinstance(row, Response):
            return row
        row.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class LLMKeyCheckView(_KeyView):
    @extend_schema(request=None, responses=LLMKeySerializer)
    def post(self, request: Request, pk: int) -> Response:
        row = self.managed_row(request, pk)
        if isinstance(row, Response):
            return row
        services.recheck(row)
        return Response(LLMKeySerializer(row, context=_context(self.user(request))).data)
