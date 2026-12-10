"""
REST API v1 views for Cross-Portal Collab Posts, @Mention Search, Bookmarks, Public Explore Feed, and Admin Moderation.
"""

import uuid
from typing import Set

from django.core.exceptions import ValidationError
from django.db.models import Q
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.decorators import require_module_access
from apps.accounts.models import ModuleChoice
from apps.businesses.models import BusinessProfile, BusinessStatus
from apps.common.media_utils import build_presigned_upload_payload, persist_validated_media
from apps.creators.models import CreatorProfile, ProfileStatus
from apps.social_feed.api.v1.serializers import (
    AdminPostModerationSerializer,
    CollabInboxItemSerializer,
    PresignedUploadRequestSerializer,
    SocialPostCreateSerializer,
    SocialPostSerializer,
    SocialPostUpdateSerializer,
)
from apps.social_feed.models import PostModerationStatus, PostSave, SocialPost
from apps.social_feed.services import (
    _base_post_queryset,
    _resolve_author_identity,
    admin_moderate_post,
    create_social_post,
    get_collab_inbox_queryset,
    get_profile_posts_queryset,
    get_public_feed_queryset,
    increment_post_metric,
    report_social_post,
    respond_to_collab_invite,
    search_mention_targets,
    toggle_save_post,
)


class StandardFeedPagination(PageNumberPagination):
    """Standardized DRF pagination for Explore feeds, saved grids, and moderation queues."""

    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 50


def _resolve_saved_post_ids(user, post_objs) -> Set:
    """
    Prefetch the subset of post IDs bookmarked by the authenticated user to eliminate N+1 queries.

    :param user: Authenticated request.user or anonymous user.
    :param post_objs: List/page of SocialPost instances.
    :return: Set of saved SocialPost UUIDs.
    """
    if not user or not user.is_authenticated or not post_objs:
        return set()
    post_ids = [p.id for p in post_objs]
    return set(
        PostSave.objects.filter(
            user=user,
            post_id__in=post_ids,
            is_deleted=False,
        ).values_list('post_id', flat=True)
    )


class MentionSearchView(APIView):
    """
    Unified @mention and Collaborator autocomplete lookup across active Creators and Businesses.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        """
        Return matching @handles for caption mention tagging or Co-Author invitation selection.

        :param request: Authenticated HTTP request with query parameter 'q' and optional 'limit'.
        :return: 200 OK JSON list under 'results' matching Creators and Businesses.
        """
        query = request.query_params.get('q', '')
        try:
            limit = int(request.query_params.get('limit', 15))
        except (TypeError, ValueError):
            limit = 15

        results = search_mention_targets(query=query, limit=limit)
        return Response({'results': results}, status=status.HTTP_200_OK)


class FeedMediaUploadView(APIView):
    """
    Authenticated multipart media upload supporting Images (up to 10 MB) and unlimited-size Videos (unrestricted duration).
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        """
        Validate uploaded image/video bytes, store under server-generated UUID path, and return MediaAsset metadata.

        :param request: Authenticated multipart HTTP request with 'file' field.
        :return: 201 Created JSON with media_asset_id, url, media_type, and file_size_bytes.
        """
        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            return Response({'detail': "No file provided in 'file' field."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            media_asset = persist_validated_media(
                user=request.user,
                uploaded_file=uploaded_file,
                folder_prefix=f"posts/{request.user.id}",
                requested_file_type=request.data.get('file_type'),
                request=request,
                allow_pdf=False,
            )
        except ValidationError as err:
            detail = err.message if hasattr(err, 'message') else (err.messages[0] if err.messages else str(err))
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {
                'id': str(media_asset.id),
                'media_asset_id': str(media_asset.id),
                'url': media_asset.cdn_url,
                'file_name': media_asset.file_name,
                'media_type': 'VIDEO' if media_asset.file_type == 'VIDEO' else 'IMAGE',
                'file_type': media_asset.file_type,
                'file_size_bytes': media_asset.file_size_bytes,
            },
            status=status.HTTP_201_CREATED,
        )


class FeedMediaPresignView(APIView):
    """
    Generate S3/R2 presigned direct PUT URLs for unlimited-size video uploads when USE_S3=True,
    or signal multipart fallback endpoint in local development.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        """
        Validate requested upload filename/size and return direct upload instructions.

        :param request: Authenticated HTTP request with file_name, content_type, and file_size_bytes.
        :return: 200 OK upload instruction dictionary or 400 Validation Error.
        """
        serializer = PresignedUploadRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            payload = build_presigned_upload_payload(
                folder_prefix=f"posts/{request.user.id}",
                file_name=serializer.validated_data['file_name'],
                content_type=serializer.validated_data['content_type'],
                file_size_bytes=serializer.validated_data['file_size_bytes'],
            )
        except ValidationError as err:
            detail = err.message if hasattr(err, 'message') else (err.messages[0] if err.messages else str(err))
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

        return Response(payload, status=status.HTTP_200_OK)


class FeedMediaRegisterView(APIView):
    """
    Register an S3/R2 presigned direct-PUT uploaded media object as a verified MediaAsset record.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        """
        Validate uploaded object metadata and register MediaAsset owned by request.user.

        :param request: Authenticated POST with cdn_url, file_name, mime_type, file_size_bytes.
        :return: 201 Created JSON with media_asset_id, url, media_type, and file_size_bytes.
        """
        from django.conf import settings
        from apps.common.models import MediaAsset

        cdn_url = str(request.data.get('cdn_url') or request.data.get('url') or '').strip()
        file_name = str(request.data.get('file_name') or 'upload.bin').strip()[:200]
        mime_type = str(request.data.get('mime_type') or request.data.get('content_type') or 'application/octet-stream').strip()[:100]
        try:
            file_size_bytes = max(1, int(request.data.get('file_size_bytes') or 1))
        except (ValueError, TypeError):
            return Response({'detail': 'Invalid file_size_bytes.'}, status=status.HTTP_400_BAD_REQUEST)

        allowed_prefix = getattr(settings, 'MEDIA_URL', '/media/')
        if not cdn_url or (not cdn_url.startswith('https://') and not cdn_url.startswith(allowed_prefix)):
            return Response({'detail': 'Invalid media CDN URL.'}, status=status.HTTP_400_BAD_REQUEST)

        file_type = 'VIDEO' if mime_type.startswith('video/') else 'IMAGE'
        asset = MediaAsset.objects.create(
            uploader=request.user,
            file_name=file_name,
            file_type=file_type,
            file_size_bytes=file_size_bytes,
            cdn_url=cdn_url,
            mime_type=mime_type,
        )
        return Response(
            {
                'id': str(asset.id),
                'media_asset_id': str(asset.id),
                'url': asset.cdn_url,
                'file_name': asset.file_name,
                'media_type': file_type,
                'file_type': asset.file_type,
                'file_size_bytes': asset.file_size_bytes,
            },
            status=status.HTTP_201_CREATED,
        )


class SocialPostListCreateView(APIView):
    """
    Authenticated endpoint for Creator Hub & Business Suite users to list their authored/collab posts
    or publish a new Instagram-style Video/Image/Carousel showcase post.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        """
        Return paginated list of the authenticated user's authored and accepted collab posts.

        :param request: Authenticated HTTP request.
        :return: Paginated SocialPostSerializer collection.
        """
        try:
            author_role, creator, business = _resolve_author_identity(request.user)
        except ValidationError as err:
            detail = err.message if hasattr(err, 'message') else str(err)
            return Response({'detail': detail}, status=status.HTTP_403_FORBIDDEN)

        qs = get_profile_posts_queryset(creator=creator, business=business, public_only=False)
        paginator = StandardFeedPagination()
        page = paginator.paginate_queryset(qs, request)
        saved_ids = _resolve_saved_post_ids(request.user, page)
        serializer = SocialPostSerializer(
            page, many=True, context={'request': request, 'saved_post_ids': saved_ids}
        )
        return paginator.get_paginated_response(serializer.data)

    def post(self, request, *args, **kwargs):
        """
        Create a new SocialPost with media items, @mentions, and optional Co-Author Collab Invites.

        :param request: Authenticated HTTP request matching SocialPostCreateSerializer.
        :return: 201 Created serialized SocialPost or 400/403 on validation failure.
        """
        serializer = SocialPostCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            post = create_social_post(user=request.user, validated_data=serializer.validated_data)
        except ValidationError as err:
            detail = err.message if hasattr(err, 'message') else (err.messages[0] if err.messages else str(err))
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

        out = SocialPostSerializer(post, context={'request': request, 'saved_post_ids': set()})
        return Response(out.data, status=status.HTTP_201_CREATED)


class SocialPostDetailView(APIView):
    """
    Inspect, update caption/visibility, or soft-delete an authored SocialPost (owner-only mutations).
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, pk, *args, **kwargs):
        """
        Retrieve post details for the author or an invited collaborator.

        :param request: Authenticated HTTP request.
        :param pk: SocialPost UUID.
        :return: 200 OK serialized SocialPost or 404 Not Found.
        """
        post = _base_post_queryset().filter(id=pk).filter(
            Q(author_user=request.user)
            | Q(collaborators__target_user=request.user)
            | (Q(is_public=True) & ~Q(moderation_status=PostModerationStatus.REMOVED))
        ).distinct().first()
        if not post:
            return Response({'detail': 'Post not found.'}, status=status.HTTP_404_NOT_FOUND)

        saved_ids = _resolve_saved_post_ids(request.user, [post])
        return Response(
            SocialPostSerializer(post, context={'request': request, 'saved_post_ids': saved_ids}).data,
            status=status.HTTP_200_OK,
        )

    def patch(self, request, pk, *args, **kwargs):
        """
        Update caption or public visibility strictly for the owning author.

        :param request: Authenticated HTTP request matching SocialPostUpdateSerializer.
        :param pk: SocialPost UUID.
        :return: 200 OK updated SocialPost or 404 Not Found.
        """
        post = _base_post_queryset().filter(id=pk, author_user=request.user).first()
        if not post:
            return Response({'detail': 'Post not found or permission denied.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = SocialPostUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        update_fields = ['updated_at']
        if 'caption' in serializer.validated_data:
            post.caption = serializer.validated_data['caption'].strip()
            update_fields.append('caption')
        if 'is_public' in serializer.validated_data:
            post.is_public = serializer.validated_data['is_public']
            update_fields.append('is_public')
        if 'external_links' in serializer.validated_data:
            post.external_links = [
                {
                    'platform': str(l.get('platform', 'Website')).strip()[:60],
                    'label': str(l.get('label', '')).strip()[:80],
                    'url': str(l.get('url', '')).strip()[:500],
                }
                for l in serializer.validated_data['external_links']
            ]
            update_fields.append('external_links')

        post.save(update_fields=update_fields)
        saved_ids = _resolve_saved_post_ids(request.user, [post])
        return Response(
            SocialPostSerializer(post, context={'request': request, 'saved_post_ids': saved_ids}).data,
            status=status.HTTP_200_OK,
        )

    def delete(self, request, pk, *args, **kwargs):
        """
        Soft-delete an authored SocialPost strictly owned by request.user.

        :param request: Authenticated HTTP request.
        :param pk: SocialPost UUID.
        :return: 204 No Content on success, or 404 Not Found.
        """
        post = SocialPost.objects.filter(id=pk, author_user=request.user, is_deleted=False).first()
        if not post:
            return Response({'detail': 'Post not found or permission denied.'}, status=status.HTTP_404_NOT_FOUND)
        post.soft_delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CollabInboxListView(APIView):
    """
    List incoming Co-Author Collab Invites and @Mentions addressed to the authenticated Creator or Business.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        """
        Paginated list of incoming collab requests & caption mentions for the logged-in user.

        :param request: Authenticated HTTP request with optional 'relation_type' and 'status' filters.
        :return: Paginated CollabInboxItemSerializer response.
        """
        relation = request.query_params.get('relation_type')
        invite_status = request.query_params.get('status')
        qs = get_collab_inbox_queryset(request.user, relation_filter=relation, status_filter=invite_status)

        paginator = StandardFeedPagination()
        page = paginator.paginate_queryset(qs, request)
        posts = [item.post for item in page]
        saved_ids = _resolve_saved_post_ids(request.user, posts)
        serializer = CollabInboxItemSerializer(
            page, many=True, context={'request': request, 'saved_post_ids': saved_ids}
        )
        return paginator.get_paginated_response(serializer.data)


class CollabInviteRespondView(APIView):
    """
    Accept, decline, or remove a Co-Author Collab Invite sent by a partner Creator or Business.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, pk, *args, **kwargs):
        """
        Respond to an incoming collab tag ('ACCEPT', 'DECLINE', or 'REMOVE').

        :param request: Authenticated HTTP request with {'action': ...}.
        :param pk: SocialPost UUID.
        :return: 200 OK with updated invite_status, or 400 Bad Request.
        """
        action = request.data.get('action', '')
        try:
            collab = respond_to_collab_invite(user=request.user, post_id=str(pk), action=str(action))
        except ValidationError as err:
            detail = err.message if hasattr(err, 'message') else (err.messages[0] if err.messages else str(err))
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {
                'post_id': str(collab.post_id),
                'invite_status': collab.invite_status,
                'responded_at': collab.responded_at,
            },
            status=status.HTTP_200_OK,
        )


class SocialPostToggleSaveView(APIView):
    """
    Bookmark / Save or Unsave a SocialPost for the authenticated Creator or Business user.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, pk, *args, **kwargs):
        """
        Toggle saved bookmark status atomically on a post.

        :param request: Authenticated HTTP request.
        :param pk: SocialPost UUID.
        :return: 200 OK {'post_id', 'is_saved', 'saves_count'}.
        """
        try:
            result = toggle_save_post(user=request.user, post_id=str(pk))
        except ValidationError as err:
            detail = err.message if hasattr(err, 'message') else (err.messages[0] if err.messages else str(err))
            return Response({'detail': detail}, status=status.HTTP_404_NOT_FOUND)
        return Response(result, status=status.HTTP_200_OK)


class SavedPostListView(APIView):
    """
    List all SocialPosts bookmarked/saved by the authenticated Creator or Business user.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        """
        Return paginated list of bookmarked posts ordered by most recently saved.

        :param request: Authenticated HTTP request.
        :return: Paginated SocialPostSerializer collection.
        """
        saved_post_ids_ordered = list(
            PostSave.objects.filter(
                user=request.user,
                is_deleted=False,
                post__is_deleted=False,
                post__moderation_status=PostModerationStatus.ACTIVE,
            ).order_by('-created_at').values_list('post_id', flat=True)
        )
        qs = _base_post_queryset().filter(id__in=saved_post_ids_ordered)
        paginator = StandardFeedPagination()
        page = paginator.paginate_queryset(qs, request)
        serializer = SocialPostSerializer(
            page,
            many=True,
            context={'request': request, 'saved_post_ids': set(saved_post_ids_ordered)},
        )
        return paginator.get_paginated_response(serializer.data)


class SocialPostReportView(APIView):
    """
    Allow logged-in users to report unauthorized brand tags or policy-violating posts.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, pk, *args, **kwargs):
        """
        Create a PostReport for Admin Portal review.

        :param request: Authenticated HTTP request with 'reason' and optional 'details'.
        :param pk: SocialPost UUID.
        :return: 201 Created report ID or 400/404 error.
        """
        try:
            report = report_social_post(
                user=request.user,
                post_id=str(pk),
                reason=str(request.data.get('reason', '')),
                details=str(request.data.get('details', '')),
            )
        except ValidationError as err:
            detail = err.message if hasattr(err, 'message') else (err.messages[0] if err.messages else str(err))
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'id': str(report.id), 'status': report.status}, status=status.HTTP_201_CREATED)


class PublicFeedListView(APIView):
    """
    Public Explore & Reels discovery feed for kerala-creator-collab.
    Uses AllowAny strictly for unauthenticated marketplace browsing, protected by ScopedRateThrottle.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'public_feed'

    def get(self, request, *args, **kwargs):
        """
        List public ACTIVE showcase posts with filtering by type, collab_only, city, tag, q, and sort.

        :param request: Public HTTP request with optional filter query params.
        :return: Paginated SocialPostSerializer collection.
        """
        qs = get_public_feed_queryset(request.query_params)
        paginator = StandardFeedPagination()
        page = paginator.paginate_queryset(qs, request)
        saved_ids = _resolve_saved_post_ids(request.user, page)
        serializer = SocialPostSerializer(
            page, many=True, context={'request': request, 'saved_post_ids': saved_ids}
        )
        return paginator.get_paginated_response(serializer.data)


class PublicFeedDetailView(APIView):
    """
    Public single-post deep link endpoint (/post/:id).
    AllowAny justified for public showcase sharing, rate-limited with ScopedRateThrottle.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'public_feed'

    def get(self, request, pk, *args, **kwargs):
        """
        Fetch full details of a single public ACTIVE post.

        :param request: Public HTTP request.
        :param pk: SocialPost UUID.
        :return: 200 OK serialized SocialPost or 404 Not Found.
        """
        post = _base_post_queryset().filter(
            id=pk,
            is_public=True,
            moderation_status=PostModerationStatus.ACTIVE,
        ).first()
        if not post:
            return Response({'detail': 'Post not found.'}, status=status.HTTP_404_NOT_FOUND)

        saved_ids = _resolve_saved_post_ids(request.user, [post])
        return Response(
            SocialPostSerializer(post, context={'request': request, 'saved_post_ids': saved_ids}).data,
            status=status.HTTP_200_OK,
        )


class PublicPostMetricTrackView(APIView):
    """
    Public impression ('view'), outbound share ('share'), and anonymous save ('save'/'unsave') telemetry endpoint.
    AllowAny permitted so marketplace visitors persist reach and bookmark counts; throttled via public_feed scope.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'public_feed'

    def post(self, request, pk, *args, **kwargs):
        """
        Increment or decrement views_count, shares_count, or saves_count atomically.

        :param request: HTTP request with {'action': 'view' | 'share' | 'save' | 'unsave'}.
        :param pk: SocialPost UUID.
        :return: 200 OK updated counts or 400 Bad Request.
        """
        action = request.data.get('action', 'view')
        try:
            result = increment_post_metric(post_id=str(pk), metric=str(action))
        except ValidationError as err:
            detail = err.message if hasattr(err, 'message') else (err.messages[0] if err.messages else str(err))
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result, status=status.HTTP_200_OK)


class PublicCreatorPostsView(APIView):
    """
    Public profile posts + accepted collab posts grid for a creator (/creator/$slug).
    AllowAny justified for public creator showcase discovery, protected by ScopedRateThrottle.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'public_feed'

    def get(self, request, slug, *args, **kwargs):
        """
        Return paginated public posts & accepted collab posts authored or co-authored by creator slug/UUID.

        :param request: Public HTTP request.
        :param slug: Creator unique handle or UUID.
        :return: Paginated SocialPostSerializer collection or 404 Not Found.
        """
        clean_slug = (slug or '').strip().lstrip('@')
        creator_qs = CreatorProfile.objects.filter(status=ProfileStatus.ACTIVE, is_deleted=False)
        try:
            uid = uuid.UUID(clean_slug)
            creator = creator_qs.filter(Q(id=uid) | Q(handle__iexact=clean_slug)).first()
        except ValueError:
            creator = creator_qs.filter(handle__iexact=clean_slug).first()

        if not creator:
            return Response({'detail': 'Creator not found.'}, status=status.HTTP_404_NOT_FOUND)

        qs = get_profile_posts_queryset(creator=creator, public_only=True)
        paginator = StandardFeedPagination()
        page = paginator.paginate_queryset(qs, request)
        saved_ids = _resolve_saved_post_ids(request.user, page)
        serializer = SocialPostSerializer(
            page, many=True, context={'request': request, 'saved_post_ids': saved_ids}
        )
        return paginator.get_paginated_response(serializer.data)


class PublicBusinessShowcaseView(APIView):
    """
    Public brand profile + accepted Creator x Brand collab posts grid (/business/$slug).
    AllowAny justified for public marketplace discovery when clicking @brand mentions, throttled via public_feed.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'public_feed'

    def get(self, request, slug, *args, **kwargs):
        """
        Return public Business summary metadata along with paginated authored & accepted collab posts.

        :param request: Public HTTP request.
        :param slug: Business unique @handle or UUID.
        :return: Paginated response containing brand metadata and collab posts, or 404 Not Found.
        """
        clean_slug = (slug or '').strip().lstrip('@')
        biz_qs = BusinessProfile.objects.select_related('hq_location').filter(
            status=BusinessStatus.ACTIVE, is_deleted=False
        )
        try:
            uid = uuid.UUID(clean_slug)
            business = biz_qs.filter(Q(id=uid) | Q(handle__iexact=clean_slug)).first()
        except ValueError:
            business = biz_qs.filter(handle__iexact=clean_slug).first()

        if not business:
            return Response({'detail': 'Business showcase not found.'}, status=status.HTTP_404_NOT_FOUND)

        qs = get_profile_posts_queryset(business=business, public_only=True)
        paginator = StandardFeedPagination()
        page = paginator.paginate_queryset(qs, request)
        saved_ids = _resolve_saved_post_ids(request.user, page)
        serializer = SocialPostSerializer(
            page, many=True, context={'request': request, 'saved_post_ids': saved_ids}
        )

        response = paginator.get_paginated_response(serializer.data)
        response.data['business'] = {
            'id': str(business.id),
            'company_name': business.company_name,
            'handle': business.handle or '',
            'business_type': business.business_type,
            'about': business.about,
            'logo_url': business.logo_url or '',
            'city': business.hq_location.name if business.hq_location else '',
            'verified': business.verification_status == 'VERIFIED',
        }
        return response


class AdminSocialPostListView(APIView):
    """Admin Control Panel list of SocialPosts filterable by moderation_status."""

    permission_classes = [IsAuthenticated]

    @require_module_access(ModuleChoice.MEDIA, 'VIEW')
    def get(self, request, *args, **kwargs):
        """
        List all SocialPosts including flagged/removed posts for moderation triage.

        :param request: Authenticated Staff/SuperAdmin HTTP request.
        :return: Paginated AdminPostModerationSerializer collection.
        """
        qs = _base_post_queryset().order_by('-created_at')
        mod_status = (request.query_params.get('moderation_status') or '').strip().upper()
        if mod_status in {
            PostModerationStatus.ACTIVE,
            PostModerationStatus.FLAGGED,
            PostModerationStatus.REMOVED,
        }:
            qs = qs.filter(moderation_status=mod_status)

        paginator = StandardFeedPagination()
        page = paginator.paginate_queryset(qs, request)
        serializer = AdminPostModerationSerializer(page, many=True, context={'request': request})
        return paginator.get_paginated_response(serializer.data)


class AdminSocialPostDetailView(APIView):
    """Admin Control Panel endpoint to hide/restore or feature a SocialPost."""

    permission_classes = [IsAuthenticated]

    @require_module_access(ModuleChoice.MEDIA, 'MANAGE')
    def patch(self, request, pk, *args, **kwargs):
        """
        Moderate post visibility or featured state and record an immutable AuditLog entry.

        :param request: Authenticated Staff/SuperAdmin request with moderation_status or is_featured.
        :param pk: SocialPost UUID.
        :return: 200 OK updated AdminPostModerationSerializer or 400 Bad Request.
        """
        try:
            post = admin_moderate_post(
                admin_user=request.user,
                post_id=str(pk),
                moderation_status=request.data.get('moderation_status'),
                is_featured=request.data.get('is_featured'),
                note=str(request.data.get('note', '')),
                request=request,
            )
        except ValidationError as err:
            detail = err.message if hasattr(err, 'message') else (err.messages[0] if err.messages else str(err))
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            AdminPostModerationSerializer(post, context={'request': request}).data,
            status=status.HTTP_200_OK,
        )
