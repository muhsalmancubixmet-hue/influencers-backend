"""
Standardized pagination utilities for Influencers.com REST APIs.

Enforces bounded page sizes across all collection endpoints per
BACKEND_ENGINEERING_RULES.md Section 4 (Pagination & Filtering Standards).
"""

from rest_framework.pagination import PageNumberPagination


class StandardPageNumberPagination(PageNumberPagination):
    """
    Bounded PageNumberPagination enforcing default page size 20 and ceiling 100.

    Prevents unbounded querysets or resource-exhaustion requests such as ?page_size=999999.
    """

    # Default number of records returned per page
    page_size = 20
    # Optional client query parameter allowing custom page size up to max_page_size
    page_size_query_param = 'page_size'
    # Strict upper ceiling preventing excessive database/memory load per request
    max_page_size = 100
