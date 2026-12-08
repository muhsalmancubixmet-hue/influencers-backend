from django.urls import path
from apps.websites.api.v1.views import (
    AdminDomainListView,
    AdminDomainVerifyView,
    AdminWebsiteDetailView,
    AdminWebsiteListView,
    CreatorWebsiteDomainView,
    CreatorWebsitePublishView,
    CreatorWebsiteUnpublishView,
    CreatorWebsiteView,
    PublicPortfolioResolveView,
    PublicPortfolioTrackView,
)

urlpatterns = [
    # Creator self-scoped standardized website management
    path('creator/website/', CreatorWebsiteView.as_view(), name='creator_website'),
    path('creator/website/publish/', CreatorWebsitePublishView.as_view(), name='creator_website_publish'),
    path('creator/website/unpublish/', CreatorWebsiteUnpublishView.as_view(), name='creator_website_unpublish'),
    path('creator/website/domain/', CreatorWebsiteDomainView.as_view(), name='creator_website_domain'),

    # Public standardized portfolio resolver & approximate view counter
    path('public/portfolios/resolve/', PublicPortfolioResolveView.as_view(), name='public_portfolios_resolve'),
    path('public/portfolios/track-view/', PublicPortfolioTrackView.as_view(), name='public_portfolios_track_view'),

    # Admin custom domain management & DNS verification
    path('admin/domains/', AdminDomainListView.as_view(), name='admin_domains_list'),
    path('admin/domains/<uuid:pk>/verify-dns/', AdminDomainVerifyView.as_view(), name='admin_domains_verify_dns'),

    # Admin website moderation
    path('admin/websites/', AdminWebsiteListView.as_view(), name='admin_websites_list'),
    path('admin/websites/<uuid:pk>/', AdminWebsiteDetailView.as_view(), name='admin_websites_detail'),
]
