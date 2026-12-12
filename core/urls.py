"""
Master URL configuration for core project.
"""
import mimetypes
import os
import re
from django.conf import settings
from django.contrib import admin
from django.core.exceptions import SuspiciousFileOperation
from django.http import FileResponse, Http404, HttpResponse, StreamingHttpResponse
from django.urls import include, path, re_path
from django.utils._os import safe_join
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView
)


_RANGE_RE = re.compile(r'bytes=(\d+)-(\d*)')


def _iter_file_range(file_obj, start: int, length: int, chunk_size: int = 65536):
    """
    Yield fixed-size byte slices from an open binary file without buffering into memory.

    :param file_obj: Open binary file handle closed automatically after iteration.
    :param start: Zero-based byte offset to seek before streaming.
    :param length: Exact total byte count to yield from start offset.
    :param chunk_size: Maximum bytes yielded per read chunk.
    :return: Byte chunk generator consumed by StreamingHttpResponse.
    """
    with file_obj:
        file_obj.seek(start)
        remaining = length
        while remaining > 0:
            data = file_obj.read(min(chunk_size, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


def stream_media_with_range(request, path: str):
    """
    Serve local media files with RFC 7233 HTTP Byte-Range (206 Partial Content) support
    so HTML5 <video> seeking, metadata preload, and loop playback avoid connection resets.

    :param request: Incoming HTTP GET/HEAD request optionally containing Range header.
    :param path: Relative path under MEDIA_ROOT.
    :return: HttpResponse/StreamingHttpResponse/FileResponse with Accept-Ranges header.
    :raises Http404: If path escapes MEDIA_ROOT or file does not exist.
    """
    media_root = getattr(settings, 'MEDIA_ROOT', None)
    if not media_root:
        raise Http404("Local media storage is not configured.")
    try:
        full_path = safe_join(str(media_root), path)
    except SuspiciousFileOperation as err:
        raise Http404("Invalid media path.") from err

    if not os.path.isfile(full_path):
        raise Http404("Media file not found.")

    file_size = os.path.getsize(full_path)
    content_type, _ = mimetypes.guess_type(full_path)
    content_type = content_type or 'application/octet-stream'

    range_header = request.META.get('HTTP_RANGE', '').strip()
    range_match = _RANGE_RE.match(range_header) if range_header else None

    if range_match:
        start = int(range_match.group(1))
        end_raw = range_match.group(2)
        end = int(end_raw) if end_raw else file_size - 1
        end = min(end, file_size - 1)
        if start >= file_size or start > end:
            resp = HttpResponse(status=416)
            resp['Content-Range'] = f'bytes */{file_size}'
            return resp

        length = end - start + 1
        response = StreamingHttpResponse(
            _iter_file_range(open(full_path, 'rb'), start, length),
            status=206,
            content_type=content_type,
        )
        response['Content-Length'] = str(length)
        response['Content-Range'] = f'bytes {start}-{end}/{file_size}'
    else:
        response = FileResponse(open(full_path, 'rb'), content_type=content_type)
        response['Content-Length'] = str(file_size)

    response['Accept-Ranges'] = 'bytes'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


urlpatterns = [
    # Django Admin Site
    path('admin/', admin.site.urls),

    # OpenAPI 3.0 Documentation & Swagger UI
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('api/docs/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
    path('api/redoc/', SpectacularRedocView.as_view(url_name='schema'), name='redoc'),

    # Modular Domain REST APIs (v1)
    path('api/v1/', include('apps.accounts.api.v1.urls')),
    path('api/v1/', include('apps.taxonomies.api.v1.urls')),
    path('api/v1/', include('apps.common.api.v1.urls')),
    path('api/v1/', include('apps.creators.api.v1.urls')),
    path('api/v1/', include('apps.businesses.api.v1.urls')),
    path('api/v1/', include('apps.campaigns.api.v1.urls')),
    path('api/v1/', include('apps.websites.api.v1.urls')),
    path('api/v1/', include('apps.billing.api.v1.urls')),
    path('api/v1/', include('apps.social_feed.api.v1.urls')),
]

# Range-capable media serving (active as fallback when S3/R2 CDN is disabled)
urlpatterns += [
    re_path(r'^media/(?P<path>.*)$', stream_media_with_range),
]

