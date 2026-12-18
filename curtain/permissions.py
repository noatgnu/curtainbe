from rest_framework.permissions import BasePermission, SAFE_METHODS
from rest_framework_api_key.permissions import BaseHasAPIKey
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import AccessToken

from curtain.authentication import check_api_key_method_permission
from curtain.models import CurtainAccessToken, UserAPIKey
from curtainbe import settings


def _user_can_post_curtain(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_staff:
        return True
    extra = getattr(user, "extraproperties", None)
    if extra is not None:
        return bool(not extra.curtain_link_limit_exceed and extra.curtain_post)
    return bool(settings.CURTAIN_DEFAULT_USER_CAN_POST)


def _has_valid_curtain_token(request, view, obj) -> bool:
    token = (
        view.kwargs.get("token")
        or request.query_params.get("token")
        or request.META.get("HTTP_X_CURTAIN_TOKEN")
        or ""
    )
    if not token:
        return False
    t = CurtainAccessToken.objects.filter(token=token, curtain=obj).first()
    if not t:
        return False
    try:
        access_token = AccessToken(token)
        access_token.check_exp()
        return True
    except TokenError:
        return False


class IsOwnerOrReadOnly(BasePermission):
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        if request.method in SAFE_METHODS:
            return True
        return bool(request.user and request.user.is_authenticated and request.user in obj.owners.all())


class IsFileOwnerOrPublic(BasePermission):
    def has_object_permission(self, request, view, obj):
        if obj.project.enable:
            return True
        return bool(request.user and request.user.is_authenticated and request.user in obj.project.owners.all())


class IsNonUserPostAllow(BasePermission):
    def has_permission(self, request, view):
        if settings.CURTAIN_ALLOW_NON_USER_POST:
            if request.method == "POST" or request.method == "PUT":
                return True
        return False

    def has_object_permission(self, request, view, obj):
        return False


class IsCurtainOwnerOrPublic(BasePermission):
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return _user_can_post_curtain(request.user)

    def has_object_permission(self, request, view, obj):
        if request.user and request.user.is_authenticated and request.user.is_staff:
            return True
        if obj.enable and request.method in SAFE_METHODS:
            return True
        if _user_can_post_curtain(request.user):
            return bool(request.user in obj.owners.all())
        return False


class CurtainViewSetPermission(BasePermission):
    """
    Unified permission class for CurtainViewSet that enforces both view-level
    and object-level authorization without using DRF `|` composition on
    permissions that omit `has_object_permission`.
    """
    def has_permission(self, request, view):
        action = getattr(view, "action", None)
        if action in ("list", "retrieve") or request.method in SAFE_METHODS:
            return True

        if action == "create" or request.method == "POST":
            if request.user and request.user.is_authenticated:
                return _user_can_post_curtain(request.user)
            return bool(settings.CURTAIN_ALLOW_NON_USER_POST)

        if not (request.user and request.user.is_authenticated):
            return False

        if request.user.is_staff:
            return True

        if action == "destroy" or request.method == "DELETE":
            return bool(settings.CURTAIN_ALLOW_NON_STAFF_DELETE)

        return True

    def has_object_permission(self, request, view, obj):
        if request.user and request.user.is_authenticated and request.user.is_staff:
            return True

        if request.method in SAFE_METHODS:
            if obj.enable:
                return True
            if request.user and request.user.is_authenticated:
                return bool(request.user in obj.owners.all())
            return False

        if not (request.user and request.user.is_authenticated):
            return False

        if request.method == "DELETE":
            if not settings.CURTAIN_ALLOW_NON_STAFF_DELETE:
                return False
            return bool(request.user in obj.owners.all())

        return bool(request.user in obj.owners.all())


class CanAccessCurtainWithToken(BasePermission):
    """
    Allows read access to public Curtains, staff users, Curtain owners,
    or callers presenting a valid CurtainAccessToken for the target Curtain.
    """
    def has_permission(self, request, view):
        return request.method in SAFE_METHODS

    def has_object_permission(self, request, view, obj):
        if request.user and request.user.is_authenticated and request.user.is_staff:
            return True
        if obj.enable:
            return True
        if request.user and request.user.is_authenticated and request.user in obj.owners.all():
            return True
        return _has_valid_curtain_token(request, view, obj)


class IsAdminOrOwnerOrHasCurtainToken(BasePermission):
    """
    Allows access to staff users, Curtain owners, or callers with a valid
    CurtainAccessToken for the target Curtain (even when Curtain is private).
    """
    def has_permission(self, request, view):
        return True

    def has_object_permission(self, request, view, obj):
        if request.user and request.user.is_authenticated:
            if request.user.is_staff or request.user in obj.owners.all():
                return True
        return _has_valid_curtain_token(request, view, obj)


class HasCurtainToken(BasePermission):
    def has_object_permission(self, request, view, obj):
        return _has_valid_curtain_token(request, view, obj)


class IsCurtainOwner(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        if bool(request.user and request.user.is_authenticated):
            return bool(request.user in obj.owners.all())
        return False


class IsAdminUserOrCurtainOwner(BasePermission):
    """
    Allows access only to staff users or owners of the Curtain object.

    Unlike `permissions.IsAdminUser | IsCurtainOwner`, this checks staff status
    at the object level too. `IsAdminUser` never overrides `has_object_permission`,
    so it inherits `BasePermission`'s default of `True` - ORing it with another
    permission makes the object-level check always pass, regardless of ownership.
    """
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        if request.user.is_staff:
            return True
        return bool(request.user in obj.owners.all())


class IsDataFilterListOwner(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        if bool(request.user and request.user.is_authenticated):
            return bool(request.user == obj.user)
        return False


class DataFilterListPermission(BasePermission):
    """
    Safe methods are allowed for default filters (and own filters for
    authenticated users). Mutating/deleting requires authentication and
    ownership of a non-default filter, or staff status.
    """
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        if request.user and request.user.is_authenticated and request.user.is_staff:
            return True
        if request.method in SAFE_METHODS:
            if obj.default:
                return True
            return bool(request.user and request.user.is_authenticated and request.user == obj.user)
        if not (request.user and request.user.is_authenticated):
            return False
        if obj.default:
            return False
        return bool(request.user == obj.user)


class IsAdminOrReadOnly(BasePermission):
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return bool(request.user and request.user.is_authenticated and request.user.is_staff)

    def has_object_permission(self, request, view, obj):
        if request.method in SAFE_METHODS:
            return True
        return bool(request.user and request.user.is_authenticated and request.user.is_staff)


class CanChunkedUploadCurtain(BasePermission):
    """
    Controls access to CurtainChunkedUploadView without using DRF `|` on
    IsAdminUser.
    """
    def has_permission(self, request, view):
        if request.user and request.user.is_authenticated:
            if request.user.is_staff:
                return True
            return _user_can_post_curtain(request.user)
        if settings.CURTAIN_ALLOW_NON_USER_POST and request.method in ("POST", "PUT"):
            return True
        return False

    def has_object_permission(self, request, view, obj):
        if request.user and request.user.is_authenticated:
            if request.user.is_staff:
                return True
            return bool(obj.user_id == request.user.id)
        return bool(settings.CURTAIN_ALLOW_NON_USER_POST and obj.user_id is None and request.method in ("POST", "PUT"))


class IsCollectionOwner(BasePermission):
    """
    Permission to check if the user is the owner of the collection.
    """
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        if bool(request.user and request.user.is_authenticated):
            return bool(request.user.is_staff or request.user == obj.owner)
        return False


class HasUserAPIKey(BaseHasAPIKey):
    model = UserAPIKey

    def get_key(self, request):
        key = request.META.get("HTTP_X_API_KEY")
        if key:
            return key
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        parts = auth_header.split()
        if len(parts) == 2 and parts[0].lower() in ("api-key", "bearer"):
            return parts[1]
        return super().get_key(request)

    def has_permission(self, request, view):
        assert self.model is not None
        key = self.get_key(request)
        if key is None:
            return False
        try:
            api_key = self.model.objects.get_from_key(key)
        except (self.model.DoesNotExist, ValueError):
            return False
        if not api_key.user or not api_key.user.is_active:
            return False
        return check_api_key_method_permission(api_key, request.method)

    def has_object_permission(self, request, view, obj):
        assert self.model is not None
        key = self.get_key(request)
        if key is None:
            return False
        try:
            api_key = self.model.objects.get_from_key(key)
        except (self.model.DoesNotExist, ValueError):
            return False
        user = api_key.user
        if not user or not user.is_active:
            return False
        if not check_api_key_method_permission(api_key, request.method):
            return False
        if user.is_staff:
            return True
        if hasattr(obj, "user"):
            return bool(user == obj.user)
        if hasattr(obj, "owners"):
            return bool(user in obj.owners.all())
        return False
