from django.contrib.auth.models import User
from rest_framework import authentication
from rest_framework import exceptions
from rest_framework.permissions import SAFE_METHODS

from curtain.models import UserAPIKey


def check_api_key_method_permission(api_key: UserAPIKey, method: str) -> bool:
    """
    Verify that a UserAPIKey grants permission for the given HTTP method.
    """
    method = method.upper()
    if method in SAFE_METHODS:
        return bool(api_key.can_read)
    if method == "POST":
        return bool(api_key.can_create)
    if method in ("PUT", "PATCH"):
        return bool(api_key.can_update)
    if method == "DELETE":
        return bool(api_key.can_delete)
    return False


class APIKeyAuthentication(authentication.BaseAuthentication):
    def authenticate(self, request):
        key = request.META.get('HTTP_X_API_KEY')
        if not key:
            return None
        try:
            api_key = UserAPIKey.objects.get_from_key(key)
        except (UserAPIKey.DoesNotExist, User.DoesNotExist, ValueError):
            raise exceptions.AuthenticationFailed("Invalid or revoked API key.")

        user = api_key.user
        if not user or not user.is_active:
            raise exceptions.AuthenticationFailed("User account is inactive or unavailable.")

        if not check_api_key_method_permission(api_key, request.method):
            raise exceptions.PermissionDenied("API key does not have permission for this HTTP method.")

        return (user, api_key)
