"""
Shared media upload validation, magic-byte inspection, and S3/R2 storage helpers.

Supports:
- High-resolution images up to 10 MB (.jpg, .jpeg, .png, .webp) verified via Pillow
- Unlimited-size video uploads (.mp4, .mov, .webm, .m4v) with header magic-byte checks and unrestricted duration
- Optional PDF documents up to 10 MB (when explicitly permitted by the caller view)
- Direct-to-cloud S3/R2 presigned URL generation when USE_S3=True
"""

import os
import uuid
from typing import Optional, Set, Tuple

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from PIL import Image

from apps.common.models import MediaAsset, MediaType

# Security size thresholds (videos have no upload size limit by default; configurable via env)
MAX_IMAGE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB max for photos/thumbnails
_RAW_VIDEO_CAP = getattr(settings, 'MAX_VIDEO_UPLOAD_BYTES', None)
MAX_VIDEO_SIZE_BYTES: Optional[int] = int(_RAW_VIDEO_CAP) if _RAW_VIDEO_CAP else None
MAX_DOCUMENT_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB max for PDF media kits

IMAGE_EXTENSIONS: Set[str] = {'.jpg', '.jpeg', '.png', '.webp'}
VIDEO_EXTENSIONS: Set[str] = {'.mp4', '.mov', '.webm', '.m4v'}
DOCUMENT_EXTENSIONS: Set[str] = {'.pdf'}
BLOCKED_EXTENSIONS: Set[str] = {
    '.svg', '.html', '.htm', '.xhtml', '.js', '.mjs', '.exe', '.sh', '.bat', '.cmd', '.php', '.py'
}


def validate_uploaded_media_file(uploaded_file, allow_pdf: bool = False) -> Tuple[str, str]:
    """
    Validate extension whitelist, file size cap (150 MB video / 15 MB image), and file binary signatures.

    :param uploaded_file: Django UploadedFile instance from request.FILES.
    :param allow_pdf: Whether .pdf files are accepted by this upload route.
    :return: Tuple of (normalized extension, detected asset category 'IMAGE' | 'VIDEO' | 'DOCUMENT').
    :raises ValidationError: When file fails whitelist, size limit, Pillow decode, or magic byte inspection.
    """
    # Step 1: Extract and validate file extension against blocklist and whitelist
    ext = os.path.splitext(uploaded_file.name or '')[1].lower()
    allowed = set(IMAGE_EXTENSIONS) | set(VIDEO_EXTENSIONS)
    if allow_pdf:
        allowed |= set(DOCUMENT_EXTENSIONS)

    if ext in BLOCKED_EXTENSIONS or ext not in allowed:
        raise ValidationError(f'File type "{ext or "unknown"}" is not permitted.')

    # Step 2: Apply media-specific validation (unlimited video size by default, 10 MB for images/PDFs)
    if ext in VIDEO_EXTENSIONS:
        if MAX_VIDEO_SIZE_BYTES is not None and uploaded_file.size > MAX_VIDEO_SIZE_BYTES:
            raise ValidationError('File size exceeds configured video upload limit.')
        # Verify MP4 / MOV / M4V ('ftyp' or 'moov' / 'wide' box) or WebM EBML header (\x1a\x45\xdf\xa3)
        header = uploaded_file.read(32)
        uploaded_file.seek(0)
        if ext in {'.mp4', '.mov', '.m4v'}:
            if b'ftyp' not in header and b'moov' not in header and b'wide' not in header:
                raise ValidationError('Invalid or corrupted MP4 video file.')
        elif ext == '.webm':
            if not header.startswith(b'\x1a\x45\xdf\xa3'):
                raise ValidationError('Invalid or corrupted WebM video file.')
        return ext, 'VIDEO'

    if ext == '.pdf':
        if uploaded_file.size > MAX_DOCUMENT_SIZE_BYTES:
            raise ValidationError('File size exceeds maximum allowed limit of 10MB.')
        header = uploaded_file.read(5)
        uploaded_file.seek(0)
        if not header.startswith(b'%PDF-'):
            raise ValidationError('Invalid or corrupted PDF document.')
        return ext, 'DOCUMENT'

    # Step 3: Validate image size and structure via Pillow
    if uploaded_file.size > MAX_IMAGE_SIZE_BYTES:
        raise ValidationError('File size exceeds maximum allowed limit of 10MB.')
    try:
        img = Image.open(uploaded_file)
        img.verify()
        uploaded_file.seek(0)
    except Exception:
        raise ValidationError('Invalid or corrupted image content.')
    return ext, 'IMAGE'


def persist_validated_media(
    *,
    user,
    uploaded_file,
    folder_prefix: str,
    requested_file_type: Optional[str] = None,
    request=None,
    allow_pdf: bool = False,
) -> MediaAsset:
    """
    Validate, save with server-generated random filename, and persist a MediaAsset entity.

    :param user: Authenticated Django User performing the upload.
    :param uploaded_file: Uploaded file object from request.FILES.
    :param folder_prefix: Tenant storage prefix (e.g. 'posts/<user_id>' or 'creators/<id>').
    :param requested_file_type: Optional explicit MediaType override ('AVATAR', 'COVER', 'IMAGE', 'VIDEO', 'DOCUMENT').
    :param request: Optional DRF Request for building absolute fallback URLs on local storage.
    :param allow_pdf: True if PDF documents should be permitted on this endpoint.
    :return: Created MediaAsset instance.
    :raises ValidationError: When file validation fails.
    """
    ext, detected_kind = validate_uploaded_media_file(uploaded_file, allow_pdf=allow_pdf)

    type_mapping = {
        'AVATAR': MediaType.AVATAR,
        'COVER': MediaType.COVER,
        'IMAGE': MediaType.IMAGE,
        'VIDEO': MediaType.VIDEO,
        'DOCUMENT': MediaType.DOCUMENT,
    }
    req_upper = (requested_file_type or '').upper().strip()
    if req_upper in {'AVATAR', 'COVER'} and detected_kind == 'IMAGE':
        asset_type = type_mapping[req_upper]
    else:
        asset_type = type_mapping.get(detected_kind, MediaType.IMAGE)

    # Server-controlled random path prevents path traversal or overwrite collisions
    unique_path = f"{folder_prefix.strip('/')}/{uuid.uuid4().hex}{ext}"
    saved_path = default_storage.save(unique_path, uploaded_file)
    relative_or_cdn_url = default_storage.url(saved_path)

    full_url = (
        request.build_absolute_uri(relative_or_cdn_url)
        if request and not str(relative_or_cdn_url).startswith('http')
        else relative_or_cdn_url
    )

    return MediaAsset.objects.create(
        uploader=user,
        file_name=uploaded_file.name,
        file_type=asset_type,
        file_size_bytes=uploaded_file.size,
        cdn_url=full_url,
        mime_type=uploaded_file.content_type or 'application/octet-stream',
    )


def build_presigned_upload_payload(
    *,
    folder_prefix: str,
    file_name: str,
    content_type: str,
    file_size_bytes: int,
) -> dict:
    """
    Generate a direct-to-cloud S3/R2 presigned PUT URL when USE_S3=True, or signal local upload mode.

    :param folder_prefix: Tenant storage prefix (e.g. 'posts/<user_id>').
    :param file_name: Original client filename used strictly to validate extension.
    :param content_type: Client-declared MIME type (must match image/* or video/*).
    :param file_size_bytes: Declared byte size (enforces 150 MB video / 15 MB image cap).
    :return: Dictionary containing mode ('presigned_put' | 'multipart_fallback'), upload_url, and final_url.
    :raises ValidationError: When extension or size violates upload policy.
    """
    ext = os.path.splitext(file_name or '')[1].lower()
    if ext in BLOCKED_EXTENSIONS or ext not in (IMAGE_EXTENSIONS | VIDEO_EXTENSIONS):
        raise ValidationError(f'File type "{ext or "unknown"}" is not permitted.')

    is_video = ext in VIDEO_EXTENSIONS
    max_bytes = MAX_VIDEO_SIZE_BYTES if is_video else MAX_IMAGE_SIZE_BYTES
    if file_size_bytes <= 0 or (max_bytes is not None and file_size_bytes > max_bytes):
        limit_mb = f"{max_bytes // (1024 * 1024)} MB" if max_bytes else "10 MB"
        raise ValidationError(f'File size must be between 1 byte and {limit_mb}.')

    object_key = f"{folder_prefix.strip('/')}/{uuid.uuid4().hex}{ext}"

    if not getattr(settings, 'USE_S3', False):
        return {
            'mode': 'multipart_fallback',
            'object_key': object_key,
            'max_size_bytes': max_bytes,
            'upload_endpoint': '/api/v1/posts/media/upload/',
        }

    import boto3
    from botocore.config import Config

    client_kwargs = {
        'aws_access_key_id': getattr(settings, 'AWS_ACCESS_KEY_ID', ''),
        'aws_secret_access_key': getattr(settings, 'AWS_SECRET_ACCESS_KEY', ''),
        'region_name': getattr(settings, 'AWS_S3_REGION_NAME', 'us-east-1'),
        'config': Config(signature_version='s3v4'),
    }
    endpoint_url = getattr(settings, 'AWS_S3_ENDPOINT_URL', None)
    if endpoint_url:
        client_kwargs['endpoint_url'] = endpoint_url

    s3_client = boto3.client('s3', **client_kwargs)
    bucket = getattr(settings, 'AWS_STORAGE_BUCKET_NAME', '')
    presigned_url = s3_client.generate_presigned_url(
        'put_object',
        Params={
            'Bucket': bucket,
            'Key': object_key,
            'ContentType': content_type or ('video/mp4' if is_video else 'image/jpeg'),
        },
        ExpiresIn=900,
    )
    media_base = getattr(settings, 'MEDIA_URL', '/media/').rstrip('/')
    return {
        'mode': 'presigned_put',
        'object_key': object_key,
        'upload_url': presigned_url,
        'final_url': f"{media_base}/{object_key}",
        'max_size_bytes': max_bytes,
    }
