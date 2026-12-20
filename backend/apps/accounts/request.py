from rest_framework.exceptions import NotAuthenticated
from rest_framework.request import Request

from .models import User


def current_user(request: Request) -> User:
    """The signed-in user, typed. Views behind IsAuthenticated always have one."""
    if not isinstance(request.user, User):
        raise NotAuthenticated()
    return request.user
