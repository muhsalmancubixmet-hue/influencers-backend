"""
Periodic Celery background tasks for shared platform operations.
"""

import logging
from celery import shared_task
from django.utils import timezone

logger = logging.getLogger(__name__)


@shared_task
def dispatch_due_scheduled_notifications_task() -> int:
    """
    Transition scheduled broadcast notifications whose scheduled_at timestamp has elapsed to SENT.

    :return: Number of notifications transitioned to SENT.
    """
    from apps.common.models import Notification, NotificationStatus

    now = timezone.now()
    # Step 1: Locate all due scheduled notifications atomically
    due_qs = Notification.objects.filter(
        status=NotificationStatus.SCHEDULED,
        scheduled_at__isnull=False,
        scheduled_at__lte=now,
        is_deleted=False,
    )
    updated_count = due_qs.update(status=NotificationStatus.SENT, updated_at=now)
    if updated_count:
        logger.info("Dispatched %s due scheduled notification(s).", updated_count)
    return int(updated_count)
