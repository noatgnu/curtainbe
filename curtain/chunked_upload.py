import hashlib
import mimetypes
import os
from typing import List, Optional, Tuple

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import models
from django.utils import timezone
from django.contrib.auth.models import AnonymousUser

from drf_chunked_upload.models import AbstractChunkedUpload
from drf_chunked_upload.serializers import ChunkedUploadSerializer
from drf_chunked_upload.views import ChunkedUploadView
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from curtain.encryption import apply_encryption_request
from curtain.models import Curtain
from curtain.serializers import CurtainSerializer
from curtain.permissions import CanChunkedUploadCurtain
from curtain.throttling import ChunkedUploadThrottle
from rest_framework import permissions


class CurtainChunkedUpload(AbstractChunkedUpload):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="curtain_chunked_uploads",
        editable=False,
        on_delete=models.CASCADE,
        null=True,
        blank=True
    )
    original_filename = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Original filename as provided by client",
    )
    mime_type = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Detected MIME type of the uploaded file",
    )
    file_size = models.BigIntegerField(
        blank=True,
        null=True,
        help_text="Total size of the uploaded file in bytes",
    )
    upload_session_id = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Session ID for tracking related uploads",
    )

    class Meta:
        app_label = "curtain"

    @property
    def checksum(self):
        """
        Override to calculate checksum from temp file for remote storage.

        When using S3/GCS, chunks are stored in a local temp file during upload.
        The parent's checksum property reads from self.file which would be empty,
        so we need to read from the temp file instead.
        """
        temp_dir = os.path.join(settings.BASE_DIR, 'temp_uploads')
        temp_path = os.path.join(temp_dir, f"temp_{self.id}.tmp")

        if os.path.exists(temp_path):
            checksum_type = getattr(settings, 'DRF_CHUNKED_UPLOAD_CHECKSUM', 'md5')
            if checksum_type == 'sha256':
                hasher = hashlib.sha256()
            else:
                hasher = hashlib.md5()

            with open(temp_path, 'rb') as f:
                for data in iter(lambda: f.read(8192), b''):
                    hasher.update(data)
            return hasher.hexdigest()

        return super().checksum

    def _is_remote_storage(self):
        return (
            hasattr(self.file.storage, 'bucket') or
            hasattr(self.file.storage, 'client') or
            'S3' in str(type(self.file.storage)) or
            'GCS' in str(type(self.file.storage)) or
            'GoogleCloud' in str(type(self.file.storage))
        )

    def _get_temp_path(self):
        temp_dir = os.path.join(settings.BASE_DIR, 'temp_uploads')
        os.makedirs(temp_dir, exist_ok=True)
        return os.path.join(temp_dir, f"temp_{self.id}.tmp")

    def append_chunk(self, chunk, chunk_size=None, save=True):
        incoming_size = chunk_size or len(chunk)

        if self._is_remote_storage():
            temp_path = self._get_temp_path()

            with open(temp_path, 'ab') as temp_file:
                for subchunk in chunk.chunks():
                    temp_file.write(subchunk)

            self.offset += incoming_size
            self._temp_upload_path = temp_path
        else:
            self.offset += incoming_size
            try:
                self.file.open(mode='ab')
                for subchunk in chunk.chunks():
                    self.file.write(subchunk)
            finally:
                self.file.close()

        if save:
            self.save()

    def completed(self, completed_at=None, ext=None):
        if completed_at is None:
            completed_at = timezone.now()

        self.status = self.COMPLETE
        self.completed_at = completed_at
        self.save()

        if not self._is_remote_storage() and self.file and self.file.name:
            from drf_chunked_upload import settings as _settings
            if ext is None:
                ext = _settings.COMPLETE_EXT
            if ext != _settings.INCOMPLETE_EXT:
                original_path = self.file.path
                self.file.name = os.path.splitext(self.file.name)[0] + ext
                self.save()
                os.rename(original_path, os.path.splitext(self.file.path)[0] + ext)

    def save(self, *args, **kwargs):
        if not self.original_filename and self.filename:
            self.original_filename = self.filename

        if self.filename and not self.mime_type:
            self.mime_type, _ = mimetypes.guess_type(self.filename)

        if self.status == self.COMPLETE and hasattr(self, '_temp_upload_path'):
            temp_path = self._temp_upload_path
            if os.path.exists(temp_path):
                with open(temp_path, 'rb') as temp_file:
                    filename = self.filename or self.generate_filename()
                    from django.core.files import File as djangoFile
                    self.file.save(filename, djangoFile(temp_file), save=False)

                try:
                    os.remove(temp_path)
                except OSError:
                    pass

        if self.status == self.COMPLETE and self.file and not self.file_size:
            try:
                if hasattr(self.file, 'size'):
                    self.file_size = self.file.size
                elif hasattr(self.file, 'path') and os.path.exists(self.file.path):
                    self.file_size = os.path.getsize(self.file.path)
            except (OSError, ValueError, AttributeError):
                pass

        super().save(*args, **kwargs)

    def generate_filename(self):
        if self.file:
            sha256_hash = hashlib.sha256()
            self.file.seek(0)
            for chunk in iter(lambda: self.file.read(4096), b""):
                sha256_hash.update(chunk)
            self.file.seek(0)

            hash_prefix = sha256_hash.hexdigest()[:16]
            timestamp = timezone.now().strftime("%Y%m%d_%H%M%S")
            user_id = self.user.id if self.user else "anonymous"

            original_ext = ""
            if self.original_filename or self.filename:
                source_name = self.original_filename or self.filename
                original_ext = os.path.splitext(source_name)[1].lower()

            return f"curtain_{user_id}_{hash_prefix}_{timestamp}{original_ext}"

        import uuid
        return f"curtain_{uuid.uuid4().hex[:8]}_{timezone.now().strftime('%Y%m%d_%H%M%S')}"

    def verify_integrity(self, expected_checksum: str = None) -> bool:
        if not self.file or not os.path.exists(self.file.path):
            return False

        calculated_checksum = self.checksum
        if not calculated_checksum:
            return False

        if expected_checksum:
            return calculated_checksum == expected_checksum

        return True

    def get_allowed_extensions(self) -> List[str]:
        return [".json"]

    def get_allowed_mime_types(self) -> List[str]:
        return [
            "application/json",
            "text/json",
            "text/plain"
        ]

    def validate_file_type(self) -> Tuple[bool, str]:
        if not self.filename:
            return True, ""

        allowed_extensions = self.get_allowed_extensions()
        allowed_mime_types = self.get_allowed_mime_types()

        if not allowed_extensions and not allowed_mime_types:
            return True, ""

        file_ext = os.path.splitext(self.filename.lower())[1]
        if allowed_extensions and file_ext not in allowed_extensions:
            return (
                False,
                f"Unsupported file extension: {file_ext}. Allowed: {', '.join(allowed_extensions)}",
            )

        if allowed_mime_types and self.mime_type and self.mime_type not in allowed_mime_types:
            return (
                False,
                f"Unsupported MIME type: {self.mime_type}. Allowed: {', '.join(allowed_mime_types)}",
            )

        return True, ""

    def get_max_file_size(self) -> Optional[int]:
        return getattr(settings, "DRF_CHUNKED_UPLOAD_MAX_BYTES", None)

    def validate_file_size(self) -> Tuple[bool, str]:
        max_size = self.get_max_file_size()
        if not max_size or not self.file_size:
            return True, ""

        if self.file_size > max_size:
            max_size_mb = max_size / (1024 * 1024)
            return (
                False,
                (
                    f"File size ({self.file_size / (1024 * 1024):.1f} MB) "
                    f"exceeds maximum allowed size ({max_size_mb:.1f} MB)"
                ),
            )

        return True, ""

    def validate_upload(self) -> Tuple[bool, str]:
        is_valid, error_msg = self.validate_file_type()
        if not is_valid:
            return is_valid, error_msg

        is_valid, error_msg = self.validate_file_size()
        if not is_valid:
            return is_valid, error_msg

        return True, ""


class CurtainChunkedUploadSerializer(ChunkedUploadSerializer):
    class Meta:
        model = CurtainChunkedUpload
        fields = (
            "id",
            "file",
            "filename",
            "offset",
            "created_at",
            "status",
            "completed_at",
            "original_filename",
            "mime_type",
            "file_size",
            "upload_session_id",
        )
        read_only_fields = (
            "id",
            "created_at",
            "status",
            "completed_at",
            "mime_type",
            "file_size",
        )

    def create(self, validated_data):
        file_data = validated_data.pop('file', None)
        instance = super().create(validated_data)

        if file_data and instance._is_remote_storage():
            temp_path = instance._get_temp_path()

            with open(temp_path, 'wb') as temp_file:
                for chunk in file_data.chunks():
                    temp_file.write(chunk)

            instance._temp_upload_path = temp_path
        elif file_data:
            instance.file = file_data
            instance.save()

        return instance


class CurtainChunkedUploadView(ChunkedUploadView):
    model = CurtainChunkedUpload
    serializer_class = CurtainChunkedUploadSerializer
    permission_classes = [CanChunkedUploadCurtain]
    parser_classes = [MultiPartParser]
    throttle_classes = [ChunkedUploadThrottle]

    def get_queryset(self):
        """
        Override to handle anonymous users safely.

        For authenticated users, filter by user as normal (staff sees all).
        For anonymous users, only allow lookups when anonymous posting is enabled
        and a specific upload pk is targeted (preventing anonymous listing).
        """
        if isinstance(self.request.user, AnonymousUser) or not self.request.user.is_authenticated:
            if not settings.CURTAIN_ALLOW_NON_USER_POST or 'pk' not in self.kwargs:
                return self.model.objects.none()
            return self.model.objects.filter(user__isnull=True)
        if self.request.user.is_staff:
            return self.model.objects.all()
        return self.model.objects.filter(user=self.request.user)

    def on_completion(self, uploaded_file, request):
        try:
            is_valid, validation_error = uploaded_file.validate_upload()
            if not is_valid:
                uploaded_file.delete()
                return Response(
                    data={"error": validation_error},
                    status=status.HTTP_400_BAD_REQUEST
                )

            curtain_id = request.data.get("curtain_id")
            link_id = request.data.get("link_id")
            is_update = bool(curtain_id or link_id)

            if is_update:
                if curtain_id:
                    c = Curtain.objects.filter(id=curtain_id).first()
                else:
                    c = Curtain.objects.filter(link_id=link_id).first()

                if not c:
                    return Response(
                        data={"error": "Curtain session not found"},
                        status=status.HTTP_404_NOT_FOUND
                    )

                is_allowed_owner = (
                    request.user
                    and request.user.is_authenticated
                    and (request.user.is_staff or request.user in c.owners.all())
                )
                if not is_allowed_owner:
                    return Response(
                        data={"error": "You do not have permission to update this curtain"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            else:
                c = Curtain(permanent=False)

            name = request.data.get("name", "" if not is_update else c.name)
            description = request.data.get("description", "" if not is_update else c.description)
            enable = str(request.data.get("enable", "True" if not is_update else str(c.enable))) == "True"
            curtain_type = request.data.get("curtain_type", "TP" if not is_update else c.curtain_type)
            permanent = str(request.data.get("permanent", "False" if not is_update else str(c.permanent))) == "True"
            expiry_duration = request.data.get("expiry_duration")

            if permanent and not settings.CURTAIN_ALLOW_USER_SET_PERMANENT and not request.user.is_staff:
                return Response(
                    data={"error": "Only staff users can set permanent to True"},
                    status=status.HTTP_403_FORBIDDEN
                )

            c.name = name
            c.description = description
            c.enable = enable
            c.curtain_type = curtain_type
            c.permanent = permanent
            encryption_factors = apply_encryption_request(request.data, c)

            if expiry_duration:
                from datetime import timedelta
                try:
                    expiry_months = int(expiry_duration)
                except (TypeError, ValueError):
                    return Response(
                        data={"error": "expiry_duration must be an integer"},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                if expiry_months not in [3, 6]:
                    if not request.user.is_staff:
                        return Response(
                            data={"error": "expiry_duration must be 3 or 6 months"},
                            status=status.HTTP_400_BAD_REQUEST
                        )
                c.expiry_duration = timedelta(days=expiry_months * 30)

            from django.core.files import File as djangoFile
            if uploaded_file._is_remote_storage():
                temp_path = uploaded_file._get_temp_path()
                if os.path.exists(temp_path):
                    with open(temp_path, 'rb') as f:
                        c.file.save(str(c.link_id) + ".json", djangoFile(f))
            elif uploaded_file.file:
                uploaded_file.file.open(mode='rb')
                try:
                    c.file.save(str(c.link_id) + ".json", djangoFile(uploaded_file.file))
                finally:
                    uploaded_file.file.close()

            c.save()

            if encryption_factors is not None:
                encryption_factors.curtain = c
                encryption_factors.save()

            if not is_update:
                if request.user and not isinstance(request.user, AnonymousUser) and request.user.is_authenticated:
                    c.owners.add(request.user)
                    extra = getattr(request.user, "extraproperties", None)
                    if extra is not None:
                        if settings.CURTAIN_DEFAULT_USER_LINK_LIMIT != 0:
                            total_count = request.user.curtain.count()
                            extra.curtain_link_limit_exceed = (
                                total_count >= settings.CURTAIN_DEFAULT_USER_LINK_LIMIT
                            )
                        else:
                            extra.curtain_link_limit_exceed = False
                        extra.save()

            curtain_json = CurtainSerializer(c, many=False, context={"request": request})

            uploaded_file.delete()

            result = {
                "curtain": curtain_json.data,
                "message": "Curtain session updated successfully from chunked upload" if is_update else "Curtain session created successfully from chunked upload",
            }
            return Response(result, status=status.HTTP_200_OK)

        except Exception:
            import logging
            logger = logging.getLogger(__name__)
            logger.exception("Failed to create curtain from chunked upload")
            result = {
                "error": "File uploaded but curtain creation failed."
            }
            return Response(result, status=status.HTTP_400_BAD_REQUEST)
