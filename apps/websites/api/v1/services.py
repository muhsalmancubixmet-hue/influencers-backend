import hashlib
import re
from typing import Any, Dict, Optional

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.text import slugify

from apps.creators.models import CreatorProfile, ProfileStatus
from apps.websites.api.v1.serializers import (
    RESERVED_SUBDOMAINS,
    SUBDOMAIN_PATTERN,
    get_public_portfolio_domain,
    validate_creator_subdomain,
)
from apps.websites.models import (
    CreatorWebsite,
    DomainRecord,
    DomainSSLStatus,
    DomainType,
    DomainVerificationStatus,
    WebsiteSection,
    WebsiteStatus,
)
from apps.websites.services import generate_dns_token

# Regex to identify automated crawlers and headless tools skipped by approximate view counter
BOT_USER_AGENT_PATTERN = re.compile(
    r"(bot|crawl|spider|slurp|bingpreview|facebookexternalhit|whatsapp|telegrambot|headless|curl|wget|python-requests|httpclient|lighthouse|pagespeed)",
    re.IGNORECASE,
)

# Deduplication TTL in seconds for approximate portfolio view counting (30 minutes)
VIEW_TRACK_TTL_SECONDS = 1800

# Website statuses whose platform subdomain remains publicly accessible when is_published=True
PUBLIC_VISIBLE_WEBSITE_STATUSES = (
    WebsiteStatus.PUBLISHED,
    WebsiteStatus.DOMAIN_PENDING,
    WebsiteStatus.DOMAIN_CONNECTED,
)


def _published_websites_queryset():
    """
    Return the shared base queryset for publicly visible, non-suspended creator portfolios.
    A pending custom domain verification (DOMAIN_PENDING) never takes down the platform subdomain.

    :return: Filtered Django QuerySet of active, published CreatorWebsite rows.
    """
    return CreatorWebsite.objects.filter(
        is_deleted=False,
        is_published=True,
        status__in=PUBLIC_VISIBLE_WEBSITE_STATUSES,
        creator__is_deleted=False,
        creator__status=ProfileStatus.ACTIVE,
    )


def _build_safe_default_subdomain(creator: CreatorProfile) -> str:
    """
    Generate a unique, non-reserved lowercase subdomain slug from a creator handle.

    :param creator: CreatorProfile instance lacking a website record.
    :return: Safe, unclaimed subdomain slug string.
    """
    # Step 1: Normalize handle into valid lowercase DNS label
    base = slugify((creator.handle or '').replace('.', '-').replace('_', '-')) or 'creator'
    base = base[:55].strip('-') or 'creator'
    if base in RESERVED_SUBDOMAINS or not SUBDOMAIN_PATTERN.match(base):
        base = f"{base}-creator"[:55]

    # Step 2: Ensure uniqueness if another creator already holds this slug
    candidate = base
    suffix = 1
    while CreatorWebsite.objects.filter(subdomain__iexact=candidate).exists():
        candidate = f"{base[:50]}-{suffix}"
        suffix += 1
    return candidate


def get_or_create_creator_website(creator: CreatorProfile) -> CreatorWebsite:
    """
    Ensure creator has an initialized standardized website entity with default sections.

    :param creator: CreatorProfile instance.
    :return: CreatorWebsite instance.
    """
    # Step 1: Look up existing website or compute collision-free default subdomain
    existing = CreatorWebsite.objects.filter(creator=creator).first()
    if existing:
        return existing

    safe_subdomain = _build_safe_default_subdomain(creator)
    website, created = CreatorWebsite.objects.get_or_create(
        creator=creator,
        defaults={
            'subdomain': safe_subdomain,
            'title': creator.display_name,
            'tagline': creator.bio or '',
        },
    )

    if created:
        # Step 2: Initialize platform-defined standard section records (immutable structure)
        standard_sections = [
            ('Hero', 0, {'show_avatar': True}),
            ('About', 1, {'show_socials': True}),
            ('Portfolio', 2, {'grid_columns': 3}),
            ('Services', 3, {'show_rates': True}),
            ('Contact', 4, {'form_enabled': True}),
        ]
        for name, order, config in standard_sections:
            WebsiteSection.objects.create(
                website=website,
                section_name=name,
                order=order,
                config_json=config,
            )

    return website


def update_website_settings(website: CreatorWebsite, validated_data: Dict[str, Any]) -> CreatorWebsite:
    """
    Update creator-editable content fields on a standardized portfolio website.
    Design-system controls (template, font_family, accent_color, layout_style) and status
    flags are explicitly ignored so layout stays platform-controlled.

    :param website: CreatorWebsite instance owned by the authenticated creator.
    :param validated_data: Validated dictionary from CreatorWebsiteUpdateSerializer.
    :return: Updated CreatorWebsite instance.
    :raises ValidationError: If requested subdomain is invalid, reserved, or claimed elsewhere.
    """
    update_fields = ['updated_at']

    # Step 1: Update whitelisted creator text & external reference URL
    for field in ['title', 'tagline', 'external_url']:
        if field in validated_data and validated_data[field] is not None:
            setattr(website, field, validated_data[field])
            update_fields.append(field)

    # Step 2: Validate and apply optional subdomain update atomically
    if 'subdomain' in validated_data and validated_data['subdomain'] is not None:
        normalized_sub = validate_creator_subdomain(validated_data['subdomain'])
        conflict = CreatorWebsite.objects.filter(
            subdomain__iexact=normalized_sub
        ).exclude(pk=website.pk).exists()
        if conflict:
            raise ValidationError("This subdomain is already claimed by another creator.")
        website.subdomain = normalized_sub
        update_fields.append('subdomain')

    with transaction.atomic():
        website.save(update_fields=list(dict.fromkeys(update_fields)))

    return website


def publish_creator_website(website: CreatorWebsite) -> CreatorWebsite:
    """
    Transition a creator's standardized website to PUBLISHED status after moderation checks.

    :param website: CreatorWebsite owned by the authenticated creator.
    :return: Published CreatorWebsite instance.
    :raises PermissionDenied: If site or creator profile is suspended by moderation.
    """
    # Step 1: Enforce moderation lock before permitting publication
    if website.status == WebsiteStatus.SUSPENDED:
        raise PermissionDenied("This portfolio is suspended by moderation and cannot be published.")
    if website.creator.status != ProfileStatus.ACTIVE:
        raise PermissionDenied("Creator profile must be active before publishing a portfolio.")

    # Step 2: Persist published flags, authoritative status, and initial publish timestamp atomically
    has_verified_domain = website.domain_records.filter(
        verification_status=DomainVerificationStatus.VERIFIED,
        is_deleted=False,
    ).exists()

    with transaction.atomic():
        website.is_published = True
        website.status = WebsiteStatus.DOMAIN_CONNECTED if has_verified_domain else WebsiteStatus.PUBLISHED
        if not website.published_at:
            website.published_at = timezone.now()
        website.save(update_fields=['is_published', 'status', 'published_at', 'updated_at'])

    return website


def unpublish_creator_website(website: CreatorWebsite) -> CreatorWebsite:
    """
    Revert a published standardized portfolio website back to private DRAFT status.

    :param website: CreatorWebsite owned by the authenticated creator.
    :return: Draft CreatorWebsite instance.
    :raises PermissionDenied: If site is currently locked under moderation suspension.
    """
    if website.status == WebsiteStatus.SUSPENDED:
        raise PermissionDenied("Suspended portfolios cannot be modified directly.")

    with transaction.atomic():
        website.is_published = False
        website.status = WebsiteStatus.DRAFT
        website.save(update_fields=['is_published', 'status', 'updated_at'])

    return website


def extract_slug_from_domain(domain: str) -> Optional[str]:
    """
    Extract a validated creator subdomain slug from an incoming hostname or URL host.
    Supports configured root domain (e.g. 'yoyo.influencers.com') and local '.localhost' testing.

    :param domain: Raw Host header or query domain parameter (with or without port).
    :return: Subdomain slug if host matches a valid single-label creator subdomain, else None.
    """
    # Step 1: Normalize host string by stripping protocol, path, port, and casing
    clean = (domain or '').strip().lower()
    clean = clean.replace('https://', '').replace('http://', '').split('/')[0]
    host_only = clean.split(':')[0].strip('.')
    if not host_only:
        return None

    # Step 2: Match against configured platform domain and local dev .localhost suffix
    platform_domain = get_public_portfolio_domain()
    for suffix in (f".{platform_domain}", ".localhost"):
        if host_only.endswith(suffix):
            candidate = host_only[:-len(suffix)]
            if candidate and '.' not in candidate and SUBDOMAIN_PATTERN.match(candidate) and candidate not in RESERVED_SUBDOMAINS:
                return candidate
    return None


def resolve_public_portfolio(slug: Optional[str] = None, domain: Optional[str] = None) -> Optional[CreatorWebsite]:
    """
    Resolve a published, non-suspended standardized creator portfolio by semantic slug or host.
    Never exposes drafts, unpublished, suspended, or inactive creator sites.

    :param slug: Optional explicit creator subdomain slug.
    :param domain: Optional incoming HTTP host/domain string.
    :return: Published CreatorWebsite instance with prefetched relations, or None.
    """
    base_qs = _published_websites_queryset().select_related(
        'creator',
        'creator__primary_location',
        'creator__primary_location__parent',
    ).prefetch_related(
        'creator__categories__category',
        'creator__languages',
        'creator__social_accounts__platform',
        'creator__portfolio_items',
        'creator__services',
    )

    # Step 1: Direct semantic slug resolution
    if slug:
        normalized_slug = slug.strip().lower()
        if not SUBDOMAIN_PATTERN.match(normalized_slug) or normalized_slug in RESERVED_SUBDOMAINS:
            return None
        return base_qs.filter(subdomain__iexact=normalized_slug).first()

    # Step 2: Incoming hostname / subdomain resolution
    if domain:
        clean_host = domain.strip().lower().replace('https://', '').replace('http://', '').split('/')[0].split(':')[0].strip('.')
        extracted_slug = extract_slug_from_domain(clean_host)
        if extracted_slug:
            return base_qs.filter(subdomain__iexact=extracted_slug).first()

        # Future-ready verified custom domain lookup without side effects
        if clean_host:
            verified_record = DomainRecord.objects.select_related('website').filter(
                domain__iexact=clean_host,
                verification_status=DomainVerificationStatus.VERIFIED,
                is_deleted=False,
            ).first()
            if verified_record:
                return base_qs.filter(pk=verified_record.website_id).first()

    return None


def track_portfolio_view(slug: str, client_ip: str, user_agent: str) -> Optional[bool]:
    """
    Record an approximate view increment on a published portfolio with bot filtering and
    fail-closed cache deduplication. If cache operations fail, returns False without
    incrementing or impacting page availability.

    :param slug: Target portfolio subdomain slug.
    :param client_ip: Server-resolved client IP address.
    :param user_agent: HTTP User-Agent string from request headers.
    :return: True if counted, False if skipped/deduped/cache-unavailable, None if not found.
    """
    # Step 1: Verify portfolio exists and is currently published/active
    website = _published_websites_queryset().filter(
        subdomain__iexact=slug.strip().lower(),
    ).only('id', 'subdomain').first()
    if not website:
        return None

    # Step 2: Skip missing or obvious crawler/bot User-Agents
    ua_clean = (user_agent or '').strip()
    if not ua_clean or BOT_USER_AGENT_PATTERN.search(ua_clean):
        return False

    # Step 3: Fail-closed cache deduplication using non-reversible SHA-256 fingerprint
    fingerprint = hashlib.sha256(f"{website.subdomain}:{client_ip or 'unknown'}:{ua_clean}".encode('utf-8')).hexdigest()
    cache_key = f"portfolio_pv:{fingerprint}"
    try:
        is_fresh = cache.add(cache_key, 1, timeout=VIEW_TRACK_TTL_SECONDS)
    except Exception:
        # Cache unavailable: fail closed on increment so counts are never inflated unsafely
        return False

    if not is_fresh:
        return False

    # Step 4: Perform atomic row-locked counter increment per engineering rules
    with transaction.atomic():
        locked = CreatorWebsite.objects.select_for_update().filter(pk=website.pk, is_deleted=False).first()
        if not locked:
            return None
        CreatorWebsite.objects.filter(pk=locked.pk).update(visitors_count=F('visitors_count') + 1)

    return True


def connect_website_domain(website: CreatorWebsite, domain: str) -> DomainRecord:
    """
    Map a custom domain to creator website and generate TXT verification token (future service).

    :param website: CreatorWebsite instance.
    :param domain: FQDN domain string (e.g. 'ananyanair.com').
    :return: Created or existing DomainRecord.
    :raises ValidationError: If domain is already mapped to another active website.
    """
    clean_domain = domain.lower().strip().replace('https://', '').replace('http://', '').strip('/')

    existing = DomainRecord.objects.filter(domain=clean_domain, is_deleted=False).exclude(website=website).first()
    if existing:
        raise ValidationError(f"Domain '{clean_domain}' is already connected to another creator website.")

    token = generate_dns_token(clean_domain)

    with transaction.atomic():
        domain_record, _created = DomainRecord.objects.update_or_create(
            website=website,
            domain=clean_domain,
            defaults={
                'domain_type': DomainType.CUSTOM,
                'verification_status': DomainVerificationStatus.PENDING,
                'ssl_status': DomainSSLStatus.PENDING,
                'dns_txt_token': token,
            },
        )

        website.status = WebsiteStatus.DOMAIN_PENDING
        website.save(update_fields=['status', 'updated_at'])

    return domain_record
