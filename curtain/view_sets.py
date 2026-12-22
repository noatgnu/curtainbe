import base64
import json
import logging
import os
import re
import uuid
from datetime import timedelta

import requests
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization, hashes
from cryptography.hazmat.primitives.asymmetric import padding
from datacite import schema45, DataCiteRESTClient
from django.conf import settings as django_settings
from django.contrib.admin.templatetags.admin_list import pagination
from django.core.files.base import File as djangoFile
from django.contrib.auth.models import User, AnonymousUser
from django.core.signing import TimestampSigner
from django.db.models import Q, Count, OuterRef, Subquery, Prefetch, F, DateTimeField, ExpressionWrapper
from django.db.models.functions import Coalesce
from django.http import FileResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page, never_cache
# from django_sendfile import sendfile
from filters.mixins import FiltersMixin
from rest_flex_fields import is_expanded
from rest_flex_fields.views import FlexFieldsMixin
from rest_framework import viewsets, filters, permissions
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError, PermissionDenied
from curtain.throttling import BurstRateThrottle, SustainedRateThrottle, UploadThrottle, CreateThrottle, AuthThrottle
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.parsers import MultiPartParser, JSONParser
from rest_framework.response import Response
import pandas as pd
from rest_framework_api_key.permissions import HasAPIKey
from rest_framework_simplejwt.tokens import AccessToken
from uniprotparser.betaparser import UniprotParser
import numpy as np
from rest_framework import status
from django.db import transaction
import io

from curtain.models import Curtain, CurtainAccessToken, KinaseLibraryModel, DataFilterList, UserPublicKey, UserAPIKey, \
    DataAESEncryptionFactors, LastAccess, DataCite, Announcement, PermanentLinkRequest, CurtainCollection
from curtain.permissions import IsOwnerOrReadOnly, IsFileOwnerOrPublic, IsCurtainOwnerOrPublic, HasCurtainToken, \
    IsCurtainOwner, IsNonUserPostAllow, IsDataFilterListOwner, HasUserAPIKey, IsCollectionOwner, \
    IsAdminUserOrCurtainOwner, CurtainViewSetPermission, CanAccessCurtainWithToken, \
    IsAdminOrOwnerOrHasCurtainToken, DataFilterListPermission, IsAdminOrReadOnly
from curtain.pydantic_models import DataCiteForm
from curtain.datacite_form import clean_datacite_form_data
from curtain.serializers import UserSerializer, CurtainSerializer, KinaseLibrarySerializer, DataFilterListSerializer, \
    UserPublicKeySerializer, UserAPIKeySerializer, DataCiteSerializer, AnnouncementSerializer, PermanentLinkRequestSerializer, \
    CurtainCollectionSerializer
from curtain.storage import DataCiteLocalStorage
from curtain.encryption import apply_encryption_request
from curtain.utils import is_user_staff, delete_file_related_objects, calculate_boxplot_parameters, \
    check_nan_return_none, get_uniprot_data, encrypt_data
from curtain.validations import curtain_query_schema, kinase_library_query_schema, data_filter_list_query_schema
from curtainbe import settings
import kinase_library as kl


class UserViewSet(FlexFieldsMixin, FiltersMixin, viewsets.ModelViewSet):
    """
    A viewset for viewing and editing user instances.
    Non-staff users may only view their own user record; write/delete and
    cross-user access require staff privileges.
    """
    queryset = User.objects.all()
    serializer_class = UserSerializer
    permission_classes = (permissions.IsAuthenticated,)

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            return [permissions.IsAuthenticated()]
        return [permissions.IsAdminUser()]

    def get_queryset(self):
        qs = User.objects.all()
        if not self.request.user.is_staff:
            qs = qs.filter(pk=self.request.user.pk)
        if is_expanded(self.request, 'project'):
            qs = qs.prefetch_related('project')
        if is_expanded(self.request, 'curtain'):
            qs = qs.prefetch_related('curtain')

        return qs


class DataFilterListViewSet(FiltersMixin, viewsets.ModelViewSet):
    """
    A viewset for viewing and editing data filter lists.
    Users can create, delete, and list their own filters.
    Default filters are also available.
    """
    queryset = DataFilterList.objects.all()
    serializer_class = DataFilterListSerializer
    filter_backends = [filters.OrderingFilter]
    permission_classes = [DataFilterListPermission]
    parser_classes = [MultiPartParser, JSONParser]
    ordering_fields = ("id", "name", "category")
    ordering = ("name", "category", "id")
    filter_mappings = {
        "id": "id",
        "name_exact": "name__exact",
        "category_exact": "category__exact",
    }
    filter_validation_schema = data_filter_list_query_schema

    def get_queryset(self):
        name = self.request.query_params.get("name", None)
        data = self.request.query_params.get("data", None)
        category = self.request.query_params.get("category", None)
        query = Q()
        if name:
            query.add(Q(name__icontains=name), Q.OR)
        if data:
            query.add(Q(data__icontains=data), Q.OR)
        if category:
            query.add(Q(category__icontains=category), Q.OR)
        result = DataFilterList.objects.filter(query)
        if self.request.user and self.request.user.is_authenticated:
            if self.request.user.is_staff:
                return result.distinct()
            query = Q(default=True) | Q(user=self.request.user)
            return result.filter(query).distinct()
        return result.filter(default=True).distinct()

    def create(self, request, *args, **kwargs):
        if "name" not in self.request.data or "data" not in self.request.data:
            return Response({"error": "Both 'name' and 'data' are required."}, status=status.HTTP_400_BAD_REQUEST)
        filter_list = DataFilterList(
            name=self.request.data["name"],
            data=self.request.data["data"],
            category="User's lists",
            user=self.request.user
        )

        filter_list.save()
        filter_data = DataFilterListSerializer(filter_list, many=False, context={"request": request})
        return Response(data=filter_data.data)

    def destroy(self, request, *args, **kwargs):
        filter_list = self.get_object()
        filter_list.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(methods=["get"], detail=False, permission_classes=[permissions.AllowAny])
    def get_all_category(self, request, *args, **kwargs):
        """
        Returns a list of all distinct data filter list categories.
        """
        categories = DataFilterList.objects.values("category").distinct()
        # results = [i["category"] for i in categories if i["category"] != ""]
        results = [i["category"] for i in categories if i["category"] != ""]
        return Response(data=results, )


class CurtainViewSet(FiltersMixin, viewsets.ModelViewSet):
    """
    A viewset for viewing and editing Curtains.
    This is the main viewset of the application and handles the creation, download, and management of Curtains.
    """
    queryset = Curtain.objects.all()
    serializer_class = CurtainSerializer
    filter_backends = [filters.OrderingFilter]
    parser_classes = [MultiPartParser, JSONParser]
    permission_classes = [CurtainViewSetPermission]
    lookup_field = 'link_id'
    ordering_fields = ("id", "created")
    ordering = ("created", "id")
    filter_mappings = {
        "id": "id",
        "username": "owners__username",
        "name": "name__icontains",
        "description": "description__icontains",
        "curtain_type": "curtain_type__in"
    }
    filter_validation_schema = curtain_query_schema

    def get_throttles(self):
        if self.action in ['create', 'update', 'partial_update']:
            return [CreateThrottle(), SustainedRateThrottle()]
        if self.action == 'upload':
            return [UploadThrottle(), SustainedRateThrottle()]
        return [BurstRateThrottle(), SustainedRateThrottle()]

    def get_permissions(self):
        if self.action in [
            'update', 'partial_update', 'generate_token', 'set_encryption_factors',
            'get_ownership', 'add_owner', 'remove_owner'
        ]:
            return [IsAdminUserOrCurtainOwner()]
        if self.action in ['download', 'get_encryption_factors']:
            return [CanAccessCurtainWithToken()]
        if self.action == 'get_owners':
            return [IsAdminOrOwnerOrHasCurtainToken()]
        if self.action in ['create_encrypted', 'get_curtain_list']:
            return [permissions.IsAuthenticated()]
        if self.action in ['api_create', 'api_create_encrypted', 'api_update']:
            return [HasUserAPIKey()]
        return [CurtainViewSetPermission()]

    def get_queryset(self):
        latest_last_access_subquery = LastAccess.objects.filter(
            curtain=OuterRef('pk')
        ).order_by('-last_access').values('last_access')[:1]

        qs = Curtain.objects.annotate(
            latest_last_access=Subquery(latest_last_access_subquery)
        ).annotate(
            expires_at=ExpressionWrapper(
                Coalesce(F('latest_last_access'), F('created')) + F('expiry_duration'),
                output_field=DateTimeField()
            )
        )

        query = Q(permanent=True) | Q(expires_at__gte=timezone.now())
        qs = qs.filter(query).prefetch_related(
            Prefetch('data_cite', queryset=DataCite.objects.select_related('curtain').order_by('-updated'), to_attr='prefetched_data_cite')
        )

        if self.action == 'list':
            user = self.request.user
            if user and user.is_authenticated:
                if not user.is_staff:
                    qs = qs.filter(Q(enable=True) | Q(owners=user)).distinct()
            else:
                qs = qs.filter(enable=True)

        return qs

    def get_object(self):
        return super().get_object()

    @action(methods=["get"], url_path="download/?token=(?P<token>[^/]*)", detail=True, permission_classes=[
        CanAccessCurtainWithToken
    ])
    @method_decorator(cache_page(0))
    def download(self, request, pk=None, link_id=None, token=None):
        """
        Downloads the file associated with a Curtain.
        If the storage backend is cloud-based (S3, GCloud), it returns a signed URL.
        If the storage is local, it returns the file content directly.
        """

        c = self.get_object()
        LastAccess.objects.create(curtain=c)
        # check if storage backend is S3 or similar
        if settings.STORAGES["default"]["BACKEND"] == "storages.backends.gcloud.GoogleCloudStorage" or settings.STORAGES["default"]["BACKEND"] == "storages.backends.s3boto3.S3Boto3Storage":
            return Response(data={"url": c.file.url}, status=status.HTTP_200_OK)
        elif settings.STORAGES["default"]["BACKEND"] == "django.core.files.storage.FileSystemStorage":
            try:
                return FileResponse(open(c.file.path, "rb"), content_type="application/json")
            except FileNotFoundError:
                return Response(status=status.HTTP_404_NOT_FOUND)

    @action(methods=["post"], detail=True, permission_classes=[IsAdminUserOrCurtainOwner])
    def generate_token(self, request, pk=None, link_id=None):
        """
        Generates a time-limited access token for a Curtain.
        """
        c = self.get_object()
        try:
            lifetime_days = float(self.request.data["lifetime"])
        except (KeyError, TypeError, ValueError):
            return Response(data={"error": "Valid 'lifetime' (in days) is required."}, status=status.HTTP_400_BAD_REQUEST)
        if lifetime_days <= 0 or lifetime_days > 365:
            return Response(data={"error": "Token lifetime must be between 1 and 365 days."}, status=status.HTTP_400_BAD_REQUEST)

        a = AccessToken()
        a.set_exp(lifetime=timedelta(days=lifetime_days))
        ca = CurtainAccessToken(token=str(a), curtain=c)
        ca.save()

        return Response(data={"link_id": c.link_id, "token": ca.token})

    def encrypt_data(self, curtain):
        """
        Validates the client's encryption request and sets curtain.encrypted.

        Delegates to apply_encryption_request so this endpoint and the
        chunked-upload endpoint enforce the same rule: encrypted is never set
        to True unless a valid AES key and IV were actually submitted with
        the request.
        """
        return apply_encryption_request(self.request.data, curtain)

    @action(methods=["get"], detail=True, permission_classes=[CanAccessCurtainWithToken])
    def get_encryption_factors(self, request, **kwargs):
        """
        Returns the encryption factors (key and IV) for an end-to-end encrypted Curtain.
        """
        c: Curtain = self.get_object()
        if c.encrypted:
            factors = c.encryption_factors.first()
            if not factors:
                return Response(status=status.HTTP_404_NOT_FOUND)
            return Response(data={"encryption_key": factors.encrypted_decryption_key, "encryption_iv": factors.encrypted_iv})
        return Response(status=status.HTTP_400_BAD_REQUEST)

    @action(methods=["post"], detail=True, permission_classes=[IsAdminUserOrCurtainOwner])
    def set_encryption_factors(self, request, **kwargs):
        """
        Sets the encryption factors (key and IV) for an end-to-end encrypted Curtain.
        """
        c: Curtain = self.get_object()
        if c.encrypted:
            if "encryption_iv" not in request.data or "encryption_key" not in request.data:
                return Response(status=status.HTTP_400_BAD_REQUEST)
            factors = DataAESEncryptionFactors(encrypted_iv=request.data["encryption_iv"], encrypted_decryption_key=request.data["encryption_key"], curtain=c)
            factors.save()
            return Response(status=status.HTTP_200_OK)
        return Response(status=status.HTTP_400_BAD_REQUEST)

    def _update_user_link_limit(self, user):
        if not user or isinstance(user, AnonymousUser) or not user.is_authenticated:
            return
        extra = getattr(user, "extraproperties", None)
        if extra is None:
            return
        if settings.CURTAIN_DEFAULT_USER_LINK_LIMIT != 0:
            total_count = user.curtain.count()
            extra.curtain_link_limit_exceed = total_count >= settings.CURTAIN_DEFAULT_USER_LINK_LIMIT
        else:
            extra.curtain_link_limit_exceed = False
        extra.save()

    def _validate_upload_size(self, uploaded_file):
        max_bytes = getattr(django_settings, "CURTAIN_MAX_UPLOAD_BYTES", 250 * 1024 * 1024)
        file_size = getattr(uploaded_file, "size", None)
        if max_bytes and file_size is not None and file_size > max_bytes:
            return Response(
                data={"error": f"Uploaded file exceeds maximum allowed size ({max_bytes} bytes)."},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        return None

    def create(self, request, **kwargs):
        if "file" not in self.request.data:
            return Response(data={"error": "'file' is required"}, status=status.HTTP_400_BAD_REQUEST)
        size_err = self._validate_upload_size(self.request.data["file"])
        if size_err is not None:
            return size_err
        c = Curtain(permanent=False)
        factors = self.encrypt_data(c)
        if "description" in self.request.data:
            c.description = self.request.data["description"]

        if "enable" in self.request.data:
            c.enable = str(self.request.data["enable"]) == "True"
        if "curtain_type" in self.request.data:
            c.curtain_type = self.request.data["curtain_type"]
        if "permanent" in self.request.data:
            if str(self.request.data["permanent"]) == "True":
                if not settings.CURTAIN_ALLOW_USER_SET_PERMANENT and not request.user.is_staff:
                    return Response(data={"error": "Only staff users can set permanent to True"}, status=status.HTTP_403_FORBIDDEN)
                c.permanent = True
            else:
                c.permanent = False

        if "expiry_duration" in self.request.data:
            try:
                expiry_months = int(self.request.data["expiry_duration"])
            except (TypeError, ValueError):
                return Response(data={"error": "expiry_duration must be an integer"}, status=status.HTTP_400_BAD_REQUEST)
            if expiry_months not in [3, 6]:
                if not request.user.is_staff:
                    return Response(data={"error": "expiry_duration must be 3 or 6 months"}, status=status.HTTP_400_BAD_REQUEST)
            c.expiry_duration = timedelta(days=expiry_months * 30)

        c.file.save(str(c.link_id) + ".json", djangoFile(self.request.data["file"]))
        c.save()
        if factors is not None:
            factors.curtain = c
            factors.save()
        if type(self.request.user) != AnonymousUser and self.request.user.is_authenticated:
            c.owners.add(self.request.user)
            self._update_user_link_limit(self.request.user)
        curtain_json = CurtainSerializer(c, many=False, context={"request": request})
        return Response(data=curtain_json.data)

    @action(methods=["post"], detail=False, permission_classes=[permissions.IsAuthenticated])
    def create_encrypted(self, request, **kwargs):
        """
        A dedicated endpoint for creating an encrypted Curtain.
        """
        if "file" not in self.request.data:
            return Response(data={"error": "'file' is required"}, status=status.HTTP_400_BAD_REQUEST)
        size_err = self._validate_upload_size(self.request.data["file"])
        if size_err is not None:
            return size_err
        c = Curtain(permanent=False)
        if "description" in self.request.data:
            c.description = self.request.data["description"]

        if "enable" in self.request.data:
            c.enable = str(self.request.data["enable"]) == "True"
        if "curtain_type" in self.request.data:
            c.curtain_type = self.request.data["curtain_type"]
        if "permanent" in self.request.data:
            if str(self.request.data["permanent"]) == "True":
                if not settings.CURTAIN_ALLOW_USER_SET_PERMANENT and not request.user.is_staff:
                    return Response(data={"error": "Only staff users can set permanent to True"}, status=status.HTTP_403_FORBIDDEN)
                c.permanent = True
            else:
                c.permanent = False

        if "expiry_duration" in self.request.data:
            try:
                expiry_months = int(self.request.data["expiry_duration"])
            except (TypeError, ValueError):
                return Response(data={"error": "expiry_duration must be an integer"}, status=status.HTTP_400_BAD_REQUEST)
            if expiry_months not in [3, 6]:
                if not request.user.is_staff:
                    return Response(data={"error": "expiry_duration must be 3 or 6 months"}, status=status.HTTP_400_BAD_REQUEST)
            c.expiry_duration = timedelta(days=expiry_months * 30)

        c.encrypted = True
        c.file.save(str(c.link_id) + ".json", djangoFile(self.request.data["file"]))
        c.save()
        if type(self.request.user) != AnonymousUser and self.request.user.is_authenticated:
            c.owners.add(self.request.user)
            self._update_user_link_limit(self.request.user)
        curtain_json = CurtainSerializer(c, many=False, context={"request": request})
        return Response(data=curtain_json.data)

    def _resolve_api_key_user(self, request, required_flag):
        key = request.META.get("HTTP_X_API_KEY")
        if not key and "HTTP_AUTHORIZATION" in request.META:
            parts = request.META["HTTP_AUTHORIZATION"].split()
            if len(parts) == 2:
                key = parts[1]
        if not key:
            return None, Response(status=status.HTTP_401_UNAUTHORIZED)
        try:
            api_key = UserAPIKey.objects.get_from_key(key)
        except (UserAPIKey.DoesNotExist, ValueError):
            return None, Response(status=status.HTTP_401_UNAUTHORIZED)
        if not api_key.user or not api_key.user.is_active:
            return None, Response(status=status.HTTP_401_UNAUTHORIZED)
        if not getattr(api_key, required_flag, False):
            return None, Response(status=status.HTTP_403_FORBIDDEN)
        return api_key.user, None

    @action(methods=["post"], detail=False, permission_classes=[HasUserAPIKey])
    def api_create(self, request, **kwargs):
        """
        Creates a new Curtain using an API key.
        """
        user, error_response = self._resolve_api_key_user(request, "can_create")
        if error_response is not None:
            return error_response
        self.request.user = user
        return self.create(request, **kwargs)

    @action(methods=["post"], detail=False, permission_classes=[HasUserAPIKey])
    def api_create_encrypted(self, request, **kwargs):
        """
        Creates a new encrypted Curtain using an API key.
        """
        user, error_response = self._resolve_api_key_user(request, "can_create")
        if error_response is not None:
            return error_response
        self.request.user = user
        return self.create_encrypted(request, **kwargs)

    @action(methods=["patch"], detail=True, permission_classes=[HasUserAPIKey])
    def api_update(self, request, **kwargs):
        """
        Updates a Curtain using an API key.
        """
        user, error_response = self._resolve_api_key_user(request, "can_update")
        if error_response is not None:
            return error_response
        self.request.user = user
        c = self.get_object()
        if not user.is_staff and user not in c.owners.all():
            return Response(status=status.HTTP_403_FORBIDDEN)
        return self.update(request, **kwargs)

    def update(self, request, *args, **kwargs):
        c = self.get_object()
        factors = self.encrypt_data(c)

        if "enable" in self.request.data:
            if self.request.data["enable"] == "True":
                c.enable = True
            else:
                c.enable = False
        if "permanent" in self.request.data:
            if self.request.data["permanent"] == "True":
                if not settings.CURTAIN_ALLOW_USER_SET_PERMANENT and not request.user.is_staff:
                    return Response(data={"error": "Only staff users can set permanent to True"}, status=status.HTTP_403_FORBIDDEN)
                c.permanent = True
            else:
                c.permanent = False
        if "expiry_duration" in self.request.data:
            expiry_months = int(self.request.data["expiry_duration"])
            if expiry_months not in [3, 6]:
                if not request.user.is_staff:
                    return Response(data={"error": "expiry_duration must be 3 or 6 months"}, status=status.HTTP_400_BAD_REQUEST)
            c.expiry_duration = timedelta(days=expiry_months * 30)
        try:
            self.encrypt_data(c)
        except ValueError as e:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        if "file" in self.request.data:
            size_err = self._validate_upload_size(self.request.data["file"])
            if size_err is not None:
                return size_err
            c.file.save(str(c.link_id) + ".json", djangoFile(self.request.data["file"]))
        if "description" in self.request.data:
            c.description = self.request.data["description"]

        c.save()
        if factors:
            factors.curtain = c
            factors.save()
        curtain_json = CurtainSerializer(c, many=False, context={"request": request})
        return Response(data=curtain_json.data)

    @action(methods=["get"], detail=True, permission_classes=[IsAdminUserOrCurtainOwner])
    def get_ownership(self, request, pk=None, link_id=None):
        """
        Checks if the current user is an owner of the Curtain.
        """
        c = self.get_object()
        if self.request.user in c.owners.all():
            return Response(data={"link_id": c.link_id, "ownership": True})
        return Response(data={"link_id": c.link_id, "ownership": False})

    @action(methods=["get"], detail=True, permission_classes=[
        IsAdminOrOwnerOrHasCurtainToken
    ])
    def get_owners(self, request, pk=None, link_id=None):
        """
        Returns a list of all owners of the Curtain.
        """
        c = self.get_object()
        owners = []
        for i in c.owners.all():
            owners.append({"id": i.id, "username": i.username})
        return Response(data={"link_id": link_id, "owners": owners})

    @action(methods=["patch"], detail=True, permission_classes=[IsAdminUserOrCurtainOwner])
    def add_owner(self, request, pk=None, link_id=None):
        """
        Adds a new owner to the Curtain.
        If the user does not exist and the username is valid, creates a placeholder
        account with an unusable password (e.g. for pre-sharing with an ORCID ID).
        """
        c = self.get_object()
        if "username" in self.request.data:
            username = str(self.request.data["username"]).strip()
            if not username or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,150}", username):
                return Response(data={"error": "Invalid username format."}, status=status.HTTP_400_BAD_REQUEST)
            user = User.objects.filter(username=username).first()
            if user:
                if user not in c.owners.all():
                    c.owners.add(user)
                    c.save()
                return Response(status=status.HTTP_204_NO_CONTENT)
            else:
                user = User(username=username)
                user.set_unusable_password()
                user.save()
                if user not in c.owners.all():
                    c.owners.add(user)
                    c.save()
                return Response(status=status.HTTP_204_NO_CONTENT)
        else:
            return Response(status=status.HTTP_400_BAD_REQUEST)

    @action(methods=["patch"], detail=True, permission_classes=[IsAdminUserOrCurtainOwner])
    def remove_owner(self, request, pk=None, link_id=None):
        """
        Removes an owner from the Curtain.
        At least one owner must remain.
        """
        c = self.get_object()
        if "username" in self.request.data:
            user = User.objects.filter(username=self.request.data["username"]).first()
            if user:
                if user in c.owners.all():
                    if c.owners.count() <= 1:
                        return Response(
                            data={"error": "Cannot remove the last owner. At least one owner must remain."},
                            status=status.HTTP_400_BAD_REQUEST
                        )
                    c.owners.remove(user)
                    c.save()
                    return Response(status=status.HTTP_204_NO_CONTENT)
                else:
                    return Response(
                        data={"error": "User is not an owner of this curtain."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            else:
                return Response(
                    data={"error": "User not found."},
                    status=status.HTTP_404_NOT_FOUND
                )
        else:
            return Response(status=status.HTTP_400_BAD_REQUEST)

    @action(methods=["get"], detail=False, permission_classes=[permissions.IsAuthenticated])
    def get_curtain_list(self, request, pk=None, link_id=None):
        """
        Returns a list of all Curtains owned by the current user.
        """
        cs = self.request.user.curtain.all()
        cs_json = CurtainSerializer(cs, many=True, context={"request": request})
        return Response(data=cs_json.data)

    def destroy(self, request, *args, **kwargs):
        if not request.user.is_staff and not settings.CURTAIN_ALLOW_NON_STAFF_DELETE:
            return Response(status=status.HTTP_403_FORBIDDEN)
        curtain = self.get_object()
        curtain.delete()
        self._update_user_link_limit(self.request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class KinaseLibraryViewSet(FiltersMixin, viewsets.ModelViewSet):
    """
    A viewset for viewing and editing kinase library data.
    """
    queryset = KinaseLibraryModel.objects.all()
    serializer_class = KinaseLibrarySerializer
    permission_classes = [IsAdminOrReadOnly]
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ("id", "entry")
    ordering = ("entry")
    filter_mappings = {
        "id": "id",
        "position": "position",
        "entry": "entry",
        "residue": "residue"
    }
    filter_validation_schema = kinase_library_query_schema


def update_section(section, data_array, model):
    section.clear()
    for ct in data_array:
        if "id" in ct:
            if ct["id"]:
                cell_type = model.objects.get(pk=ct["id"])
                section.add(cell_type)
            else:
                if "name" in ct:
                    cell_type = model.objects.filter(name__exact=ct["name"]).first()
                    if cell_type:
                        section.add(cell_type)
                # cell_type = model(**ct)
                # cell_type.save()
                # section.add(cell_type)
        else:
            if "name" in ct:
                cell_type = model.objects.filter(name__exact=ct["name"]).first()
                if cell_type:
                    section.add(cell_type)
                else:
                    cell_type = model(**ct)
                    cell_type.save()
                    section.add(cell_type)
            # cell_type = model(**ct)
            # cell_type.save()
            # section.add(cell_type)


class UserPublicKeyViewSets(viewsets.ModelViewSet):
    """
    A viewset for managing user public keys.
    Authenticated users can manage their own public keys.
    """
    queryset = UserPublicKey.objects.all()
    serializer_class = UserPublicKeySerializer
    permission_classes = [permissions.IsAuthenticated, ]
    parser_classes = [MultiPartParser, JSONParser]
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ("id", "created")
    ordering = ("created", "id")

    def get_queryset(self):
        return self.queryset.filter(user=self.request.user)

    def create(self, request, *args, **kwargs):
        user_public_key = UserPublicKey(user=self.request.user, public_key=self.request.data["public_key"])
        user_public_key.save()
        return Response(status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        user_public_key = self.get_object()
        user_public_key.public_key = self.request.data["public_key"]
        user_public_key.save()
        return Response(status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        user_public_key = self.get_object()
        user_public_key.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class UserAPIKeyViewSets(viewsets.ModelViewSet):
    """
    A viewset for managing user API keys.
    Authenticated users can manage their own API keys.
    """
    queryset = UserAPIKey.objects.all()
    serializer_class = UserAPIKeySerializer
    permission_classes = [permissions.IsAuthenticated, ]
    lookup_field = "id"
    lookup_value_regex = '[^/]+'

    def get_queryset(self):
        return self.queryset.filter(user=self.request.user)

    def get_object(self):
        queryset = self.get_queryset()
        print(self.kwargs)
        filter_id = self.kwargs[self.lookup_field]
        print(filter_id)
        data_object = queryset.get(id=filter_id)
        self.check_object_permissions(self.request, data_object)
        return data_object

    def create(self, request, *args, **kwargs):
        api_key, key = UserAPIKey.objects.create_key(name=self.request.data["name"], user=self.request.user)
        return Response(data={"key": key}, status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        api_key = self.get_object()
        if api_key.user != self.request.user:
            return Response(status=status.HTTP_401_UNAUTHORIZED)
        api_key.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

class DataCiteViewSets(viewsets.ModelViewSet):
    """
    A viewset for managing DataCite DOI registration.
    This viewset handles the entire workflow of creating and managing DOIs for Curtains.
    """
    queryset = DataCite.objects.all()
    serializer_class = DataCiteSerializer
    permission_classes = [permissions.IsAuthenticated, ]
    parser_classes = [MultiPartParser, JSONParser]
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ("id", "created")
    ordering = ("-updated", "id")
    pagination_class = LimitOffsetPagination
    throttle_classes = [CreateThrottle, SustainedRateThrottle]

    def get_queryset(self):
        status = self.request.query_params.get("status", None)
        title = self.request.query_params.get("title", None)
        manage = self.request.query_params.get("manage", "false")
        curtain_type = self.request.query_params.get("curtain_type", None)

        query = Q()
        if status:
            query &= Q(status=status)
        if title:
            query &= Q(title__icontains=title)
        if curtain_type:
            query &= Q(curtain__curtain_type=curtain_type)
        if manage == "true":
            if self.request.user.is_staff:
                return self.queryset.filter(query)
            else:
                return self.queryset.none()
        query &= Q(user=self.request.user)
        return self.queryset.filter(query)

    def create(self, request, *args, **kwargs):
        if "contact_email" not in self.request.data or "pii_statement" not in self.request.data or "token" not in self.request.data or "form" not in self.request.data or "linkID" not in self.request.data:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        signer = TimestampSigner()
        try:
            suffix = signer.unsign(self.request.data["token"], max_age=timedelta(minutes=30))
            form_data = self.request.data["form"]
            if not isinstance(form_data, dict) or form_data.get("suffix") != suffix:
                return Response(data={"error": "Token does not match DOI suffix."}, status=status.HTTP_400_BAD_REQUEST)
            try:
                schema45.validate(data=form_data)
            except ValueError as e:
                return Response(status=status.HTTP_400_BAD_REQUEST)
            link_id = self.request.data["linkID"]
            curtain = Curtain.objects.filter(link_id=link_id)
            if curtain.exists():
                curtain = curtain.first()
                if self.request.user.is_authenticated:
                    user_datacite_count_today = DataCite.objects.filter(user=self.request.user, created__date=timezone.now().date()).count()
                    if user_datacite_count_today >= settings.DATACITE_MAX_DOI_PER_DAY_PER_USER:
                        return Response(status=status.HTTP_400_BAD_REQUEST)
                    if curtain.owners.filter(id=self.request.user.id).exists() or self.request.user.is_staff:
                        client = DataCiteRESTClient(
                            username=settings.DATACITE_USERNAME,
                            password=settings.DATACITE_PASSWORD,
                            prefix=settings.DATACITE_PREFIX,
                            test_mode=settings.DATACITE_TEST_MODE
                        )
                        collection = None
                        collection_id = self.request.data.get("collection") or self.request.data.get("collection_id")
                        if collection_id:
                            collection = CurtainCollection.objects.filter(id=collection_id).first()
                            if not collection:
                                return Response(data={"error": "Collection not found."}, status=status.HTTP_404_NOT_FOUND)
                            if not self.request.user.is_staff and collection.owner != self.request.user:
                                return Response(data={"error": "You do not own this collection."}, status=status.HTTP_403_FORBIDDEN)
                            if not self.request.user.is_staff:
                                for col_curtain in collection.curtains.all():
                                    if not col_curtain.enable and not col_curtain.owners.filter(id=self.request.user.id).exists():
                                        return Response(
                                            data={"error": "Collection contains a private curtain you do not own."},
                                            status=status.HTTP_403_FORBIDDEN
                                        )

                        data_cite = DataCite(
                            user=self.request.user,
                            curtain=curtain,
                            collection=collection,
                            title=form_data["titles"][0]["title"],
                            form_data=form_data,
                            contact_email=self.request.data["contact_email"],
                            pii_statement=self.request.data["pii_statement"]
                        )
                        data_cite.save()

                        data_cite.rebuild_local_files(request=request)
                        form_data = data_cite.form_data

                        try:
                            doi = client.draft_doi(
                                doi=f"{settings.DATACITE_PREFIX}/{form_data['suffix']}",
                                metadata=form_data
                            )
                        except Exception as draft_error:
                            error_text = str(draft_error)
                            data_cite.status = "error"
                            data_cite.error_message = error_text
                            data_cite.save(update_fields=["status", "error_message"])
                            return Response(
                                data={"error": error_text},
                                status=status.HTTP_502_BAD_GATEWAY
                            )

                        data_cite.doi = doi
                        data_cite.status = "draft"
                        data_cite.save()

                        return Response(data=DataCiteSerializer(data_cite, many=False).data, status=status.HTTP_201_CREATED)
            return Response(status=status.HTTP_400_BAD_REQUEST)
        except ValueError as e:
            return Response(status=status.HTTP_400_BAD_REQUEST)

    def update(self, request, *args, **kwargs):
        data_cite: DataCite = self.get_object()
        if data_cite.lock:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        if data_cite.user != self.request.user:
            return Response(status=status.HTTP_401_UNAUTHORIZED)
        form_data = self.request.data["form"]
        try:
            schema45.validate(data=form_data)
        except ValueError as e:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        data_cite.form_data = form_data
        data_cite.title = form_data["titles"][0]["title"]
        data_cite.contact_email = self.request.data["contact_email"]
        data_cite.pii_statement = self.request.data["pii_statement"]

        client = DataCiteRESTClient(
            username=settings.DATACITE_USERNAME,
            password=settings.DATACITE_PASSWORD,
            prefix=settings.DATACITE_PREFIX,
            test_mode=settings.DATACITE_TEST_MODE
        )
        client.update_doi(doi=data_cite.doi, metadata=form_data)
        data_cite.lock = True
        data_cite.save()
        return Response(data=DataCiteSerializer(data_cite, many=False).data,status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        data_cite = self.get_object()
        if not request.user.is_staff:
            if data_cite.user != request.user or data_cite.lock or data_cite.status == "published":
                return Response(status=status.HTTP_403_FORBIDDEN)
        data_cite.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(methods=["post"], detail=True, permission_classes=[permissions.IsAuthenticated])
    def change_status(self, request, pk=None):
        """
        Changes the status of a DataCite entry (e.g., from "draft" to "published").
        This action is restricted to staff users.
        """
        data_cite = self.get_object()
        if not request.user.is_staff:
            return Response(status=status.HTTP_401_UNAUTHORIZED)
        if "status" in self.request.data:
            if self.request.data["status"] != data_cite.status:
                if self.request.data["status"] in ["published", "draft", "rejected"]:
                    data_cite.status = self.request.data["status"]
                    client = DataCiteRESTClient(
                        username=settings.DATACITE_USERNAME,
                        password=settings.DATACITE_PASSWORD,
                        prefix=settings.DATACITE_PREFIX,
                        test_mode=settings.DATACITE_TEST_MODE
                    )
                    if data_cite.status == "published":
                        if not data_cite.doi:
                            return Response(
                                data={"error": "No DOI registered. Use 'Retry draft DOI' before publishing."},
                                status=status.HTTP_400_BAD_REQUEST
                            )
                        try:
                            cleaned = clean_datacite_form_data(dict(data_cite.form_data or {}))
                            data_cite.form_data = cleaned
                            publish_payload = dict(cleaned)
                            publish_payload["event"] = "publish"
                            client.update_doi(doi=data_cite.doi, metadata=publish_payload)
                        except Exception as e:
                            return Response(
                                data={"error": str(e)},
                                status=status.HTTP_502_BAD_GATEWAY
                            )
                        if data_cite.curtain:
                            data_cite.curtain.permanent = True
                            data_cite.curtain.save(update_fields=["permanent"])
                        if data_cite.collection:
                            data_cite.collection.curtains.filter(permanent=False).update(permanent=True)
                    data_cite.save()
                    try:
                        data_cite.send_notification()
                    except Exception:
                        logging.getLogger(__name__).exception("Failed to send DataCite notification email")
                    return Response(data=DataCiteSerializer(data_cite, many=False).data,status=status.HTTP_200_OK)
        return Response(status=status.HTTP_400_BAD_REQUEST)

    @action(methods=["post"], detail=True, permission_classes=[permissions.IsAdminUser])
    def lock(self, request, pk=None):
        """
        Locks or unlocks a DataCite entry to prevent or allow editing.
        This action is restricted to staff users.
        """
        if not request.user.is_staff:
            return Response(status=status.HTTP_403_FORBIDDEN)
        data_cite = self.get_object()
        if "lock" not in request.data:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        data_cite.lock = bool(request.data["lock"])
        data_cite.save()
        return Response(data=DataCiteSerializer(data_cite, many=False).data, status=status.HTTP_200_OK)

    @action(methods=["get"], detail=False, permission_classes=[permissions.IsAuthenticated])
    def get_random_suffix(self, request, *args, **kwargs):
        """
        Retrieves a random DOI suffix from the DataCite API to ensure uniqueness.
        """
        datacite_url = f"{settings.DATACITE_API_URL}/dois/random?prefix={settings.DATACITE_PREFIX}"
        response = requests.get(datacite_url, timeout=15)
        if response.status_code == 200:
            data = response.json()
            result = [i for i in data["dois"] if i.startswith(settings.DATACITE_PREFIX)]
            if len(result) > 0:
                return Response(data={"suffix": result[0].replace(settings.DATACITE_PREFIX+"/", ""), "prefix": settings.DATACITE_PREFIX})
        return Response(status=status.HTTP_400_BAD_REQUEST)

    @action(methods=["get"], detail=False, permission_classes=[permissions.IsAuthenticated])
    def get_time_limited_permission_token(self, request, *args, **kwargs):
        """
        Generates a time-limited token that can be used to authorize certain actions.
        """
        suffix = self.request.query_params.get("suffix", None)
        if suffix is None:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        signer = TimestampSigner()
        token = signer.sign(suffix)
        return Response(data={"token": token})

    @action(methods=["get"], detail=False, permission_classes=[permissions.IsAuthenticated])
    def proxy_orcid(self, request, *args, **kwargs):
        """
        A proxy to the ORCID API to retrieve public records.
        """
        orcid = self.request.query_params.get("orcid", None)
        if orcid is None or not re.fullmatch(r"\d{4}-\d{4}-\d{4}-\d{3}[\dX]", orcid):
            return Response(data={"error": "Invalid ORCID format."}, status=status.HTTP_400_BAD_REQUEST)
        orcid_url = f"https://orcid.org/{orcid}/public-record.json"
        try:
            data = requests.get(orcid_url, timeout=15, allow_redirects=False)
        except requests.exceptions.RequestException:
            return Response(status=status.HTTP_502_BAD_GATEWAY)
        if data.status_code == 200:
            return Response(data=data.json())
        else:
            return Response(status=status.HTTP_400_BAD_REQUEST)

    @action(methods=["get"], detail=False, permission_classes=[permissions.IsAuthenticated])
    def get_quota(self, request, *args, **kwargs):
        """
        Returns the remaining DOI creation quota for the current user for the day.
        """
        user_datacite_count_today = DataCite.objects.filter(user=self.request.user, created__date=timezone.now().date()).count()
        return Response(data={"quota": settings.DATACITE_MAX_DOI_PER_DAY_PER_USER - user_datacite_count_today, "max_quota": settings.DATACITE_MAX_DOI_PER_DAY_PER_USER})


class AnnouncementViewSet(viewsets.ModelViewSet):
    """
    A viewset for viewing announcements.
    Public read-only access for active announcements.
    Staff-only write access.
    """
    queryset = Announcement.objects.all()
    serializer_class = AnnouncementSerializer
    permission_classes = [permissions.AllowAny]
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ("id", "created", "priority")
    ordering = ("-priority", "-created")

    def get_queryset(self):
        queryset = self.queryset

        if self.request.user.is_staff:
            return queryset

        queryset = queryset.filter(is_active=True)

        now = timezone.now()
        queryset = queryset.filter(
            Q(starts_at__isnull=True) | Q(starts_at__lte=now)
        ).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gte=now)
        )

        return queryset

    def get_permissions(self):
        if self.action in ['list', 'retrieve', 'curtains']:
            return [permissions.AllowAny()]
        return [permissions.IsAdminUser()]

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)


class PermanentLinkRequestViewSet(viewsets.ModelViewSet):
    """
    A viewset for managing permanent link requests.
    Users can request their curtain sessions to be made permanent.
    Staff can approve or reject requests.
    """
    queryset = PermanentLinkRequest.objects.all()
    serializer_class = PermanentLinkRequestSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ("id", "requested_at", "status")
    ordering = ("-requested_at",)
    throttle_classes = [CreateThrottle, SustainedRateThrottle]

    def get_queryset(self):
        queryset = self.queryset

        if self.request.user.is_staff:
            return queryset

        return queryset.filter(requested_by=self.request.user)

    def get_permissions(self):
        if self.action in ['create', 'list', 'retrieve']:
            return [permissions.IsAuthenticated()]
        return [permissions.IsAdminUser()]

    def perform_create(self, serializer):
        curtain = serializer.validated_data.get('curtain')
        request_type = serializer.validated_data.get('request_type', 'permanent')
        requested_expiry_months = serializer.validated_data.get('requested_expiry_months')

        if request_type == 'permanent' and curtain.permanent:
            raise ValidationError({"error": "This curtain is already permanent"})

        if request_type == 'extend' and not requested_expiry_months:
            raise ValidationError({"error": "requested_expiry_months is required for extend request type"})

        if request_type == 'extend' and requested_expiry_months <= 0:
            raise ValidationError({"error": "requested_expiry_months must be greater than 0"})

        if not self.request.user.is_staff and not curtain.owners.filter(id=self.request.user.id).exists():
            raise PermissionDenied("You must be an owner of this curtain to request permanent status or expiry extension")

        existing_pending = PermanentLinkRequest.objects.filter(
            curtain=curtain,
            requested_by=self.request.user,
            status='pending'
        ).exists()

        if existing_pending:
            raise ValidationError({"error": "You already have a pending request for this curtain"})

        serializer.save(requested_by=self.request.user)

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAdminUser])
    def approve(self, request, pk=None):
        """
        Approve a permanent link request or expiry extension request.
        """
        permanent_request = self.get_object()

        if permanent_request.status != 'pending':
            return Response(
                data={"error": "This request has already been reviewed"},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            permanent_request.approve(request.user)

        if permanent_request.request_type == 'permanent':
            message = "Request approved and curtain made permanent"
        else:
            message = f"Request approved and expiry duration extended to {permanent_request.requested_expiry_months} months"

        serializer = self.get_serializer(permanent_request)
        return Response(
            data={"message": message, "request": serializer.data},
            status=status.HTTP_200_OK
        )

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAdminUser])
    def reject(self, request, pk=None):
        """
        Reject a permanent link request.
        """
        permanent_request = self.get_object()

        if permanent_request.status != 'pending':
            return Response(
                data={"error": "This request has already been reviewed"},
                status=status.HTTP_400_BAD_REQUEST
            )

        admin_notes = request.data.get('admin_notes', None)
        with transaction.atomic():
            permanent_request.reject(request.user, admin_notes)

        serializer = self.get_serializer(permanent_request)
        return Response(
            data={"message": "Request rejected", "request": serializer.data},
            status=status.HTTP_200_OK
        )


class CurtainCollectionViewSet(viewsets.ModelViewSet):
    """
    A viewset for managing curtain collections.
    Users can create collections and group their accessible curtain sessions.
    Unauthenticated users can view collections (read-only).
    """
    queryset = CurtainCollection.objects.all()
    serializer_class = CurtainCollectionSerializer
    filter_backends = [filters.OrderingFilter, filters.SearchFilter]
    search_fields = ["name", "description"]
    ordering_fields = ("id", "created", "updated", "name")
    ordering = ("-updated",)
    throttle_classes = [BurstRateThrottle, SustainedRateThrottle]

    def get_permissions(self):
        """
        Allow read-only access for unauthenticated users.
        Require authentication for create operations.
        Require ownership for update, delete, add_curtain, and remove_curtain operations.
        """
        if self.action in ['list', 'retrieve', 'curtains']:
            return [permissions.AllowAny()]
        elif self.action == 'create':
            return [permissions.IsAuthenticated()]
        elif self.action in ['update', 'partial_update', 'destroy', 'add_curtain', 'remove_curtain']:
            return [permissions.IsAuthenticated(), IsCollectionOwner()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        """
        Returns collections based on user access.
        Supports filtering:
        - owned=true: Filter for only collections owned by the current user (requires authentication)
        - curtain_id: Filter by curtain ID
        - link_id: Filter by curtain link ID (for curtains in collection)
        """
        queryset = self.queryset.all()

        owned = self.request.query_params.get('owned')
        if owned and owned.lower() == 'true':
            if self.request.user.is_authenticated:
                queryset = queryset.filter(owner=self.request.user)
            else:
                queryset = queryset.none()
        elif self.action == 'list':
            if self.request.user.is_authenticated:
                queryset = queryset.filter(Q(enable=True) | Q(owner=self.request.user))
            else:
                queryset = queryset.filter(enable=True)

        curtain_id = self.request.query_params.get('curtain_id')
        link_id = self.request.query_params.get('link_id')

        if curtain_id:
            queryset = queryset.filter(curtains__id=curtain_id)
        elif link_id:
            queryset = queryset.filter(curtains__link_id=link_id)

        return queryset

    def perform_create(self, serializer):
        """
        Set the owner to the current user when creating a collection.
        """
        serializer.save(owner=self.request.user)

    def retrieve(self, request, *args, **kwargs):
        """
        Retrieve a collection by ID.
        Only returns enabled collections or collections owned by the requesting user.
        """
        collection = self.get_object()
        is_owner = request.user.is_authenticated and (request.user == collection.owner or request.user.is_staff)
        if not collection.enable and not is_owner:
            return Response(
                data={"error": "Collection not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        serializer = self.get_serializer(collection)
        return Response(serializer.data)

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated])
    def add_curtain(self, request, pk=None):
        """
        Add a curtain session to the collection.
        User must have access to the curtain (owner or public).
        """
        collection = self.get_object()
        curtain_id = request.data.get('curtain_id')
        link_id = request.data.get('link_id')

        if not curtain_id and not link_id:
            return Response(
                data={"error": "Either curtain_id or link_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            if curtain_id:
                curtain = Curtain.objects.get(id=curtain_id)
            else:
                curtain = Curtain.objects.get(link_id=link_id)
        except Curtain.DoesNotExist:
            return Response(
                data={"error": "Curtain not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        if request.user not in curtain.owners.all():
            return Response(
                data={"error": "You do not have access to this curtain"},
                status=status.HTTP_403_FORBIDDEN
            )

        if curtain in collection.curtains.all():
            return Response(
                data={"error": "Curtain already in collection"},
                status=status.HTTP_400_BAD_REQUEST
            )

        collection.curtains.add(curtain)
        serializer = self.get_serializer(collection)
        return Response(
            data={"message": "Curtain added to collection", "collection": serializer.data},
            status=status.HTTP_200_OK
        )

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated])
    def remove_curtain(self, request, pk=None):
        """
        Remove a curtain session from the collection.
        """
        collection = self.get_object()
        curtain_id = request.data.get('curtain_id')
        link_id = request.data.get('link_id')

        if not curtain_id and not link_id:
            return Response(
                data={"error": "Either curtain_id or link_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            if curtain_id:
                curtain = Curtain.objects.get(id=curtain_id)
            else:
                curtain = Curtain.objects.get(link_id=link_id)
        except Curtain.DoesNotExist:
            return Response(
                data={"error": "Curtain not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        if curtain not in collection.curtains.all():
            return Response(
                data={"error": "Curtain not in collection"},
                status=status.HTTP_400_BAD_REQUEST
            )

        collection.curtains.remove(curtain)
        serializer = self.get_serializer(collection)
        return Response(
            data={"message": "Curtain removed from collection", "collection": serializer.data},
            status=status.HTTP_200_OK
        )

    @action(detail=True, methods=['get'], permission_classes=[permissions.AllowAny])
    def curtains(self, request, pk=None):
        """
        Get all curtain sessions in this collection with full details.
        """
        collection = self.get_object()
        is_owner = request.user.is_authenticated and (request.user == collection.owner or request.user.is_staff)
        if not collection.enable and not is_owner:
            return Response(
                data={"error": "Collection not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        if is_owner:
            curtains = collection.curtains.all()
        else:
            curtains = collection.curtains.filter(enable=True)

        serializer = CurtainSerializer(curtains, many=True, context={"request": request})
        return Response(
            data={"collection_id": collection.id, "collection_name": collection.name, "curtains": serializer.data},
            status=status.HTTP_200_OK
        )

