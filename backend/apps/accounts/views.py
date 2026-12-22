from django.contrib.auth import login, logout
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotAuthenticated, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.client_ip import client_ip

from . import lockout
from .invitations import RegistrationRefused, registration_mode
from .models import User
from .serializers import LoginSerializer, RegisterSerializer, UserSerializer
from .services import register_user


def _current_user(request: Request) -> User:
    if not isinstance(request.user, User):
        raise NotAuthenticated()
    return request.user


def _user_payload(user: User) -> dict[str, object]:
    user = User.objects.prefetch_related("memberships__organization").get(pk=user.pk)
    return dict(UserSerializer(user).data)


@method_decorator(ensure_csrf_cookie, name="dispatch")
class CsrfView(APIView):
    """Sets the csrftoken cookie. The frontend calls this once before any POST."""

    authentication_classes = ()
    permission_classes = (AllowAny,)

    @extend_schema(responses={200: dict})
    def get(self, request: Request) -> Response:
        return Response({"detail": "CSRF cookie set"})


# DRF only enforces CSRF for authenticated sessions; anonymous login/register need it too
# (login CSRF). csrf_protect makes these views check the token regardless.
@method_decorator(csrf_protect, name="dispatch")
class RegisterView(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_scope = "auth"

    @extend_schema(request=RegisterSerializer, responses={201: UserSerializer})
    def post(self, request: Request) -> Response:
        if registration_mode() == "closed":
            return Response({"detail": "Registration is closed."}, status=403)
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            user = register_user(**serializer.validated_data)
        except RegistrationRefused as exc:
            return Response({"detail": str(exc)}, status=exc.status)
        login(request._request, user, backend="django.contrib.auth.backends.ModelBackend")
        return Response(_user_payload(user), status=status.HTTP_201_CREATED)


@method_decorator(csrf_protect, name="dispatch")
class LoginView(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_scope = "auth"

    @extend_schema(request=LoginSerializer, responses={200: UserSerializer, 429: dict})
    def post(self, request: Request) -> Response:
        raw_email = request.data.get("email") if hasattr(request.data, "get") else None
        email = str(raw_email or "")[:254]
        ip = client_ip(request._request)
        if email and lockout.locked_out(email, ip):
            # Same answer whether or not the account exists.
            return Response(
                {"detail": "Too many failed attempts for this email. Try again later."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        serializer = LoginSerializer(data=request.data, context={"request": request._request})
        if not serializer.is_valid():
            if email:
                lockout.record_failure(email, ip)
            raise ValidationError(serializer.errors)
        user: User = serializer.validated_data["user"]
        lockout.clear(email, ip)
        login(request._request, user)
        return Response(_user_payload(user))


class LogoutView(APIView):
    permission_classes = (IsAuthenticated,)

    @extend_schema(request=None, responses={204: None})
    def post(self, request: Request) -> Response:
        logout(request._request)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MeView(APIView):
    permission_classes = (IsAuthenticated,)

    @extend_schema(responses={200: UserSerializer})
    def get(self, request: Request) -> Response:
        return Response(_user_payload(_current_user(request)))

    @extend_schema(request=UserSerializer, responses={200: UserSerializer})
    def patch(self, request: Request) -> Response:
        user = _current_user(request)
        serializer = UserSerializer(user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(_user_payload(user))
