"""
Python API for UHC Store events: store every delivery of an event, and keep the order item a BILL event describes.

Events may arrive more than once, in any order and late, so an order item is merged field by field rather than
overwritten, and any delivery order gives the same row.

Never log EFIDs (``subject``, ``efid``) or request bodies: log event and order item IDs instead.
"""
import logging
from datetime import datetime
from datetime import timezone as dt_timezone

import attrs
from django.db import transaction
from django.utils import timezone

from enterprise_access.apps.reseller_activations.constants import ALERT_PREFIX, UHC_LEGACY_EVENT_TYPE_PREFIX
from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent, ResellerOrderItem

logger = logging.getLogger(__name__)


@attrs.define(frozen=True)
class BillTransaction:
    """
    The fields of a BILL event that describe the item bought.
    """
    order_item_id: str
    product_id: str
    efid: str
    purchase_at: datetime
    service_valid_until: datetime | None = None


def normalize_uhc_event_type(event_type):
    """
    Return ``(event_type, used_legacy_prefix)``: the event type in lower case, with UHC's undocumented ``hc.``
    prefix read as ``uhc.``, and whether it had that prefix.
    """
    normalized = event_type.strip().lower()
    if normalized.startswith(UHC_LEGACY_EVENT_TYPE_PREFIX):
        return f'u{normalized}', True
    return normalized, False


def cohort_month_for(purchase_at):
    """
    The cohort of a purchase: its calendar month in UTC, as ``YYYY-MM``.
    """
    return purchase_at.astimezone(dt_timezone.utc).strftime('%Y-%m')


def record_uhc_event(*, event_id, event_type, vendor_id, event_time, payload, bill=None):
    """
    Store one delivery of a UHC event. Every delivery gets its own row, a resent ``event_id`` too, so the audit trail
    shows each time UHC sent it. Only the first delivery of an ``event_id`` is applied: for a BILL, it creates or
    updates the order item. A resend changes no order item, even if its content differs.

    Both writes share one transaction, so an event is never stored without its order item. Returns
    ``(event, is_new)``: the stored row, and whether it is the first delivery of its ``event_id``.

    Two deliveries of a new ``event_id`` that arrive at the same moment may both be applied (nothing makes the
    ``event_id`` unique). With the same content, that gives the same order item as applying one, because merging a
    BILL again changes nothing.
    """
    with transaction.atomic():
        first_delivery = ResellerInboundEvent.objects.filter(event_id=event_id).order_by('created').first()
        event = ResellerInboundEvent.objects.create(
            event_id=event_id,
            event_type=event_type,
            vendor_id=vendor_id,
            event_time=event_time,
            payload=payload,
        )
        if first_delivery:
            if first_delivery.payload != payload:
                logger.warning(
                    '[Reseller events] UHC resent event ID %s with different content. Stored it; applied only the '
                    'first delivery.', event_id,
                )
            return event, False
        if bill:
            _merge_order_item(vendor_id, bill, event_id)
    return event, True


def _merge_order_item(vendor_id, bill, event_id):
    """
    Create the order item for ``bill``, or merge ``bill`` into it:

    - ``purchase_at`` (and so ``cohort_month``) only moves earlier;
    - ``service_valid_until`` only moves later;
    - ``first_seen_at`` is set once, when the item is created.

    A BILL for an order item that belongs to another member or product changes nothing and is alerted on.
    """
    item, created = ResellerOrderItem.objects.select_for_update().get_or_create(
        vendor_id=vendor_id,
        order_item_id=bill.order_item_id,
        defaults={
            'product_id': bill.product_id,
            'efid': bill.efid,
            'purchase_at': bill.purchase_at,
            'service_valid_until': bill.service_valid_until,
            'first_seen_at': timezone.now(),
            'cohort_month': cohort_month_for(bill.purchase_at),
        },
    )
    if created:
        logger.info('[Reseller events] Created order item %s from event %s.', item, event_id)
        return

    if (item.efid, item.product_id) != (bill.efid, bill.product_id):
        logger.error(
            '%s Event %s is a BILL for order item %s, which belongs to another member or product. Not applied.',
            ALERT_PREFIX, event_id, item,
        )
        return

    changed_fields = []
    if bill.purchase_at < item.purchase_at:
        item.purchase_at = bill.purchase_at
        item.cohort_month = cohort_month_for(bill.purchase_at)
        changed_fields += ['purchase_at', 'cohort_month']
    if bill.service_valid_until and (
        item.service_valid_until is None or bill.service_valid_until > item.service_valid_until
    ):
        item.service_valid_until = bill.service_valid_until
        changed_fields.append('service_valid_until')
    if changed_fields:
        item.save(update_fields=changed_fields + ['modified'])
    logger.info(
        '[Reseller events] Merged event %s into order item %s; changed: %s.', event_id, item, changed_fields or 'none',
    )
