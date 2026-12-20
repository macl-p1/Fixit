import pytest

from apps.accounts.models import User


@pytest.mark.django_db
def test_create_user_uses_email_and_hashes_password() -> None:
    user = User.objects.create_user(email="Dev@Example.COM", password="s3cret-pass!")
    assert user.email == "dev@example.com"
    assert user.password != "s3cret-pass!"
    assert user.check_password("s3cret-pass!")
    assert not user.is_staff


@pytest.mark.django_db
def test_create_user_requires_email() -> None:
    with pytest.raises(ValueError):
        User.objects.create_user(email="", password="x")
