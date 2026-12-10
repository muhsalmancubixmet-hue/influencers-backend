from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import User, UserRole
from apps.common.models import SocialPlatform
from apps.creators.models import (
    CreatorProfile,
    CreatorService,
    PortfolioItem,
    ProfileStatus,
    SocialAccount,
    VerificationStatus,
)
from apps.websites.models import CreatorWebsite, WebsiteStatus


class StandardizedWebsiteModuleTests(TestCase):
    """
    Regression & security tests covering self-scoped creator website management,
    public portfolio resolution, fail-closed view tracking, and privacy boundaries.
    """

    def setUp(self):
        cache.clear()
        self.client = APIClient()

        # Primary test creator
        self.creator_user = User.objects.create_user(
            username='yoyo@example.com',
            email='yoyo@example.com',
            password='StrongPassword123!',
            role=UserRole.CREATOR,
            is_active=True,
        )
        self.creator = CreatorProfile.objects.create(
            user=self.creator_user,
            handle='yoyo',
            display_name='Yoyo',
            bio='Food & Travel Creator',
            about='Working with Kerala brands since 2020.',
            photo_url='https://cdn.example.com/yoyo-avatar.jpg',
            cover_url='https://cdn.example.com/yoyo-cover.jpg',
            verification_status=VerificationStatus.VERIFIED,
            status=ProfileStatus.ACTIVE,
        )

        # Second creator to verify subdomain isolation and uniqueness
        self.other_user = User.objects.create_user(
            username='ananya@example.com',
            email='ananya@example.com',
            password='StrongPassword123!',
            role=UserRole.CREATOR,
            is_active=True,
        )
        self.other_creator = CreatorProfile.objects.create(
            user=self.other_user,
            handle='ananya',
            display_name='Ananya Nair',
            status=ProfileStatus.ACTIVE,
        )
        self.other_website = CreatorWebsite.objects.create(
            creator=self.other_creator,
            subdomain='ananya',
            title='Ananya Nair',
            is_published=True,
            status=WebsiteStatus.PUBLISHED,
        )

        # Business user lacking creator profile
        self.business_user = User.objects.create_user(
            username='brand@example.com',
            email='brand@example.com',
            password='StrongPassword123!',
            role=UserRole.BUSINESS,
            is_active=True,
        )

        # Sample portfolio showcase & services for public serialization checks
        platform = SocialPlatform.objects.create(name='Instagram', slug='instagram')
        SocialAccount.objects.create(
            creator=self.creator,
            platform=platform,
            username='yoyo.kerala',
            profile_url='https://instagram.com/yoyo.kerala',
            followers_count=125000,
            engagement_rate=4.8,
            is_verified=True,
        )
        PortfolioItem.objects.create(
            creator=self.creator,
            title='Onam Sadya Reel',
            description='Editorial food film',
            media_url='https://cdn.example.com/reel1.jpg',
            media_type='IMAGE',
            brand_name='Kadal Spice',
            format_tag='Reel',
        )
        CreatorService.objects.create(
            creator=self.creator,
            name='60s Instagram Reel',
            description='End-to-end production',
            starting_price_cents=1500000,
            turnaround_days=5,
        )

    def test_creator_website_requires_creator_role(self):
        """Unauthenticated callers get 401 and business callers receive 403."""
        unauth_res = self.client.get('/api/v1/creator/website/')
        self.assertEqual(unauth_res.status_code, status.HTTP_401_UNAUTHORIZED)

        self.client.force_authenticate(user=self.business_user)
        biz_res = self.client.get('/api/v1/creator/website/')
        self.assertEqual(biz_res.status_code, status.HTTP_403_FORBIDDEN)

    def test_patch_whitelists_content_and_ignores_design_overrides(self):
        """Design fields and visitors_count cannot be injected via PATCH /creator/website/."""
        self.client.force_authenticate(user=self.creator_user)
        res = self.client.patch(
            '/api/v1/creator/website/',
            {
                'title': 'Yoyo Studio',
                'tagline': 'Visual stories from Kochi',
                'external_url': 'https://yoyokerala.com',
                'subdomain': 'yoyo',
                'template': 'FASHION',
                'accent_color': '#000000',
                'font_family': 'Comic Sans',
                'layout_style': 'Custom',
                'visitors_count': 999999,
                'is_published': True,
                'status': 'PUBLISHED',
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['title'], 'Yoyo Studio')
        self.assertEqual(res.data['external_url'], 'https://yoyokerala.com')
        self.assertEqual(res.data['public_url'], 'https://yoyo.influencers.com')
        self.assertFalse(res.data['is_published'])
        self.assertEqual(res.data['visitors_count'], 0)

        website = CreatorWebsite.objects.get(creator=self.creator)
        self.assertEqual(website.template, 'MINIMAL')
        self.assertEqual(website.accent_color, '#6366f1')
        self.assertEqual(website.visitors_count, 0)

    def test_subdomain_validation_blocks_reserved_duplicates_and_bad_urls(self):
        """Reserved subdomains, other creators' subdomains, and invalid URL schemes fail with 400."""
        self.client.force_authenticate(user=self.creator_user)

        for reserved in ('admin', 'api', 'www', 'localhost'):
            res = self.client.patch('/api/v1/creator/website/', {'subdomain': reserved}, format='json')
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        dup_res = self.client.patch('/api/v1/creator/website/', {'subdomain': 'ananya'}, format='json')
        self.assertEqual(dup_res.status_code, status.HTTP_400_BAD_REQUEST)

        xss_res = self.client.patch(
            '/api/v1/creator/website/',
            {'external_url': 'javascript:alert(1)'},
            format='json',
        )
        self.assertEqual(xss_res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_publish_unpublish_and_moderation_suspension_lock(self):
        """Creators can publish/unpublish active portfolios, while SUSPENDED sites fail with 403."""
        self.client.force_authenticate(user=self.creator_user)
        pub_res = self.client.post('/api/v1/creator/website/publish/')
        self.assertEqual(pub_res.status_code, status.HTTP_200_OK)
        self.assertTrue(pub_res.data['is_published'])
        self.assertEqual(pub_res.data['status'], 'PUBLISHED')

        unpub_res = self.client.post('/api/v1/creator/website/unpublish/')
        self.assertEqual(unpub_res.status_code, status.HTTP_200_OK)
        self.assertFalse(unpub_res.data['is_published'])
        self.assertEqual(unpub_res.data['status'], 'DRAFT')

        website = CreatorWebsite.objects.get(creator=self.creator)
        website.status = WebsiteStatus.SUSPENDED
        website.is_published = False
        website.save(update_fields=['status', 'is_published'])

        blocked_res = self.client.post('/api/v1/creator/website/publish/')
        self.assertEqual(blocked_res.status_code, status.HTTP_403_FORBIDDEN)

    def test_public_resolve_hides_drafts_resolves_slug_and_domain_and_strips_ids_and_pii(self):
        """Public resolve returns 404 for drafts/suspended, 200 when live, and never leaks IDs/PII."""
        CreatorWebsite.objects.create(
            creator=self.creator,
            subdomain='yoyo',
            title='Yoyo Official',
            tagline='Food & Travel Creator',
            external_url='https://yoyokerala.com',
            is_published=False,
            status=WebsiteStatus.DRAFT,
        )

        # Draft returns uniform 404
        draft_res = self.client.get('/api/v1/public/portfolios/resolve/?slug=yoyo')
        self.assertEqual(draft_res.status_code, status.HTTP_404_NOT_FOUND)

        # Missing query params returns 400
        bad_res = self.client.get('/api/v1/public/portfolios/resolve/')
        self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Publish portfolio
        self.client.force_authenticate(user=self.creator_user)
        self.client.post('/api/v1/creator/website/publish/')
        self.client.force_authenticate(user=None)

        # Resolve by slug and by subdomain variants
        slug_res = self.client.get('/api/v1/public/portfolios/resolve/?slug=yoyo')
        self.assertEqual(slug_res.status_code, status.HTTP_200_OK)

        prod_domain_res = self.client.get('/api/v1/public/portfolios/resolve/?domain=yoyo.influencers.com')
        self.assertEqual(prod_domain_res.status_code, status.HTTP_200_OK)

        local_domain_res = self.client.get('/api/v1/public/portfolios/resolve/?domain=yoyo.localhost:8082')
        self.assertEqual(local_domain_res.status_code, status.HTTP_200_OK)

        payload = slug_res.data
        self.assertEqual(payload['slug'], 'yoyo')
        self.assertEqual(payload['creator']['handle'], 'yoyo')
        self.assertEqual(payload['creator']['followers'], 125000)
        self.assertEqual(len(payload['creator']['portfolio']), 1)
        self.assertEqual(len(payload['creator']['services']), 1)

        # Verify zero internal DB IDs and zero private PII exposed anywhere
        raw_text = str(payload)
        self.assertNotIn('yoyo@example.com', raw_text)
        self.assertNotIn("'id'", raw_text)
        self.assertNotIn('creator_id', payload)

    def test_track_view_dedupes_filters_bots_and_fails_closed_on_cache_error(self):
        """Approximate view tracker counts unique human views once, skips bots, and fails safe on cache errors."""
        CreatorWebsite.objects.create(
            creator=self.creator,
            subdomain='yoyo',
            title='Yoyo Official',
            is_published=True,
            status=WebsiteStatus.PUBLISHED,
        )

        # Bot request ignored without incrementing
        bot_res = self.client.post(
            '/api/v1/public/portfolios/track-view/',
            {'slug': 'yoyo'},
            format='json',
            HTTP_USER_AGENT='Googlebot/2.1 (+http://www.google.com/bot.html)',
        )
        self.assertEqual(bot_res.status_code, status.HTTP_200_OK)
        self.assertFalse(bot_res.data['counted'])

        # First human hit increments atomically
        human_res_1 = self.client.post(
            '/api/v1/public/portfolios/track-view/',
            {'slug': 'yoyo'},
            format='json',
            HTTP_USER_AGENT='Mozilla/5.0 Chrome/130.0.0.0',
        )
        self.assertEqual(human_res_1.status_code, status.HTTP_200_OK)
        self.assertTrue(human_res_1.data['counted'])

        # Immediate repeat from same client/UA is deduplicated
        human_res_2 = self.client.post(
            '/api/v1/public/portfolios/track-view/',
            {'slug': 'yoyo'},
            format='json',
            HTTP_USER_AGENT='Mozilla/5.0 Chrome/130.0.0.0',
        )
        self.assertEqual(human_res_2.status_code, status.HTTP_200_OK)
        self.assertFalse(human_res_2.data['counted'])

        # Simulate cache outage: must fail-closed (no unsafe increment, no 500 error)
        with patch('apps.websites.api.v1.services.cache.add', side_effect=RuntimeError('Redis down')):
            cache_err_res = self.client.post(
                '/api/v1/public/portfolios/track-view/',
                {'slug': 'yoyo'},
                format='json',
                HTTP_USER_AGENT='Mozilla/5.0 Safari/537.36',
            )
            self.assertEqual(cache_err_res.status_code, status.HTTP_200_OK)
            self.assertFalse(cache_err_res.data['counted'])

        website = CreatorWebsite.objects.get(creator=self.creator)
        self.assertEqual(website.visitors_count, 1)

    def test_published_portfolio_with_domain_pending_resolves_and_publish_heals_status(self):
        """
        Portfolios with is_published=True and status=DOMAIN_PENDING must remain accessible
        on the platform subdomain/slug, and POST /publish/ transitions status cleanly to PUBLISHED.
        """
        website = CreatorWebsite.objects.create(
            creator=self.creator,
            subdomain='salu',
            title='Salu Portfolio',
            is_published=True,
            status=WebsiteStatus.DOMAIN_PENDING,
        )

        # Public resolver & view tracker must serve DOMAIN_PENDING when is_published=True
        res = self.client.get('/api/v1/public/portfolios/resolve/?slug=salu')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['slug'], 'salu')

        track_res = self.client.post(
            '/api/v1/public/portfolios/track-view/',
            {'slug': 'salu'},
            format='json',
            HTTP_USER_AGENT='Mozilla/5.0 Chrome/130.0.0.0',
        )
        self.assertEqual(track_res.status_code, status.HTTP_200_OK)
        self.assertTrue(track_res.data['counted'])

        # Calling publish endpoint heals sticky DOMAIN_PENDING status back to PUBLISHED
        self.client.force_authenticate(user=self.creator_user)
        pub_res = self.client.post('/api/v1/creator/website/publish/')
        self.assertEqual(pub_res.status_code, status.HTTP_200_OK)
        self.assertEqual(pub_res.data['status'], 'PUBLISHED')
        website.refresh_from_db()
        self.assertEqual(website.status, WebsiteStatus.PUBLISHED)
        self.assertTrue(website.is_published)


class DomainVerificationHardeningTests(TestCase):
    """
    Regression checks verifying live DNS probe non-simulation behavior and FQDN serializer validation.
    """

    def setUp(self) -> None:
        from rest_framework.test import APIClient
        from apps.creators.models import CreatorProfile

        self.client = APIClient()
        self.admin = User.objects.create_superuser(
            username='dom_admin',
            email='dom_admin@influencers.com',
            password='StrongDomainPass#2026!',
        )
        self.creator_user = User.objects.create_user(
            username='dom_creator',
            email='dom_creator@example.com',
            password='StrongDomainPass#2026!',
            role=UserRole.CREATOR,
        )
        self.creator = CreatorProfile.objects.create(
            user=self.creator_user,
            handle='domcreator',
            display_name='Dom Creator',
        )
        self.site = CreatorWebsite.objects.create(
            creator=self.creator,
            title='Dom Creator',
            subdomain='domcreator',
        )

    def test_connect_custom_domain_rejects_invalid_and_internal_domains(self) -> None:
        """ConnectCustomDomainSerializer rejects localhost, IPs, and influencers.com domains."""
        from apps.websites.api.v1.serializers import ConnectCustomDomainSerializer

        bad_inputs = ['localhost', '127.0.0.1', 'sub.influencers.com', 'not a domain!']
        for domain in bad_inputs:
            ser = ConnectCustomDomainSerializer(data={'domain': domain})
            self.assertFalse(ser.is_valid(), f"Expected '{domain}' to fail validation")

        good_ser = ConnectCustomDomainSerializer(data={'domain': 'https://Studio.Example.com/'})
        self.assertTrue(good_ser.is_valid())
        self.assertEqual(good_ser.validated_data['domain'], 'studio.example.com')

    def test_admin_domain_verify_does_not_simulate_by_default(self) -> None:
        """AdminDomainVerifyView defaults simulated=False and executes real resolver path."""
        from unittest.mock import patch
        from apps.websites.models import DomainRecord, DomainVerificationStatus

        rec = DomainRecord.objects.create(
            website=self.site,
            domain='nonexistent-unverified-example.invalid',
            dns_txt_token='verify=dom-abc123',
        )
        self.client.force_authenticate(user=self.admin)
        with patch(
            'apps.websites.services._resolve_live_dns_records',
            return_value={'a': None, 'cname': None, 'txt': None},
        ) as mock_probe:
            res = self.client.post(f'/api/v1/admin/domains/{rec.id}/verify-dns/', {}, format='json')
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            mock_probe.assert_called_once()
            self.assertEqual(res.data['verification_status'], DomainVerificationStatus.FAILED)
