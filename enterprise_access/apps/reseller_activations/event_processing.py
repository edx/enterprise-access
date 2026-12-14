"""
Applying stored reseller events to order items (tech spec §9.4).

Events are assumed to arrive at least once, in any order, possibly late. Each field of an order item is merged by
its own rule, not by arrival order, so any delivery order converges:

* ``first_seen_at`` only ever moves earlier;
* ``purchase_at`` is the earliest ``transactionDate`` of a BILL event;
* ``service_valid_until`` comes from the event with the latest ``time``.

REFUND, FAILED and CANCELED are recorded only. Removing access waits on Product and Legal (spec D-6, question I6).

Never log or store EFIDs (``subject``) or request bodies in messages: log event IDs instead.
"""
import logging

from django.db import transaction
from django.utils import timezone

from enterprise_access.apps.reseller_activations.constants import (
    ALERT_PREFIX,
    IgnoredReason,
    InboundEventStatus,
    OrderItemSource,
    UhcTransactionType
)
from enterprise_access.apps.reseller_activations.models import (
    ResellerInboundEvent,
    ResellerOrderItem,
    ResellerTenantConfig
)
from enterprise_access.apps.reseller_activations.uhc_events import parse_event_data

logger = logging.getLogger(__name__)


def apply_inbound_event(event_uuid):
    """
    Apply one stored event to its order item, and return the event with its new status.

    Safe to call more than once: an applied event is left alone. Any error marks the event ``failed`` (the
    dead-letter queue), and returns None.
    """
    try:
        with transaction.atomic():
            event = ResellerInboundEvent.objects.select_for_update().get(uuid=event_uuid)
            if event.status not in InboundEventStatus.APPLICABLE:
                return event
            _apply_locked_event(event)
            event.processed_at = timezone.now()
            event.save(update_fields=['status', 'error', 'order_item', 'processed_at', 'modified'])
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.exception('[Reseller events] Failed to apply event %s.', event_uuid)
        ResellerInboundEvent.objects.filter(uuid=event_uuid).update(
            status=InboundEventStatus.FAILED,
            error=type(exc).__name__[:255],
            processed_at=timezone.now(),
            modified=timezone.now(),
        )
        return None

    logger.info(
        '[Reseller events] %s event %s (%s): %s %s',
        event.reseller, event.event_id, event.event_type, event.status, event.error,
    )
    return event


def _apply_locked_event(event):
    """
    Set ``event.status``, ``event.error`` and ``event.order_item``. The caller holds the event's row lock.
    """
    parsed = parse_event_data(event.event_type, event.data)

    if not parsed.order_item_id:
        # A subscription event that doesn't name an order item: recorded only.
        _set_outcome(event, InboundEventStatus.APPLIED)
        return

    tenant = _find_tenant(event, parsed.product_id)
    if tenant is None:
        return

    order_item, created = ResellerOrderItem.objects.get_or_create(
        vendor_id=event.vendor_id,
        order_item_id=parsed.order_item_id,
        defaults={
            'tenant': tenant,
            'product_id': parsed.product_id,
            'efid': event.subject,
            'first_seen_at': event.created,
            'sources': [OrderItemSource.EVENT],
        },
    )
    if not created:
        order_item = ResellerOrderItem.objects.select_for_update().get(pk=order_item.pk)
        if (order_item.tenant_id, order_item.product_id, order_item.efid) != (
            tenant.pk, parsed.product_id, event.subject,
        ):
            # Either UHC sent bad data or someone is replaying another member's purchase.
            _ignore(event, IgnoredReason.ORDER_ITEM_CONFLICT)
            return

    _merge_into_order_item(order_item, event, parsed)
    order_item.save()
    _set_outcome(event, InboundEventStatus.APPLIED, order_item=order_item)


def _find_tenant(event, product_id):
    """
    Return the active tenant that sells this product under this vendor ID, or ignore the event and return None.
    """
    tenants = list(ResellerTenantConfig.objects.filter(
        reseller=event.reseller, vendor_id=event.vendor_id, is_active=True,
    ))
    if not tenants:
        _ignore(event, IgnoredReason.VENDOR_UNKNOWN)
        return None
    for tenant in tenants:
        if product_id in tenant.product_ids:
            return tenant
    _ignore(event, IgnoredReason.PRODUCT_UNKNOWN)
    return None


def _merge_into_order_item(order_item, event, parsed):
    """
    Merge one event into an order item by field-specific rules, so that delivery order doesn't matter.
    """
    if OrderItemSource.EVENT not in order_item.sources:
        order_item.sources = [*order_item.sources, OrderItemSource.EVENT]

    order_item.first_seen_at = min(order_item.first_seen_at, event.created)

    if parsed.transaction_type == UhcTransactionType.BILL and (
        order_item.purchase_at is None or parsed.transaction_date < order_item.purchase_at
    ):
        order_item.purchase_at = parsed.transaction_date

    latest_time = order_item.service_valid_until_event_time
    if parsed.service_valid_until and (latest_time is None or event.event_time >= latest_time):
        order_item.service_valid_until = parsed.service_valid_until
        order_item.service_valid_until_event_time = event.event_time


def _ignore(event, reason):
    """
    Mark the event ignored, and alert: an ignored event usually means missing configuration or bad data.
    """
    logger.error(
        '%s Ignored %s event %s from vendor %s: %s.',
        ALERT_PREFIX, event.reseller, event.event_id, event.vendor_id, reason,
    )
    _set_outcome(event, InboundEventStatus.IGNORED, error=reason)


def _set_outcome(event, status, error='', order_item=None):
    """
    Set the fields that record what applying the event did. The caller saves them.
    """
    event.status = status
    event.error = error
    event.order_item = order_item
