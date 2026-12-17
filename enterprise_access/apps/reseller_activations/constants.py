"""
Constants for the reseller_activations app.
"""

# Field sizes, from the UHC Store event fields (UHC System Manual pp.32-37).
EVENT_ID_MAX_LENGTH = 128
EVENT_TYPE_MAX_LENGTH = 128
VENDOR_ID_MAX_LENGTH = 64
PRODUCT_ID_MAX_LENGTH = 64
ORDER_ITEM_ID_MAX_LENGTH = 64
EFID_MAX_LENGTH = 128

# A cohort is the calendar month of the purchase, as YYYY-MM.
COHORT_MONTH_PATTERN = r'^\d{4}-(0[1-9]|1[0-2])$'

# UHC Store event types (UHC System Manual pp.35-37). UHC's examples also use an undocumented "hc." prefix, so
# event types are compared after normalize_uhc_event_type().
UHC_TRANSACTION_EVENT_TYPE = 'uhc.uhcstore.transaction.external.v1'
UHC_SUBSCRIPTION_EVENT_TYPE = 'uhc.uhcstore.subscription.external.v1'
UHC_EVENT_TYPES = (UHC_TRANSACTION_EVENT_TYPE, UHC_SUBSCRIPTION_EVENT_TYPE)
UHC_LEGACY_EVENT_TYPE_PREFIX = 'hc.'


class UhcTransactionType:
    """
    The transactionType of a UHC transaction event. Only BILL creates or updates an order item; the others are
    stored only.
    """
    BILL = 'BILL'
    FAILED = 'FAILED'
    REFUND = 'REFUND'
    CHOICES = (BILL, FAILED, REFUND)


# Log lines that should page someone start with this, so a log monitor can match them.
ALERT_PREFIX = '[Reseller events ALERT]'
