"""
Constants for the reseller_activations app.

Event names and values come from UHC's System Manual pp.32-37 (tech spec §9.4, page 4391239719).
"""

# Log messages that start with this are meant to alert someone: set the Datadog monitors on it.
ALERT_PREFIX = '[Reseller events ALERT]'


class Reseller:
    """
    Resellers whose stores sell enterprise products.
    """
    UHC = 'uhc'

    CHOICES = (
        (UHC, 'UHC Store'),
    )


class InboundEventStatus:
    """
    Where a stored reseller event is in processing.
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

    # Statuses that apply_inbound_event() will process. An applied event is never applied again.
    APPLICABLE = (RECEIVED, FAILED, IGNORED)


class IgnoredReason:
    """
    Why a stored event was ignored. Stored in ResellerInboundEvent.error, so never put PII here.
    """
    VENDOR_UNKNOWN = 'vendor_unknown'
    PRODUCT_UNKNOWN = 'product_unknown'
    ORDER_ITEM_CONFLICT = 'order_item_conflict'


class OrderItemSource:
    """
    What told us about an order item: the SSO login, a reseller event, or both.
    """
    SSO = 'sso'
    EVENT = 'event'


class UhcEventType:
    """
    The event types UHC documents. Examples in UHC's manual also use an ``hc.`` prefix (spec DR-13).
    """
    TRANSACTION = 'uhc.uhcstore.transaction.external.v1'
    SUBSCRIPTION = 'uhc.uhcstore.subscription.external.v1'

    ALL = (TRANSACTION, SUBSCRIPTION)

    # Seen in the manual's examples. Accepted, normalized to the documented ``uhc.`` prefix, and alerted on.
    LEGACY_PREFIX = 'hc.uhcstore.'


class UhcTransactionType:
    """
    Values of ``data.transactionType`` in a transaction event.
    """
    BILL = 'BILL'
    FAILED = 'FAILED'
    REFUND = 'REFUND'

    ALL = (BILL, FAILED, REFUND)


class UhcSubscriptionUpdate:
    """
    Values of ``data.updateType`` and ``data.updateValue`` in a subscription event.
    """
    TYPE_STATUS = 'STATUS'
    TYPES = (TYPE_STATUS,)

    ACTIVATED = 'ACTIVATED'
    CANCELED = 'CANCELED'
    VALUES = (ACTIVATED, CANCELED)


# The same check the Auth0 gate makes on OrderItemID (spec §8.2.3, rule 5). Format unconfirmed by UHC (question 13).
ORDER_ITEM_ID_PATTERN = r'^[A-Za-z0-9._-]{1,64}$'
VENDOR_ID_MAX_LENGTH = 64
PRODUCT_ID_MAX_LENGTH = 64
EFID_MAX_LENGTH = 128
EVENT_ID_MAX_LENGTH = 128
