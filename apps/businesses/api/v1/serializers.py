from typing import Optional
from django.core.validators import URLValidator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework import serializers

from apps.businesses.models import (
    BusinessProfile,
    BusinessVerificationStatus,
    BusinessStatus,
    BusinessShortlist,
    ShortlistEntry,
    BusinessSavedSearch
)
from apps.taxonomies.api.v1.serializers import LocationSerializer


def _validate_business_handle(value: str, instance: Optional[BusinessProfile] = None) -> str:
    """
    Validate format and case-insensitive uniqueness of a brand @handle.

    :param value: Candidate handle submitted by business owner.
    :param instance: Existing BusinessProfile excluded from uniqueness query, if any.
    :return: Normalized lowercase handle string.
    :raises serializers.ValidationError: If characters are invalid or handle is taken.
    """
    import re
    clean = (value or '').strip().lstrip('@').lower()
    if not clean:
        return clean
    if not re.match(r'^[a-z0-9._-]{3,60}$', clean):
        raise serializers.ValidationError(
            'Handle must be 3-60 characters containing only letters, numbers, dots, underscores, or hyphens.'
        )
    qs = BusinessProfile.objects.filter(handle__iexact=clean)
    if instance:
        qs = qs.exclude(pk=instance.pk)
    if qs.exists():
        raise serializers.ValidationError('This brand handle is already taken.')
    return clean


class BusinessProfileSerializer(serializers.ModelSerializer):
    """Detailed serializer for business profile."""
    email = serializers.EmailField(source='user.email', read_only=True)
    hq_location_details = LocationSerializer(source='hq_location', read_only=True)
    subscription_plan = serializers.SerializerMethodField(read_only=True)
    website = serializers.SerializerMethodField(read_only=True)
    location = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = BusinessProfile
        fields = [
            'id',
            'email',
            'company_name',
            'handle',
            'business_type',
            'hq_location',
            'hq_location_details',
            'location',
            'website',
            'contact_name',
            'contact_email',
            'contact_phone',
            'about',
            'logo_url',
            'tax_id',
            'verification_status',
            'status',
            'subscription_plan',
            'notification_preferences',
            'created_at'
        ]
        read_only_fields = ['id', 'email', 'subscription_plan', 'website', 'location', 'created_at']

    def get_subscription_plan(self, obj: BusinessProfile) -> str:
        """
        Resolve the brand's current active or trialing subscription plan title.

        :param obj: BusinessProfile instance.
        :return: Active plan name (e.g. 'Pro', 'Enterprise') or 'Free'.
        """
        from apps.billing.models import Subscription, SubscriptionStatus
        sub = (
            Subscription.objects.filter(
                user=obj.user,
                is_deleted=False,
                status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING],
            )
            .select_related('plan')
            .order_by('-created_at')
            .first()
        )
        if sub and sub.plan:
            return sub.plan.name
        return 'Free'

    def get_website(self, obj: BusinessProfile) -> str:
        """
        Read saved corporate website URL from profile preferences metadata.

        :param obj: BusinessProfile instance.
        :return: Website URL string or empty string.
        """
        prefs = obj.notification_preferences if isinstance(obj.notification_preferences, dict) else {}
        extras = prefs.get('profile_extras') if isinstance(prefs.get('profile_extras'), dict) else {}
        if extras.get('website'):
            return str(extras['website'])
        verif = prefs.get('verification_submission') if isinstance(prefs.get('verification_submission'), dict) else {}
        return str(verif.get('official_website') or '')

    def get_location(self, obj: BusinessProfile) -> str:
        """
        Compile displayable headquarters location string with free-text fallback.

        :param obj: BusinessProfile instance.
        :return: Human-readable location label.
        """
        prefs = obj.notification_preferences if isinstance(obj.notification_preferences, dict) else {}
        extras = prefs.get('profile_extras') if isinstance(prefs.get('profile_extras'), dict) else {}
        if extras.get('location'):
            return str(extras['location'])
        if obj.hq_location:
            loc = obj.hq_location
            country = 'India' if loc.country_code == 'IN' else (loc.country_code or '')
            parts = [p for p in [loc.name, country] if p]
            return ', '.join(parts)
        return ''

    def validate_handle(self, value: str) -> str:
        """
        Validate format and uniqueness of submitted brand @handle.

        :param value: Candidate handle string.
        :return: Normalized lowercase handle.
        """
        return _validate_business_handle(value, self.instance)


class AdminBusinessListSerializer(serializers.ModelSerializer):
    """Tabular serializer for Control Panel brand / business accounts."""
    name = serializers.CharField(source='company_name', read_only=True)
    type = serializers.CharField(source='business_type', read_only=True)
    email = serializers.EmailField(source='user.email', read_only=True)
    hq_city = serializers.CharField(source='hq_location.name', read_only=True, allow_null=True)
    location = serializers.SerializerMethodField()
    campaigns = serializers.SerializerMethodField()
    verification = serializers.SerializerMethodField()
    joined = serializers.SerializerMethodField()

    subscription = serializers.SerializerMethodField()

    class Meta:
        model = BusinessProfile
        fields = [
            'id',
            'name',
            'type',
            'company_name',
            'business_type',
            'email',
            'contact_name',
            'contact_phone',
            'hq_city',
            'location',
            'campaigns',
            'subscription',
            'verification',
            'verification_status',
            'status',
            'joined',
            'created_at'
        ]

    def get_location(self, obj):
        """Return headquarters location dictionary when configured on the BusinessProfile."""
        loc = obj.hq_location
        if not loc:
            return {
                "city": "",
                "country": "",
                "countryCode": "",
            }
        country_code = loc.country_code or ""
        return {
            "city": loc.name,
            "country": "United States" if country_code == "US" else (country_code or "Global"),
            "countryCode": country_code
        }

    def get_subscription(self, obj):
        """Resolve the business account's active SaaS plan name from Billing."""
        from apps.billing.models import Subscription, SubscriptionStatus
        sub = (
            Subscription.objects.select_related('plan')
            .filter(
                user=obj.user,
                status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING],
                is_deleted=False,
            )
            .first()
        )
        return sub.plan.name if sub and sub.plan else "Free"

    def get_campaigns(self, obj):
        return obj.campaigns.filter(is_deleted=False).count()

    def get_verification(self, obj):
        return (obj.verification_status or "unverified").lower()

    def get_joined(self, obj):
        return obj.created_at.strftime("%b %d, %Y") if obj.created_at else ""



class AdminBusinessModerationSerializer(serializers.Serializer):
    """Payload contract for admin moderation of brand business status."""
    verification_status = serializers.ChoiceField(choices=BusinessVerificationStatus.choices, required=False)
    status = serializers.ChoiceField(choices=BusinessStatus.choices, required=False)


class BusinessOperatingLocationSerializer(serializers.ModelSerializer):
    """Serializer representing branch outlet or operational venue with radius targeting."""
    location_name = serializers.CharField(source='location.name', read_only=True, allow_null=True)
    location_country = serializers.CharField(source='location.country_code', read_only=True, allow_null=True)

    class Meta:
        from apps.businesses.models import BusinessOperatingLocation
        model = BusinessOperatingLocation
        fields = [
            'id',
            'label',
            'address',
            'location',
            'location_name',
            'location_country',
            'radius_km',
            'created_at'
        ]
        read_only_fields = ['id', 'location_name', 'location_country', 'created_at']


class BusinessRegistrationSerializer(serializers.Serializer):
    """
    Payload contract for brand/business public self-registration.
    Adheres strictly to BACKEND_ENGINEERING_RULES.md security standards.
    """
    company_name = serializers.CharField(max_length=200, help_text="Official business/brand trade name.")
    email = serializers.EmailField(help_text="Corporate business representative email address.")
    password = serializers.CharField(min_length=8, write_only=True, help_text="Account authentication password.")
    business_type = serializers.CharField(max_length=100, required=False, default="General", help_text="Industry vertical.")
    contact_name = serializers.CharField(max_length=150, required=False, allow_blank=True, help_text="Representative name.")
    contact_phone = serializers.CharField(max_length=30, required=False, allow_blank=True, help_text="Contact phone number.")

    def validate_email(self, value: str) -> str:
        """Ensure email uniqueness across the platform."""
        clean = value.strip().lower()
        from apps.accounts.models import User
        if User.objects.filter(email=clean).exists():
            raise serializers.ValidationError("An account with this electronic mail address already exists.")
        return clean

    def validate_password(self, value: str) -> str:
        """Enforce Django password validators on business registration (REQ-SEC-05)."""
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            validate_password(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(list(exc.messages))
        return value


class BusinessProfileUpdateSerializer(serializers.ModelSerializer):
    """
    Payload contract for updating brand profile attributes.
    Restricted to authenticated business owners; merges nested preference keys safely.
    """
    website = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        write_only=True,
        help_text="Corporate website URL stored under profile_extras metadata."
    )
    location = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        write_only=True,
        help_text="City/country display label resolved to hq_location when matched."
    )

    class Meta:
        model = BusinessProfile
        fields = [
            'company_name',
            'handle',
            'business_type',
            'hq_location',
            'location',
            'website',
            'contact_name',
            'contact_email',
            'contact_phone',
            'about',
            'logo_url',
            'tax_id',
            'notification_preferences'
        ]

    def validate_handle(self, value: str) -> str:
        """
        Validate format and uniqueness of submitted brand @handle.

        :param value: Candidate handle string.
        :return: Normalized lowercase handle.
        """
        return _validate_business_handle(value, self.instance)

    def validate_website(self, value: str) -> str:
        """
        Sanitize and validate corporate website URL using http/https schemes only.

        :param value: Submitted website URL string.
        :return: Normalized valid URL or empty string.
        :raises serializers.ValidationError: If the URL scheme or syntax is invalid.
        """
        clean = (value or '').strip()
        if not clean:
            return ''
        if '://' not in clean:
            clean = f'https://{clean}'
        validator = URLValidator(schemes=['http', 'https'])
        try:
            validator(clean)
        except DjangoValidationError:
            raise serializers.ValidationError('Enter a valid http:// or https:// website URL.')
        return clean

    def update(self, instance: BusinessProfile, validated_data: dict) -> BusinessProfile:
        """
        Persist brand profile updates atomically without clobbering sibling JSON metadata.

        :param instance: Target BusinessProfile record.
        :param validated_data: Sanitized serializer payload.
        :return: Saved BusinessProfile instance.
        """
        from apps.businesses.api.v1.views import _resolve_location

        website = validated_data.pop('website', None)
        location_str = validated_data.pop('location', None)
        incoming_prefs = validated_data.pop('notification_preferences', None)
        explicit_hq_provided = 'hq_location' in validated_data

        with transaction.atomic():
            # Step 1: Merge notification toggles while preserving metadata keys like verification_submission & profile_extras
            merged_prefs = dict(instance.notification_preferences or {})
            if isinstance(incoming_prefs, dict):
                for key, val in incoming_prefs.items():
                    if key in ('profile_extras', 'verification_submission') and isinstance(val, dict):
                        nested = dict(merged_prefs.get(key) or {})
                        nested.update(val)
                        merged_prefs[key] = nested
                    else:
                        merged_prefs[key] = val

            extras = dict(merged_prefs.get('profile_extras') or {})
            extras_changed = False

            if website is not None:
                extras['website'] = website
                extras_changed = True

            if location_str is not None:
                clean_loc = location_str.strip()
                extras['location'] = clean_loc
                extras_changed = True
                if not explicit_hq_provided:
                    instance.hq_location = _resolve_location(clean_loc) if clean_loc else None
            elif explicit_hq_provided and 'location' in extras:
                extras.pop('location', None)
                extras_changed = True

            if extras_changed:
                merged_prefs['profile_extras'] = extras

            instance.notification_preferences = merged_prefs

            # Step 2: Apply remaining direct scalar fields safely (skip empty handle overwrites)
            for attr, val in validated_data.items():
                if attr == 'handle' and not val:
                    continue
                setattr(instance, attr, val)

            instance.save()
            return instance


class BusinessVerificationApplySerializer(serializers.Serializer):
    """
    Payload contract for submitting official brand verification documents and tax identifier.
    Transitions verification status to PENDING for platform administration review.
    """
    tax_id = serializers.CharField(max_length=50, help_text="Official GSTIN, VAT, or corporate EIN number.")
    official_website = serializers.URLField(max_length=500, required=False, allow_blank=True, help_text="Official corporate domain.")
    notes = serializers.CharField(required=False, allow_blank=True, help_text="Additional verification notes for reviewers.")


class ShortlistEntrySerializer(serializers.ModelSerializer):
    """Serializer representing a creator entry inside a shortlist."""
    creator_id = serializers.UUIDField(source='creator.id', read_only=True)
    creator_name = serializers.CharField(source='creator.display_name', read_only=True)
    creator_handle = serializers.CharField(source='creator.handle', read_only=True)
    creator_avatar = serializers.CharField(source='creator.photo_url', read_only=True)
    creator_category = serializers.SerializerMethodField()
    creator_location = serializers.SerializerMethodField()
    creator_bio = serializers.CharField(source='creator.bio', read_only=True)
    creator_verified = serializers.SerializerMethodField()

    class Meta:
        model = ShortlistEntry
        fields = [
            'id',
            'creator_id',
            'creator_name',
            'creator_handle',
            'creator_avatar',
            'creator_category',
            'creator_location',
            'creator_bio',
            'creator_verified',
            'notes',
            'tags',
            'created_at'
        ]

    def get_creator_category(self, obj) -> str:
        """Resolve primary creator category name without relying on non-existent direct field."""
        if not obj.creator:
            return "Creator"
        cat_rel = obj.creator.categories.select_related('category').filter(is_deleted=False).first()
        return cat_rel.category.name if cat_rel and cat_rel.category else "Creator"

    def get_creator_location(self, obj) -> str:
        """Resolve primary city/location display string for the shortlisted creator."""
        loc = getattr(obj.creator, 'primary_location', None)
        return loc.name if loc else ""

    def get_creator_verified(self, obj) -> bool:
        """Return whether the shortlisted creator holds VERIFIED badge status."""
        from apps.creators.models import VerificationStatus
        return bool(obj.creator and obj.creator.verification_status == VerificationStatus.VERIFIED)
        read_only_fields = ['id', 'created_at']


class BusinessShortlistSerializer(serializers.ModelSerializer):
    """Comprehensive serializer for business shortlists."""
    creators_count = serializers.SerializerMethodField()
    creator_avatars = serializers.SerializerMethodField()
    entries = ShortlistEntrySerializer(many=True, read_only=True)

    class Meta:
        model = BusinessShortlist
        fields = [
            'id',
            'name',
            'description',
            'color',
            'is_archived',
            'creators_count',
            'creator_avatars',
            'entries',
            'created_at',
            'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_creators_count(self, obj) -> int:
        return obj.entries.count()

    def get_creator_avatars(self, obj) -> list:
        return [
            entry.creator.photo_url for entry in obj.entries.select_related('creator')[:4]
            if entry.creator.photo_url
        ]


class BusinessShortlistCreateSerializer(serializers.ModelSerializer):
    """Payload contract for creating or updating a shortlist."""
    class Meta:
        model = BusinessShortlist
        fields = ['name', 'description', 'color']

    def validate_name(self, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise serializers.ValidationError("Shortlist name cannot be blank.")
        return clean


class BusinessSavedSearchSerializer(serializers.ModelSerializer):
    """
    Serializer contract for business saved creator discovery searches.
    
    Includes name, filter dictionary parameters, real-time alert notification status,
    and count of new matching creators discovered.
    """
    categories = serializers.SerializerMethodField()
    locations = serializers.SerializerMethodField()
    languages = serializers.SerializerMethodField()
    platforms = serializers.SerializerMethodField()
    followers = serializers.SerializerMethodField()
    budget = serializers.SerializerMethodField()
    minEngagement = serializers.SerializerMethodField()
    notify = serializers.BooleanField(source='notify_enabled', required=False)
    newMatches = serializers.IntegerField(source='new_matches_count', read_only=True)

    class Meta:
        model = BusinessSavedSearch
        fields = [
            'id',
            'name',
            'filters',
            'notify',
            'notify_enabled',
            'newMatches',
            'new_matches_count',
            'categories',
            'locations',
            'languages',
            'platforms',
            'followers',
            'budget',
            'minEngagement',
            'created_at',
            'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'newMatches', 'new_matches_count']

    def get_categories(self, obj) -> list:
        return (obj.filters or {}).get('categories', [])

    def get_locations(self, obj) -> list:
        return (obj.filters or {}).get('locations', [])

    def get_languages(self, obj) -> list:
        return (obj.filters or {}).get('languages', [])

    def get_platforms(self, obj) -> list:
        return (obj.filters or {}).get('platforms', [])

    def get_followers(self, obj) -> list:
        return (obj.filters or {}).get('followers', [0, 5000000])

    def get_budget(self, obj) -> list:
        return (obj.filters or {}).get('budget', [0, 500000])

    def get_minEngagement(self, obj) -> float:
        return (obj.filters or {}).get('minEngagement', 0)


