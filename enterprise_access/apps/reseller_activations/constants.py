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
