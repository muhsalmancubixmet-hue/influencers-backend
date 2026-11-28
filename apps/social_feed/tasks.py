"""
Asynchronous Celery tasks for social feed media processing, including video poster thumbnail generation
and web-optimized H.264 MP4 compression when OS ffmpeg is installed.
Adheres strictly to BACKEND_ENGINEERING_RULES.md standards with typed signatures and full docstrings.
"""

import logging
import os
import shutil
import subprocess
import tempfile

from celery import shared_task
from django.conf import settings
from django.core.files.base import File
from django.core.files.storage import default_storage

logger = logging.getLogger(__name__)

# Trigger background H.264 web optimization whenever an uploaded video exceeds 25 MB
COMPRESS_THRESHOLD_BYTES = 25 * 1024 * 1024


@shared_task(bind=True, max_retries=2, default_retry_delay=30)
def generate_video_poster_thumbnail_task(self, media_item_id: str) -> bool:
    """
    Extract a representative JPEG poster frame from an uploaded video PostMediaItem using OS ffmpeg,
    and optionally transcode oversized raw videos into fast-start H.264 MP4 format.

    Gracefully skips if ffmpeg is not installed on the worker host.

    :param self: Celery task instance for retry management.
    :param media_item_id: UUID string of the target PostMediaItem record.
    :return: True when a poster thumbnail or compressed asset was generated and saved, False when skipped.
    """
    from apps.social_feed.models import PostMediaItem

    # Step 1: Load media record and verify video target exists
    try:
        item = PostMediaItem.objects.filter(id=media_item_id, is_deleted=False).first()
    except (ValueError, TypeError):
        return False

    if not item or item.media_type != 'VIDEO' or not item.media_url:
        return False

    # Step 2: Check whether ffmpeg CLI binary exists in system PATH
    ffmpeg_bin = shutil.which('ffmpeg')
    if not ffmpeg_bin:
        logger.info('Skipping video poster/compression for %s: ffmpeg binary not found.', media_item_id)
        return False

    updated_any = False
    tmp_jpg_path = None
    tmp_mp4_path = None

    try:
        # Step 3: Extract poster JPEG frame at 00:00:01 if client did not already supply one
        if not item.thumbnail_url:
            with tempfile.NamedTemporaryFile(suffix='.jpg', delete=False) as tmp:
                tmp_jpg_path = tmp.name

            cmd = [
                ffmpeg_bin,
                '-y',
                '-ss',
                '00:00:01',
                '-i',
                item.media_url,
                '-vframes',
                '1',
                '-q:v',
                '4',
                tmp_jpg_path,
            ]
            result = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
            if result.returncode != 0 or not os.path.exists(tmp_jpg_path) or os.path.getsize(tmp_jpg_path) == 0:
                cmd[3] = '00:00:00'
                result = subprocess.run(cmd, capture_output=True, timeout=60, check=False)

            if result.returncode == 0 and os.path.exists(tmp_jpg_path) and os.path.getsize(tmp_jpg_path) > 0:
                poster_key = f"posters/{item.post_id}/{item.id}.jpg"
                with open(tmp_jpg_path, 'rb') as jpg_file:
                    saved_path = default_storage.save(poster_key, File(jpg_file))
                rel_or_abs_url = default_storage.url(saved_path)
                if str(rel_or_abs_url).startswith('http'):
                    item.thumbnail_url = rel_or_abs_url
                else:
                    api_base = getattr(settings, 'BACKEND_PUBLIC_URL', '').rstrip('/')
                    item.thumbnail_url = f"{api_base}{rel_or_abs_url}" if api_base else rel_or_abs_url
                updated_any = True

        # Step 4: Compress oversized videos (>25 MB) into fast-start H.264 MP4 when smaller than original
        if (item.file_size_bytes or 0) > COMPRESS_THRESHOLD_BYTES:
            with tempfile.NamedTemporaryFile(suffix='.mp4', delete=False) as tmp_vid:
                tmp_mp4_path = tmp_vid.name

            compress_cmd = [
                ffmpeg_bin,
                '-y',
                '-i',
                item.media_url,
                '-c:v',
                'libx264',
                '-crf',
                '24',
                '-preset',
                'fast',
                '-movflags',
                '+faststart',
                '-c:a',
                'aac',
                '-b:a',
                '128k',
                tmp_mp4_path,
            ]
            comp_res = subprocess.run(compress_cmd, capture_output=True, timeout=600, check=False)
            if (
                comp_res.returncode == 0
                and os.path.exists(tmp_mp4_path)
                and 0 < os.path.getsize(tmp_mp4_path) < (item.file_size_bytes or float('inf'))
            ):
                compressed_key = f"compressed/{item.post_id}/{item.id}.mp4"
                new_size = os.path.getsize(tmp_mp4_path)
                with open(tmp_mp4_path, 'rb') as vid_file:
                    saved_vid_path = default_storage.save(compressed_key, File(vid_file))
                vid_url = default_storage.url(saved_vid_path)
                if str(vid_url).startswith('http'):
                    item.media_url = vid_url
                else:
                    api_base = getattr(settings, 'BACKEND_PUBLIC_URL', '').rstrip('/')
                    item.media_url = f"{api_base}{vid_url}" if api_base else vid_url
                item.file_size_bytes = new_size
                updated_any = True

        if updated_any:
            item.save(update_fields=['thumbnail_url', 'media_url', 'file_size_bytes', 'updated_at'])

        return updated_any
    except Exception as exc:
        logger.warning('Video processing task skipped/failed for %s: %s', media_item_id, exc)
        return False
    finally:
        for path in (tmp_jpg_path, tmp_mp4_path):
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
