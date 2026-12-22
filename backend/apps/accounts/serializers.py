from typing import Any

from django.contrib.auth import authenticate, password_validation
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from apps.organizations.models import OrganizationMember

from .invitations import registration_mode
from .models import User


class MembershipSerializer(serializers.ModelSerializer[OrganizationMember]):
    id = serializers.IntegerField(source="organization.id")
    name = serializers.CharField(source="organization.name")

    class Meta:
        model = OrganizationMember
        fields = ("id", "name", "role")


class UserSerializer(serializers.ModelSerializer[User]):
    organizations = MembershipSerializer(source="memberships", many=True, read_only=True)

    class Meta:
        model = User
        fields = ("id", "email", "first_name", "last_name", "created_at", "organizations")
        read_only_fields = ("id", "email", "created_at", "organizations")


class RegisterSerializer(serializers.Serializer[User]):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, trim_whitespace=False)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    invite = serializers.CharField(
        max_length=200,
        required=False,
        allow_blank=True,
        write_only=True,
        help_text="Invitation token (required while registration is invite-only).",
    )

    def validate_email(self, value: str) -> str:
        email = value.strip().lower()
        # Open registration (development only; prod refuses it) says so to help. In invite and
        # closed modes the service answers exactly like a bad invitation (audit_1 L2).
        if registration_mode() == "open" and User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError("An account with this email already exists.")
        return email

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        try:
            password_validation.validate_password(attrs["password"], User(email=attrs["email"]))
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": list(exc.messages)}) from exc
        return attrs


class LoginSerializer(serializers.Serializer[User]):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        user = authenticate(
            self.context.get("request"),
            username=attrs["email"].strip().lower(),
            password=attrs["password"],
        )
        if user is None or not user.is_active:
            # Same message for unknown email and wrong password: no account enumeration.
            raise serializers.ValidationError("Invalid email or password.")
        attrs["user"] = user
        return attrs
