from apps.organizations.scoping import OrgScopedReadOnlyViewSet

from .models import Repository
from .serializers import RepositorySerializer


class RepositoryViewSet(OrgScopedReadOnlyViewSet[Repository]):
    base_queryset = Repository.objects.filter(is_active=True)
    org_path = "organization"
    serializer_class = RepositorySerializer
