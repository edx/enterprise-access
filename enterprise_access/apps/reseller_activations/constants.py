"""
Constants for the reseller_activations app.
"""

# Prefix of log lines that alert the team (a Datadog monitor watches for it).
ALERT_PREFIX = '[Reseller ALERT]'

# Field sizes, from the UHC Store event fields (UHC System Manual pp.32-37).
EVENT_ID_MAX_LENGTH = 128
EVENT_TYPE_MAX_LENGTH = 128
VENDOR_ID_MAX_LENGTH = 64
PRODUCT_ID_MAX_LENGTH = 64
ORDER_ITEM_ID_MAX_LENGTH = 64
EFID_MAX_LENGTH = 128  # UHC EFIDs are 44 characters; the rest is headroom.


class Reseller:
    """
    Resellers whose store sells edX products.
    """
    UHC = 'uhc'
    CHOICES = ((UHC, 'UHC Store'),)


class InboundEventStatus:
    """
    Whether an inbound event has been applied to its order item.
    """
    RECEIVED = 'received'
    APPLIED = 'applied'
    IGNORED = 'ignored'
    FAILED = 'failed'
    CHOICES = (
        (RECEIVED, 'Received, not applied yet'),
        (APPLIED, 'Applied'),
        (IGNORED, 'Ignored'),
        (FAILED, 'Failed'),
    )
    # Events that may still be applied, e.g. when their BILL arrives later.
    APPLICABLE = (RECEIVED, FAILED, IGNORED)


class IgnoredReason:
    """
    Why an inbound event was ignored. Never PII.
    """
    PRODUCT_UNKNOWN = 'product_unknown'
    ORDER_ITEM_CONFLICT = 'order_item_conflict'


class OrderItemStatus:
    """
    Where a purchase is. Refunds and cancellations are kept in refunded_at / canceled_at, never in status.
    """
    PAID = 'paid'
    ASSIGNED = 'assigned'
    LICENSED = 'licensed'
    CHOICES = (
        (PAID, 'Paid, not licensed'),
        (ASSIGNED, 'License assigned, not activated'),
        (LICENSED, 'Licensed (activated)'),
    )


class ReviewReason:
    """
    Why an order item is flagged to the support team. Never PII.
    """
    DUPLICATE_BILL = 'duplicate_bill'
    DUPLICATE_PRODUCT_PURCHASE = 'duplicate_product_purchase'
    NO_PLAN_FOR_MONTH = 'no_plan_for_month'
    ENGAGEMENT_FAILED = 'engagement_failed'
