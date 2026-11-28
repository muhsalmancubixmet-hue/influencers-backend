from django.conf import settings
from django.db import models

from apps.common.models import BaseModel


class PostType(models.TextChoices):
    """Visual media format classification for cross-portal feed posts."""
    IMAGE = 'IMAGE', 'Single Image Post'
    VIDEO = 'VIDEO', 'Video Post'
    REEL = 'REEL', 'Vertical Short Reel'
    CAROUSEL = 'CAROUSEL', 'Multi-Media Carousel'


class AuthorRole(models.TextChoices):
    """Portal identity role of the user who created the feed post."""
    CREATOR = 'CREATOR', 'Creator / Influencer'
    BUSINESS = 'BUSINESS', 'Business / Brand'


class PostModerationStatus(models.TextChoices):
    """Moderation visibility state managed by platform administrators."""
    ACTIVE = 'ACTIVE', 'Active & Visible'
    FLAGGED = 'FLAGGED', 'Flagged for Review'
    REMOVED = 'REMOVED', 'Removed by Moderator'


class CollaboratorRelationType(models.TextChoices):
    """Distinguishes lightweight caption @mentions from dual-profile Co-Author Collab Invites."""
    MENTION = 'MENTION', 'Caption @Mention'
    COLLAB_INVITE = 'COLLAB_INVITE', 'Co-Author Collab Invite'


class CollabInviteStatus(models.TextChoices):
    """Approval lifecycle state for collaborator mirroring across Creator and Business profiles."""
    PENDING = 'PENDING', 'Pending Approval'
    ACCEPTED = 'ACCEPTED', 'Accepted & Mirrored'
    DECLINED = 'DECLINED', 'Declined'
    REMOVED = 'REMOVED', 'Tag Removed'


class PostReportStatus(models.TextChoices):
    """Admin review triage state for community-reported feed posts."""
    OPEN = 'OPEN', 'Open Report'
    DISMISSED = 'DISMISSED', 'Dismissed'
    ACTIONED = 'ACTIONED', 'Action Taken'


class SocialPost(BaseModel):
    """
    Unified Instagram-style showcase post published from Creator Hub or Business Suite.

    Rendered on the author's workspace, mirrored onto accepted collaborator profiles,
    and surfaced inside the public kerala-creator-collab Explore feed.
    """

    # Authenticated user who authored and owns this post
    author_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='social_posts',
        help_text="Authenticated user account that published this post."
    )

    # Portal role classifying whether the author posted as a Creator or a Business
    author_role = models.CharField(
        max_length=20,
        choices=AuthorRole.choices,
        db_index=True,
        help_text="Author role context ('CREATOR' or 'BUSINESS')."
    )

    # Creator profile link when authored by an influencer
    creator_profile = models.ForeignKey(
        'creators.CreatorProfile',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='authored_social_posts',
        help_text="Creator profile when post was published from Creator Hub."
    )

    # Business profile link when authored by a brand
    business_profile = models.ForeignKey(
        'businesses.BusinessProfile',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='authored_social_posts',
        help_text="Business profile when post was published from Business Suite."
    )

    # Structural media layout format of the post (IMAGE, VIDEO, REEL, CAROUSEL)
    post_type = models.CharField(
        max_length=20,
        choices=PostType.choices,
        default=PostType.IMAGE,
        db_index=True,
        help_text="Media layout type controlling frontend player and aspect ratio."
    )

    # Plaintext post caption supporting @handle mentions and #hashtags
    caption = models.TextField(
        blank=True,
        help_text="Plaintext description including optional @handles and #hashtags."
    )

    # Parsed lowercase hashtag strings extracted from caption for fast discovery filtering
    hashtags = models.JSONField(
        default=list,
        blank=True,
        help_text="List of lowercase hashtag keywords parsed from the post caption."
    )

    # Multiple external platform links (Instagram, YouTube, Website, etc.) attached by author
    external_links = models.JSONField(
        default=list,
        blank=True,
        help_text="List of external platform link objects [{'platform', 'label', 'url'}] rendered alongside the post."
    )

    # Optional geographic location node attached to this shoot or collaboration
    location = models.ForeignKey(
        'taxonomies.Location',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='social_posts',
        help_text="City or region associated with this showcase post."
    )

    # Optional verified campaign link proving paid collaboration authenticity
    linked_campaign = models.ForeignKey(
        'campaigns.Campaign',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='showcase_posts',
        help_text="Optional verified campaign tie-in displaying a Verified Collab badge."
    )

    # Toggle permitting the post to appear on the public kerala-creator-collab Explore feed
    is_public = models.BooleanField(
        default=True,
        db_index=True,
        help_text="True if post is visible in the public kerala-creator-collab feed."
    )

    # Staff editorial flag highlighting top creator-brand collabs at the top of Explore
    is_featured = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True if staff promoted this post to the Featured Collab showcase."
    )

    # Administrative moderation state governing public visibility
    moderation_status = models.CharField(
        max_length=20,
        choices=PostModerationStatus.choices,
        default=PostModerationStatus.ACTIVE,
        db_index=True,
        help_text="Staff moderation visibility status (ACTIVE, FLAGGED, REMOVED)."
    )

    # Denormalized count of users who bookmarked/saved this post for quick sorting
    saves_count = models.PositiveIntegerField(
        default=0,
        help_text="Total active bookmark/save count maintained atomically."
    )

    # Denormalized total public and workspace impressions count
    views_count = models.PositiveIntegerField(
        default=0,
        help_text="Cumulative playback/impression counter."
    )

    # Denormalized outbound share clicks counter
    shares_count = models.PositiveIntegerField(
        default=0,
        help_text="Cumulative share-link click counter."
    )

    class Meta:
        verbose_name = 'Social Post'
        verbose_name_plural = 'Social Posts'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['is_public', 'moderation_status', '-created_at']),
            models.Index(fields=['post_type', '-created_at']),
        ]

    def __str__(self) -> str:
        """
        Return concise identifier for admin listings and logs.

        :return: Post type, author role, and truncated ID.
        """
        return f"{self.post_type} by {self.author_role} ({str(self.id)[:8]})"


class PostMediaItem(BaseModel):
    """
    Individual image or video attachment belonging to a SocialPost (supports carousels).
    """

    # Parent social post owning this media slide
    post = models.ForeignKey(
        SocialPost,
        on_delete=models.CASCADE,
        related_name='media_items',
        help_text="Parent SocialPost rendering this image or video item."
    )

    # Optional tracked MediaAsset reference for quota and cleanup auditing
    media_asset = models.ForeignKey(
        'common.MediaAsset',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='post_media_links',
        help_text="Underlying uploaded MediaAsset metadata row."
    )

    # Media asset type restricting rendering to image tag or video player
    media_type = models.CharField(
        max_length=20,
        choices=[('IMAGE', 'Image'), ('VIDEO', 'Video')],
        default='IMAGE',
        help_text="Attachment playback kind ('IMAGE' or 'VIDEO')."
    )

    # Direct CDN or storage URL for the full image or MP4/MOV/WebM video (up to 150 MB)
    media_url = models.URLField(
        max_length=500,
        help_text="Storage URL for the primary image or video stream."
    )

    # Optional preview poster frame image URL rendered before video playback starts
    thumbnail_url = models.URLField(
        max_length=500,
        blank=True,
        help_text="Optional poster frame image URL for fast video grid previews."
    )

    # Aspect ratio hint guiding consistent card framing across feeds
    aspect_ratio = models.CharField(
        max_length=16,
        default='4:5',
        help_text="Aspect ratio hint (e.g. '9:16', '1:1', '4:5', '16:9')."
    )

    # Recorded file size in bytes (supports videos up to 150 MB with unrestricted duration)
    file_size_bytes = models.BigIntegerField(
        default=0,
        help_text="Exact file size in bytes."
    )

    # Optional video length in seconds recorded as informational metadata only (no cap enforced)
    duration_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Optional duration in seconds (unrestricted length)."
    )

    # Zero-based slide position within multi-media carousels
    order = models.PositiveSmallIntegerField(
        default=0,
        help_text="Zero-indexed display ordering inside carousel posts."
    )

    class Meta:
        verbose_name = 'Post Media Item'
        verbose_name_plural = 'Post Media Items'
        ordering = ['order', 'created_at']

    def __str__(self) -> str:
        """
        Return attachment type and parent post reference.

        :return: Media type, slide index, and post UUID prefix.
        """
        return f"{self.media_type} #{self.order} on post {str(self.post_id)[:8]}"


class PostCollaborator(BaseModel):
    """
    Bidirectional @mention and Co-Author Collab Invite link between a SocialPost and a Creator or Business.

    Plain @mentions immediately surface on the target's Tagged/Mentions feed.
    Collab invites require explicit ACCEPT confirmation before mirroring on the target's profile grid
    and displaying dual-author ("Creator x Brand") attribution on kerala-creator-collab.
    """

    # Parent social post referencing the collaborator or mentioned account
    post = models.ForeignKey(
        SocialPost,
        on_delete=models.CASCADE,
        related_name='collaborators',
        help_text="The SocialPost mentioning or inviting this target account."
    )

    # Target user account being mentioned or invited to collaborate
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='post_collaborations',
        help_text="Target creator or business user referenced by this link."
    )

    # Role classification of the targeted account
    target_role = models.CharField(
        max_length=20,
        choices=AuthorRole.choices,
        db_index=True,
        help_text="Target account portal role ('CREATOR' or 'BUSINESS')."
    )

    # Linked creator profile if target_role is CREATOR
    creator_profile = models.ForeignKey(
        'creators.CreatorProfile',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='post_tags',
        help_text="Creator profile receiving the mention or collab invitation."
    )

    # Linked business profile if target_role is BUSINESS
    business_profile = models.ForeignKey(
        'businesses.BusinessProfile',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='post_tags',
        help_text="Business profile receiving the mention or collab invitation."
    )

    # Distinguishes passive caption @mentions from explicit dual-profile Co-Author Collab invites
    relation_type = models.CharField(
        max_length=20,
        choices=CollaboratorRelationType.choices,
        default=CollaboratorRelationType.MENTION,
        db_index=True,
        help_text="Link behavior: lightweight MENTION or dual-profile COLLAB_INVITE."
    )

    # Approval status dictating whether collab post mirrors on the target's profile grid
    invite_status = models.CharField(
        max_length=20,
        choices=CollabInviteStatus.choices,
        default=CollabInviteStatus.PENDING,
        db_index=True,
        help_text="Approval status ('PENDING', 'ACCEPTED', 'DECLINED', 'REMOVED')."
    )

    # UTC timestamp recording when target accepted, declined, or removed the tag
    responded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when the target user responded to the invite."
    )

    class Meta:
        verbose_name = 'Post Collaborator'
        verbose_name_plural = 'Post Collaborators'
        ordering = ['created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['post', 'target_user', 'relation_type'],
                name='uniq_post_collab_relation'
            )
        ]

    def __str__(self) -> str:
        """
        Return relation type, target user email, and approval status.

        :return: Formatted collaboration status string.
        """
        return f"{self.relation_type} -> {self.target_user.email} [{self.invite_status}]"


class PostSave(BaseModel):
    """
    Bookmark/Save action recorded by an authenticated Creator or Business user on a SocialPost.
    """

    # Target bookmarked social post
    post = models.ForeignKey(
        SocialPost,
        on_delete=models.CASCADE,
        related_name='saves',
        help_text="SocialPost bookmarked by the user."
    )

    # Authenticated user who saved this post
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='saved_social_posts',
        help_text="User account holding this saved bookmark."
    )

    class Meta:
        verbose_name = 'Post Save'
        verbose_name_plural = 'Post Saves'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['post', 'user'], name='uniq_post_save_user')
        ]

    def __str__(self) -> str:
        """
        Return saver email and target post UUID prefix.

        :return: Formatted bookmark label.
        """
        return f"{self.user.email} saved {str(self.post_id)[:8]}"


class PostReport(BaseModel):
    """
    Safety or copyright report submitted against a public feed post for Admin triage.
    """

    # Target social post being reported
    post = models.ForeignKey(
        SocialPost,
        on_delete=models.CASCADE,
        related_name='reports',
        help_text="Reported SocialPost entity."
    )

    # Authenticated reporter user (optional for logged-in reporters)
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='filed_post_reports',
        help_text="User who filed this moderation report."
    )

    # Concise standardized abuse/policy category
    reason = models.CharField(
        max_length=100,
        help_text="Short reason classification (e.g. 'Unauthorized Brand Tag', 'Spam')."
    )

    # Optional reporter context notes
    details = models.TextField(
        blank=True,
        help_text="Detailed explanation submitted by the reporter."
    )

    # Moderation triage resolution state
    status = models.CharField(
        max_length=20,
        choices=PostReportStatus.choices,
        default=PostReportStatus.OPEN,
        db_index=True,
        help_text="Staff triage resolution status."
    )

    class Meta:
        verbose_name = 'Post Report'
        verbose_name_plural = 'Post Reports'
        ordering = ['-created_at']

    def __str__(self) -> str:
        """
        Return report reason and triage status.

        :return: Formatted report summary.
        """
        return f"Report [{self.status}] on {str(self.post_id)[:8]}: {self.reason}"
