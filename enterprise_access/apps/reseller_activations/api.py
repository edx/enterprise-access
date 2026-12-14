"""
Python API for reseller events: store each event once, then apply it asynchronously (tech spec §9.4).

Never log or store EFIDs (``subject``) or request bodies in messages: log event IDs instead.
"""
import logging
from functools import partial

from django.db import transaction

from enterprise_access.apps.reseller_activations.constants import InboundEventStatus
from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent
from enterprise_access.apps.reseller_activations.tasks import apply_reseller_inbound_event_task

logger = logging.getLogger(__name__)


def record_inbound_event(*, reseller, event_id, event_type, vendor_id, subject, event_time, data):
    """
    Store an event once, keyed by ``(reseller, event_id)``, and queue it to be applied after the commit.

    Returns ``(event, created)``. A repeat of an event already stored changes nothing, except that an event still
    waiting to be applied is queued again, in case the first queuing failed after the commit.
    """
    with transaction.atomic():
        event, created = ResellerInboundEvent.objects.get_or_create(
            reseller=reseller,
            event_id=event_id,
            defaults={
                'event_type': event_type,
                'vendor_id': vendor_id,
                'subject': subject,
                'event_time': event_time,
                'data': data,
            },
        )
        if not created:
            stored = (event.event_type, event.vendor_id, event.subject, event.event_time, event.data)
            same_content = stored == (event_type, vendor_id, subject, event_time, data)
            logger.info(
                '[Reseller events] Duplicate %s event %s (status %s, same content: %s).',
                reseller, event_id, event.status, same_content,
            )
            if not same_content:
                logger.warning(
                    '[Reseller events] %s reused event ID %s for different content. Kept the first one.',
                    reseller, event_id,
                )
        if created or event.status == InboundEventStatus.RECEIVED:
            transaction.on_commit(partial(apply_reseller_inbound_event_task.delay, str(event.uuid)))
    return event, created
