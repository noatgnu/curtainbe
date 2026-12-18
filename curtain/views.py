import json
import logging
import os
import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

import django_rq

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth.models import update_last_login
from django.core.cache import cache
from django.db.models import Count
from django.db.models.functions import TruncDay, TruncWeek
from django.http import FileResponse, Http404
from django.utils import timezone
from rest_framework import status, serializers
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken, AccessToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework.response import Response
from rq.exceptions import NoSuchJobError
from rq.job import Job
from scipy.stats import ttest_ind

from django.contrib.auth.base_user import BaseUserManager
from django.utils.crypto import get_random_string
from curtain.models import User, ExtraProperties, SocialPlatform, Curtain, UserAPIKey, DataCite
from curtain.storage import DataCiteLocalStorage
from curtain.throttling import AuthThrottle, CreateThrottle, SustainedRateThrottle
from curtainbe import settings
import requests
from request.models import Request
from curtain.worker_tasks import compare_session
import kinase_library as kl

logger = logging.getLogger(__name__)

INTERACTOME_ATLAS_ALLOWED_HOSTS = frozenset({"interactome-atlas.org", "www.interactome-atlas.org"})


def _sanitize_disposition_filename(filename: str) -> str:
    base = os.path.basename(filename or "download.json")
    return re.sub(r'["\\\r\n]', "_", base)


def _is_allowed_orcid_redirect_uri(redirect_uri: str) -> bool:
    if not isinstance(redirect_uri, str) or not redirect_uri:
        return False
    parsed = urlparse(redirect_uri)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    if os.environ.get("WORKING_ENV", "").upper() != "PRODUCTION":
        return True
    allowed_origins = set(getattr(settings, "CORS_ALLOWED_ORIGINS", []) or getattr(settings, "CORS_ORIGIN_WHITELIST", []))
    extra_allowed = [u.strip() for u in os.environ.get("ORCID_ALLOWED_REDIRECT_ORIGINS", "").split(",") if u.strip()]
    allowed_origins.update(extra_allowed)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return origin in allowed_origins


class LogoutView(APIView):
    """
    View to handle user logout by blacklisting the refresh token.
    """
    permission_classes = (IsAuthenticated,)
    # only access this view if user is authenticated

    def post(self, request):
        # try to blacklist the refresh token and return 205 if successful or 400 if not successful (bad request)
        try:
            refresh_token = request.data["refresh_token"]
            token = RefreshToken(refresh_token)
            if str(token.get("user_id")) != str(request.user.id):
                return Response(status=status.HTTP_403_FORBIDDEN)
            token.blacklist()
            return Response(status=status.HTTP_205_RESET_CONTENT)
        except Exception:
            return Response(status=status.HTTP_400_BAD_REQUEST)

# View to get user information
class UserView(APIView):
    """
    View to get information about the currently authenticated user.
    """
    permission_classes = (IsAuthenticated,)
    # only access this view if user is authenticated

    def post(self, request, *args, **kwargs):
        user = request.user
        if not user or not user.is_authenticated:
            return Response(status=status.HTTP_401_UNAUTHORIZED)

        extra = ExtraProperties.objects.filter(user=user).first()
        if not extra:
            extra = ExtraProperties(user=user)
            extra.save()

        user_json = {
            "username": user.username,
            "id": user.id,
            "total_curtain": user.curtain.count(),
            "is_staff": bool(user.is_staff),
            "can_delete": True if settings.CURTAIN_ALLOW_NON_STAFF_DELETE else bool(user.is_staff),
            "curtain_link_limit": extra.curtain_link_limits,
            "curtain_link_limit_exceed": extra.curtain_link_limit_exceed,
        }
        return Response(user_json)

# View for handling ORCID OAuth
class ORCIDOAUTHView(APIView):
    """
    View to handle the OAuth2 flow for ORCID authentication.
    It exchanges an authorization code for an access token and creates or logs in a user.
    """
    permission_classes = (AllowAny,)
    throttle_classes = [AuthThrottle]

    def post(self, request):
        auth_token = self.request.data.get("auth_token")
        redirect_uri = self.request.data.get("redirect_uri")
        if auth_token and redirect_uri:
            if not _is_allowed_orcid_redirect_uri(redirect_uri):
                return Response(data={"error": "Invalid redirect_uri"}, status=status.HTTP_400_BAD_REQUEST)

            payload = {
                "client_id": settings.ORCID["client_id"],
                "client_secret": settings.ORCID["secret"],
                "grant_type": "authorization_code",
                "code": auth_token,
                "redirect_uri": redirect_uri
            }
            headers = {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded"
            }
            try:
                response = requests.post("https://orcid.org/oauth/token", payload, headers=headers, timeout=15)
                data = response.json()
            except (requests.exceptions.RequestException, ValueError):
                logger.warning("ORCID token exchange failed")
                return Response(status=status.HTTP_502_BAD_GATEWAY)

            orcid_id = data.get("orcid")
            if not orcid_id:
                return Response(status=status.HTTP_400_BAD_REQUEST)

            try:
                user = User.objects.filter(username=orcid_id).first()

                if user:
                    if not user.is_active:
                        return Response(data={"error": "Account is disabled."}, status=status.HTTP_403_FORBIDDEN)

                    social = SocialPlatform.objects.filter(name="ORCID").first()

                    if not hasattr(user, 'extraproperties'):
                        ex = ExtraProperties(user=user)
                        ex.save()
                        user.refresh_from_db()

                    if social:
                        if user.extraproperties.social_platform != social:
                            user.extraproperties.social_platform = social
                            user.extraproperties.save()
                else:
                    user = User.objects.create_user(username=orcid_id,
                                                    password=get_random_string(50))
                    user.set_unusable_password()
                    user.save()
                    ex = ExtraProperties(user=user)
                    ex.save()
                    social, _ = SocialPlatform.objects.get_or_create(name="ORCID")
                    ex.social_platform = social
                    ex.save()

                update_last_login(None, user)
                remember_me = bool(self.request.data.get("remember_me", False))
                refresh_token = RefreshToken.for_user(user)

                if remember_me:
                    refresh_token.set_exp(lifetime=timedelta(days=settings.JWT_REMEMBER_ME_REFRESH_TOKEN_LIFETIME_DAYS))
                    access_token = refresh_token.access_token
                    access_token.set_exp(lifetime=timedelta(days=settings.JWT_REMEMBER_ME_ACCESS_TOKEN_LIFETIME_DAYS))
                else:
                    access_token = refresh_token.access_token

                return Response(data={"refresh": str(refresh_token), "access": str(access_token)})
            except Exception:
                logger.exception("ORCID login processing failed")
                return Response(status=status.HTTP_400_BAD_REQUEST)
        return Response(status=status.HTTP_400_BAD_REQUEST)


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    """
    Custom serializer to handle 'remember_me' parameter.
    """
    remember_me = serializers.BooleanField(default=False, required=False, write_only=True)

    def validate(self, attrs):
        remember_me = attrs.pop('remember_me', False)

        if remember_me:
            from rest_framework.exceptions import AuthenticationFailed
            from django.contrib.auth import authenticate

            authenticate_kwargs = {
                self.username_field: attrs[self.username_field],
                'password': attrs['password'],
            }

            self.user = authenticate(**authenticate_kwargs)

            if self.user is None or not self.user.is_active:
                raise AuthenticationFailed('No active account found with the given credentials')

            update_last_login(None, self.user)
            refresh = RefreshToken.for_user(self.user)
            refresh.set_exp(lifetime=timedelta(days=settings.JWT_REMEMBER_ME_REFRESH_TOKEN_LIFETIME_DAYS))
            access = refresh.access_token
            access.set_exp(lifetime=timedelta(days=settings.JWT_REMEMBER_ME_ACCESS_TOKEN_LIFETIME_DAYS))

            return {
                'refresh': str(refresh),
                'access': str(access),
            }
        else:
            return super().validate(attrs)


class CustomTokenObtainPairView(TokenObtainPairView):
    """
    Custom token view that supports 'remember_me' parameter.
    """
    serializer_class = CustomTokenObtainPairSerializer
    throttle_classes = [AuthThrottle]


class ThrottledTokenRefreshView(TokenRefreshView):
    """
    Token refresh view protected with AuthThrottle.
    """
    throttle_classes = [AuthThrottle]


# Get general site properties
class SitePropertiesView(APIView):
    """
    View to return general site-wide settings and properties.
    """
    permission_classes = (AllowAny,)

    def get(self, request, format=None):
        app_type = request.query_params.get('app', '').lower()

        umami_website_id = settings.UMAMI_WEBSITE_ID
        if app_type == 'curtainptm':
            umami_website_id = settings.UMAMI_WEBSITE_ID_CURTAINPTM
        elif app_type == 'curtain':
            umami_website_id = settings.UMAMI_WEBSITE_ID_CURTAIN

        return Response(data={
            "non_user_post": settings.CURTAIN_ALLOW_NON_USER_POST,
            "allow_user_set_permanent": settings.CURTAIN_ALLOW_USER_SET_PERMANENT,
            "expiry_duration_options": [3, 6],
            "default_expiry_duration_months": 3,
            "jwt_access_token_lifetime_minutes": settings.JWT_ACCESS_TOKEN_LIFETIME_MINUTES,
            "jwt_refresh_token_lifetime_days": settings.JWT_REFRESH_TOKEN_LIFETIME_DAYS,
            "jwt_remember_me_access_token_lifetime_days": settings.JWT_REMEMBER_ME_ACCESS_TOKEN_LIFETIME_DAYS,
            "jwt_remember_me_refresh_token_lifetime_days": settings.JWT_REMEMBER_ME_REFRESH_TOKEN_LIFETIME_DAYS,
            "umami_website_id": umami_website_id,
            "umami_url": settings.UMAMI_URL,
            "orcid_client_id": settings.ORCID.get('client_id', '')
        })

# Kinase Library Proxy view for getting kinase scores
class KinaseLibraryProxyView(APIView):
    """
    A proxy view to the external Kinase Library API for scoring sequences.
    """
    permission_classes = (AllowAny,)
    MAX_SEQUENCE_LENGTH = 200

    def get(self, request, format=None):
        sequence = request.query_params.get('sequence', '')
        if not sequence or len(sequence) > self.MAX_SEQUENCE_LENGTH or not re.fullmatch(r'[A-Za-z]+', sequence):
            return Response(data={"error": "Invalid sequence parameter."}, status=status.HTTP_400_BAD_REQUEST)

        letters = ['s', 't', 'y']
        if not any(letter in sequence.lower() for letter in letters):
            return Response(status=status.HTTP_400_BAD_REQUEST)
        for letter in letters:
            pos = str.find(sequence, letter)
            if pos != -1:
                s = kl.Substrate(sequence, phos_pos=pos+1)
                res = s.predict()
                res = res.reset_index()
                data = res.to_dict("records")
                return Response(data=data)
        return Response(status=status.HTTP_400_BAD_REQUEST)

# View for getting Curtain download stats
class DownloadStatsView(APIView):
    """
    View to get the total number of Curtain downloads.
    """
    permission_classes = (AllowAny,)

    def get(self, request, format=None):
        cache_key = "curtain:stats:download_total"
        download_stats = cache.get(cache_key)
        if download_stats is None:
            download_stats = Request.objects.filter(path__regex=r"/curtain/[a-z0-9\-]+/download/\w*").count()
            cache.set(cache_key, download_stats, timeout=300)
        return Response(data={
            "download": download_stats
        })

class StatsView(APIView):
    """
    View to get more detailed statistics about Curtain usage,
    including downloads and creations per day and per week.
    """
    permission_classes = (AllowAny,)
    MAX_DAYS = 365

    def get(self, request, last_n_days, format=None):
        if last_n_days < 1 or last_n_days > self.MAX_DAYS:
            return Response(
                data={"error": f"last_n_days must be between 1 and {self.MAX_DAYS}."},
                status=status.HTTP_400_BAD_REQUEST
            )

        cache_key = f"curtain:stats:summary:{last_n_days}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(data=cached)

        cutoff = timezone.now() - timedelta(days=last_n_days)
        download_stats = Request.objects.filter(path__regex=r"/curtain/[a-z0-9\-]+/download/\w*", time__gte=cutoff)
        download_per_day = (download_stats.annotate(date=TruncDay('time')).values('date').annotate(downloads=Count("response")))
        result = []
        for i in download_per_day:
            result.append({"date": i["date"].strftime("%Y-%m-%d"), "downloads": i["downloads"]})
        curtain_stats = Curtain.objects.filter(created__gte=cutoff)
        created_per_day = (curtain_stats.annotate(date=TruncDay('created')).values('date').annotate(count=Count("id")))
        result2 = []
        for i in created_per_day:
            result2.append({"date": i["date"].strftime("%Y-%m-%d"), "count": i["count"]})
        download_per_week = (download_stats.annotate(date=TruncWeek('time')).values('date').annotate(downloads=Count("response")))
        result3 = []
        for i in download_per_week:
            result3.append({"date": i["date"].strftime("%Y-%m-%d"), "downloads": i["downloads"]})
        created_per_week = (curtain_stats.annotate(date=TruncWeek('created')).values('date').annotate(count=Count("id")))
        result4 = []
        for i in created_per_week:
            result4.append({"date": i["date"].strftime("%Y-%m-%d"), "count": i["count"]})

        payload = {
            "session_download_per_day": result,
            "session_created_per_day": result2,
            "session_download_per_week": result3,
            "session_created_per_week": result4
        }
        cache.set(cache_key, payload, timeout=300)
        return Response(data=payload)

class InteractomeAtlasProxyView(APIView):
    """
    A proxy view strictly restricted to the Interactome Atlas API.
    """
    permission_classes = (AllowAny,)

    def post(self, request, format=None):
        link = request.data.get("link")
        if not link or not isinstance(link, str):
            return Response(
                data={"error": "Missing 'link' parameter"},
                status=status.HTTP_400_BAD_REQUEST
            )

        parsed = urlparse(link.strip())
        hostname = (parsed.hostname or "").lower()
        if (
            parsed.scheme.lower() not in ("http", "https")
            or hostname not in INTERACTOME_ATLAS_ALLOWED_HOSTS
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 80, 443)
        ):
            return Response(
                data={"error": "URL host is not permitted"},
                status=status.HTTP_400_BAD_REQUEST
            )

        safe_url = f"https://interactome-atlas.org{parsed.path or '/'}"
        if parsed.query:
            safe_url = f"{safe_url}?{parsed.query}"

        try:
            res = requests.get(safe_url, timeout=15, allow_redirects=False)
            res.raise_for_status()

            try:
                return Response(data=res.json())
            except ValueError:
                return Response(
                    data={"error": "External API returned non-JSON response"},
                    status=status.HTTP_502_BAD_GATEWAY
                )

        except requests.exceptions.Timeout:
            return Response(
                data={"error": "Request to external API timed out"},
                status=status.HTTP_504_GATEWAY_TIMEOUT
            )
        except requests.exceptions.RequestException:
            logger.warning("Failed to reach Interactome Atlas API")
            return Response(
                data={"error": "Failed to reach external API"},
                status=status.HTTP_502_BAD_GATEWAY
            )

class PrimitiveStatsTestView(APIView):
    """
    A view to perform a primitive statistical t-test on provided data.
    """
    permission_classes = (AllowAny,)
    MAX_GROUP_SIZE = 100000

    def post(self, request, format=None):
        test_type = request.data.get("type")
        test_data = request.data.get("data")
        if (
            test_type == "t-test"
            and isinstance(test_data, list)
            and len(test_data) == 2
            and isinstance(test_data[0], list)
            and isinstance(test_data[1], list)
        ):
            if len(test_data[0]) > self.MAX_GROUP_SIZE or len(test_data[1]) > self.MAX_GROUP_SIZE:
                return Response(
                    data={"error": f"Each group may contain at most {self.MAX_GROUP_SIZE} values."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            try:
                x = ttest_ind(test_data[0], test_data[1])
            except (TypeError, ValueError):
                return Response(status=status.HTTP_400_BAD_REQUEST)
            return Response(data={
                "test_statistic": x.statistic, "p_value": x.pvalue, "degrees_of_freedom": x.df
            })
        return Response(status=status.HTTP_400_BAD_REQUEST)

class CompareSessionView(APIView):
    """
    A view to initiate a background job to compare data from multiple Curtain sessions.
    It uses Django Channels to send real-time feedback to the client.
    """
    permission_classes = (AllowAny,)
    throttle_classes = [CreateThrottle, SustainedRateThrottle]

    def post(self, request, format=None):
        id_list = request.data.get("idList")
        study_list = request.data.get("studyList")
        match_type = request.data.get("matchType")
        session_id = request.data.get("sessionId")
        if not isinstance(id_list, list) or not isinstance(study_list, list) or not match_type or not session_id:
            return Response(data={"error": "Invalid request payload"}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(session_id, str) or not re.fullmatch(r"\w{1,128}", session_id):
            return Response(data={"error": "Invalid sessionId"}, status=status.HTTP_400_BAD_REQUEST)

        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(session_id, {
            'type': 'job_message',
            'message': {
                'message': "Started operation",
                'senderName': "Server",
                'requestType': "Compare Session",
                'operationId': ""
            }
        })
        to_be_processed_list = []
        has_private = False
        curtain_list = Curtain.objects.filter(link_id__in=id_list)
        for item in curtain_list:
            owners = item.owners.all()
            if len(owners) > 0:
                if not item.enable:
                    if request.user and request.user.is_authenticated and (request.user.is_staff or request.user in owners):
                        to_be_processed_list.append(item.link_id)
                        has_private = True
                else:
                    to_be_processed_list.append(item.link_id)
            else:
                if item.enable:
                    to_be_processed_list.append(item.link_id)
        job = compare_session.delay(to_be_processed_list, study_list, match_type, session_id)
        if has_private and request.user and request.user.is_authenticated:
            job.meta["has_private"] = True
            job.meta["user_id"] = request.user.id
            job.save_meta()
        return Response(data={"job_id": job.id})


class JobResultView(APIView):
    """
    A view to check the status and result of a background job.
    """
    permission_classes = (AllowAny,)

    def get(self, request, job_id):
        connection = django_rq.get_connection()
        try:
            task = Job.fetch(job_id, connection=connection)
        except NoSuchJobError:
            return Response(status=status.HTTP_404_NOT_FOUND)

        if task:
            meta = getattr(task, "meta", None) or {}
            if meta.get("has_private"):
                owner_id = meta.get("user_id")
                if not (request.user and request.user.is_authenticated and (request.user.is_staff or request.user.id == owner_id)):
                    return Response(status=status.HTTP_403_FORBIDDEN)

            job_status = task.get_status()
            if job_status == 'finished':
                return Response(data=task.result)
            elif job_status == 'failed':
                return Response(data={"status": "failed"})
            elif job_status == 'started':
                return Response(data={"status": "progressing"})
            elif job_status == 'queued':
                return Response(data={"status": "queued"})
            else:
                return Response(data={"status": "unknown"})
        else:
            return Response(status=status.HTTP_404_NOT_FOUND)

class APIKeyView(APIView):
    """
    A simpler, non-ViewSet view for managing user API keys.
    """
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        key_name = self.request.data["name"]
        user_api_key, key = UserAPIKey.objects.create_key(name=key_name, user=self.request.user)
        return Response(data={"key": key})

    def delete(self, request):
        key_name = self.request.data["name"]
        keys = self.request.user.api_keys.all()
        keys.filter(name=key_name).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def get(self, request):
        keys = self.request.user.api_keys.all()
        return Response(data={"keys": [{"name": key.name} for key in keys]})


class DataCiteFileView(APIView):
    """
    Public view for serving published DataCite local files without authentication.
    Unpublished (draft/pending/rejected) files are restricted to the owner or staff.
    """
    permission_classes = [AllowAny]

    def get(self, request, datacite_id):
        try:
            datacite = DataCite.objects.get(id=datacite_id)
            if not datacite.local_file:
                raise Http404("File not found")

            if datacite.status != "published":
                user = request.user
                if not (user and user.is_authenticated and (user.is_staff or datacite.user_id == user.id)):
                    raise Http404("File not found")

            response = FileResponse(datacite.local_file.open('rb'))
            safe_name = _sanitize_disposition_filename(datacite.local_file.name)
            response['Content-Disposition'] = f'inline; filename="{safe_name}"'
            return response
        except DataCite.DoesNotExist:
            raise Http404("DataCite not found")


class DataCiteMediaView(APIView):
    """
    Public view for serving published DataCite metadata and alternative session files.
    Unpublished collection/session files are restricted to the owning user or staff.
    """
    permission_classes = [AllowAny]

    def _is_authorized_for_filepath(self, request, filepath: str) -> bool:
        user = request.user
        if user and user.is_authenticated and user.is_staff:
            return True

        normalized = filepath.lstrip("/")
        collection_match = re.match(r"^(?:datacite_files/)?collection_(\d+)_", normalized)
        if collection_match:
            collection_id = int(collection_match.group(1))
            if DataCite.objects.filter(collection_id=collection_id, status="published").exists():
                return True
            if user and user.is_authenticated:
                return DataCite.objects.filter(collection_id=collection_id, user=user).exists()
            return False

        if DataCite.objects.filter(local_file=normalized, status="published").exists():
            return True
        if user and user.is_authenticated:
            return DataCite.objects.filter(local_file=normalized, user=user).exists()
        return False

    def get(self, request, filepath):
        if not self._is_authorized_for_filepath(request, filepath):
            raise Http404("File not found")

        storage = DataCiteLocalStorage()
        if not storage.exists(filepath):
            raise Http404("File not found")

        try:
            f = storage.open(filepath, 'rb')
            response = FileResponse(f, content_type='application/json')
            safe_name = _sanitize_disposition_filename(filepath)
            response['Content-Disposition'] = f'inline; filename="{safe_name}"'
            return response
        except Exception:
            raise Http404("File not found")

