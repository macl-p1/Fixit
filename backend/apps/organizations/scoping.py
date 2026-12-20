"""Base classes that make org scoping the default for every API view (invariant 7)."""

from typing import Any, ClassVar, TypeVar

from django.db import models
from rest_framework import generics, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request

from .services import scope_to_user

M = TypeVar("M", bound=models.Model)


def int_param(request: Request, name: str) -> int | None:
    raw = request.query_params.get(name)
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValidationError({name: "Must be an integer."}) from exc


class OrgScopedMixin(generics.GenericAPIView[M]):
    """Subclasses set ``base_queryset`` and ``org_path``; get_queryset() is always scoped.

    Optional ``?organization=<id>`` narrows to one of the user's orgs.
    """

    base_queryset: ClassVar[models.QuerySet[Any]]
    org_path: ClassVar[str]

    def get_queryset(self) -> models.QuerySet[M]:
        qs: models.QuerySet[M] = scope_to_user(
            self.base_queryset.all(), self.request.user, org_path=self.org_path
        )
        org_id = int_param(self.request, "organization")
        if org_id is not None:
            field = f"{self.org_path}_id" if self.org_path else "pk"
            qs = qs.filter(**{field: org_id})
        return qs


class OrgScopedReadOnlyViewSet(OrgScopedMixin[M], viewsets.ReadOnlyModelViewSet[M]):
    pass


class OrgScopedListView(OrgScopedMixin[M], generics.ListAPIView[M]):
    pass
