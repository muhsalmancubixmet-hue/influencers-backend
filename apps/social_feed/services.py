"""
Service layer for cross-portal Social Posts, bidirectional @mentions, Collab Invites, and Bookmarks.

Handles atomic post publishing, handle extraction, collaboration invite approvals,
save/bookmark toggling, impression/share counters, public Explore feed queries, and moderation.
"""

import re
import uuid
from typing import Dict, List, Optional, Tuple

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User, UserRole
from apps.businesses.models import BusinessProfile, BusinessStatus
from apps.campaigns.models import Campaign
from apps.common.api.v1.services import create_user_notification, record_audit_log
from apps.common.models import MediaAsset, NotificationKind
from apps.creators.models import CreatorProfile, ProfileStatus
from apps.social_feed.models import (
    AuthorRole,
    CollabInviteStatus,
    CollaboratorRelationType,
    PostCollaborator,
    PostMediaItem,
    PostModerationStatus,
    PostReport,
    PostReportStatus,
    PostSave,
    PostType,
    SocialPost,
)
from apps.taxonomies.models import Location

MENTION_PATTERN = re.compile(r'@([a-zA-Z0-9._-]{2,60})')
HASHTAG_PATTERN = re.compile(r'#([a-zA-Z0-9_]{2,50})')


def _resolve_author_identity(user: User) -> Tuple[str, Optional[CreatorProfile], Optional[BusinessProfile]]:
    """
    Resolve the portal author identity (CREATOR or BUSINESS) for an authenticated user.

    :param user: Authenticated User attempting to publish or respond to a post.
    :return: Tuple of (AuthorRole value, CreatorProfile or None, BusinessProfile or None).
    :raises ValidationError: When the user holds neither an active Creator nor Business profile.
    """
    creator = getattr(user, 'creator_profile', None)
    if creator and not creator.is_deleted and user.role == UserRole.CREATOR:
        return AuthorRole.CREATOR, creator, None

    business = getattr(user, 'business_profile', None)
    if business and not business.is_deleted and user.role == UserRole.BUSINESS:
        return AuthorRole.BUSINESS, None, business

    if creator and not creator.is_deleted:
        return AuthorRole.CREATOR, creator, None
    if business and not business.is_deleted:
        return AuthorRole.BUSINESS, None, business

    raise ValidationError('An active Creator or Business profile is required to publish posts.')


def _resolve_target_account_by_user_id(user_id_str: str) -> Optional[Tuple[User, str, Optional[CreatorProfile], Optional[BusinessProfile]]]:
    """
    Look up a taggable Creator or Business target account safely by User UUID.

    :param user_id_str: Target User UUID string.
    :return: Tuple of (User, AuthorRole, CreatorProfile|None, BusinessProfile|None) or None.
    """
    try:
        uid = uuid.UUID(str(user_id_str))
    except (ValueError, TypeError, AttributeError):
        return None

    user = User.objects.select_related('creator_profile', 'business_profile').filter(
        id=uid,
        is_active=True,
        is_deleted=False,
    ).first()
    if not user:
        return None

    creator = getattr(user, 'creator_profile', None)
    if creator and not creator.is_deleted and creator.status == ProfileStatus.ACTIVE:
        return user, AuthorRole.CREATOR, creator, None

    business = getattr(user, 'business_profile', None)
    if business and not business.is_deleted and business.status == BusinessStatus.ACTIVE:
        return user, AuthorRole.BUSINESS, None, business

    return None


def _resolve_target_account_by_handle(handle_str: str) -> Optional[Tuple[User, str, Optional[CreatorProfile], Optional[BusinessProfile]]]:
    """
    Resolve an @handle string from caption text to either a CreatorProfile or BusinessProfile.

    :param handle_str: Normalized handle without leading '@'.
    :return: Tuple of (User, AuthorRole, CreatorProfile|None, BusinessProfile|None) or None.
    """
    clean = (handle_str or '').strip().lstrip('@').lower()
    if not clean:
        return None

    creator = CreatorProfile.objects.select_related('user').filter(
        handle__iexact=clean,
        status=ProfileStatus.ACTIVE,
        is_deleted=False,
        user__is_active=True,
        user__is_deleted=False,
    ).first()
    if creator:
        return creator.user, AuthorRole.CREATOR, creator, None

    business = BusinessProfile.objects.select_related('user').filter(
        handle__iexact=clean,
        status=BusinessStatus.ACTIVE,
        is_deleted=False,
        user__is_active=True,
        user__is_deleted=False,
    ).first()
    if business:
        return business.user, AuthorRole.BUSINESS, None, business

    return None


def search_mention_targets(query: str, limit: int = 15) -> List[Dict]:
    """
    Search active Creators and Businesses by @handle or display/company name for @mention autocomplete.

    :param query: Search prefix typed after '@' in post caption or collab picker.
    :param limit: Maximum combined suggestions returned (capped at 25).
    :return: List of uniform mention target dictionaries across CREATOR and BUSINESS portals.
    """
    clean_q = (query or '').strip().lstrip('@')
    capped_limit = max(1, min(int(limit or 15), 25))
    half = max(1, capped_limit // 2)

    creators_qs = CreatorProfile.objects.select_related('user').filter(
        status=ProfileStatus.ACTIVE,
        is_deleted=False,
        user__is_active=True,
        user__is_deleted=False,
    )
    businesses_qs = BusinessProfile.objects.select_related('user').filter(
        status=BusinessStatus.ACTIVE,
        is_deleted=False,
        user__is_active=True,
        user__is_deleted=False,
    )

    if clean_q:
        creators_qs = creators_qs.filter(
            Q(handle__icontains=clean_q) | Q(display_name__icontains=clean_q)
        )
        businesses_qs = businesses_qs.filter(
            Q(handle__icontains=clean_q) | Q(company_name__icontains=clean_q)
        )

    results: List[Dict] = []

    for c in creators_qs.order_by('-created_at')[:half]:
        results.append({
            'user_id': str(c.user_id),
            'profile_id': str(c.id),
            'role': AuthorRole.CREATOR,
            'handle': c.handle,
            'display_name': c.display_name,
            'avatar_url': c.photo_url or '',
            'verified': c.verification_status == 'VERIFIED',
        })

    for b in businesses_qs.order_by('-created_at')[:capped_limit - len(results)]:
        results.append({
            'user_id': str(b.user_id),
            'profile_id': str(b.id),
            'role': AuthorRole.BUSINESS,
            'handle': b.handle or '',
            'display_name': b.company_name,
            'avatar_url': b.logo_url or '',
            'verified': b.verification_status == 'VERIFIED',
        })

    return results[:capped_limit]


def _get_author_display_label(author_role: str, creator: Optional[CreatorProfile], business: Optional[BusinessProfile]) -> str:
    """
    Build a concise human-readable author handle label for notification messages.

    :param author_role: AuthorRole value.
    :param creator: Optional CreatorProfile instance.
    :param business: Optional BusinessProfile instance.
    :return: Handle or company name string.
    """
    if author_role == AuthorRole.CREATOR and creator:
        return f"@{creator.handle}"
    if author_role == AuthorRole.BUSINESS and business:
        return f"@{business.handle}" if business.handle else business.company_name
    return "Partner Account"


@transaction.atomic
def create_social_post(*, user: User, validated_data: Dict) -> SocialPost:
    """
    Publish a new SocialPost from Creator Hub or Business Suite with media slides,
    caption @mentions, and bidirectional Co-Author Collab Invites.

    :param user: Authenticated Creator or Business user authoring the post.
    :param validated_data: Validated payload dictionary from SocialPostCreateSerializer.
    :return: Created SocialPost instance with prefetched media and collaborator relations.
    :raises ValidationError: When author profile, media items, location, or campaign links are invalid.
    """
    # Step 1: Verify author tenant identity (Creator or Business)
    author_role, creator_profile, business_profile = _resolve_author_identity(user)

    caption = (validated_data.get('caption') or '').strip()
    media_items = validated_data.get('media_items') or []
    if not media_items:
        raise ValidationError('At least one image or video attachment is required.')

    # Step 2: Derive accurate post layout classification from actual media slides
    requested_type = validated_data.get('post_type') or PostType.IMAGE
    first_slide = media_items[0]
    first_media_type = (first_slide.get('media_type') or 'IMAGE').upper()
    if first_slide.get('media_asset_id'):
        first_asset = MediaAsset.objects.filter(
            id=first_slide['media_asset_id'],
            uploader=user,
            is_deleted=False,
        ).only('file_type').first()
        if first_asset and first_asset.file_type == 'VIDEO':
            first_media_type = 'VIDEO'
        elif first_asset and first_asset.file_type == 'IMAGE':
            first_media_type = 'IMAGE'

    if len(media_items) > 1:
        post_type = PostType.CAROUSEL
    elif first_media_type == 'VIDEO':
        post_type = requested_type if requested_type in {PostType.REEL, PostType.VIDEO} else PostType.REEL
    else:
        post_type = PostType.IMAGE

    # Step 3: Resolve optional taxonomy location and verified campaign reference
    location_obj = None
    location_id = validated_data.get('location_id')
    if location_id:
        location_obj = Location.objects.filter(id=location_id, is_deleted=False).first()

    campaign_obj = None
    linked_campaign_id = validated_data.get('linked_campaign_id')
    if linked_campaign_id:
        campaign_obj = Campaign.objects.filter(id=linked_campaign_id, is_deleted=False).first()
        if not campaign_obj:
            raise ValidationError("Linked campaign does not exist.")
        is_owner_biz = bool(business_profile and campaign_obj.business_id == business_profile.id)
        is_accepted_creator = bool(
            creator_profile
            and campaign_obj.bids.filter(
                creator=creator_profile,
                status__in=['ACCEPTED', 'SHORTLISTED'],
                is_deleted=False,
            ).exists()
        )
        if not (is_owner_biz or is_accepted_creator):
            raise ValidationError("You do not have permission to link this campaign to a post.")

    # Step 4: Parse unique lowercase hashtags from caption text
    hashtags = []
    seen_tags = set()
    for tag in HASHTAG_PATTERN.findall(caption):
        low = tag.lower()
        if low not in seen_tags:
            seen_tags.add(low)
            hashtags.append(low)

    # Step 4.5: Normalize validated external platform links
    raw_links = validated_data.get('external_links') or []
    clean_links = [
        {
            'platform': str(link.get('platform', 'Website')).strip()[:60],
            'label': str(link.get('label', '')).strip()[:80],
            'url': str(link.get('url', '')).strip()[:500],
        }
        for link in raw_links
        if isinstance(link, dict) and link.get('url')
    ]

    # Step 5: Persist root SocialPost entity
    post = SocialPost.objects.create(
        author_user=user,
        author_role=author_role,
        creator_profile=creator_profile,
        business_profile=business_profile,
        post_type=post_type,
        caption=caption,
        hashtags=hashtags,
        external_links=clean_links,
        location=location_obj,
        linked_campaign=campaign_obj,
        is_public=bool(validated_data.get('is_public', True)),
        moderation_status=PostModerationStatus.ACTIVE,
    )

    # Step 6: Persist ordered PostMediaItem records linking validated MediaAssets when supplied
    for idx, slide in enumerate(media_items):
        asset_obj = None
        asset_id = slide.get('media_asset_id')
        if asset_id:
            asset_obj = MediaAsset.objects.filter(
                id=asset_id,
                uploader=user,
                is_deleted=False,
            ).first()
        media_url = asset_obj.cdn_url if asset_obj else slide.get('media_url')
        file_size = asset_obj.file_size_bytes if asset_obj else int(slide.get('file_size_bytes') or 0)
        media_type = slide.get('media_type') or ('VIDEO' if asset_obj and asset_obj.file_type == 'VIDEO' else 'IMAGE')

        media_item = PostMediaItem.objects.create(
            post=post,
            media_asset=asset_obj,
            media_type=media_type,
            media_url=media_url,
            thumbnail_url=slide.get('thumbnail_url') or '',
            aspect_ratio=slide.get('aspect_ratio') or ('9:16' if post_type == PostType.REEL else '4:5'),
            file_size_bytes=file_size,
            duration_seconds=slide.get('duration_seconds'),
            order=idx,
        )

        # Enqueue background ffmpeg poster thumbnail generation for videos cleanly after DB commit
        if media_type == 'VIDEO' and not media_item.thumbnail_url:
            item_id_str = str(media_item.id)

            def _enqueue_poster(target_id: str = item_id_str) -> None:
                try:
                    from apps.social_feed.tasks import generate_video_poster_thumbnail_task
                    generate_video_poster_thumbnail_task.delay(target_id)
                except Exception:
                    pass

            transaction.on_commit(_enqueue_poster)

    author_label = _get_author_display_label(author_role, creator_profile, business_profile)

    # Step 7: Persist explicit Co-Author Collab Invites (require ACCEPT before profile mirroring)
    invited_user_ids = set()
    for target_uid in validated_data.get('collaborator_user_ids') or []:
        resolved = _resolve_target_account_by_user_id(str(target_uid))
        if not resolved:
            continue
        target_user, target_role, target_creator, target_business = resolved
        if target_user.id == user.id or target_user.id in invited_user_ids:
            continue
        invited_user_ids.add(target_user.id)

        PostCollaborator.objects.create(
            post=post,
            target_user=target_user,
            target_role=target_role,
            creator_profile=target_creator,
            business_profile=target_business,
            relation_type=CollaboratorRelationType.COLLAB_INVITE,
            invite_status=CollabInviteStatus.PENDING,
        )
        create_user_notification(
            recipient=target_user,
            title=f"Collab Invite from {author_label}",
            message=f"{author_label} invited you to collaborate on a {post_type.lower()} showcase post. Accept to feature it on your profile.",
            kind=NotificationKind.CAMPAIGN,
        )

    # Step 8: Resolve explicit mentions + caption @handle mentions (immediately accepted on Mentions tab)
    mentioned_user_ids = set()
    mention_candidates = []

    for target_uid in validated_data.get('mention_user_ids') or []:
        resolved = _resolve_target_account_by_user_id(str(target_uid))
        if resolved:
            mention_candidates.append(resolved)

    for raw_handle in MENTION_PATTERN.findall(caption):
        resolved = _resolve_target_account_by_handle(raw_handle)
        if resolved:
            mention_candidates.append(resolved)

    for target_user, target_role, target_creator, target_business in mention_candidates:
        if target_user.id == user.id or target_user.id in mentioned_user_ids:
            continue
        mentioned_user_ids.add(target_user.id)

        PostCollaborator.objects.create(
            post=post,
            target_user=target_user,
            target_role=target_role,
            creator_profile=target_creator,
            business_profile=target_business,
            relation_type=CollaboratorRelationType.MENTION,
            invite_status=CollabInviteStatus.ACCEPTED,
            responded_at=timezone.now(),
        )
        if target_user.id not in invited_user_ids:
            create_user_notification(
                recipient=target_user,
                title=f"{author_label} mentioned you in a post",
                message=f"{author_label} tagged you in a {post_type.lower()} post caption.",
                kind=NotificationKind.CAMPAIGN,
            )

    return SocialPost.objects.select_related(
        'author_user', 'creator_profile', 'business_profile', 'location', 'linked_campaign'
    ).prefetch_related('media_items', 'collaborators__creator_profile', 'collaborators__business_profile').get(id=post.id)


@transaction.atomic
def respond_to_collab_invite(*, user: User, post_id: str, action: str) -> PostCollaborator:
    """
    Accept, decline, or remove a Co-Author Collab Invite targeting the authenticated Creator or Business.

    :param user: Authenticated target collaborator user responding to the invite.
    :param post_id: UUID string of the SocialPost containing the invite.
    :param action: Action verb ('ACCEPT', 'DECLINE', or 'REMOVE').
    :return: Updated PostCollaborator instance.
    :raises ValidationError: When no valid collab invite exists or action is invalid.
    """
    normalized = (action or '').strip().upper()
    action_map = {
        'ACCEPT': CollabInviteStatus.ACCEPTED,
        'DECLINE': CollabInviteStatus.DECLINED,
        'REMOVE': CollabInviteStatus.REMOVED,
    }
    if normalized not in action_map:
        raise ValidationError("Action must be 'ACCEPT', 'DECLINE', or 'REMOVE'.")

    collab = PostCollaborator.objects.select_for_update().select_related(
        'post', 'post__author_user', 'creator_profile', 'business_profile'
    ).filter(
        post_id=post_id,
        target_user=user,
        relation_type=CollaboratorRelationType.COLLAB_INVITE,
        is_deleted=False,
        post__is_deleted=False,
    ).first()

    if not collab:
        raise ValidationError('Collaboration invitation not found for your account.')

    collab.invite_status = action_map[normalized]
    collab.responded_at = timezone.now()
    collab.save(update_fields=['invite_status', 'responded_at', 'updated_at'])

    responder_label = _get_author_display_label(
        collab.target_role, collab.creator_profile, collab.business_profile
    )
    if normalized == 'ACCEPT':
        create_user_notification(
            recipient=collab.post.author_user,
            title=f"{responder_label} accepted your Collab Post!",
            message=f"{responder_label} accepted your collaboration tag. The post now appears on both profiles.",
            kind=NotificationKind.CAMPAIGN,
        )

    return collab


@transaction.atomic
def toggle_save_post(*, user: User, post_id: str) -> Dict:
    """
    Bookmark or unbookmark a SocialPost atomically using row-level locking on saves_count.

    :param user: Authenticated user toggling saved status.
    :param post_id: UUID string of the target SocialPost.
    :return: Dictionary containing {'post_id': str, 'is_saved': bool, 'saves_count': int}.
    :raises ValidationError: When the post does not exist or is removed.
    """
    # Step 1: Lock post row so concurrent bookmark requests never corrupt saves_count
    post = SocialPost.objects.select_for_update().filter(
        id=post_id,
        is_deleted=False,
        moderation_status=PostModerationStatus.ACTIVE,
    ).first()
    if not post:
        raise ValidationError('Post not found.')

    # Step 2: Check existing non-deleted save link
    existing_save = PostSave.objects.filter(post=post, user=user, is_deleted=False).first()
    if existing_save:
        existing_save.soft_delete()
        is_saved = False
    else:
        soft_deleted = PostSave.objects.filter(post=post, user=user, is_deleted=True).first()
        if soft_deleted:
            soft_deleted.restore()
        else:
            PostSave.objects.create(post=post, user=user)
        is_saved = True

    # Step 3: Recompute exact active saves count from authoritative PostSave rows
    exact_count = PostSave.objects.filter(post=post, is_deleted=False).count()
    post.saves_count = exact_count
    post.save(update_fields=['saves_count', 'updated_at'])

    return {
        'post_id': str(post.id),
        'is_saved': is_saved,
        'saves_count': exact_count,
    }


@transaction.atomic
def increment_post_metric(*, post_id: str, metric: str) -> Dict:
    """
    Atomically update public impression ('view'), outbound 'share', or anonymous 'save'/'unsave'
    counter on an active post using row locking to preserve consistency.

    :param post_id: UUID string of the target SocialPost.
    :param metric: Counter keyword ('view', 'share', 'save', or 'unsave').
    :return: Dictionary containing updated views_count, shares_count, and saves_count.
    :raises ValidationError: When metric keyword is unsupported or post is unavailable.
    """
    clean_metric = (metric or '').strip().lower()
    if clean_metric not in {'view', 'share', 'save', 'unsave'}:
        raise ValidationError("Metric must be 'view', 'share', 'save', or 'unsave'.")

    # Step 1: Lock target SocialPost row atomically while computing delta
    post = SocialPost.objects.select_for_update().filter(
        id=post_id,
        is_deleted=False,
        moderation_status=PostModerationStatus.ACTIVE,
    ).first()
    if not post:
        raise ValidationError('Post not found.')

    # Step 2: Apply counter mutation on the locked row (clamping unsave at 0)
    if clean_metric == 'view':
        post.views_count += 1
        post.save(update_fields=['views_count', 'updated_at'])
    elif clean_metric == 'share':
        post.shares_count += 1
        post.save(update_fields=['shares_count', 'updated_at'])
    elif clean_metric == 'save':
        post.saves_count += 1
        post.save(update_fields=['saves_count', 'updated_at'])
    else:
        post.saves_count = max(0, post.saves_count - 1)
        post.save(update_fields=['saves_count', 'updated_at'])

    return {
        'post_id': str(post.id),
        'views_count': post.views_count,
        'shares_count': post.shares_count,
        'saves_count': post.saves_count,
    }


def _base_post_queryset():
    """
    Shared optimized queryset preloading author profiles, media slides, and collaborators.

    :return: Django QuerySet for active SocialPost records.
    """
    return SocialPost.objects.select_related(
        'author_user',
        'creator_profile',
        'business_profile',
        'location',
        'linked_campaign',
    ).prefetch_related(
        'media_items',
        'collaborators__creator_profile',
        'collaborators__business_profile',
    ).filter(is_deleted=False)


def get_public_feed_queryset(query_params: Dict):
    """
    Return filtered queryset for the public kerala-creator-collab Explore & Reels feed.

    :param query_params: Request query parameters supporting type, collab_only, city, tag, q, and sort.
    :return: Filtered QuerySet of public ACTIVE SocialPost records.
    """
    qs = _base_post_queryset().filter(
        is_public=True,
        moderation_status=PostModerationStatus.ACTIVE,
    )

    post_type = (query_params.get('type') or '').strip().upper()
    if post_type in {PostType.IMAGE, PostType.VIDEO, PostType.REEL, PostType.CAROUSEL}:
        qs = qs.filter(post_type=post_type)

    collab_only = (query_params.get('collab_only') or '').strip().lower()
    if collab_only in {'true', '1', 'yes'}:
        qs = qs.filter(
            collaborators__relation_type=CollaboratorRelationType.COLLAB_INVITE,
            collaborators__invite_status=CollabInviteStatus.ACCEPTED,
            collaborators__is_deleted=False,
        ).distinct()

    city = (query_params.get('city') or '').strip()
    if city:
        qs = qs.filter(
            Q(location__name__icontains=city) | Q(location__parent__name__icontains=city)
        )

    tag = (query_params.get('tag') or '').strip().lstrip('#').lower()
    if tag:
        qs = qs.filter(caption__icontains=f"#{tag}")

    search = (query_params.get('q') or '').strip()
    if search:
        qs = qs.filter(
            Q(caption__icontains=search)
            | Q(creator_profile__display_name__icontains=search)
            | Q(creator_profile__handle__icontains=search)
            | Q(business_profile__company_name__icontains=search)
            | Q(business_profile__handle__icontains=search)
        )

    sort = (query_params.get('sort') or '').strip().lower()
    if sort == 'trending':
        return qs.order_by('-is_featured', '-saves_count', '-views_count', '-created_at')
    return qs.order_by('-is_featured', '-created_at')


def get_profile_posts_queryset(*, creator: Optional[CreatorProfile] = None, business: Optional[BusinessProfile] = None, public_only: bool = True):
    """
    Retrieve authored posts PLUS accepted Co-Author Collab posts mirrored onto a Creator or Business grid.

    :param creator: Target CreatorProfile (mutually exclusive with business).
    :param business: Target BusinessProfile (mutually exclusive with creator).
    :param public_only: Restrict results strictly to public ACTIVE posts when True.
    :return: Distinct ordered QuerySet of SocialPost objects.
    """
    qs = _base_post_queryset()
    if public_only:
        qs = qs.filter(is_public=True, moderation_status=PostModerationStatus.ACTIVE)

    if creator is not None:
        return qs.filter(
            Q(creator_profile=creator)
            | Q(
                collaborators__creator_profile=creator,
                collaborators__relation_type=CollaboratorRelationType.COLLAB_INVITE,
                collaborators__invite_status=CollabInviteStatus.ACCEPTED,
                collaborators__is_deleted=False,
            )
        ).distinct().order_by('-created_at')

    if business is not None:
        return qs.filter(
            Q(business_profile=business)
            | Q(
                collaborators__business_profile=business,
                collaborators__relation_type=CollaboratorRelationType.COLLAB_INVITE,
                collaborators__invite_status=CollabInviteStatus.ACCEPTED,
                collaborators__is_deleted=False,
            )
        ).distinct().order_by('-created_at')

    return qs.none()


def get_collab_inbox_queryset(user: User, relation_filter: Optional[str] = None, status_filter: Optional[str] = None):
    """
    Retrieve incoming Collab Invites and @Mentions addressed to the authenticated Creator or Business.

    :param user: Authenticated target user.
    :param relation_filter: Optional filter ('MENTION' or 'COLLAB_INVITE').
    :param status_filter: Optional invite status filter ('PENDING', 'ACCEPTED', 'DECLINED').
    :return: QuerySet of PostCollaborator rows with preloaded posts.
    """
    qs = PostCollaborator.objects.select_related(
        'post',
        'post__author_user',
        'post__creator_profile',
        'post__business_profile',
        'post__location',
        'creator_profile',
        'business_profile',
    ).prefetch_related('post__media_items').filter(
        target_user=user,
        is_deleted=False,
        post__is_deleted=False,
        post__moderation_status=PostModerationStatus.ACTIVE,
    )

    if relation_filter:
        qs = qs.filter(relation_type=relation_filter.upper())
    if status_filter:
        qs = qs.filter(invite_status=status_filter.upper())

    return qs.order_by('-created_at')


@transaction.atomic
def report_social_post(*, user: User, post_id: str, reason: str, details: str = '') -> PostReport:
    """
    Record a safety or unauthorized-tag report against a SocialPost for Admin moderation triage.

    :param user: Authenticated reporter user.
    :param post_id: Target SocialPost UUID string.
    :param reason: Standardized moderation reason string.
    :param details: Optional supporting context text.
    :return: Created PostReport record.
    :raises ValidationError: When post does not exist or reason is blank.
    """
    post = SocialPost.objects.filter(id=post_id, is_deleted=False).first()
    if not post:
        raise ValidationError('Post not found.')
    clean_reason = (reason or '').strip()
    if not clean_reason:
        raise ValidationError('Report reason is required.')

    report = PostReport.objects.create(
        post=post,
        reporter=user,
        reason=clean_reason[:100],
        details=(details or '').strip(),
        status=PostReportStatus.OPEN,
    )
    if post.moderation_status == PostModerationStatus.ACTIVE:
        post.moderation_status = PostModerationStatus.FLAGGED
        post.save(update_fields=['moderation_status', 'updated_at'])
    return report


@transaction.atomic
def admin_moderate_post(
    *,
    admin_user: User,
    post_id: str,
    moderation_status: Optional[str] = None,
    is_featured: Optional[bool] = None,
    note: str = '',
    request=None,
) -> SocialPost:
    """
    Update moderation visibility or Featured status of a SocialPost and record an AuditLog entry.

    :param admin_user: Authenticated Staff or Super Admin user executing moderation.
    :param post_id: Target SocialPost UUID string.
    :param moderation_status: Optional new PostModerationStatus ('ACTIVE', 'FLAGGED', 'REMOVED').
    :param is_featured: Optional boolean toggling featured spotlight in Explore feed.
    :param note: Optional administrative justification recorded in AuditLog.
    :param request: Optional DRF request for forensic IP/User-Agent capture.
    :return: Updated SocialPost instance.
    :raises ValidationError: When post does not exist or moderation_status is invalid.
    """
    post = SocialPost.objects.select_for_update().filter(id=post_id, is_deleted=False).first()
    if not post:
        raise ValidationError('Post not found.')

    update_fields = ['updated_at']
    if moderation_status is not None:
        normalized = str(moderation_status).strip().upper()
        if normalized not in {
            PostModerationStatus.ACTIVE,
            PostModerationStatus.FLAGGED,
            PostModerationStatus.REMOVED,
        }:
            raise ValidationError("Invalid moderation_status value.")
        post.moderation_status = normalized
        update_fields.append('moderation_status')
        if normalized == PostModerationStatus.REMOVED:
            PostReport.objects.filter(post=post, status=PostReportStatus.OPEN).update(
                status=PostReportStatus.ACTIONED
            )
        elif normalized == PostModerationStatus.ACTIVE:
            PostReport.objects.filter(post=post, status=PostReportStatus.OPEN).update(
                status=PostReportStatus.DISMISSED
            )

    if is_featured is not None:
        post.is_featured = bool(is_featured)
        update_fields.append('is_featured')

    post.save(update_fields=update_fields)

    record_audit_log(
        admin=admin_user,
        action='MODERATE_SOCIAL_POST',
        entity='SocialPost',
        entity_id=str(post.id),
        request=request,
        reason=note or f"Set moderation_status={post.moderation_status}, is_featured={post.is_featured}",
    )
    return post
