from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.decorators import require_module_access
from apps.accounts.models import ModuleChoice
from apps.creators.api.v1.views import get_creator_profile_or_403
from apps.websites.api.v1.serializers import (
    AdminWebsiteSerializer,
    ConnectCustomDomainSerializer,
    CreatorWebsiteSerializer,
    CreatorWebsiteUpdateSerializer,
    DomainRecordSerializer,
    PublicPortfolioSerializer,
    PublicPortfolioTrackViewSerializer,
)
from apps.websites.api.v1.services import (
    connect_website_domain,
    get_or_create_creator_website,
    publish_creator_website,
    resolve_public_portfolio,
    track_portfolio_view,
    unpublish_creator_website,
    update_website_settings,
)
from apps.websites.models import CreatorWebsite, DomainRecord
from apps.websites.services import verify_custom_domain_dns


def _resolve_client_ip(request) -> str:
    """
    Determine client IP address respecting configured reverse proxy count.
    Ignores client-supplied X-Forwarded-For when NUM_PROXIES == 0.

    :param request: Django/DRF HTTP request object.
    :return: Client IP string.
    """
    num_proxies = int(getattr(settings, 'NUM_PROXIES', 0) or 0)
    if num_proxies > 0:
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        parts = [p.strip() for p in xff.split(',') if p.strip()]
        if len(parts) >= num_proxies:
            return parts[-num_proxies]
    return request.META.get('REMOTE_ADDR', '') or ''


class CreatorWebsiteView(APIView):
    """
    Authenticated, self-scoped endpoint for creator standardized website management.
    Always resolves ownership from request.user.creator_profile.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        """
        Retrieve standardized portfolio website settings for the authenticated creator.

        :param request: Authenticated HTTP request.
        :return: Standardized CreatorWebsite JSON response.
        """
        profile = get_creator_profile_or_403(request.user)
        if not profile:
            return Response({'detail': 'Creator profile required.'}, status=status.HTTP_403_FORBIDDEN)

        website = get_or_create_creator_website(profile)
        serializer = CreatorWebsiteSerializer(website)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def patch(self, request, *args, **kwargs):
        """
        Update permitted content and subdomain fields on the creator's standardized site.

        :param request: Authenticated HTTP PATCH request.
        :return: Updated CreatorWebsite JSON or 400 validation error.
        """
        profile = get_creator_profile_or_403(request.user)
        if not profile:
            return Response({'detail': 'Creator profile required.'}, status=status.HTTP_403_FORBIDDEN)

        website = get_or_create_creator_website(profile)
        in_serializer = CreatorWebsiteUpdateSerializer(data=request.data)
        in_serializer.is_valid(raise_exception=True)

        try:
            updated = update_website_settings(website, in_serializer.validated_data)
        except ValidationError as err:
            detail = err.messages[0] if hasattr(err, 'messages') and err.messages else str(err)
            return Response({'subdomain': [detail]}, status=status.HTTP_400_BAD_REQUEST)

        serializer = CreatorWebsiteSerializer(updated)
        return Response(serializer.data, status=status.HTTP_200_OK)


class CreatorWebsitePublishView(APIView):
    """
    Publish the authenticated creator's standardized portfolio website.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        """
        Mark the creator's standardized portfolio as PUBLISHED and publicly visible.

        :param request: Authenticated HTTP POST request.
        :return: Updated CreatorWebsite JSON or 403 if suspended.
        """
        profile = get_creator_profile_or_403(request.user)
        if not profile:
            return Response({'detail': 'Creator profile required.'}, status=status.HTTP_403_FORBIDDEN)

        website = get_or_create_creator_website(profile)
        try:
            updated = publish_creator_website(website)
        except PermissionDenied as err:
            return Response({'detail': str(err)}, status=status.HTTP_403_FORBIDDEN)

        serializer = CreatorWebsiteSerializer(updated)
        return Response(serializer.data, status=status.HTTP_200_OK)


class CreatorWebsiteUnpublishView(APIView):
    """
    Unpublish the authenticated creator's standardized portfolio back to DRAFT.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        """
        Revert creator's standardized portfolio back to private DRAFT visibility.

        :param request: Authenticated HTTP POST request.
        :return: Updated CreatorWebsite JSON or 403 if suspended.
        """
        profile = get_creator_profile_or_403(request.user)
        if not profile:
            return Response({'detail': 'Creator profile required.'}, status=status.HTTP_403_FORBIDDEN)

        website = get_or_create_creator_website(profile)
        try:
            updated = unpublish_creator_website(website)
        except PermissionDenied as err:
            return Response({'detail': str(err)}, status=status.HTTP_403_FORBIDDEN)

        serializer = CreatorWebsiteSerializer(updated)
        return Response(serializer.data, status=status.HTTP_200_OK)


class PublicPortfolioResolveView(APIView):
    """
    Publicly accessible endpoint (AllowAny + ScopedRateThrottle) resolving published
    standardized creator portfolios by semantic slug or incoming domain/subdomain.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'public_portfolio'

    def get(self, request, *args, **kwargs):
        """
        Resolve a published creator portfolio via ?slug=<slug> or ?domain=<host>.

        :param request: Public HTTP GET request.
        :return: Sanitized public portfolio JSON (200), 400 if selector missing, or 404.
        """
        slug_param = (request.query_params.get('slug') or '').strip()
        domain_param = (request.query_params.get('domain') or '').strip()

        if not slug_param and not domain_param:
            return Response(
                {'detail': "Provide a 'slug' or 'domain' query parameter."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        website = resolve_public_portfolio(slug=slug_param or None, domain=domain_param or None)
        if not website:
            return Response(
                {'detail': 'Portfolio not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = PublicPortfolioSerializer(website)
        return Response(serializer.data, status=status.HTTP_200_OK)


class PublicPortfolioTrackView(APIView):
    """
    Public approximate view-tracking endpoint (AllowAny + ScopedRateThrottle) decoupled
    from portfolio rendering and fail-closed on cache outages.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'public_portfolio_track'

    def post(self, request, *args, **kwargs):
        """
        Record an approximate view hit with bot filtering and cache deduplication.

        :param request: Public HTTP POST request containing { "slug": "<slug>" }.
        :return: { "counted": true | false } or 404 if portfolio is missing/unpublished.
        """
        in_serializer = PublicPortfolioTrackViewSerializer(data=request.data)
        in_serializer.is_valid(raise_exception=True)

        client_ip = _resolve_client_ip(request)
        user_agent = request.META.get('HTTP_USER_AGENT', '')
        counted = track_portfolio_view(
            slug=in_serializer.validated_data['slug'],
            client_ip=client_ip,
            user_agent=user_agent,
        )
        if counted is None:
            return Response({'detail': 'Portfolio not found.'}, status=status.HTTP_404_NOT_FOUND)

        return Response({'counted': bool(counted)}, status=status.HTTP_200_OK)


class CreatorWebsiteDomainView(APIView):
    """Connect a custom domain and retrieve DNS instructions (future custom domain service)."""
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        profile = get_creator_profile_or_403(request.user)
        if not profile:
            return Response({'detail': 'Creator profile required.'}, status=status.HTTP_403_FORBIDDEN)

        website = get_or_create_creator_website(profile)
        records = website.domain_records.filter(is_deleted=False).order_by('-created_at')
        serializer = DomainRecordSerializer(records, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        profile = get_creator_profile_or_403(request.user)
        if not profile:
            return Response({'detail': 'Creator profile required.'}, status=status.HTTP_403_FORBIDDEN)

        website = get_or_create_creator_website(profile)
        serializer = ConnectCustomDomainSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            record = connect_website_domain(
                website=website,
                domain=serializer.validated_data['domain'],
            )
        except ValidationError as err:
            return Response({'detail': err.message}, status=status.HTTP_400_BAD_REQUEST)

        out_serializer = DomainRecordSerializer(record)
        return Response(out_serializer.data, status=status.HTTP_201_CREATED)


class AdminDomainListView(APIView):
    """Control panel view listing all custom domain mappings."""
    permission_classes = [IsAuthenticated]

    @require_module_access(ModuleChoice.DOMAINS, 'VIEW')
    def get(self, request, *args, **kwargs):
        domains = DomainRecord.objects.select_related('website__creator').filter(
            is_deleted=False
        ).order_by('-created_at')

        status_param = request.query_params.get('status')
        if status_param:
            domains = domains.filter(verification_status=status_param.upper())

        paginator = PageNumberPagination()
        paginator.page_size = 20
        page = paginator.paginate_queryset(domains, request)
        serializer = DomainRecordSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class AdminDomainVerifyView(APIView):
    """Trigger automated or simulated DNS & TLS verification probe."""
    permission_classes = [IsAuthenticated]

    @require_module_access(ModuleChoice.DOMAINS, 'MANAGE')
    def post(self, request, pk, *args, **kwargs):
        """
        Execute live DNS & TLS verification probe against the mapped domain.
        Simulated mode is strictly blocked outside DEBUG/development environments.
        """
        from django.conf import settings
        requested_sim = bool(request.data.get('simulated', False))
        simulated = requested_sim and bool(getattr(settings, 'DEBUG', False))
        try:
            result = verify_custom_domain_dns(
                domain_record_id=str(pk),
                simulated=simulated,
            )
        except Exception as err:
            return Response({'detail': str(err)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(result, status=status.HTTP_200_OK)


class AdminWebsiteListView(APIView):
    """
    Control panel view listing all deployed creator websites.
    Enables search by creator handle/title and filtering by status.
    """
    permission_classes = [IsAuthenticated]

    @require_module_access(ModuleChoice.WEBSITES, 'VIEW')
    def get(self, request, *args, **kwargs):
        """
        List creator websites with search and status filtering.

        :param request: Authenticated administrative HTTP request.
        :return: Paginated JSON list of creator websites.
        """
        websites = CreatorWebsite.objects.select_related('creator').prefetch_related(
            'domain_records'
        ).filter(is_deleted=False).order_by('-created_at')

        status_param = request.query_params.get('status')
        if status_param and status_param.lower() != 'all':
            websites = websites.filter(status=status_param.upper())

        q = request.query_params.get('q', '').strip()
        if q:
            websites = websites.filter(
                models.Q(title__icontains=q) |
                models.Q(subdomain__icontains=q) |
                models.Q(creator__display_name__icontains=q) |
                models.Q(creator__handle__icontains=q)
            )

        paginator = PageNumberPagination()
        paginator.page_size = 20
        page = paginator.paginate_queryset(websites, request)
        serializer = AdminWebsiteSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class AdminWebsiteDetailView(APIView):
    """
    Administrative control endpoint for moderating or suspending a creator website.
    """
    permission_classes = [IsAuthenticated]

    @require_module_access(ModuleChoice.WEBSITES, 'VIEW')
    def get(self, request, pk, *args, **kwargs):
        """Retrieve full website detail."""
        try:
            site = CreatorWebsite.objects.select_related('creator').get(id=pk, is_deleted=False)
        except (CreatorWebsite.DoesNotExist, ValueError):
            return Response({'detail': 'Website not found.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = AdminWebsiteSerializer(site)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @require_module_access(ModuleChoice.WEBSITES, 'MANAGE')
    def patch(self, request, pk, *args, **kwargs):
        """Moderate website status (e.g. SUSPENDED, PUBLISHED)."""
        try:
            site = CreatorWebsite.objects.get(id=pk, is_deleted=False)
        except (CreatorWebsite.DoesNotExist, ValueError):
            return Response({'detail': 'Website not found.'}, status=status.HTTP_404_NOT_FOUND)

        new_status = request.data.get('status')
        if new_status:
            from apps.websites.models import WebsiteStatus
            normalized = str(new_status).strip().upper()
            if normalized not in WebsiteStatus.values:
                return Response(
                    {'detail': f"Invalid website status '{new_status}'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            site.status = normalized
            if site.status == WebsiteStatus.PUBLISHED:
                site.is_published = True
            elif site.status == WebsiteStatus.SUSPENDED:
                site.is_published = False
            site.save(update_fields=['status', 'is_published', 'updated_at'])

        serializer = AdminWebsiteSerializer(site)
        return Response(serializer.data, status=status.HTTP_200_OK)
