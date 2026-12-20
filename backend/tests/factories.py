"""factory_boy factories for every model. Use these instead of hand-built objects."""

from typing import Any

import factory
from factory.django import DjangoModelFactory

from apps.accounts.models import User
from apps.github_integration.models import GitHubInstallation
from apps.investigations.models import AgentExecution, Investigation, ProposedFix
from apps.organizations.models import Organization, OrganizationMember, Role
from apps.pull_requests.models import PullRequest
from apps.repositories.models import Repository

PASSWORD = "correct-horse-battery-1"


class UserFactory(DjangoModelFactory[User]):
    class Meta:
        model = User
        skip_postgeneration_save = True

    email = factory.Sequence(lambda n: f"user{n}@example.com")

    @factory.post_generation
    def password(obj: User, create: bool, extracted: str | None, **kwargs: Any) -> None:
        obj.set_password(extracted or PASSWORD)
        if create:
            obj.save(update_fields=["password"])


class OrganizationFactory(DjangoModelFactory[Organization]):
    class Meta:
        model = Organization
        skip_postgeneration_save = True

    name = factory.Sequence(lambda n: f"Org {n}")
    owner = factory.SubFactory(UserFactory)

    @factory.post_generation
    def owner_membership(obj: Organization, create: bool, extracted: Any, **kwargs: Any) -> None:
        if create:
            OrganizationMember.objects.get_or_create(
                organization=obj, user=obj.owner, defaults={"role": Role.OWNER}
            )


class OrganizationMemberFactory(DjangoModelFactory[OrganizationMember]):
    class Meta:
        model = OrganizationMember

    organization = factory.SubFactory(OrganizationFactory)
    user = factory.SubFactory(UserFactory)
    role = Role.DEVELOPER


class GitHubInstallationFactory(DjangoModelFactory[GitHubInstallation]):
    class Meta:
        model = GitHubInstallation

    organization = factory.SubFactory(OrganizationFactory)
    installation_id = factory.Sequence(lambda n: 5000 + n)
    account_login = factory.Sequence(lambda n: f"acct{n}")
    account_type = "User"


class RepositoryFactory(DjangoModelFactory[Repository]):
    class Meta:
        model = Repository

    installation = factory.SubFactory(GitHubInstallationFactory)
    organization = factory.SelfAttribute("installation.organization")
    github_repository_id = factory.Sequence(lambda n: 9000 + n)
    name = factory.Sequence(lambda n: f"repo{n}")
    full_name = factory.LazyAttribute(lambda o: f"{o.installation.account_login}/{o.name}")
    default_branch = "main"


class InvestigationFactory(DjangoModelFactory[Investigation]):
    class Meta:
        model = Investigation

    repository = factory.SubFactory(RepositoryFactory)
    workflow_run_id = factory.Sequence(lambda n: 70000 + n)
    workflow_name = "CI"
    branch = "main"
    commit_sha = factory.Sequence(lambda n: f"{n:040x}")


class ProposedFixFactory(DjangoModelFactory[ProposedFix]):
    class Meta:
        model = ProposedFix

    investigation = factory.SubFactory(InvestigationFactory)
    attempt_number = 1
    patch = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    explanation = "Fix the constant."
    files_changed = factory.LazyFunction(lambda: ["app.py"])


class PullRequestFactory(DjangoModelFactory[PullRequest]):
    class Meta:
        model = PullRequest

    investigation = factory.SubFactory(InvestigationFactory)
    proposed_fix = factory.SubFactory(
        ProposedFixFactory, investigation=factory.SelfAttribute("..investigation")
    )
    number = factory.Sequence(lambda n: n + 1)
    url = factory.LazyAttribute(
        lambda o: f"https://github.com/{o.investigation.repository.full_name}/pull/{o.number}"
    )
    branch_name = factory.LazyAttribute(
        lambda o: f"buildfix/{o.investigation.pk}-{o.investigation.commit_sha[:7]}"
    )
    base_branch = "main"


class AgentExecutionFactory(DjangoModelFactory[AgentExecution]):
    class Meta:
        model = AgentExecution

    investigation = factory.SubFactory(InvestigationFactory)
    node_name = "analyze_logs"
    input_summary = "log excerpt (12 KB)"
    output_summary = "error_type=ImportError"
    duration_ms = 1200
