from apps.organizations.scoping import OrgScopedReadOnlyViewSet

from .models import PullRequest
from .serializers import PullRequestSerializer


class PullRequestViewSet(OrgScopedReadOnlyViewSet[PullRequest]):
    base_queryset = PullRequest.objects.select_related("investigation__repository")
    org_path = "investigation__repository__organization"
    serializer_class = PullRequestSerializer
