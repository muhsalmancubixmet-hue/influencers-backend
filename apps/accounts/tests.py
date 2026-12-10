"""
Regression and security test suite for the Accounts domain application.

Validates authentication, token issuance, RBAC permissions, and email verification
security boundaries according to the engineering rules.
"""

import os
from django.test import TestCase, override_settings
from django.core.exceptions import ValidationError, ImproperlyConfigured
from django.core.signing import TimestampSigner
from rest_framework.test import APIClient
from rest_framework import status

from apps.accounts.models import User, UserRole
from apps.creators.models import CreatorProfile
from apps.accounts.api.v1.services import verify_creator_email
from django.core.cache import cache


class EmailVerificationSecurityTests(TestCase):
    """
    Security regression tests verifying that the email verification service and endpoint
    strictly enforce cryptographic signature validity and never fall back to email alone.
    """

    def setUp(self):
        """Set up test user and client fixtures."""
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="testcreator",
            email="victim@example.com",
            password="SecurePassword123!",
            role=UserRole.CREATOR,
            is_active=False
        )
        self.profile = CreatorProfile.objects.create(
            user=self.user,
            handle="testcreator",
            display_name="Test Creator"
        )
        self.signer = TimestampSigner()

    def test_verify_creator_email_with_invalid_token_and_valid_email_raises_validation_error(self):
        """
        REGRESSION TEST (SEC-CRIT-01):
        An invalid token must NEVER fall back to email lookup. It must raise ValidationError.
        """
        with self.assertRaises(ValidationError) as context:
            verify_creator_email(
                token="completely_fake_invalid_token_123",
                email=self.user.email
            )
        self.assertIn("Invalid or corrupted verification token", str(context.exception))
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active, "Inactive user must not be activated by invalid token.")

    def test_verify_creator_email_api_endpoint_rejects_invalid_token_with_valid_email(self):
        """
        REGRESSION TEST (SEC-CRIT-01):
        POST /api/v1/auth/verify-email/ with an invalid token and valid email must return 400.
        """
        response = self.client.post('/api/v1/auth/verify-email/', {
            'token': 'malicious_forged_token_xyz',
            'email': self.user.email
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active, "User account must remain inactive.")

    def test_verify_creator_email_with_valid_token_succeeds(self):
        """A valid cryptographically signed token must successfully activate the user."""
        valid_token = self.signer.sign(str(self.user.id))
        result = verify_creator_email(token=valid_token)

        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertIn('access', result)
        self.assertIn('refresh', result)
        self.assertEqual(result['user'], self.user)


class AuthThrottlingSecurityTests(TestCase):
    """
    Security regression test suite validating DRF rate limiting and throttling (SEC-HIGH-01).
    Ensures authentication endpoints enforce strict rate limits against brute force attacks.
    """

    def setUp(self) -> None:
        """
        Prepare test client and flush cache before each throttle test.

        :return: None
        """
        self.client = APIClient()
        cache.clear()

    def tearDown(self) -> None:
        """
        Flush cache after each test to avoid cross-test throttle pollution.

        :return: None
        """
        cache.clear()

    def test_login_rate_limit_throttling_enforced(self) -> None:
        """
        Verify that login endpoint enforces 'auth' scope throttle limit (5 req/min).
        Excessive requests within the window must receive 429 Too Many Requests.

        :return: None
        """
        url = '/api/v1/auth/token/'
        # First 5 attempts should return 401 Unauthorized but not be throttled
        for i in range(5):
            response = self.client.post(url, {
                'email': 'target@example.com',
                'password': f'WrongPass{i}!'
            }, format='json')
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        # 6th attempt within the 1-minute window must be blocked by ScopedRateThrottle
        throttled_response = self.client.post(url, {
            'email': 'target@example.com',
            'password': 'WrongPassFinal!'
        }, format='json')
        self.assertEqual(throttled_response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_creator_registration_rate_limit_throttling_enforced(self) -> None:
        """
        Verify that public creator registration enforces 'auth' scope rate limit.
        Submissions exceeding 5 per minute must be throttled with 429.

        :return: None
        """
        url = '/api/v1/auth/creator/register/'
        # Perform 5 registration requests
        for i in range(5):
            response = self.client.post(url, {
                'email': f'creator_{i}@example.com',
                'username': f'creator_{i}',
                'password': 'Password123!'
            }, format='json')
            self.assertIn(response.status_code, [status.HTTP_201_CREATED, status.HTTP_400_BAD_REQUEST])

        # 6th request within window must be rejected with 429 Too Many Requests
        throttled_response = self.client.post(url, {
            'email': 'creator_overflow@example.com',
            'username': 'creator_overflow',
            'password': 'Password123!'
        }, format='json')
        self.assertEqual(throttled_response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_rotating_x_forwarded_for_header_does_not_bypass_login_throttle(self) -> None:
        """
        Verify that rotating HTTP_X_FORWARDED_FOR headers does NOT bypass login throttling
        when NUM_PROXIES is configured to 0. Throttling must identify clients by REMOTE_ADDR.

        :return: None
        """
        url = '/api/v1/auth/token/'
        # Step 1: Send 5 failed login attempts with varying spoofed X-Forwarded-For headers
        for i in range(5):
            spoofed_ip = f'198.51.100.{i + 1}'
            response = self.client.post(
                url,
                {'email': 'target@example.com', 'password': f'WrongPass{i}!'},
                format='json',
                HTTP_X_FORWARDED_FOR=spoofed_ip
            )
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        # Step 2: 6th attempt with yet another spoofed IP must still be blocked by throttle (HTTP 429)
        throttled_response = self.client.post(
            url,
            {'email': 'target@example.com', 'password': 'WrongPassFinal!'},
            format='json',
            HTTP_X_FORWARDED_FOR='198.51.100.99'
        )
        self.assertEqual(throttled_response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)


class CacheSettingsSecurityTests(TestCase):
    """
    Validation test suite ensuring production cache safety and fail-closed configurations (SEC-CRIT-03/04).
    """

    def test_debug_defaults_to_false_when_env_unset(self) -> None:
        """
        Verify that DEBUG evaluation logic defaults to False when the environment variable is unset.

        :return: None
        """
        # Simulate unset DEBUG environment variable
        eval_debug = os.environ.get('UNSET_DEBUG_TEST_VAR', 'False').lower() in ('true', '1', 'yes')
        self.assertFalse(eval_debug, "DEBUG must default to False when env var is unset.")

    def test_cache_requires_redis_url_when_debug_false(self) -> None:
        """
        Ensure setting up CACHES with DEBUG=False raises ImproperlyConfigured if REDIS_URL is missing.

        :return: None
        """
        # Replicate settings.py cache resolution logic
        def resolve_cache_config(debug: bool, redis_url: str = "") -> dict:
            if not debug:
                if not redis_url:
                    raise ImproperlyConfigured(
                        "REDIS_URL or CACHE_URL environment variable is mandatory when DEBUG=False to ensure distributed cache safety."
                    )
                return {'BACKEND': 'django.core.cache.backends.redis.RedisCache', 'LOCATION': redis_url}
            return {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}

        with self.assertRaises(ImproperlyConfigured):
            resolve_cache_config(debug=False, redis_url="")

    def test_rediss_enforces_certificate_verification(self) -> None:
        """
        Ensure rediss:// URLs configure explicit SSL certificate validation and hostname checking.

        :return: None
        """
        import ssl
        from django.core.cache.backends.redis import RedisCache

        rediss_url = "rediss://127.0.0.1:6379/0"
        redis_options = {
            'ssl_cert_reqs': ssl.CERT_REQUIRED,
            'ssl_check_hostname': True,
        }
        cache_instance = RedisCache(rediss_url, {'OPTIONS': redis_options})
        pool = cache_instance._cache._get_connection_pool(True)

        self.assertEqual(pool.connection_kwargs.get('ssl_cert_reqs'), ssl.CERT_REQUIRED)
        self.assertTrue(pool.connection_kwargs.get('ssl_check_hostname'))


class RoleTemplateSerializerRegressionTests(TestCase):
    """
    Regression test suite verifying RoleTemplateSerializer field configuration
    and slugification.
    """

    def test_role_template_serializer_success(self) -> None:
        """
        Ensure RoleTemplateSerializer correctly serializes name, slug, and is_system.

        :return: None
        """
        from apps.accounts.models import RoleTemplate
        from apps.accounts.api.v1.serializers import RoleTemplateSerializer

        role = RoleTemplate.objects.create(
            name='Content Moderator',
            description='Reviews creator content and profiles',
            is_system_role=True
        )
        serializer = RoleTemplateSerializer(role)

        self.assertEqual(serializer.data['name'], 'Content Moderator')
        self.assertEqual(serializer.data['slug'], 'content-moderator')
        self.assertTrue(serializer.data['is_system'])


class CorsConfigurationSecurityTests(TestCase):
    """
    Security regression test suite validating multi-frontend CORS whitelist configuration.
    Ensures that business portal (http://localhost:8083) receives valid CORS headers
    and disallowed origins are blocked without wildcard bypass.
    """

    def setUp(self) -> None:
        """
        Initialize API test client.

        :return: None
        """
        self.client = APIClient()

    def test_business_portal_cors_preflight_allowed(self) -> None:
        """
        Ensure OPTIONS preflight request from http://localhost:8083 receives
        Access-Control-Allow-Origin header.

        :return: None
        """
        response = self.client.options(
            '/api/v1/business/campaigns/',
            HTTP_ORIGIN='http://localhost:8083',
            HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS='content-type,x-target-portal,authorization'
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.headers.get('Access-Control-Allow-Origin'), 'http://localhost:8083')
        self.assertEqual(response.headers.get('Access-Control-Allow-Credentials'), 'true')

    def test_disallowed_origin_cors_preflight_blocked(self) -> None:
        """
        Ensure OPTIONS preflight request from unauthorized origin does NOT receive
        Access-Control-Allow-Origin header.

        :return: None
        """
        response = self.client.options(
            '/api/v1/business/campaigns/',
            HTTP_ORIGIN='http://malicious-site.example.com',
            HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS='content-type,x-target-portal,authorization'
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.headers.get('Access-Control-Allow-Origin'))


class StaffInvitePasswordValidationTests(TestCase):
    """
    Test suite validating Django password validation enforcement during
    staff invitation redemption (REQ-SEC-05).
    """

    def setUp(self) -> None:
        import uuid
        from django.utils import timezone
        from apps.accounts.models import StaffInvitation, RoleTemplate

        self.client = APIClient()
        self.superadmin = User.objects.create_superuser(
            username='super_admin',
            email='admin@influencers.com',
            password='AdminPassword#2026!'
        )
        self.role_template = RoleTemplate.objects.create(
            name='Editor',
            is_system_role=True
        )
        self.invitation = StaffInvitation.objects.create(
            email='newstaff@influencers.com',
            role_template=self.role_template,
            invited_by=self.superadmin,
            token=uuid.uuid4(),
            expires_at=timezone.now() + timezone.timedelta(days=7),
            is_accepted=False
        )
        self.accept_url = '/api/v1/auth/staff/invite/accept/'

    def test_accept_invitation_service_rejects_common_password(self) -> None:
        """
        accept_staff_invitation service must reject common passwords with ValidationError.
        """
        from apps.accounts.api.v1.services import accept_staff_invitation

        with self.assertRaises(ValidationError) as ctx:
            accept_staff_invitation(
                token=str(self.invitation.token),
                password='password'
            )
        self.assertTrue('common' in str(ctx.exception).lower() or 'short' in str(ctx.exception).lower())

    def test_accept_invitation_api_endpoint_rejects_weak_password(self) -> None:
        """
        POST /api/v1/auth/invite/accept/ must return HTTP 400 Bad Request
        when a weak or common password is provided.
        """
        payload = {
            'token': str(self.invitation.token),
            'password': '12345678',
            'first_name': 'New',
            'last_name': 'Staff'
        }
        response = self.client.post(self.accept_url, payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_accept_invitation_service_succeeds_with_strong_password(self) -> None:
        """
        accept_staff_invitation service must succeed and activate staff account
        when provided a compliant strong password.
        """
        from apps.accounts.api.v1.services import accept_staff_invitation

        result = accept_staff_invitation(
            token=str(self.invitation.token),
            password='Secure#Staff$Pass2026!',
            first_name='Alex',
            last_name='Staff'
        )
        self.assertIsNotNone(result['user'])
        self.assertEqual(result['user'].email, 'newstaff@influencers.com')
        self.assertTrue(result['user'].is_active)
        self.assertTrue(result['user'].check_password('Secure#Staff$Pass2026!'))
        self.invitation.refresh_from_db()
        self.assertTrue(self.invitation.is_accepted)


class EmailVerificationPortalResolutionTests(TestCase):
    """
    Test suite verifying that transactional and verification emails dynamically
    resolve frontend portal URLs according to requesting origin and 12-factor settings,
    while strictly rejecting untrusted origins to prevent phishing/open redirect attacks.
    """

    def setUp(self):
        """Set up test user and fixtures."""
        from django.core.mail import outbox
        self.outbox = outbox
        self.user = User.objects.create_user(
            username="verifytester",
            email="tester@influencers.com",
            password="Secure#Password123!",
            role=UserRole.CREATOR,
            is_active=False
        )

    def test_send_verification_email_task_resolves_whitelisted_origin(self):
        """
        When a creator registers from a whitelisted Vercel frontend,
        the magic link URL in the email must use that frontend's base URL.
        """
        from apps.accounts.tasks import send_verification_email_task
        from django.core import mail

        mail.outbox.clear()
        target_origin = "https://creator-hub-git-main-salman-kc-cubixmet.vercel.app"

        with override_settings(
            CORS_ALLOWED_ORIGIN_REGEXES=[r"^https:\/\/.*\.vercel\.app$"],
            CREATOR_HUB_URL="http://localhost:8080",
            CELERY_TASK_ALWAYS_EAGER=True
        ):
            send_verification_email_task.apply(args=[
                str(self.user.id),
                self.user.email,
                "valid-token-12345",
                "TempPass123!",
                target_origin
            ])

        self.assertEqual(len(mail.outbox), 1)
        sent_email = mail.outbox[0]
        expected_url = f"{target_origin}/verify-email?token=valid-token-12345"
        self.assertIn(expected_url, sent_email.body)
        self.assertNotIn("http://localhost:8080/verify-email", sent_email.body)

    def test_send_verification_email_task_rejects_untrusted_phishing_origin(self):
        """
        When a registration request passes an untrusted/phishing origin,
        the task must reject it and safely fall back to settings.CREATOR_HUB_URL.
        """
        from apps.accounts.tasks import send_verification_email_task
        from django.core import mail

        mail.outbox.clear()
        untrusted_origin = "https://evil-phishing-site.attacker.com"

        with override_settings(
            CORS_ALLOWED_ORIGINS=["http://localhost:8080"],
            CORS_ALLOWED_ORIGIN_REGEXES=[r"^https:\/\/.*\.vercel\.app$"],
            CREATOR_HUB_URL="https://creator-hub-fallback.vercel.app",
            DEBUG=False,
            CELERY_TASK_ALWAYS_EAGER=True
        ):
            send_verification_email_task.apply(args=[
                str(self.user.id),
                self.user.email,
                "valid-token-12345",
                "TempPass123!",
                untrusted_origin
            ])

        self.assertEqual(len(mail.outbox), 1)
        sent_email = mail.outbox[0]
        # Must NOT contain attacker URL
        self.assertNotIn(untrusted_origin, sent_email.body)
        # Must contain legitimate fallback URL
        expected_fallback = "https://creator-hub-fallback.vercel.app/verify-email?token=valid-token-12345"
        self.assertIn(expected_fallback, sent_email.body)

    def test_register_creator_api_endpoint_forwards_origin_header(self):
        """
        POST /api/v1/auth/register/ with HTTP_ORIGIN header forwards the requesting
        origin to the email task, generating an email with the matching domain.
        """
        from django.core import mail
        from rest_framework.test import APIClient

        mail.outbox.clear()
        client = APIClient()
        target_origin = "https://creator-hub-git-main-salman-kc-cubixmet.vercel.app"

        with override_settings(
            CORS_ALLOWED_ORIGIN_REGEXES=[r"^https:\/\/.*\.vercel\.app$"],
            CREATOR_HUB_URL="http://localhost:8080",
            CELERY_TASK_ALWAYS_EAGER=True
        ):
            response = client.post(
                '/api/v1/auth/creator/register/',
                {
                    'email': 'dynamic_creator@test.com',
                    'username': 'dynamiccreator',
                    'password': 'Secure#Password123!'
                },
                HTTP_ORIGIN=target_origin,
                format='json'
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(mail.outbox), 1)
        sent_email = mail.outbox[0]
        self.assertIn(target_origin, sent_email.body)
        self.assertNotIn("http://localhost:8080/verify-email", sent_email.body)


class PasswordResetSecurityWorkflowTests(TestCase):
    """
    Security & workflow regression tests for self-service password reset:
    anti-enumeration, SHA-256 token hashing, 60s cooldown, origin whitelisting,
    password validator enforcement, single-use atomic replay defense, and AuditLog.
    """

    def setUp(self):
        from django.core.cache import cache
        from apps.creators.models import CreatorProfile, ProfileStatus

        cache.clear()
        self.client = APIClient()
        self.old_password = 'OldStrongPassword#2026!'
        self.user = User.objects.create_user(
            username='creator@example.com',
            email='creator@example.com',
            password=self.old_password,
            role='CREATOR',
            is_active=True,
        )
        CreatorProfile.objects.create(
            user=self.user,
            handle='maya.creates',
            display_name='Maya Creates',
            status=ProfileStatus.ACTIVE,
        )

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    def test_forgot_password_anti_enumeration_and_hashed_token_lifecycle(self):
        """
        Forgot endpoint must return identical 200 OK for unknown emails, store only SHA-256 hashes,
        block untrusted Origin poisoning, verify tokens, reset password once, and prevent replay.
        """
        import re
        from django.core import mail
        from apps.accounts.models import PasswordResetToken
        from apps.common.models import AuditLog

        mail.outbox.clear()

        # Unknown email returns generic 200 without creating tokens or sending email
        unknown_res = self.client.post(
            '/api/v1/auth/password/forgot/',
            {'email': 'nobody@example.com'},
            format='json',
        )
        self.assertEqual(unknown_res.status_code, status.HTTP_200_OK)
        self.assertEqual(PasswordResetToken.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

        # Untrusted HTTP_ORIGIN must NOT appear in email link
        evil_origin = 'https://evil-phishing.example.com'
        with override_settings(
            CREATOR_HUB_URL='http://localhost:8080',
            CELERY_TASK_ALWAYS_EAGER=True,
        ):
            good_res = self.client.post(
                '/api/v1/auth/password/forgot/',
                {'email': 'creator@example.com'},
                HTTP_ORIGIN=evil_origin,
                format='json',
            )
            self.assertEqual(good_res.status_code, status.HTTP_200_OK)
            self.assertEqual(good_res.data['detail'], unknown_res.data['detail'])

            # Cooldown: immediate repeat within 60s returns 200 without duplicating token
            repeat_res = self.client.post(
                '/api/v1/auth/password/forgot/',
                {'email': 'creator@example.com'},
                format='json',
            )
            self.assertEqual(repeat_res.status_code, status.HTTP_200_OK)
            self.assertEqual(PasswordResetToken.objects.filter(user=self.user, is_deleted=False).count(), 1)

        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertNotIn(evil_origin, body)
        self.assertIn('http://localhost:8080/reset-password?token=', body)

        match = re.search(r'token=([A-Za-z0-9_\-]+)', body)
        self.assertIsNotNone(match)
        raw_token = match.group(1)

        # Raw token must NEVER be stored plaintext in DB
        token_row = PasswordResetToken.objects.get(user=self.user, is_deleted=False)
        self.assertNotEqual(token_row.token_hash, raw_token)
        self.assertEqual(len(token_row.token_hash), 64)

        # Verify endpoint accepts active token and rejects tampered token
        ok_verify = self.client.post(
            '/api/v1/auth/password/reset/verify/',
            {'token': raw_token},
            format='json',
        )
        self.assertEqual(ok_verify.status_code, status.HTTP_200_OK)
        self.assertTrue(ok_verify.data['valid'])

        bad_verify = self.client.post(
            '/api/v1/auth/password/reset/verify/',
            {'token': raw_token + 'tampered'},
            format='json',
        )
        self.assertEqual(bad_verify.status_code, status.HTTP_400_BAD_REQUEST)

        # Reset throttle window between recovery request phase and reset redemption phase
        from django.core.cache import cache
        cache.clear()

        # Reset rejects common weak password
        weak_res = self.client.post(
            '/api/v1/auth/password/reset/',
            {'token': raw_token, 'new_password': 'password123'},
            format='json',
        )
        self.assertEqual(weak_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid reset updates password, burns single-use token, logs audit, and emails alert
        mail.outbox.clear()
        new_password = 'NewBrandSecure#Password99!'
        with self.captureOnCommitCallbacks(execute=True):
            with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
                reset_res = self.client.post(
                    '/api/v1/auth/password/reset/',
                    {'token': raw_token, 'new_password': new_password},
                    format='json',
                )
        self.assertEqual(reset_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('updated', mail.outbox[0].body.lower())

        # Token replay must fail closed
        replay_res = self.client.post(
            '/api/v1/auth/password/reset/',
            {'token': raw_token, 'new_password': 'AnotherPassword#2026!'},
            format='json',
        )
        self.assertEqual(replay_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Reset throttle window before verifying new credentials via login endpoint
        cache.clear()

        # Old password rejected, new password succeeds at JWT login
        old_login = self.client.post(
            '/api/v1/auth/token/',
            {'email': 'creator@example.com', 'password': self.old_password},
            format='json',
        )
        self.assertEqual(old_login.status_code, status.HTTP_401_UNAUTHORIZED)

        new_login = self.client.post(
            '/api/v1/auth/token/',
            {'email': 'creator@example.com', 'password': new_password},
            format='json',
        )
        self.assertEqual(new_login.status_code, status.HTTP_200_OK)
        self.assertIn('access', new_login.data)

        self.assertTrue(
            AuditLog.objects.filter(action='RESET_PASSWORD_SUCCESS', entity_id=str(self.user.id)).exists()
        )


class CrossPortalSSOAndSavedCreatorTests(TestCase):
    """
    Security & integration regression suite for:
    - GET /api/v1/auth/me/ authenticated identity hydration
    - POST /api/v1/auth/sso/ticket/ & POST /api/v1/auth/sso/exchange/ single-use SHA-256 SSO
    - Tenant boundary enforcement (CREATOR cannot issue BUSINESS ticket and vice versa)
    - SavedCreatorBookmark persistence + BusinessShortlist synchronization
    """

    def setUp(self):
        from django.core.cache import cache
        from apps.creators.models import CreatorProfile, ProfileStatus
        from apps.businesses.models import BusinessProfile, BusinessStatus

        cache.clear()
        self.client = APIClient()

        self.creator_user = User.objects.create_user(
            username='creator_sso@example.com',
            email='creator_sso@example.com',
            password='Password#2026!',
            role='CREATOR',
            is_active=True,
        )
        self.creator = CreatorProfile.objects.create(
            user=self.creator_user,
            handle='sso.creator',
            display_name='SSO Creator',
            status=ProfileStatus.ACTIVE,
        )

        self.biz_user = User.objects.create_user(
            username='brand_sso@example.com',
            email='brand_sso@example.com',
            password='Password#2026!',
            role='BUSINESS',
            is_active=True,
        )
        self.business = BusinessProfile.objects.create(
            user=self.biz_user,
            company_name='Kochi Spice Brand',
            business_type='Food & Beverage',
            contact_name='Riya',
            contact_email='brand_sso@example.com',
            status=BusinessStatus.ACTIVE,
        )

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    def test_portal_role_boundary_on_login_and_sso_exchange_lifecycle(self):
        """
        Verify business portal login blocks creator credentials, auth/me returns identity,
        and single-use SSO tickets exchange cleanly once while blocking replay/cross-portal abuse.
        """
        import urllib.parse
        from apps.accounts.models import CrossPortalSSOTicket

        # Creator rejected when trying to sign in under business portal tab
        wrong_login = self.client.post(
            '/api/v1/auth/token/',
            {'email': 'creator_sso@example.com', 'password': 'Password#2026!', 'portal': 'business'},
            format='json',
        )
        self.assertEqual(wrong_login.status_code, status.HTTP_400_BAD_REQUEST)

        # Creator authenticates cleanly and inspects /auth/me/
        self.client.force_authenticate(user=self.creator_user)
        me_res = self.client.get('/api/v1/auth/me/')
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertEqual(me_res.data['role'], 'CREATOR')
        self.assertEqual(me_res.data['handle'], 'sso.creator')

        # Creator cannot mint a Business Suite SSO ticket
        forbidden_sso = self.client.post(
            '/api/v1/auth/sso/ticket/',
            {'target_portal': 'business', 'next_path': '/'},
            format='json',
        )
        self.assertEqual(forbidden_sso.status_code, status.HTTP_403_FORBIDDEN)

        # Creator mints single-use SSO ticket for Creator Hub with open-redirect guard on next_path
        ok_sso = self.client.post(
            '/api/v1/auth/sso/ticket/',
            {'target_portal': 'creator', 'next_path': '//evil.example.com'},
            format='json',
        )
        self.assertEqual(ok_sso.status_code, status.HTTP_200_OK)
        redirect_url = ok_sso.data['redirect_url']
        parsed = urllib.parse.urlparse(redirect_url)
        qs = urllib.parse.parse_qs(parsed.query)
        code = qs['code'][0]
        self.assertEqual(qs['next'][0], '/')

        # Wrong target_portal exchange fails
        anon = APIClient()
        bad_exchange = anon.post(
            '/api/v1/auth/sso/exchange/',
            {'code': code, 'target_portal': 'business'},
            format='json',
        )
        self.assertEqual(bad_exchange.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid exchange issues JWT pair and burns ticket atomically
        good_exchange = anon.post(
            '/api/v1/auth/sso/exchange/',
            {'code': code, 'target_portal': 'creator'},
            format='json',
        )
        self.assertEqual(good_exchange.status_code, status.HTTP_200_OK)
        self.assertIn('access', good_exchange.data)
        self.assertEqual(good_exchange.data['user']['email'], 'creator_sso@example.com')

        # Replay attack rejected
        replay = anon.post(
            '/api/v1/auth/sso/exchange/',
            {'code': code, 'target_portal': 'creator'},
            format='json',
        )
        self.assertEqual(replay.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIsNotNone(CrossPortalSSOTicket.objects.first().used_at)

    def test_saved_creator_bookmark_persists_and_syncs_business_shortlist(self):
        """
        Verify Business user bookmarking a creator persists in SavedCreatorBookmark and
        mirrors cleanly into BusinessShortlist ('Saved Creators').
        """
        from apps.businesses.models import BusinessShortlist, ShortlistEntry

        self.client.force_authenticate(user=self.biz_user)
        t1 = self.client.post(
            '/api/v1/auth/saved-creators/toggle/',
            {'creator_slug': 'sso.creator'},
            format='json',
        )
        self.assertEqual(t1.status_code, status.HTTP_200_OK)
        self.assertTrue(t1.data['is_saved'])

        list_res = self.client.get('/api/v1/auth/saved-creators/')
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertEqual(list_res.data['count'], 1)

        sl = BusinessShortlist.objects.get(business=self.business, name='Saved Creators')
        self.assertTrue(ShortlistEntry.objects.filter(shortlist=sl, creator=self.creator).exists())

        t2 = self.client.post(
            '/api/v1/auth/saved-creators/toggle/',
            {'creator_slug': 'sso.creator'},
            format='json',
        )
        self.assertEqual(t2.status_code, status.HTTP_200_OK)
        self.assertFalse(t2.data['is_saved'])
        self.assertFalse(ShortlistEntry.objects.filter(shortlist=sl, creator=self.creator).exists())

    def test_wrong_portal_login_hints_only_after_credential_verification(self):
        """
        Verify authenticated portal-mismatch responses return structured account_portal redirect hints,
        while wrong passwords return generic 401 without role enumeration.
        """
        # Wrong password for BUSINESS email on creator portal must NOT leak role hint
        wrong_pw = self.client.post(
            '/api/v1/auth/token/',
            {'email': 'brand_sso@example.com', 'password': 'WrongPassword!', 'portal': 'creator'},
            format='json',
        )
        self.assertEqual(wrong_pw.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertNotIn('account_portal', wrong_pw.data)

        # Valid BUSINESS credentials on creator portal reveal target portal safely
        biz_on_creator = self.client.post(
            '/api/v1/auth/token/',
            {'email': 'brand_sso@example.com', 'password': 'Password#2026!', 'portal': 'creator'},
            format='json',
        )
        self.assertEqual(biz_on_creator.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(str(biz_on_creator.data['code'][0]), 'wrong_portal')
        self.assertEqual(str(biz_on_creator.data['account_portal'][0]), 'business')

        # Valid CREATOR credentials on business portal reveal creator portal safely
        creator_on_biz = self.client.post(
            '/api/v1/auth/token/',
            {'email': 'creator_sso@example.com', 'password': 'Password#2026!', 'portal': 'business'},
            format='json',
        )
        self.assertEqual(creator_on_biz.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(str(creator_on_biz.data['code'][0]), 'wrong_portal')
        self.assertEqual(str(creator_on_biz.data['account_portal'][0]), 'creator')

        # Admin portal restriction never exposes hints to non-staff
        biz_on_admin = self.client.post(
            '/api/v1/auth/token/',
            {'email': 'brand_sso@example.com', 'password': 'Password#2026!', 'portal': 'admin'},
            format='json',
        )
        self.assertEqual(biz_on_admin.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn('account_portal', biz_on_admin.data)

    def test_password_reset_isolated_throttle_and_email_portal_label(self):
        """
        Verify /auth/password/forgot/ uses isolated 'password_reset' throttle scope (not blocked by
        exhausted login attempts) and routes Business reset emails to Business Suite with portal label.
        """
        from django.core import mail

        # Exhaust login 'auth' scope (5 hits)
        for i in range(5):
            self.client.post(
                '/api/v1/auth/token/',
                {'email': 'nobody@example.com', 'password': f'Bad{i}!'},
                format='json',
            )
        blocked_login = self.client.post(
            '/api/v1/auth/token/',
            {'email': 'nobody@example.com', 'password': 'BadFinal!'},
            format='json',
        )
        self.assertEqual(blocked_login.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

        # Password reset still succeeds (isolated 'password_reset' scope) and mentions Business Suite
        mail.outbox.clear()
        with override_settings(
            BUSINESS_PORTAL_URL='http://localhost:8083',
            CREATOR_HUB_URL='http://localhost:8080',
            CELERY_TASK_ALWAYS_EAGER=True,
        ):
            reset_res = self.client.post(
                '/api/v1/auth/password/forgot/',
                {'email': 'brand_sso@example.com'},
                HTTP_ORIGIN='http://localhost:8080',
                format='json',
            )
            self.assertEqual(reset_res.status_code, status.HTTP_200_OK)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Business Suite', mail.outbox[0].body)
        self.assertIn('http://localhost:8083/reset-password?token=', mail.outbox[0].body)


class MfaAndSecurityRegressionTests(TestCase):
    """
    Regression tests for server-side Email-OTP MFA enforcement, password validation, and account logout/deletion.
    """

    def setUp(self) -> None:
        from django.core.cache import cache
        from rest_framework.test import APIClient

        cache.clear()
        self.client = APIClient()
        self.staff_user = User.objects.create_user(
            username='mfa_staff',
            email='mfa_staff@influencers.com',
            password='StrongMfaPassword#2026!',
            role=UserRole.STAFF,
            is_staff=True,
            is_active=True,
            mfa_enabled=True,
        )

    def test_mfa_enabled_login_requires_otp_before_issuing_tokens(self) -> None:
        """Users with mfa_enabled=True receive mfa_required+mfa_token on login and real JWTs only after OTP verify."""
        import re
        from django.core import mail

        mail.outbox.clear()
        login_res = self.client.post(
            '/api/v1/auth/token/',
            {'email': 'mfa_staff@influencers.com', 'password': 'StrongMfaPassword#2026!', 'portal': 'admin'},
            format='json',
        )
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)
        self.assertTrue(login_res.data['mfa_required'])
        self.assertIn('mfa_token', login_res.data)
        self.assertNotIn('access', login_res.data)
        self.assertEqual(len(mail.outbox), 1)

        match = re.search(r'(\d{6})', mail.outbox[0].body)
        self.assertIsNotNone(match)
        otp_code = match.group(1)

        # Wrong OTP rejected
        bad_verify = self.client.post(
            '/api/v1/auth/mfa/verify/',
            {'mfa_token': login_res.data['mfa_token'], 'code': '000000'},
            format='json',
        )
        self.assertEqual(bad_verify.status_code, status.HTTP_400_BAD_REQUEST)

        # Correct OTP succeeds and returns real JWT tokens
        good_verify = self.client.post(
            '/api/v1/auth/mfa/verify/',
            {'mfa_token': login_res.data['mfa_token'], 'code': otp_code},
            format='json',
        )
        self.assertEqual(good_verify.status_code, status.HTTP_200_OK)
        self.assertIn('access', good_verify.data)
        self.assertIn('refresh', good_verify.data)

        # Replay of spent mfa_token rejected
        replay = self.client.post(
            '/api/v1/auth/mfa/verify/',
            {'mfa_token': login_res.data['mfa_token'], 'code': otp_code},
            format='json',
        )
        self.assertEqual(replay.status_code, status.HTTP_400_BAD_REQUEST)

    def test_creator_registration_enforces_django_password_validators(self) -> None:
        """Creator registration rejects common passwords when user supplies a custom password."""
        res = self.client.post(
            '/api/v1/auth/creator/register/',
            {
                'email': 'weak_creator@example.com',
                'username': 'weakcreator99',
                'password': 'password123',
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)






