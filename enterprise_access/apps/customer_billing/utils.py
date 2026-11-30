"""
Utility functions for customer billing app
"""
import logging
from datetime import datetime, timezone
from typing import Union

from django.apps import apps
from django.conf import settings

from enterprise_access.apps.customer_billing.constants import SUBSCRIPTION_ITEM_TYPE


def datetime_from_timestamp(timestamp: Union[int, float]) -> datetime:
    """
    Convert a Unix timestamp (seconds since epoch) into a timezone-aware UTC datetime.

    Args:
        timestamp (Union[int, float]): Unix timestamp in seconds.

    Returns:
        datetime.datetime: A timezone-aware datetime object with tzinfo set to UTC.
    """
    return datetime.fromtimestamp(timestamp, tz=timezone.utc)


def get_subscription_item_lines(invoice: dict) -> list[dict]:
    """
    Return the invoice lines that bill a subscription item. One-off invoice items (e.g. adjustments) are left out.
    """
    lines = (invoice.get('lines') or {}).get('data') or []
    return [line for line in lines if (line.get('parent') or {}).get('type') == SUBSCRIPTION_ITEM_TYPE]


def get_subscription_term_line(invoice: dict) -> dict | None:
    """
    Return the invoice line that bills the subscription's term: the first subscription item line that is not a
    proration. None if there is no such line.
    """
    return next((
        line for line in get_subscription_item_lines(invoice)
        if not line['parent'].get('subscription_item_details', {}).get('proration')
    ), None)


def get_subscription_first_item(subscription: dict) -> dict | None:
    """
    Return the first item of a subscription (a dict, as from ``Subscription.to_dict()``), or None if it has none.
    """
    items = (subscription.get('items') or {}).get('data') or []
    return items[0] if items else None


def is_renewed_term(subscription: dict) -> bool:
    """
    Whether a Stripe subscription (a dict, as from ``Subscription.to_dict()``) is in a renewed paid term: year 2 or
    later, rather than its trial or first paid year.

    The first paid term starts when the trial ends (or, without a trial, when the subscription starts), and each
    renewal starts a later period, so only a renewed term starts after that. Read from the payload alone, so a
    webhook's answer doesn't depend on which earlier events we received.
    """
    first_item = get_subscription_first_item(subscription)
    period_start = (first_item or {}).get('current_period_start')
    first_paid_term_start = subscription.get('trial_end') or subscription.get('start_date')
    return bool(period_start and first_paid_term_start and period_start > first_paid_term_start)
def get_subscription_period(subscription: dict) -> tuple[datetime | None, datetime | None]:
    """
    Return a Stripe subscription's ``(current_period_start, current_period_end)`` as aware UTC datetimes.

    Stripe reports the billing period on the subscription item, not the subscription. Either value is None
    when the payload has no items or the item leaves it out.
    """
    items = (subscription.get('items') or {}).get('data') or []
    item = items[0] if items else {}
    start, end = item.get('current_period_start'), item.get('current_period_end')
    return (
        datetime_from_timestamp(start) if start else None,
        datetime_from_timestamp(end) if end else None,
    )


logger = logging.getLogger(__name__)


def get_default_ssp_price_lookup_key() -> str | None:
    """
    Return the `stripe_price_lookup_key` for the default SSP product as
    configured by `SSP_DEFAULT_PRODUCT_SLUG` in settings.

    Falls back to the lookup key of the first active `SspProduct` (ordered by
    slug) if `SSP_DEFAULT_PRODUCT_SLUG` is unset or does not match any active
    product. Returns None only if there are no active SspProducts at all, or
    on error.
    """
    slug = getattr(settings, 'SSP_DEFAULT_PRODUCT_SLUG', None)
    try:
        SspProduct = apps.get_model('customer_billing', 'SspProduct')
        product = None
        if slug:
            product = SspProduct.objects.filter(slug=slug, is_active=True).only('stripe_price_lookup_key').first()
        if product is None:
            product = SspProduct.objects.filter(is_active=True).order_by('slug').only('stripe_price_lookup_key').first()
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("Error resolving default SSP price lookup key for slug=%s", slug)
        return None
    return getattr(product, 'stripe_price_lookup_key', None)


# Maps (email_type, product_type) → Django settings attribute name
CAMPAIGN_SETTINGS_MAP = {
    # Teams campaigns (existing)
    ('signup_confirmation', 'teams'): 'BRAZE_ENTERPRISE_PROVISION_SIGNUP_CONFIRMATION_CAMPAIGN',
    ('trial_ending_soon', 'teams'): 'BRAZE_ENTERPRISE_PROVISION_TRIAL_ENDING_SOON_CAMPAIGN',
    ('trial_cancellation', 'teams'): 'BRAZE_TRIAL_CANCELLATION_CAMPAIGN',
    ('trial_ended_cancellation', 'teams'): 'BRAZE_ENTERPRISE_PROVISION_TRIAL_END_SUBSCRIPTION_ENDED_CAMPAIGN',
    ('payment_receipt', 'teams'): 'BRAZE_ENTERPRISE_PROVISION_PAYMENT_RECEIPT_CAMPAIGN',
    ('trial_end_subscription_started', 'teams'): 'BRAZE_ENTERPRISE_PROVISION_TRIAL_END_SUBSCRIPTION_STARTED_CAMPAIGN',
    ('billing_error', 'teams'): 'BRAZE_BILLING_ERROR_CAMPAIGN',
    ('paid_cancellation', 'teams'): 'BRAZE_PAID_CANCELLATION_CAMPAIGN',
    ('paid_subscription_ended', 'teams'): 'BRAZE_ENTERPRISE_PROVISION_SUBSCRIPTION_ENDED_AND_CANCELLED_CAMPAIGN',
    ('paid_subscription_renewal_notice', 'teams'): 'BRAZE_ENTERPRISE_PROVISION_SUBSCRIPTION_RENEWAL_NOTICE_CAMPAIGN',
    ('renewal_reminder_40_day', 'teams'): 'BRAZE_SSP_RENEWAL_REMINDER_40_DAY_CAMPAIGN_UUID',
    ('renewal_reminder_72_hour', 'teams'): 'BRAZE_SSP_RENEWAL_REMINDER_72_HOUR_CAMPAIGN_UUID',
    ('renewal_cancellation_confirmation', 'teams'): 'BRAZE_SSP_RENEWAL_CANCELLATION_CONFIRMATION_CAMPAIGN_UUID',
    ('renewal_failed_payment', 'teams'): 'BRAZE_SSP_RENEWAL_FAILED_PAYMENT_CAMPAIGN_UUID',
    ('renewal_receipt', 'teams'): 'BRAZE_SSP_RENEWAL_RECEIPT_CAMPAIGN_UUID',
    ('renewal_reinstatement', 'teams'): 'BRAZE_SSP_RENEWAL_REINSTATEMENT_CAMPAIGN_UUID',

    # Essentials campaigns (new)
    ('signup_confirmation', 'essentials'): 'BRAZE_ESSENTIALS_SIGNUP_CONFIRMATION_CAMPAIGN',
    ('trial_ending_soon', 'essentials'): 'BRAZE_ESSENTIALS_TRIAL_ENDING_SOON_CAMPAIGN',
    ('trial_cancellation', 'essentials'): 'BRAZE_ESSENTIALS_TRIAL_CANCELLATION_CAMPAIGN',
    ('trial_ended_cancellation', 'essentials'): 'BRAZE_ENTERPRISE_PROVISION_TRIAL_END_SUBSCRIPTION_ENDED_CAMPAIGN',
    ('payment_receipt', 'essentials'): 'BRAZE_ESSENTIALS_PAYMENT_RECEIPT_CAMPAIGN',
    ('trial_end_subscription_started', 'essentials'): 'BRAZE_ESSENTIALS_TRIAL_END_SUBSCRIPTION_STARTED_CAMPAIGN',
    ('billing_error', 'essentials'): 'BRAZE_ESSENTIALS_BILLING_ERROR_CAMPAIGN',
    ('paid_cancellation', 'essentials'): 'BRAZE_ESSENTIALS_PAID_CANCELLATION_CAMPAIGN',
    ('paid_subscription_ended', 'essentials'): 'BRAZE_ENTERPRISE_PROVISION_SUBSCRIPTION_ENDED_AND_CANCELLED_CAMPAIGN',
    ('paid_subscription_renewal_notice', 'essentials'): (
        'BRAZE_ENTERPRISE_PROVISION_SUBSCRIPTION_RENEWAL_NOTICE_CAMPAIGN'
    ),
    ('renewal_reminder_40_day', 'essentials'): 'BRAZE_SSP_RENEWAL_REMINDER_40_DAY_CAMPAIGN_UUID',
    ('renewal_reminder_72_hour', 'essentials'): 'BRAZE_SSP_RENEWAL_REMINDER_72_HOUR_CAMPAIGN_UUID',
    ('renewal_cancellation_confirmation', 'essentials'): 'BRAZE_SSP_RENEWAL_CANCELLATION_CONFIRMATION_CAMPAIGN_UUID',
    ('renewal_failed_payment', 'essentials'): 'BRAZE_SSP_RENEWAL_FAILED_PAYMENT_CAMPAIGN_UUID',
    ('renewal_receipt', 'essentials'): 'BRAZE_SSP_RENEWAL_RECEIPT_CAMPAIGN_UUID',
    ('renewal_reinstatement', 'essentials'): 'BRAZE_SSP_RENEWAL_REINSTATEMENT_CAMPAIGN_UUID',
}


def get_product_type(ssp_product: 'SspProduct | None'):
    """Determine product type from the canonical SspProduct fields."""
    if ssp_product and ssp_product.academy_uuid is not None:
        return 'essentials'
    return 'teams'


def get_campaign_id(email_type, ssp_product: 'SspProduct | None' = None):
    """
    Resolve the Braze campaign UUID for a given email type and product.

    Args:
        email_type (str): One of 'signup_confirmation', 'trial_ending_soon',
            'trial_cancellation', 'trial_ended_cancellation', 'payment_receipt',
            'trial_end_subscription_started', 'billing_error',
            'paid_cancellation', 'paid_subscription_ended', 'paid_subscription_renewal_notice',
            'renewal_reminder_40_day', 'renewal_reminder_72_hour', 'renewal_cancellation_confirmation',
            'renewal_failed_payment', 'renewal_receipt', 'renewal_reinstatement'.
        ssp_product (SspProduct|None): The CheckoutIntent's product.

    Returns:
        str: The Braze campaign UUID from Django settings.

    Raises:
        ValueError: If no campaign is configured for the resolved (email_type, product_type).
    """
    product_type = get_product_type(ssp_product)
    settings_key = CAMPAIGN_SETTINGS_MAP.get((email_type, product_type))

    if not settings_key:
        raise ValueError(
            f"No campaign mapping found for email_type='{email_type}', "
            f"product_type='{product_type}'"
        )

    campaign_id = getattr(settings, settings_key, None)
    if not campaign_id:
        raise ValueError(
            f"Campaign setting '{settings_key}' is not configured "
            f"(email_type='{email_type}', product_type='{product_type}')"
        )

    logger.info(
        "Resolved campaign: email_type=%s, product_slug=%s, product_type=%s, campaign_id=%s",
        email_type,
        getattr(ssp_product, 'slug', None),
        product_type,
        campaign_id,
    )
    return campaign_id
