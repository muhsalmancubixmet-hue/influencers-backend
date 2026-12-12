import re
from django.conf import settings
from django.core.validators import URLValidator
from rest_framework import serializers

from apps.creators.api.v1.serializers import PublicCreatorListSerializer
from apps.creators.models import ProfileStatus, VerificationStatus
from apps.websites.models import (
    CreatorWebsite,
    DomainRecord,
    WebsiteSection,
    WebsiteStatus,
)

# Valid DNS label regex for single-segment creator subdomains (1..63 lowercase alphanumeric/hyphen)
SUBDOMAIN_PATTERN = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')

# Subdomains reserved by the Influencers.com platform that creators cannot claim
RESERVED_SUBDOMAINS = frozenset({
    'www', 'api', 'app', 'admin', 'mail', 'smtp', 'imap', 'ftp',
    'creator', 'creators', 'business', 'businesses', 'brand', 'brands',
    'static', 'media', 'assets', 'cdn', 'img', 'images', 'files',
    'support', 'help', 'blog', 'docs', 'status', 'billing', 'auth',
    'login', 'signup', 'sso', 'oauth', 'localhost', 'influencers',
    'site', 'sites', 'portal', 'dashboard', 'webhooks', 'ws',
})


def get_public_portfolio_domain() -> str:
    """
    Resolve configured root domain for public creator portfolio URLs.

    :return: Normalized lowercase root domain string (default 'influencers.com').
    """
    return (getattr(settings, 'PUBLIC_PORTFOLIO_DOMAIN', 'influencers.com') or 'influencers.com').strip().lower()


def format_public_portfolio_url(subdomain: str) -> str:
    """
    Build the canonical HTTPS public portfolio URL for a creator subdomain.

    :param subdomain: Normalized creator subdomain slug.
    :return: Canonical public HTTPS URL string.
    """
    return f"https://{subdomain}.{get_public_portfolio_domain()}"


def validate_creator_subdomain(value: str) -> str:
    """
    Normalize and validate a creator website subdomain label.

    :param value: Raw subdomain string supplied by client or derived from handle.
    :return: Validated lowercase subdomain slug.
    :raises serializers.ValidationError: If format is invalid or name is reserved.
    """
    cleaned = (value or '').strip().lower()
    if not cleaned:
        raise serializers.ValidationError("Subdomain cannot be empty.")
    if not SUBDOMAIN_PATTERN.match(cleaned):
        raise serializers.ValidationError(
            "Subdomain may only contain lowercase letters, numbers, and hyphens (cannot start or end with a hyphen)."
        )
    if cleaned in RESERVED_SUBDOMAINS:
        raise serializers.ValidationError("This subdomain is reserved by Influencers.com.")
    return cleaned


class WebsiteSectionSerializer(serializers.ModelSerializer):
    """Serializer representing modular website section."""

    class Meta:
        model = WebsiteSection
        fields = [
            'id',
            'section_name',
            'is_enabled',
            'order',
            'config_json',
        ]
        read_only_fields = ['id']


class DomainRecordSerializer(serializers.ModelSerializer):
    """Serializer representing custom domain mapping with verification status."""

    class Meta:
        model = DomainRecord
        fields = [
            'id',
            'domain',
            'domain_type',
            'verification_status',
            'ssl_status',
            'dns_txt_token',
            'last_checked_at',
            'verified_at',
            'created_at',
        ]
        read_only_fields = [
            'id',
            'domain_type',
            'verification_status',
            'ssl_status',
            'dns_txt_token',
            'last_checked_at',
            'verified_at',
            'created_at',
        ]


class CreatorWebsiteSerializer(serializers.ModelSerializer):
    """
    Authenticated creator serializer for standardized portfolio website settings.
    Exposes editable content/subdomain fields and computed canonical public URLs.
    """
    public_url = serializers.SerializerMethodField()
    full_url = serializers.SerializerMethodField()

    class Meta:
        model = CreatorWebsite
        fields = [
            'subdomain',
            'public_url',
            'full_url',
            'title',
            'tagline',
            'external_url',
            'status',
            'is_published',
            'published_at',
            'visitors_count',
            'created_at',
        ]
        read_only_fields = [
            'public_url',
            'full_url',
            'status',
            'is_published',
            'published_at',
            'visitors_count',
            'created_at',
        ]

    def get_public_url(self, obj: CreatorWebsite) -> str:
        """
        Return canonical subdomain URL for the standardized portfolio.

        :param obj: CreatorWebsite instance.
        :return: Canonical HTTPS subdomain URL string.
        """
        return format_public_portfolio_url(obj.subdomain)

    def get_full_url(self, obj: CreatorWebsite) -> str:
        """
        Preserve legacy full_url key aligned with the canonical public portfolio URL.

        :param obj: CreatorWebsite instance.
        :return: Canonical HTTPS subdomain URL string.
        """
        return format_public_portfolio_url(obj.subdomain)


class CreatorWebsiteUpdateSerializer(serializers.Serializer):
    """
    Strict input contract for creator website content edits.
    Design-system controls (template, accent_color, font_family, layout_style, sections)
    and moderation/counters are deliberately omitted so platform controls stay immutable.
    """
    title = serializers.CharField(max_length=200, required=False, allow_blank=True)
    tagline = serializers.CharField(max_length=255, required=False, allow_blank=True)
    external_url = serializers.CharField(max_length=500, required=False, allow_blank=True)
    subdomain = serializers.CharField(max_length=63, required=False)

    def validate_title(self, value: str) -> str:
        """
        Trim whitespace from portfolio title.

        :param value: Raw title input.
        :return: Stripped title string.
        """
        return value.strip()

    def validate_tagline(self, value: str) -> str:
        """
        Trim whitespace from portfolio tagline.

        :param value: Raw tagline input.
        :return: Stripped tagline string.
        """
        return value.strip()

    def validate_external_url(self, value: str) -> str:
        """
        Validate that external_url uses an explicit http:// or https:// scheme.

        :param value: Optional URL string.
        :return: Validated URL string or empty string.
        :raises serializers.ValidationError: If scheme or URL format is invalid.
        """
        cleaned = (value or '').strip()
        if not cleaned:
            return ''
        validator = URLValidator(schemes=['http', 'https'])
        validator(cleaned)
        return cleaned

    def validate_subdomain(self, value: str) -> str:
        """
        Validate requested subdomain format and reject platform-reserved names.

        :param value: Raw subdomain value.
        :return: Normalized lowercase subdomain slug.
        :raises serializers.ValidationError: If invalid or reserved.
        """
        return validate_creator_subdomain(value)


class ConnectCustomDomainSerializer(serializers.Serializer):
    """Payload contract for connecting a custom apex or subdomain with strict FQDN validation."""
    domain = serializers.CharField(max_length=255)

    def validate_domain(self, value: str) -> str:
        """
        Normalize and validate FQDN syntax while rejecting IPs, localhost, and platform domains.

        :param value: Raw domain string submitted by user.
        :return: Lowercase normalized FQDN string.
        :raises serializers.ValidationError: When syntax is invalid or domain is reserved/internal.
        """
        import re
        from django.conf import settings

        cleaned = re.sub(r'^https?://', '', (value or '').strip().lower()).split('/')[0].strip().rstrip('.')
        if not cleaned or len(cleaned) > 253:
            raise serializers.ValidationError("Enter a valid domain name.")
        fqdn_re = re.compile(r'^(?=.{3,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$')
        if not fqdn_re.match(cleaned):
            raise serializers.ValidationError("Domain must be a valid fully qualified domain name (e.g. studio.example.com).")

        platform_domain = getattr(settings, 'PUBLIC_PORTFOLIO_DOMAIN', 'influencers.com')
        if cleaned == 'localhost' or cleaned.endswith('.localhost') or cleaned == platform_domain or cleaned.endswith(f".{platform_domain}"):
            raise serializers.ValidationError("Cannot connect internal or platform-owned domains as a custom domain.")
        return cleaned


class AdminWebsiteSerializer(serializers.ModelSerializer):
    """Administrative representation of creator websites for platform moderation."""
    creator_name = serializers.CharField(source='creator.display_name', read_only=True)
    creator_handle = serializers.CharField(source='creator.handle', read_only=True)
    creator_avatar = serializers.CharField(source='creator.photo_url', read_only=True)
    custom_domain = serializers.SerializerMethodField()
    full_url = serializers.SerializerMethodField()

    class Meta:
        model = CreatorWebsite
        fields = [
            'id',
            'creator',
            'creator_name',
            'creator_handle',
            'creator_avatar',
            'title',
            'subdomain',
            'full_url',
            'custom_domain',
            'template',
            'status',
            'is_published',
            'visitors_count',
            'created_at',
        ]

    def get_full_url(self, obj: CreatorWebsite) -> str:
        """
        Return canonical public portfolio URL for admin inspection.

        :param obj: CreatorWebsite instance.
        :return: Canonical HTTPS subdomain URL string.
        """
        return format_public_portfolio_url(obj.subdomain)

    def get_custom_domain(self, obj: CreatorWebsite):
        """
        Return verified custom domain if mapped in future scope.

        :param obj: CreatorWebsite instance.
        :return: Verified domain name or None.
        """
        rec = obj.domain_records.filter(verification_status='VERIFIED', is_deleted=False).first()
        return rec.domain if rec else None


class PublicPortfolioTrackViewSerializer(serializers.Serializer):
    """Input validation contract for approximate public portfolio view tracking."""
    slug = serializers.CharField(max_length=100)

    def validate_slug(self, value: str) -> str:
        """
        Normalize and validate requested portfolio slug.

        :param value: Raw slug string.
        :return: Lowercase validated slug.
        :raises serializers.ValidationError: If empty or malformed.
        """
        return validate_creator_subdomain(value)


class PublicPortfolioSerializer(serializers.Serializer):
    """
    Sanitized public portfolio serializer returning strictly approved public fields.
    Intentionally excludes internal database primary keys (website.id, creator.id,
    sub-resource IDs) and private creator/user PII (email, phone, preferences).
    """

    def to_representation(self, instance: CreatorWebsite) -> dict:
        """
        Serialize a published CreatorWebsite and its public CreatorProfile content.

        :param instance: Active, published CreatorWebsite instance.
        :return: Strictly sanitized dictionary for standardized public rendering.
        """
        creator = instance.creator
        list_helper = PublicCreatorListSerializer(creator)

        # Extract active social channels cleanly without internal row IDs
        social_accounts = [
            {
                'platform': sa.platform.name if sa.platform else '',
                'username': sa.username,
                'profile_url': sa.profile_url,
                'followers_count': sa.followers_count or 0,
                'engagement_rate': float(sa.engagement_rate or 0.0),
                'is_verified': bool(sa.is_verified),
            }
            for sa in creator.social_accounts.filter(is_deleted=False).select_related('platform')
            if sa.platform
        ]

        # Extract active portfolio showcase items cleanly without internal row IDs
        portfolio_items = [
            {
                'title': item.title,
                'description': item.description,
                'media_type': item.media_type,
                'media_url': item.media_url,
                'brand_name': item.brand_name,
                'format_tag': item.format_tag,
            }
            for item in creator.portfolio_items.filter(is_deleted=False).order_by('order', '-created_at')
        ]

        # Extract active rate-card service offers without internal row IDs
        services = [
            {
                'name': srv.name,
                'description': srv.description,
                'price': (srv.starting_price_cents // 100) if srv.starting_price_cents else None,
                'currency': creator.currency or 'INR',
                'delivery_time_days': getattr(srv, 'turnaround_days', 5),
            }
            for srv in creator.services.filter(is_deleted=False).order_by('starting_price_cents')
        ]

        # Collect approved collaboration brand names and testimonials (mirroring PublicCreatorDetailSerializer)
        collab_brands = set()
        for item in portfolio_items:
            if item.get('brand_name'):
                collab_brands.add(item['brand_name'])
        prefs = creator.preferences if isinstance(creator.preferences, dict) else {}
        if isinstance(prefs.get('collaborations'), list):
            collab_brands.update(str(b) for b in prefs['collaborations'] if b)
        testimonials = prefs.get('testimonials', []) if isinstance(prefs.get('testimonials'), list) else []

        categories = [
            link.category.name
            for link in creator.categories.filter(is_deleted=False).select_related('category')
            if link.category
        ]

        return {
            'slug': instance.subdomain,
            'subdomain': instance.subdomain,
            'public_url': format_public_portfolio_url(instance.subdomain),
            'title': instance.title or creator.display_name,
            'tagline': instance.tagline or creator.bio or '',
            'external_url': instance.external_url or '',
            'published_at': instance.published_at.isoformat() if instance.published_at else None,
            'creator': {
                'name': creator.display_name,
                'handle': creator.handle,
                'verified': creator.verification_status == VerificationStatus.VERIFIED,
                'available': creator.status == ProfileStatus.ACTIVE,
                'travel_available': bool(creator.travel_available),
                'remote_available': bool(creator.remote_available),
                'avatar': creator.photo_url or '',
                'cover': creator.cover_url or '',
                'bio': creator.bio or '',
                'about': creator.about or '',
                'currency': creator.currency or 'INR',
                'city': list_helper.get_city(creator),
                'country': list_helper.get_country(creator),
                'categories': categories,
                'languages': list_helper.get_languages(creator),
                'followers': list_helper.get_followers(creator),
                'followers_label': list_helper.get_followersLabel(creator),
                'engagement_rate': list_helper.get_engagement(creator),
                'social_accounts': social_accounts,
                'portfolio': portfolio_items,
                'services': services,
                'collaborations': sorted(collab_brands),
                'testimonials': testimonials,
            },
        }
