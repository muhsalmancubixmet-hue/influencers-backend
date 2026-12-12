"""
Regression tests for Taxonomy endpoints and serializers (`apps/taxonomies`).
"""

from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import User, UserRole
from apps.taxonomies.models import Category, Location, LocationType


class TaxonomySecurityAndValidationTests(TestCase):
    """
    Verify location UUID validation, partial PATCH country preservation, and read-only public listings.
    """

    def setUp(self) -> None:
        self.client = APIClient()
        self.admin = User.objects.create_superuser(
            username='tax_admin',
            email='tax_admin@influencers.com',
            password='StrongTaxPassword#2026!',
        )
        self.country_ae = Location.objects.create(
            name='United Arab Emirates',
            type=LocationType.COUNTRY,
            country_code='AE',
            is_active=True,
        )
        self.city_dubai = Location.objects.create(
            name='Dubai',
            type=LocationType.CITY,
            parent=self.country_ae,
            country_code='AE',
            is_active=True,
        )
        self.category = Category.objects.create(name='Tech', slug='tech', is_active=True)

    def test_public_location_list_rejects_invalid_parent_id_uuid_cleanly(self) -> None:
        """Malformed parent_id UUID query params must return 400 Bad Request, never 500."""
        res = self.client.get('/api/v1/public/taxonomies/locations/', {'parent_id': 'not-a-uuid'})
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_public_location_search_does_not_write_rows_to_database(self) -> None:
        """AllowAny GET search must stay strictly read-only on DB Location rows."""
        initial_count = Location.objects.count()
        res = self.client.get('/api/v1/public/taxonomies/locations/', {'search': 'NonExistentCityXYZ'})
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(Location.objects.count(), initial_count)

    def test_partial_patch_preserves_existing_country_code(self) -> None:
        """Partial PATCH on a non-IN location must not silently reset country_code to 'IN'."""
        self.client.force_authenticate(user=self.admin)
        res = self.client.patch(
            f'/api/v1/admin/taxonomies/locations/{self.city_dubai.id}/',
            {'name': 'Dubai Marina'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.city_dubai.refresh_from_db()
        self.assertEqual(self.city_dubai.country_code, 'AE')
        self.assertEqual(self.city_dubai.name, 'Dubai Marina')
