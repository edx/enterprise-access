"""
Models for the reseller_activations app (ENT-12589).

UHC's store sends an event each time something happens to a member's purchase. Every event is stored as received in
ResellerInboundEvent. A BILL event creates the ResellerOrderItem for the item bought, which then tracks the purchase
until its license is activated and UHC is told. ResellerProduct maps each reseller product to the edX setup serving it.
"""
from uuid import uuid4

from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django_extensions.db.models import TimeStampedModel
from simple_history.models import HistoricalRecords

from enterprise_access.apps.reseller_activations.constants import (
    EFID_MAX_LENGTH,
    EVENT_ID_MAX_LENGTH,
    EVENT_TYPE_MAX_LENGTH,
    ORDER_ITEM_ID_MAX_LENGTH,
    PRODUCT_ID_MAX_LENGTH,
    VENDOR_ID_MAX_LENGTH,
    InboundEventStatus,
    OrderItemStatus,
    Reseller
)

VENDOR_ID_HELP_TEXT = "edX's vendor ID at the reseller, as sent in events (vendorId)."


class ResellerProduct(TimeStampedModel):
    """
    One product sold in a reseller's store, and the edX setup that serves it: tenant, catalog, monthly plans and
    SSO provider. Products are added and edited in admin, with history.

    .. no_pii:
    """
    uuid = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    reseller = models.CharField(max_length=32, choices=Reseller.CHOICES, help_text='Which reseller sells this product.')
    vendor_id = models.CharField(max_length=VENDOR_ID_MAX_LENGTH, help_text=VENDOR_ID_HELP_TEXT)
    product_id = models.CharField(
        max_length=PRODUCT_ID_MAX_LENGTH,
        help_text="The reseller's product ID, as sent in events (data.productId), e.g. 203269_edX-Full-Access.",
    )
    enterprise_customer_uuid = models.UUIDField(
        db_index=True,
        help_text='The enterprise customer (tenant) whose members get this product.',
    )
    enterprise_catalog_uuid = models.UUIDField(
        null=True,
        blank=True,
        help_text='The catalog the monthly plans give access to.',
    )
    customer_agreement_uuid = models.UUIDField(
        null=True,
        blank=True,
        help_text='The license-manager customer agreement the monthly plans are created under.',
    )
    license_manager_product_id = models.IntegerField(
        null=True,
        blank=True,
        help_text='The license-manager product for the monthly plans. Its plan type must not require a Salesforce ID.',
    )
    plan_title_prefix = models.CharField(
        max_length=200,
        help_text='Monthly plans are titled "<prefix> YYYY-MM", e.g. "UHC Full Access 2027-01".',
    )
    plan_desired_num_licenses = models.PositiveIntegerField(
        default=500,
        help_text='Number of licenses in each monthly plan.',
    )
    lms_provider_id = models.CharField(
        max_length=255,
        help_text='The LMS SSO provider ID members of this product log in through, e.g. saml-uhc-full-access.',
    )
    is_active = models.BooleanField(
        default=True,
        help_text='Inactive products are ignored: their events are not processed and no plans are created.',
    )

    history = HistoricalRecords()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['reseller', 'vendor_id', 'product_id'], name='unique_reseller_product'),
        ]

    def __str__(self):
        return f'{self.reseller}:{self.product_id}'


class ResellerOrderItem(TimeStampedModel):
    """
    One item a member bought in a reseller's store, created from its first BILL event. ``(vendor_id,
    order_item_id)`` is unique. It tracks the purchase from paid, to license assigned, to license activated, to the
    reseller being told (Member Engagement). No history table, so EFIDs are never copied into one.

    .. pii: efid is the reseller's ID for the member (UHC External Facing ID); lms_user_id links it to an edX user.
       Deleted 90 days after the plan ends.
    .. pii_types: external_service, id
    .. pii_retirement: local_api
    """
    uuid = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    product = models.ForeignKey(
        ResellerProduct,
        on_delete=models.PROTECT,
        related_name='order_items',
        help_text='The product that was bought.',
    )
    vendor_id = models.CharField(max_length=VENDOR_ID_MAX_LENGTH, help_text=VENDOR_ID_HELP_TEXT)
    order_item_id = models.CharField(
        max_length=ORDER_ITEM_ID_MAX_LENGTH,
        help_text="The reseller's ID for this purchase (data.orderItemId).",
    )
    efid = models.CharField(
        max_length=EFID_MAX_LENGTH,
        help_text="The member's External Facing ID (subject). Case-sensitive: stored exactly as received.",
    )
    purchase_date = models.DateTimeField(
        help_text='Transaction date of the first BILL event (data.transactionDate), in UTC. Decides the monthly plan.',
    )
    access_ends_at = models.DateTimeField(
        help_text='End date of the purchase-month plan. The record is deleted 90 days after this date.',
    )
    service_valid_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Latest data.serviceValidUntil from the reseller, kept for reference only. Does not change access.',
    )
    service_valid_until_event_time = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Time of the event that set service_valid_until, so an older event cannot overwrite a newer value.',
    )
    status = models.CharField(
        max_length=16,
        choices=OrderItemStatus.CHOICES,
        default=OrderItemStatus.PAID,
        help_text='Where the purchase is: paid, license assigned, or license activated.',
    )
    refunded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When a REFUND or FAILED event arrived. Recorded only: all sales are final and the license is kept.',
    )
    canceled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When a CANCELED event arrived. Recorded only: all sales are final and the license is kept.',
    )
    lms_user_id = models.IntegerField(
        null=True,
        blank=True,
        db_index=True,
        help_text='The edX user matched to this purchase at login.',
    )
    subscription_plan_uuid = models.UUIDField(
        null=True,
        blank=True,
        help_text='The license-manager plan the license was assigned from.',
    )
    license_assigned_at = models.DateTimeField(null=True, blank=True, help_text='When the license was assigned.')
    license_uuid = models.UUIDField(null=True, blank=True, help_text='The assigned license-manager license.')
    licensed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When the member activated the license. Sent to the reseller as the enrollment date.',
    )
    engagement_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When the reseller confirmed the Member Engagement call.',
    )
    engagement_attempts = models.PositiveIntegerField(
        default=0,
        help_text='Number of Member Engagement calls tried.',
    )
    engagement_transaction_id = models.CharField(
        max_length=128,
        blank=True,
        default='',
        help_text="The reseller's transaction ID from a confirmed Member Engagement call.",
    )
    engagement_last_error = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text='Last Member Engagement error, without personal data.',
    )
    needs_review = models.BooleanField(
        default=False,
        db_index=True,
        help_text='Flagged for the support team to check.',
    )
    review_reason = models.CharField(
        max_length=64,
        blank=True,
        default='',
        help_text='Why it was flagged: a ReviewReason value.',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['vendor_id', 'order_item_id'], name='unique_reseller_order_item'),
        ]
        indexes = [
            models.Index(fields=['efid', 'status'], name='reseller_item_efid_status_idx'),
            models.Index(fields=['status', 'lms_user_id'], name='reseller_item_status_user_idx'),
        ]

    def __str__(self):
        return f'{self.vendor_id}:{self.order_item_id} ({self.status})'

    @property
    def is_eligible_for_license(self):
        """
        Whether a license may be assigned. All sales are final: a refund or cancellation never stops the license.
        """
        return self.status == OrderItemStatus.PAID

    def flag(self, reason):
        """
        Flag the item to the support team. Keeps the first reason while the item is still flagged. Does not save.
        """
        if not (self.needs_review and self.review_reason):
            self.review_reason = reason
        self.needs_review = True


class ResellerInboundEvent(TimeStampedModel):
    """
    One event a reseller sent us, stored before it is processed. ``(reseller, event_id)`` is unique, so a resent
    event is stored once. ``created`` is when we received it.

    .. pii: subject is the member's EFID (UHC External Facing ID). Deleted after 90 days.
    .. pii_types: external_service
    .. pii_retirement: local_api
    """
    uuid = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    reseller = models.CharField(max_length=32, choices=Reseller.CHOICES, help_text='Which reseller sent the event.')
    event_id = models.CharField(
        max_length=EVENT_ID_MAX_LENGTH,
        help_text="The reseller's event ID (id). Unique per reseller.",
    )
    event_type = models.CharField(
        max_length=EVENT_TYPE_MAX_LENGTH,
        help_text='The event type as received (type), e.g. uhc.uhcstore.transaction.external.v1.',
    )
    vendor_id = models.CharField(max_length=VENDOR_ID_MAX_LENGTH, help_text=VENDOR_ID_HELP_TEXT)
    subject = models.CharField(max_length=EFID_MAX_LENGTH, help_text="The member's External Facing ID (subject).")
    event_time = models.DateTimeField(help_text='When the reseller says the event happened (time).')
    reseller_order_item_id = models.CharField(
        max_length=ORDER_ITEM_ID_MAX_LENGTH,
        blank=True,
        default='',
        db_index=True,
        help_text="The reseller's order item ID (data.orderItemId).",
    )
    data = models.JSONField(
        default=dict,
        encoder=DjangoJSONEncoder,
        help_text="The event's data, exactly as received.",
    )
    status = models.CharField(
        max_length=16,
        choices=InboundEventStatus.CHOICES,
        default=InboundEventStatus.RECEIVED,
        db_index=True,
        help_text='Whether the event has been applied to its order item.',
    )
    error = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text='Why the event was ignored or failed, without personal data.',
    )
    attempt_count = models.PositiveIntegerField(default=0, help_text='Number of times processing was tried.')
    processed_at = models.DateTimeField(null=True, blank=True, help_text='When the event was last processed.')
    order_item = models.ForeignKey(
        ResellerOrderItem,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='inbound_events',
        help_text='The purchase this event was applied to.',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['reseller', 'event_id'], name='unique_reseller_inbound_event'),
        ]

    def __str__(self):
        return f'{self.reseller}:{self.event_id} ({self.status})'
