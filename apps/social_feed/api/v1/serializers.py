"""
DRF input/output serializers for cross-portal Social Posts, Mentions, Collab Invites, and Bookmarks.
"""

from rest_framework import serializers

from apps.social_feed.models import (
    AuthorRole,
    CollabInviteStatus,
    CollaboratorRelationType,
    PostCollaborator,
    PostMediaItem,
    PostReport,
    PostSave,
    PostType,
    SocialPost,
)


class PostMediaInputSerializer(serializers.Serializer):
    """Input validation schema for each image or video slide inside a post creation payload."""

    media_asset_id = serializers.UUIDField(required=False, allow_null=True)
    media_type = serializers.ChoiceField(choices=['IMAGE', 'VIDEO'], required=False, default='IMAGE')
    media_url = serializers.URLField(required=False, max_length=500, allow_blank=True)
    thumbnail_url = serializers.URLField(required=False, max_length=500, allow_blank=True)
    aspect_ratio = serializers.CharField(required=False, max_length=16, default='4:5')
    file_size_bytes = serializers.IntegerField(required=False, min_value=0, default=0)
    duration_seconds = serializers.IntegerField(required=False, allow_null=True, min_value=0)

    def validate(self, attrs):
        """
        Require either an uploaded MediaAsset UUID or a validated storage URL per media slide.

        :param attrs: Candidate slide field dictionary.
        :return: Validated attribute dictionary.
        :raises serializers.ValidationError: When both media_asset_id and media_url are absent.
        """
        if not attrs.get('media_asset_id') and not attrs.get('media_url'):
            raise serializers.ValidationError('Each media item requires media_asset_id or media_url.')
        return attrs


class ExternalLinkInputSerializer(serializers.Serializer):
    """Input validation for external platform destination links attached to a showcase post."""

    platform = serializers.CharField(max_length=60)
    label = serializers.CharField(required=False, allow_blank=True, max_length=80, default='')
    url = serializers.URLField(max_length=500)

    def validate_url(self, value: str) -> str:
        """
        Enforce safe http/https URL schemes to prevent javascript: or data: URI injection.

        :param value: Candidate external destination URL.
        :return: Trimmed safe URL string.
        :raises serializers.ValidationError: If scheme is not http or https.
        """
        clean = (value or '').strip()
        if not (clean.startswith('https://') or clean.startswith('http://')):
            raise serializers.ValidationError('External platform link URL must start with https:// or http://.')
        return clean


class SocialPostCreateSerializer(serializers.Serializer):
    """Input contract for creating a cross-portal Image, Video, Reel, or Carousel showcase post."""

    post_type = serializers.ChoiceField(choices=PostType.choices, required=False, default=PostType.IMAGE)
    caption = serializers.CharField(required=False, allow_blank=True, max_length=2200, default='')
    location_id = serializers.UUIDField(required=False, allow_null=True)
    linked_campaign_id = serializers.UUIDField(required=False, allow_null=True)
    is_public = serializers.BooleanField(required=False, default=True)
    media_items = PostMediaInputSerializer(many=True, min_length=1, max_length=10)
    external_links = ExternalLinkInputSerializer(many=True, required=False, default=list, max_length=12)
    collaborator_user_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=10,
    )
    mention_user_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=20,
    )


class SocialPostUpdateSerializer(serializers.Serializer):
    """Input contract allowing the author to edit caption, visibility, or external links."""

    caption = serializers.CharField(required=False, allow_blank=True, max_length=2200)
    is_public = serializers.BooleanField(required=False)
    external_links = ExternalLinkInputSerializer(many=True, required=False, max_length=12)


class PostMediaItemSerializer(serializers.ModelSerializer):
    """Read serializer for ordered media attachments rendered in Explore feed and profile grids."""

    class Meta:
        model = PostMediaItem
        fields = [
            'id',
            'media_type',
            'media_url',
            'thumbnail_url',
            'aspect_ratio',
            'file_size_bytes',
            'duration_seconds',
            'order',
        ]


def _serialize_actor_card(role: str, creator_profile, business_profile, fallback_user) -> dict:
    """
    Build a consistent public author/collaborator profile summary across Creator & Business roles.

    :param role: AuthorRole ('CREATOR' or 'BUSINESS').
    :param creator_profile: Linked CreatorProfile or None.
    :param business_profile: Linked BusinessProfile or None.
    :param fallback_user: Fallback User record.
    :return: Dictionary containing user_id, role, handle, display_name, avatar_url, and verified flag.
    """
    if role == AuthorRole.CREATOR and creator_profile:
        return {
            'user_id': str(creator_profile.user_id),
            'profile_id': str(creator_profile.id),
            'role': AuthorRole.CREATOR,
            'handle': creator_profile.handle,
            'display_name': creator_profile.display_name,
            'avatar_url': creator_profile.photo_url or '',
            'verified': creator_profile.verification_status == 'VERIFIED',
            'profile_path': f"/creator/{creator_profile.handle}",
        }
    if role == AuthorRole.BUSINESS and business_profile:
        handle_val = business_profile.handle or str(business_profile.id)
        return {
            'user_id': str(business_profile.user_id),
            'profile_id': str(business_profile.id),
            'role': AuthorRole.BUSINESS,
            'handle': business_profile.handle or '',
            'display_name': business_profile.company_name,
            'avatar_url': business_profile.logo_url or '',
            'verified': business_profile.verification_status == 'VERIFIED',
            'profile_path': f"/business/{handle_val}",
        }
    return {
        'user_id': str(fallback_user.id) if fallback_user else '',
        'profile_id': '',
        'role': role,
        'handle': '',
        'display_name': 'Partner',
        'avatar_url': '',
        'verified': False,
        'profile_path': '',
    }


class PostCollaboratorSerializer(serializers.ModelSerializer):
    """Read serializer exposing target identity card, link kind, and collab approval status."""

    target = serializers.SerializerMethodField()

    class Meta:
        model = PostCollaborator
        fields = [
            'id',
            'relation_type',
            'invite_status',
            'responded_at',
            'target',
        ]

    def get_target(self, obj: PostCollaborator) -> dict:
        """
        Return normalized public profile card for the mentioned or collaborating user.

        :param obj: PostCollaborator instance.
        :return: Actor profile dictionary.
        """
        return _serialize_actor_card(
            obj.target_role, obj.creator_profile, obj.business_profile, obj.target_user
        )


class SocialPostSerializer(serializers.ModelSerializer):
    """
    Full read serializer for Explore feed, profile grids, single post deep links, and saved collections.
    Exposes accepted co-authors cleanly alongside bookmarks status (no comments or likes).
    """

    author = serializers.SerializerMethodField()
    media_items = PostMediaItemSerializer(many=True, read_only=True)
    accepted_collaborators = serializers.SerializerMethodField()
    mentions = serializers.SerializerMethodField()
    pending_collaborators = serializers.SerializerMethodField()
    location_name = serializers.SerializerMethodField()
    linked_campaign_title = serializers.SerializerMethodField()
    is_saved = serializers.SerializerMethodField()

    class Meta:
        model = SocialPost
        fields = [
            'id',
            'post_type',
            'caption',
            'hashtags',
            'external_links',
            'is_public',
            'is_featured',
            'moderation_status',
            'saves_count',
            'views_count',
            'shares_count',
            'is_saved',
            'location_name',
            'linked_campaign',
            'linked_campaign_title',
            'author',
            'media_items',
            'accepted_collaborators',
            'mentions',
            'pending_collaborators',
            'created_at',
            'updated_at',
        ]

    def get_author(self, obj: SocialPost) -> dict:
        """
        Return primary author card (Creator or Business).

        :param obj: SocialPost instance.
        :return: Actor summary dictionary.
        """
        return _serialize_actor_card(
            obj.author_role, obj.creator_profile, obj.business_profile, obj.author_user
        )

    def get_accepted_collaborators(self, obj: SocialPost) -> list:
        """
        Return accepted Co-Author collaborators rendered as 'Author x Partner' on public feeds.

        :param obj: SocialPost instance.
        :return: List of serialized actor cards.
        """
        items = [
            _serialize_actor_card(
                c.target_role, c.creator_profile, c.business_profile, c.target_user
            )
            for c in obj.collaborators.all()
            if not c.is_deleted
            and c.relation_type == CollaboratorRelationType.COLLAB_INVITE
            and c.invite_status == CollabInviteStatus.ACCEPTED
        ]
        return items

    def get_mentions(self, obj: SocialPost) -> list:
        """
        Return all @mentioned accounts tagged inside the post caption or mention picker.

        :param obj: SocialPost instance.
        :return: List of serialized actor cards.
        """
        return [
            _serialize_actor_card(
                c.target_role, c.creator_profile, c.business_profile, c.target_user
            )
            for c in obj.collaborators.all()
            if not c.is_deleted and c.relation_type == CollaboratorRelationType.MENTION
        ]

    def get_pending_collaborators(self, obj: SocialPost) -> list:
        """
        Expose pending Co-Author invitations only to the post author or an invited participant.

        :param obj: SocialPost instance.
        :return: List of serialized PostCollaborator items or empty list for public viewers.
        """
        request = self.context.get('request')
        viewer = getattr(request, 'user', None)
        if not viewer or not viewer.is_authenticated:
            return []

        is_author = obj.author_user_id == viewer.id
        pending = [
            c
            for c in obj.collaborators.all()
            if not c.is_deleted
            and c.relation_type == CollaboratorRelationType.COLLAB_INVITE
            and c.invite_status == CollabInviteStatus.PENDING
            and (is_author or c.target_user_id == viewer.id)
        ]
        return PostCollaboratorSerializer(pending, many=True).data

    def get_location_name(self, obj: SocialPost) -> str:
        """
        Return readable city/location label when attached.

        :param obj: SocialPost instance.
        :return: Location name string or empty string.
        """
        return obj.location.name if obj.location else ''

    def get_linked_campaign_title(self, obj: SocialPost) -> str:
        """
        Return verified campaign title when post is tied to a completed platform campaign.

        :param obj: SocialPost instance.
        :return: Campaign title or empty string.
        """
        return obj.linked_campaign.title if obj.linked_campaign else ''

    def get_is_saved(self, obj: SocialPost) -> bool:
        """
        Indicate whether the authenticated viewer currently has this post bookmarked.

        :param obj: SocialPost instance.
        :return: Boolean saved state (False for anonymous visitors).
        """
        saved_ids = self.context.get('saved_post_ids')
        if saved_ids is not None:
            return obj.id in saved_ids
        request = self.context.get('request')
        viewer = getattr(request, 'user', None)
        if not viewer or not viewer.is_authenticated:
            return False
        return PostSave.objects.filter(post=obj, user=viewer, is_deleted=False).exists()


class CollabInboxItemSerializer(serializers.ModelSerializer):
    """Serializer for pending Co-Author invitations and @mentions received by a portal user."""

    post = SocialPostSerializer(read_only=True)

    class Meta:
        model = PostCollaborator
        fields = [
            'id',
            'relation_type',
            'invite_status',
            'responded_at',
            'created_at',
            'post',
        ]


class PresignedUploadRequestSerializer(serializers.Serializer):
    """Input validation for requesting a presigned S3/R2 video or image upload URL (no video cap)."""

    file_name = serializers.CharField(max_length=255)
    content_type = serializers.CharField(max_length=120, default='video/mp4')
    file_size_bytes = serializers.IntegerField(min_value=1)


class AdminPostModerationSerializer(serializers.ModelSerializer):
    """Admin moderation table serializer exposing report counts alongside full post metadata."""

    post = SocialPostSerializer(source='*', read_only=True)
    open_reports_count = serializers.SerializerMethodField()

    class Meta:
        model = SocialPost
        fields = [
            'id',
            'moderation_status',
            'is_featured',
            'is_public',
            'open_reports_count',
            'created_at',
            'post',
        ]

    def get_open_reports_count(self, obj: SocialPost) -> int:
        """
        Count unresolved moderation reports filed against this post.

        :param obj: SocialPost instance.
        :return: Integer count of OPEN PostReport rows.
        """
        return obj.reports.filter(status='OPEN', is_deleted=False).count()
