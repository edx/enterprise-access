"""
Models for the reseller_activations app (ENT-12589).

UHC's store sends an event each time something happens to a member's purchase. Every event is kept as received in
ResellerInboundEvent, which is the audit trail. A BILL event also creates or updates the ResellerOrderItem for the
item bought.
"""
from uuid import uuid4

from django.core.validators import RegexValidator
from django.db import models
from django_extensions.db.models import TimeStampedModel

from enterprise_access.apps.reseller_activations.constants import (
    COHORT_MONTH_PATTERN,
    EFID_MAX_LENGTH,
    EVENT_ID_MAX_LENGTH,
    EVENT_TYPE_MAX_LENGTH,
    ORDER_ITEM_ID_MAX_LENGTH,
    PRODUCT_ID_MAX_LENGTH,
    VENDOR_ID_MAX_LENGTH
)


class ResellerInboundEvent(TimeStampedModel):
    """
    One delivery of an event UHC sent us, stored exactly as received. UHC may send an event more than once, and each
    delivery gets its own row, so ``event_id`` is not unique. Only the first delivery of an ``event_id`` is applied
    to order items.

    Rows are never changed, so this table is the audit trail. ``created`` is when we received the delivery.

    .. pii: payload holds the member's External Facing ID (EFID) in its ``subject`` field.
    .. pii_types: external_service
    .. pii_retirement: retained
    """
    uuid = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    event_id = models.CharField(
        max_length=EVENT_ID_MAX_LENGTH,
        help_text="UHC's ID for the event (id). Repeated when UHC resends the event.",
    )
    event_type = models.CharField(
        max_length=EVENT_TYPE_MAX_LENGTH,
        help_text='The event type as received (type), e.g. uhc.uhcstore.transaction.external.v1.',
    )
    vendor_id = models.CharField(
        max_length=VENDOR_ID_MAX_LENGTH,
        help_text="edX's vendor ID in the UHC store (vendorId).",
    )
    event_time = models.DateTimeField(help_text='When UHC says the event happened (time).')
    payload = models.JSONField(help_text='The whole request body, as received.')

    class Meta(TimeStampedModel.Meta):
        indexes = [
            models.Index(fields=['event_id'], name='reseller_event_id_idx'),
        ]

    def __str__(self):
        return f'{self.event_type}:{self.event_id}'


class ResellerOrderItem(TimeStampedModel):
    """
    One item a member bought in UHC's store, built from its BILL events. ``(vendor_id, order_item_id)`` is unique,
    so a resent or repeated BILL updates the item rather than adding another.

    .. pii: efid is the member's External Facing ID.
    .. pii_types: external_service
    .. pii_retirement: retained
    """
    uuid = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    vendor_id = models.CharField(
        max_length=VENDOR_ID_MAX_LENGTH,
        help_text="edX's vendor ID in the UHC store (vendorId).",
    )
    order_item_id = models.CharField(
        max_length=ORDER_ITEM_ID_MAX_LENGTH,
        help_text="UHC's ID for the item bought (data.orderItemId).",
    )
    product_id = models.CharField(
        max_length=PRODUCT_ID_MAX_LENGTH,
        help_text="UHC's ID for the product (data.productId).",
    )
    efid = models.CharField(
        max_length=EFID_MAX_LENGTH,
        help_text="The member's External Facing ID (subject).",
    )
    purchase_at = models.DateTimeField(help_text='When the member bought the item (data.transactionDate).')
    service_valid_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Until when UHC says the item is paid for (data.serviceValidUntil).',
    )
    first_seen_at = models.DateTimeField(help_text='When we first heard of this item.')
    cohort_month = models.CharField(
        max_length=7,
        validators=[RegexValidator(COHORT_MONTH_PATTERN, 'Enter the cohort month as YYYY-MM.')],
        help_text='The calendar month of purchase_at, as YYYY-MM.',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['vendor_id', 'order_item_id'], name='unique_reseller_order_item'),
        ]
        indexes = [
            models.Index(fields=['efid'], name='reseller_item_efid_idx'),
        ]

    def __str__(self):
        return f'{self.vendor_id}:{self.order_item_id}'
