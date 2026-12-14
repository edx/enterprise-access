"""
Models for the reseller_activations app.

Only what the UHC events webhook needs (tech spec §9.1, ADR-05 option 5c). License issuance, acknowledgement and
cohort plans add their own fields and models.
"""
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django_extensions.db.models import TimeStampedModel
from simple_history.models import HistoricalRecords

from enterprise_access.apps.reseller_activations.constants import (
    EFID_MAX_LENGTH,
    EVENT_ID_MAX_LENGTH,
    PRODUCT_ID_MAX_LENGTH,
    VENDOR_ID_MAX_LENGTH,
    InboundEventStatus,
    Reseller
)


class ResellerTenantConfig(TimeStampedModel):
    """
    One enterprise customer whose products a reseller sells, and the reseller's IDs for them.

    An event is applied only if its vendor ID and product ID match an active row.

    .. no_pii:
    """
    uuid = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    reseller = models.CharField(max_length=32, choices=Reseller.CHOICES)
    enterprise_customer_uuid = models.UUIDField(
        unique=True,
        help_text='The enterprise customer that this reseller tenant provisions.',
    )
    vendor_id = models.CharField(
        max_length=VENDOR_ID_MAX_LENGTH,
        db_index=True,
        help_text="edX's vendor ID in the reseller's store (UHC: VID).",
    )
    product_ids = models.JSONField(
        default=list,
        help_text="The reseller's product IDs (UHC: SKUs) that belong to this tenant, as a JSON list of strings.",
    )
    is_active = models.BooleanField(default=True)

    history = HistoricalRecords()

    class Meta:
        verbose_name = 'Reseller tenant configuration'

    def __str__(self):
        return f'{self.reseller}:{self.enterprise_customer_uuid}'

    def clean(self):
        super().clean()
        if not isinstance(self.product_ids, list) or not all(
            isinstance(product_id, str) and product_id.strip() and len(product_id) <= PRODUCT_ID_MAX_LENGTH
            for product_id in self.product_ids
        ):
            raise ValidationError({'product_ids': 'Enter a JSON list of non-empty product ID strings.'})

        # A product must map to exactly one tenant, or an event can't tell which customer it is for.
        others = ResellerTenantConfig.objects.filter(
            reseller=self.reseller, vendor_id=self.vendor_id,
        ).exclude(pk=self.pk)
        taken = {product_id for other in others for product_id in other.product_ids}
        duplicates = sorted(taken.intersection(self.product_ids))
        if duplicates:
            raise ValidationError({'product_ids': f'Already used by another tenant: {", ".join(duplicates)}'})


class ResellerOrderItem(TimeStampedModel):
    """
    One item a member bought in a reseller's store. ``(vendor_id, order_item_id)`` identifies it.

    No simple_history: it would copy ``efid`` into history rows (spec §9.1, decision D-14).

    .. pii: efid is the reseller's ID for the member (UHC: External Facing ID). Retirement is not built yet: the
       spec proposes a time-based purge (§11.5) that waits on Privacy (gate G-11). Don't enable the UHC events
       webhook outside local and stage until it ships.
    .. pii_types: external_service
    .. pii_retirement: retained
    """
    uuid = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    tenant = models.ForeignKey(ResellerTenantConfig, on_delete=models.PROTECT, related_name='order_items')
    vendor_id = models.CharField(max_length=VENDOR_ID_MAX_LENGTH)
    order_item_id = models.CharField(max_length=64)
    product_id = models.CharField(max_length=PRODUCT_ID_MAX_LENGTH)
    efid = models.CharField(max_length=EFID_MAX_LENGTH)
    first_seen_at = models.DateTimeField(
        help_text='When we first heard of this item, from a login or an event. Never moved later.',
    )
    sources = models.JSONField(
        default=list,
        help_text='What told us about this item: "sso", "event" or both.',
    )
    purchase_at = models.DateTimeField(
        null=True, blank=True,
        help_text='The earliest transactionDate of a BILL event for this item. Events only.',
    )
    service_valid_until = models.DateTimeField(
        null=True, blank=True,
        help_text='serviceValidUntil from the event with the latest time. Events only.',
    )
    service_valid_until_event_time = models.DateTimeField(
        null=True, blank=True,
        help_text='The time of the event that set service_valid_until, so an older event never overwrites it.',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['vendor_id', 'order_item_id'], name='unique_reseller_order_item'),
        ]
        indexes = [
            models.Index(fields=['tenant', 'efid']),
        ]

    def __str__(self):
        return f'{self.vendor_id}:{self.order_item_id}'


class ResellerInboundEvent(TimeStampedModel):
    """
    One event a reseller sent us, stored before it's applied. ``(reseller, event_id)`` is the idempotency key.

    ``created`` is when we received it. Failed events are the dead-letter queue: replay them with
    ``./manage.py replay_reseller_inbound_events``.

    .. pii: subject is the reseller's ID for the member (UHC: External Facing ID). See ResellerOrderItem.
    .. pii_types: external_service
    .. pii_retirement: retained
    """
    uuid = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    reseller = models.CharField(max_length=32, choices=Reseller.CHOICES)
    event_id = models.CharField(max_length=EVENT_ID_MAX_LENGTH, help_text="The reseller's event ID.")
    event_type = models.CharField(max_length=128, help_text='The event type, normalized.')
    vendor_id = models.CharField(max_length=VENDOR_ID_MAX_LENGTH)
    subject = models.CharField(max_length=EFID_MAX_LENGTH)
    event_time = models.DateTimeField(help_text='When the reseller says the event happened.')
    data = models.JSONField(
        default=dict,
        encoder=DjangoJSONEncoder,
        help_text="The event's data object, as received.",
    )
    status = models.CharField(
        max_length=16,
        choices=InboundEventStatus.CHOICES,
        default=InboundEventStatus.RECEIVED,
        db_index=True,
    )
    error = models.CharField(
        max_length=255, blank=True, default='',
        help_text='Why the event was ignored or failed. Never PII.',
    )
    processed_at = models.DateTimeField(null=True, blank=True)
    order_item = models.ForeignKey(
        ResellerOrderItem,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='inbound_events',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['reseller', 'event_id'], name='unique_reseller_inbound_event'),
        ]

    def __str__(self):
        return f'{self.reseller}:{self.event_id} ({self.status})'
