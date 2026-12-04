"""
Tasks for customer billing app.
"""

import logging
from datetime import datetime

import stripe
from braze.exceptions import BrazeClientError
from celery import shared_task
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.db import OperationalError

from enterprise_access.apps.api_client.braze_client import BrazeApiClient
from enterprise_access.apps.api_client.lms_client import LmsApiClient
from enterprise_access.apps.customer_billing.constants import (
    ANNUAL_RENEWAL_GRACE_PERIOD,
    BRAZE_DATE_FORMAT_1,
    BRAZE_DATE_FORMAT_2,
    BRAZE_TIMESTAMP_FORMAT,
    CheckoutSegmentEvents,
    StripeInvoiceBillingReason,
    StripeSubscriptionStatus
)
from enterprise_access.apps.customer_billing.models import CheckoutIntent, StripeEventSummary
from enterprise_access.apps.customer_billing.segment_payloads import (
    TRANSIENT_STRIPE_ERRORS,
    AcademyTitleUnavailableError,
    IncompleteOrderPayloadError,
    build_order_cancelled_properties,
    build_order_completed_properties
)
from enterprise_access.apps.customer_billing.stripe_api import (
    get_stripe_customer,
    get_stripe_payment_intent,
    get_stripe_payment_method,
    get_stripe_subscription,
    get_stripe_trialing_subscription,
    get_upcoming_invoice
)
from enterprise_access.apps.customer_billing.utils import (
    datetime_from_timestamp,
    get_campaign_id,
    get_product_type,
    get_subscription_first_item,
    get_subscription_period,
    get_subscription_term_line
)
from enterprise_access.apps.provisioning.utils import validate_trial_subscription
from enterprise_access.apps.track.segment import SEGMENT_DELIVERY_ERRORS, track_event_or_raise
from enterprise_access.tasks import LoggedTaskWithRetry
from enterprise_access.utils import cents_to_dollars, format_cents_for_user_display, format_datetime_obj

logger = logging.getLogger(__name__)


def _format_currency_for_braze(amount_cents, suffix=''):
    """Format a cents value for Braze templates."""
    if amount_cents is None:
        return None
    return format_cents_for_user_display(
        amount_cents,
        include_cents=False,
        suffix=suffix,
        include_currency_code=False,
    )


def _build_common_trigger_properties(ssp_product=None, organization_name=None, **extra):
    """
    Build the common trigger_properties dict shared across all email tasks.

    Includes:
            - product_slug / product_key: the SSP product key/slug (omitted when not provided)
      - academy_name: resolved from SspProduct when available
      - organization: the enterprise org name
      - Any extra kwargs passed in
    """
    properties = {}
    if ssp_product:
        properties.update({'product_slug': ssp_product.slug, 'product_key': ssp_product.slug})
        provided_academy_name = extra.get('academy_name')
        if provided_academy_name:
            properties['academy_name'] = provided_academy_name
        elif ssp_product.academy_uuid is not None:
            academy_name = ssp_product.academy_title
            if academy_name:
                properties['academy_name'] = academy_name

    if organization_name:
        properties['organization'] = organization_name

    # Avoid inserting keys with None values (tests expect absent keys, not None)
    filtered_extra = {k: v for k, v in extra.items() if v is not None}
    properties.update(filtered_extra)
    return properties


def _get_checkout_intent_with_product(checkout_intent_id):
    return CheckoutIntent.objects.select_related('ssp_product').get(id=checkout_intent_id)


def _get_latest_checkout_intent_for_enterprise_slug(enterprise_slug):
    return CheckoutIntent.get_latest_for_customer(customer_slug=enterprise_slug)


def get_enterprise_admins(enterprise_slug, raise_if_empty=False):
    """
    Fetches enterprise admin users for the given slug.
    """
    lms_client = LmsApiClient()
    enterprise_data = lms_client.get_enterprise_customer_data(
        enterprise_customer_slug=enterprise_slug,
    )
    admin_users = enterprise_data.get('admin_users', [])

    if not admin_users:
        logger.error(
            'No admin users found for enterprise slug: %s. Verify admin setup in LMS.',
            enterprise_slug,
        )
        if raise_if_empty:
            raise Exception(f'No admin users for enterprise slug {enterprise_slug}')
    return admin_users


def prepare_admin_braze_recipients(braze_client, admin_users, enterprise_slug, raise_if_empty=False):
    """
    Creates a list of braze recipients for the given enterprise admins.
    """
    recipients = []
    for admin in admin_users:
        try:
            admin_email = admin['email']
            recipient = braze_client.create_braze_recipient(
                user_email=admin_email,
                lms_user_id=admin.get('lms_user_id'),
            )
            recipients.append(recipient)

        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                'Failed to create Braze recipient for admin email %s: %s',
                admin_email,
                str(exc)
            )

    if not recipients:
        logger.error('No valid Braze recipients created for enterprise %s.', enterprise_slug)
        if raise_if_empty:
            raise BrazeClientError(f'No Braze recipients created for enterprise {enterprise_slug}')
    return recipients


def send_campaign_message(
    braze_client,
    braze_campaign_uuid,
    recipients,
    trigger_properties,
    organization_name,
    email_description,
):
    """
    Helper to send a braze campaign email to a list of recipients,
    using the given API-triggered campaign properties.
    """
    try:
        braze_client.send_campaign_message(
            braze_campaign_uuid,
            recipients=recipients,
            trigger_properties=trigger_properties,
        )
        logger.info(
            'Successfully sent %s for enterprise %s to %d recipients with properties %s',
            email_description, organization_name, len(recipients), trigger_properties,
        )
    except Exception as exc:
        logger.exception(
            'Braze API error: Failed to send %s for enterprise %s. Error: %s',
            email_description, organization_name, str(exc),
        )
        raise


@shared_task(base=LoggedTaskWithRetry)
def send_enterprise_provision_signup_confirmation_email(
    subscription_start_date: datetime,
    subscription_end_date: datetime,
    number_of_licenses: int,
    activation_link: str | None,
    organization_name: str,
    enterprise_slug: str,
    checkout_intent_id: int | None = None,
):
    """
    Send confirmation emails to enterprise admins after successful signup and provisioning.

    This task handles sending a confirmation email to enterprise admins when their
    subscription has been successfully set up. It includes both subscription details and
    trial period information if a valid trial subscription exists.

    Args:
        subscription_start_date (str): The start date of the subscription
        subscription_end_date (str): The end date of the subscription
        number_of_licenses (int): Number of licenses purchased/allocated
        activation_link (str | None): Link to activate the user account
        organization_name (str): Name of the enterprise organization
        enterprise_slug (str): URL-friendly slug for the enterprise
        checkout_intent_id (int | None): Specific CheckoutIntent that triggered the notification.

    Raises:
        BrazeClientError: If there's an error communicating with Braze
        Exception: For any other unexpected errors during email sending
    """
    is_valid, subscription = validate_trial_subscription(enterprise_slug)
    if not is_valid or not subscription:
        logger.error(
            'Email not sent: No valid trial subscription found for enterprise %s (slug: %s)',
            organization_name,
            enterprise_slug,
        )
        return

    logger.info(
        'Sending signup confirmation email for enterprise %s (slug: %s)', organization_name, enterprise_slug,
    )

    trial_start_date = datetime_from_timestamp(subscription['trial_start'])
    trial_end_date = datetime_from_timestamp(subscription['trial_end'])
    amount_cents = subscription['plan']['amount']

    total_cost_cents = amount_cents * number_of_licenses

    braze_client = BrazeApiClient()
    intent = None
    if checkout_intent_id is not None:
        try:
            intent = _get_checkout_intent_with_product(checkout_intent_id)
        except CheckoutIntent.DoesNotExist:
            logger.warning(
                'Signup confirmation email fallback: CheckoutIntent %s not found for enterprise slug %s.',
                checkout_intent_id,
                enterprise_slug,
            )

    if intent is None:
        intent = _get_latest_checkout_intent_for_enterprise_slug(enterprise_slug)

    ssp_product = intent.ssp_product if intent else None
    customer_name = intent.user.get_full_name() if intent else None

    campaign_id = get_campaign_id('signup_confirmation', ssp_product)
    admin_users = get_enterprise_admins(enterprise_slug, raise_if_empty=True)
    recipients = prepare_admin_braze_recipients(braze_client, admin_users, enterprise_slug, raise_if_empty=True)

    trigger_properties = _build_common_trigger_properties(
        ssp_product=ssp_product,
        organization_name=organization_name,
        subscription_start_date=format_datetime_obj(subscription_start_date, output_pattern=BRAZE_DATE_FORMAT_2),
        subscription_end_date=format_datetime_obj(subscription_end_date, output_pattern=BRAZE_DATE_FORMAT_2),
        number_of_licenses=number_of_licenses,
        activation_link=activation_link,
        # Do not include raw enterprise_slug in trigger properties (tests/templates expect URL only)
        enterprise_admin_portal_url=f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}/admin/subscriptions',
        trial_start_datetime=format_datetime_obj(trial_start_date, output_pattern=BRAZE_TIMESTAMP_FORMAT),
        trial_end_datetime=format_datetime_obj(trial_end_date, output_pattern=BRAZE_TIMESTAMP_FORMAT),
        plan_amount=float(cents_to_dollars(amount_cents)),
        plan_amount_formatted=_format_currency_for_braze(subscription['plan']['amount']),
        total_amount=float(cents_to_dollars(total_cost_cents)),
        total_amount_formatted=_format_currency_for_braze(total_cost_cents),
        customer_name=customer_name,
    )

    send_campaign_message(
        braze_client,
        campaign_id,
        recipients=recipients,
        trigger_properties=trigger_properties,
        organization_name=organization_name,
        email_description='signup confirmation email',
    )


@shared_task(base=LoggedTaskWithRetry)
def send_finalized_cancelation_email_task(checkout_intent_id, ended_at_timestamp):
    """
    Send Braze email notification when a paid subscription status becomes ``canceled``.

    This task handles sending a final cancelation confirmation email to enterprise
    admins. The email includes the date on which the subscription become canceled.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        ended_at_timestamp (int): Unix timestamp of when the subscription became canceled.

    Raises:
        BrazeClientError: If there's an error communicating with Braze
        Exception: For any other unexpected errors during email sending
    """
    checkout_intent = _get_checkout_intent_with_product(checkout_intent_id)
    _send_cancelation_campaign(
        checkout_intent,
        ended_at_timestamp,
        settings.BRAZE_SSP_CANCELATION_FINALIZATION_CAMPAIGN,
        'cancelation finalized email',
    )


@shared_task(base=LoggedTaskWithRetry)
def send_trial_cancellation_email_task(checkout_intent_id, cancel_at_timestamp):
    """
    Send Braze email notification when a trial subscription cancelation is scheduled.

    This task handles sending a scheduled cancelation confirmation email to enterprise
    admins. The email includes the (future) trial end date and a link to
    restart their subscription via the Stripe billing portal.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        cancel_at_timestamp (int): Unix timestamp of when the trial will become cancelled.

    Raises:
        BrazeClientError: If there's an error communicating with Braze
        Exception: For any other unexpected errors during email sending
    """
    checkout_intent = _get_checkout_intent_with_product(checkout_intent_id)
    campaign_id = get_campaign_id('trial_cancellation', checkout_intent.ssp_product)
    _send_cancelation_campaign(
        checkout_intent,
        cancel_at_timestamp,
        campaign_id,
        'trial cancelation email',
    )


@shared_task(base=LoggedTaskWithRetry)
def send_paid_cancellation_email_task(checkout_intent_id, cancel_at_timestamp):
    """
    Send Braze email notification when a paid subscription cancelation is scheduled.

    This task handles sending a scheduled cancelation confirmation email to enterprise
    admins. The email includes the subscription end date and a link to
    restart their subscription via the Stripe billing portal.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        cancel_at_timestamp (int): Unix timestamp of when the paid subscription will become canceled.

    Raises:
        BrazeClientError: If there's an error communicating with Braze
        Exception: For any other unexpected errors during email sending
    """
    checkout_intent = _get_checkout_intent_with_product(checkout_intent_id)
    campaign_id = get_campaign_id('paid_cancellation', checkout_intent.ssp_product)
    _send_cancelation_campaign(
        checkout_intent,
        cancel_at_timestamp,
        campaign_id,
        'paid cancelation scheduled email',
    )


def _send_cancelation_campaign(checkout_intent, ending_timestamp, campaign_identifier, email_description):
    """
    Helper for sending campaign message related to subscription cancelation.
    """
    enterprise_slug = checkout_intent.enterprise_slug

    admin_users = get_enterprise_admins(enterprise_slug, raise_if_empty=True)
    braze_client = BrazeApiClient()
    recipients = prepare_admin_braze_recipients(
        braze_client, admin_users, enterprise_slug, raise_if_empty=True,
    )

    logger.info(
        "Sending cancellation email for CheckoutIntent %s (enterprise slug: %s)",
        checkout_intent.id,
        enterprise_slug,
    )

    # Format end date for email template
    ending_date = format_datetime_obj(
        datetime_from_timestamp(ending_timestamp),
        output_pattern=BRAZE_DATE_FORMAT_2
    )

    ssp_product = checkout_intent.ssp_product
    braze_trigger_properties = _build_common_trigger_properties(
        ssp_product=ssp_product,
        trial_end_date=ending_date,
        period_end_date=ending_date,
        restart_subscription_url=f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}',
        product_type=get_product_type(ssp_product),
    )

    send_campaign_message(
        braze_client,
        campaign_identifier,
        recipients=recipients,
        trigger_properties=braze_trigger_properties,
        organization_name=checkout_intent.enterprise_name,
        email_description=email_description,
    )


@shared_task(base=LoggedTaskWithRetry)
def send_trial_ended_cancellation_email_task(checkout_intent_id: int):
    """
    Send Braze email notification when a trial subscription ends after being cancelled.

    Supports both Teams and Essentials via a single shared Braze campaign,
    disambiguated by the ``product_type`` trigger property.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record

    Raises:
        BrazeClientError: If there's an error communicating with Braze
        Exception: For any other unexpected errors during email sending
    """
    checkout_intent = _get_checkout_intent_with_product(checkout_intent_id)
    enterprise_slug = checkout_intent.enterprise_slug

    admin_users = get_enterprise_admins(enterprise_slug, raise_if_empty=True)
    braze_client = BrazeApiClient()
    recipients = prepare_admin_braze_recipients(
        braze_client, admin_users, enterprise_slug, raise_if_empty=True,
    )

    logger.info(
        "Sending trial ended cancellation email for CheckoutIntent %s (enterprise slug: %s)",
        checkout_intent.id,
        enterprise_slug,
    )

    ssp_product = checkout_intent.ssp_product
    campaign_id = get_campaign_id('trial_ended_cancellation', ssp_product)
    product_type = get_product_type(ssp_product)

    braze_trigger_properties = _build_common_trigger_properties(
        ssp_product=ssp_product,
        organization_name=checkout_intent.enterprise_name,
        product_type=product_type,
        product_type_display=product_type.capitalize(),
        enterprise_admin_portal_url=f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}',
    )

    send_campaign_message(
        braze_client,
        campaign_id,
        recipients=recipients,
        trigger_properties=braze_trigger_properties,
        organization_name=checkout_intent.enterprise_name,
        email_description='trial ended cancellation email',
    )


def _send_paid_lifecycle_campaign(checkout_intent_id, email_type, email_description, **extra_properties):
    """
    Send a paid subscription lifecycle email to the enterprise admins.

    The campaign is shared by Teams and Essentials, which are told apart by the ``product_type``
    trigger property. ``billing_url`` links to the admin portal's Billing tab.
    Not itself a Celery task; must be called from one.
    """
    checkout_intent = _get_checkout_intent_with_product(checkout_intent_id)
    enterprise_slug = checkout_intent.enterprise_slug
    ssp_product = checkout_intent.ssp_product
    admin_portal_url = f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}'

    admin_users = get_enterprise_admins(enterprise_slug, raise_if_empty=True)
    braze_client = BrazeApiClient()
    recipients = prepare_admin_braze_recipients(
        braze_client, admin_users, enterprise_slug, raise_if_empty=True,
    )

    logger.info(
        "Sending %s for CheckoutIntent %s (enterprise slug: %s)",
        email_description,
        checkout_intent.id,
        enterprise_slug,
    )

    product_type = get_product_type(ssp_product)
    braze_trigger_properties = _build_common_trigger_properties(
        ssp_product=ssp_product,
        organization_name=checkout_intent.enterprise_name,
        product_type=product_type,
        product_type_display=product_type.capitalize(),
        enterprise_admin_portal_url=admin_portal_url,
        billing_url=f'{admin_portal_url}/admin/billing',
        **extra_properties,
    )

    send_campaign_message(
        braze_client,
        get_campaign_id(email_type, ssp_product),
        recipients=recipients,
        trigger_properties=braze_trigger_properties,
        organization_name=checkout_intent.enterprise_name,
        email_description=email_description,
    )


@shared_task(base=LoggedTaskWithRetry)
def send_paid_subscription_ended_email_task(checkout_intent_id: int, ended_at_timestamp):
    """
    Send Braze email notification when a paid subscription ends after the customer cancelled it.

    This is the end-of-term counterpart of ``send_paid_cancellation_email_task``, which is sent
    when the cancellation is scheduled.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        ended_at_timestamp (int | float): Unix timestamp of when the subscription ended.

    Raises:
        BrazeClientError: If there's an error communicating with Braze
        Exception: For any other unexpected errors during email sending
    """
    _send_paid_lifecycle_campaign(
        checkout_intent_id,
        'paid_subscription_ended',
        'paid subscription ended email',
        subscription_end_date=format_datetime_obj(
            datetime_from_timestamp(ended_at_timestamp), output_pattern=BRAZE_DATE_FORMAT_2,
        ),
    )


@shared_task(base=LoggedTaskWithRetry)
def send_paid_subscription_renewal_notice_email_task(checkout_intent_id: int, invoice_data: dict):
    """
    Send Braze email notification when a paid subscription renews for another term.

    Sent in addition to the payment receipt email.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        invoice_data (dict): The Stripe payload of the paid renewal invoice.

    Raises:
        BrazeClientError: If there's an error communicating with Braze
        Exception: For any other unexpected errors during email sending
    """
    line_item = ((invoice_data.get('lines') or {}).get('data') or [{}])[0]
    period = line_item.get('period') or {}
    properties = {
        'number_of_licenses': line_item.get('quantity'),
        'total_billing_amount_formatted': _format_currency_for_braze(invoice_data.get('amount_paid')),
        'invoice_url': invoice_data.get('hosted_invoice_url'),
    }
    # Absent timestamps are left out, as the common properties builder drops None values.
    for key, timestamp, output_pattern in (
        ('renewal_date', invoice_data.get('created'), BRAZE_DATE_FORMAT_2),
        ('subscription_start_period', period.get('start'), BRAZE_TIMESTAMP_FORMAT),
        ('subscription_end_period', period.get('end'), BRAZE_TIMESTAMP_FORMAT),
        ('next_payment_date', period.get('end'), BRAZE_TIMESTAMP_FORMAT),
    ):
        if timestamp:
            properties[key] = format_datetime_obj(datetime_from_timestamp(timestamp), output_pattern=output_pattern)

    _send_paid_lifecycle_campaign(
        checkout_intent_id,
        'paid_subscription_renewal_notice',
        'paid subscription renewal notice email',
        **properties,
    )


def _format_price_per_license(invoice):
    """
    The price per license an invoice charges for the subscription's term: its term line's amount less that line's
    discounts, so a coupon shows in it as it does in the invoice total. None without a term line or quantity.
    """
    line = get_subscription_term_line(invoice)
    if not line or not line.get('quantity'):
        return None
    discount = sum(discount_amount['amount'] for discount_amount in line.get('discount_amounts') or [])
    return format_cents_for_user_display(round((line['amount'] - discount) / line['quantity']))


def _format_payment_method(payment_method):
    """
    Describe a Stripe PaymentMethod for an email, e.g. "Visa ending in 4242" or "Bank account ending in 6789" (the
    only kinds checkout and the billing page save). None for another kind: the email is sent without it, and the
    Braze template shows its fallback text.
    """
    if payment_method.type == 'card':
        return f'{payment_method.card.brand.capitalize()} ending in {payment_method.card.last4}'
    if payment_method.type == 'us_bank_account':
        return f'Bank account ending in {payment_method.us_bank_account.last4}'
    return None


def _get_invoice_payment_method_display(invoice_id):
    """
    Describe the payment method that paid an invoice, as ``_format_payment_method`` does. It is read from the
    invoice's payment, not the subscription's default, since a payment made on Stripe's hosted invoice page can use
    another one. Our Stripe API version no longer has ``Invoice.payment_intent``, so the payment comes from the
    invoice's InvoicePayments.

    None if no PaymentIntent paid the invoice (e.g. it was paid from the customer's credit balance), or Stripe refuses
    to give the payments or the payment method (e.g. one deleted since, or an API key restricted without that
    permission): the receipt is sent without it, since the task doesn't retry those errors. Transient errors are
    raised, so the task retries them.
    """
    try:
        invoice_payments = stripe.InvoicePayment.list(
            invoice=invoice_id, status='paid', expand=['data.payment.payment_intent'],
        ).to_dict()['data']
        for invoice_payment in invoice_payments:
            payment_intent = (invoice_payment.get('payment') or {}).get('payment_intent') or {}
            if payment_method_id := payment_intent.get('payment_method'):
                return _format_payment_method(get_stripe_payment_method(payment_method_id))
    except (stripe.InvalidRequestError, stripe.PermissionError) as exc:
        logger.warning('Renewal receipt for Stripe invoice %s sent without its payment method: %s', invoice_id, exc)
    return None


def _get_renewal_payment_method_display(subscription):
    """
    Describe the payment method Stripe will charge at renewal, as ``_format_payment_method`` does: the
    subscription's own, else the Stripe customer's default. None if there is none, it is another kind, or Stripe
    can't find it or refuses to give it (e.g. an API key restricted without that permission): the email is sent
    without it, since the task doesn't retry those errors, and the Braze template shows its fallback text.
    """
    payment_method_id = subscription.get('default_payment_method')
    if not payment_method_id:
        customer = get_stripe_customer(subscription['customer']).to_dict()
        payment_method_id = (customer.get('invoice_settings') or {}).get('default_payment_method')
    if not payment_method_id:
        return None
    try:
        payment_method = get_stripe_payment_method(payment_method_id)
    except (stripe.InvalidRequestError, stripe.PermissionError) as exc:
        logger.warning(
            'Renewal email for Stripe subscription %s sent without its payment method %s: %s',
            subscription.get('id'), payment_method_id, exc,
        )
        return None
    return _format_payment_method(payment_method)


def _get_renewing_subscription(stripe_subscription_id, email_description):
    """
    Read a paid subscription from Stripe for an email about its next renewal, and return it with its first item.
    ``(None, None)``, after logging why, if it won't renew: it is no longer active, it is scheduled to cancel, or it
    has no current period.

    Not ``get_stripe_subscription``: its 60-second cache could hide a cancellation made just before the task ran.
    """
    subscription = stripe.Subscription.retrieve(stripe_subscription_id).to_dict()
    status = subscription.get('status')
    cancel_at, cancel_at_period_end = subscription.get('cancel_at'), subscription.get('cancel_at_period_end')
    if status != StripeSubscriptionStatus.ACTIVE or cancel_at or cancel_at_period_end:
        logger.info(
            '%s not sent: Stripe subscription %s will not renew (status=%s, cancel_at=%s, cancel_at_period_end=%s)',
            email_description, stripe_subscription_id, status, cancel_at, cancel_at_period_end,
        )
        return None, None

    first_item = get_subscription_first_item(subscription)
    if not first_item or not first_item.get('current_period_end'):
        logger.error(
            '%s not sent: Stripe subscription %s has no current period', email_description, stripe_subscription_id,
        )
        return None, None
    return subscription, first_item


def _format_braze_date(timestamp, offset=None):
    """
    A Unix timestamp, moved by ``offset`` (a ``timedelta`` or ``relativedelta``) if given, as a date for a Braze email,
    e.g. "Jan 01, 2027". None for a missing timestamp.
    """
    if not timestamp:
        return None
    date = datetime_from_timestamp(timestamp) + (offset or relativedelta())
    return format_datetime_obj(date, output_pattern=BRAZE_DATE_FORMAT_2)


def _next_renewal_properties(subscription, first_item, upcoming_invoice):
    """
    The trigger properties of an email about a subscription's next renewal: its date, the term it starts, the
    licenses, what Stripe will charge (``upcoming_invoice``, Stripe's preview of the renewal invoice: licenses x
    price, less any coupon, plus pending invoice items) and the payment method it will be charged to.
    """
    renewal_timestamp = first_item['current_period_end']
    return {
        'renewal_date': _format_braze_date(renewal_timestamp),
        'new_term_end_date': _format_braze_date(renewal_timestamp, offset=relativedelta(years=1)),
        'license_count': first_item.get('quantity'),
        'renewal_amount': format_cents_for_user_display(upcoming_invoice['amount_due']),
        'payment_method': _get_renewal_payment_method_display(subscription),
    }


# autoretry_for replaces the base class's list, so its errors are listed again. Transient Stripe errors are retried
# too: the command never makes up a missed day, so a failed reminder would never be sent.
@shared_task(base=LoggedTaskWithRetry, autoretry_for=(*LoggedTaskWithRetry.autoretry_for, *TRANSIENT_STRIPE_ERRORS))
def send_renewal_reminder_email_task(
    checkout_intent_id: int, stripe_subscription_id: str, email_type: str, expected_period_end: int,
):
    """
    Send a paid-to-paid renewal reminder email to the enterprise admins before a paid subscription renews.

    Queued by the ``send_renewal_reminder_emails`` command. The subscription is read again from Stripe, so
    nothing is sent if it was canceled, or stopped being active, after the command selected it, or if its term
    no longer ends on the date the command selected it by.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        stripe_subscription_id (str): ID of the paid Stripe subscription that is about to renew
        email_type (str): The reminder to send, a key of ``RENEWAL_REMINDER_LEAD_TIMES``.
        expected_period_end (int): Unix timestamp of the term end the command selected the subscription by.
    """
    subscription, first_item = _get_renewing_subscription(
        stripe_subscription_id, f'Renewal reminder email {email_type}',
    )
    if not subscription:
        return
    # The command selected by the period end on the subscription's latest StripeEventSummary, which a missed webhook
    # leaves stale. If Stripe's differs, the reminder's lead time doesn't hold and its renewal date would be wrong.
    if first_item['current_period_end'] != expected_period_end:
        logger.warning(
            'Renewal reminder email %s not sent: Stripe subscription %s renews on %s, not on %s as selected',
            email_type, stripe_subscription_id, datetime_from_timestamp(first_item['current_period_end']),
            datetime_from_timestamp(expected_period_end),
        )
        return
    _send_paid_lifecycle_campaign(
        checkout_intent_id,
        email_type,
        f'{email_type.replace("_", " ")} email',
        **_next_renewal_properties(
            subscription, first_item, get_upcoming_invoice(subscription['customer'], stripe_subscription_id),
        ),
    )


def _format_list_price_renewal_amount(subscription_item):
    """
    What renewing a subscription item would cost at its own Stripe Price: licenses x the Price's unit amount, before
    any coupon or tax. Essentials Prices differ by academy, so it is never a fixed amount. None without a per-unit
    Price (e.g. a tiered one) or a quantity.
    """
    unit_amount = (subscription_item.get('price') or {}).get('unit_amount')
    quantity = subscription_item.get('quantity')
    if unit_amount is None or not quantity:
        return None
    return format_cents_for_user_display(unit_amount * quantity)


@shared_task(base=LoggedTaskWithRetry, autoretry_for=(*LoggedTaskWithRetry.autoretry_for, *TRANSIENT_STRIPE_ERRORS))
def send_renewal_cancellation_confirmation_email_task(
    checkout_intent_id: int, stripe_subscription_id: str, canceled_at_timestamp: int,
):
    """
    Send the renewal cancellation confirmation email when an admin cancels a paid subscription in a renewed term
    (year 2 or later): it stays active until the term ends and won't renew. A first paid year gets
    ``send_paid_cancellation_email_task`` instead.

    The subscription is read again from Stripe, so nothing is sent if the cancellation was reversed after this
    was queued. The renewal amount the admin won't be charged is the licenses at the plan's Stripe Price.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        stripe_subscription_id (str): ID of the Stripe subscription scheduled to cancel
        canceled_at_timestamp (int): Unix timestamp of the Stripe event that scheduled the cancellation.
    """
    # Not get_stripe_subscription: its 60-second cache could hide a reinstatement made just before this ran.
    subscription = stripe.Subscription.retrieve(stripe_subscription_id).to_dict()
    first_item = get_subscription_first_item(subscription) or {}
    ends_at = subscription.get('cancel_at') or (
        first_item.get('current_period_end') if subscription.get('cancel_at_period_end') else None
    )
    if subscription.get('status') != StripeSubscriptionStatus.ACTIVE or not ends_at:
        logger.info(
            'Renewal cancellation email not sent: Stripe subscription %s is no longer scheduled to cancel '
            '(status=%s)', stripe_subscription_id, subscription.get('status'),
        )
        return

    _send_paid_lifecycle_campaign(
        checkout_intent_id,
        'renewal_cancellation_confirmation',
        'renewal cancellation confirmation email',
        cancellation_date=_format_braze_date(canceled_at_timestamp),
        period_end_date=_format_braze_date(ends_at),
        license_count=first_item.get('quantity'),
        renewal_amount=_format_list_price_renewal_amount(first_item),
    )


@shared_task(base=LoggedTaskWithRetry, autoretry_for=(*LoggedTaskWithRetry.autoretry_for, *TRANSIENT_STRIPE_ERRORS))
def send_renewal_reinstatement_email_task(
    checkout_intent_id: int, stripe_subscription_id: str, reinstated_at_timestamp: int,
):
    """
    Send the renewal reinstatement email when an admin reverses the scheduled cancellation of a paid subscription in
    a renewed term (year 2 or later). It confirms the subscription will renew, with the next renewal date and
    amount. A first paid year gets ``send_paid_reinstatement_email_task`` instead.

    The subscription is read again from Stripe, so nothing is sent if it was canceled again, or stopped being
    active, after this was queued.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        stripe_subscription_id (str): ID of the reinstated Stripe subscription
        reinstated_at_timestamp (int): Unix timestamp of the Stripe event that reversed the cancellation.
    """
    subscription, first_item = _get_renewing_subscription(stripe_subscription_id, 'Renewal reinstatement email')
    if not subscription:
        return
    # Not get_upcoming_invoice: its 60-second cache could hide a seat or coupon change made just before reinstating.
    upcoming_invoice = stripe.Invoice.create_preview(
        customer=subscription['customer'], subscription=stripe_subscription_id,
    ).to_dict()
    _send_paid_lifecycle_campaign(
        checkout_intent_id,
        'renewal_reinstatement',
        'renewal reinstatement email',
        reinstatement_date=_format_braze_date(reinstated_at_timestamp),
        price_per_license=_format_price_per_license(upcoming_invoice),
        **_next_renewal_properties(subscription, first_item, upcoming_invoice),
    )


# How long the failed renewal payment email waits for invoice.payment_failed to start the grace period, since Stripe
# can deliver that event after the past_due update that queues the email: up to this many retries, this many seconds
# apart. At most Celery's default max_retries (3): self.retry is called without max_retries (see the task).
RENEWAL_GRACE_PERIOD_WAIT_RETRIES = 3
RENEWAL_GRACE_PERIOD_WAIT_SECONDS = 60


@shared_task(
    bind=True,
    base=LoggedTaskWithRetry,
    autoretry_for=(*LoggedTaskWithRetry.autoretry_for, *TRANSIENT_STRIPE_ERRORS),
)
def send_renewal_failed_payment_email_task(self, checkout_intent_id: int, stripe_subscription_id: str):
    """
    Send the failed renewal payment email when a paid subscription's renewal charge fails and its grace week starts:
    the current plan stays active for ``ANNUAL_RENEWAL_GRACE_PERIOD`` after the renewal date while Stripe retries.
    Queued once, when the subscription turns ``past_due`` in a renewed term. Stripe's retries during the week don't
    change the status again. A first paid year gets ``send_billing_error_email_task`` instead.

    The subscription is read again from Stripe, so nothing is sent if the invoice was paid after this was queued.
    If the failing invoice isn't the renewal invoice (e.g. a mid-term change), there is no grace week, so the
    billing error email is sent instead.

    The email promises the grace week, so it is sent only once ``invoice.payment_failed`` has kept the current plan
    active (``CheckoutIntent.in_renewal_grace_period``). Stripe can deliver that event after the ``past_due`` update,
    so the task waits for it, ``RENEWAL_GRACE_PERIOD_WAIT_RETRIES`` times. If the grace period still hasn't started
    (e.g. keeping the plan active halted), the plan ends on the renewal date and the billing error email is sent.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        stripe_subscription_id (str): ID of the past due Stripe subscription
    """
    # Not get_stripe_subscription: its 60-second cache could hide a payment made just before this ran.
    subscription = stripe.Subscription.retrieve(stripe_subscription_id, expand=['latest_invoice']).to_dict()
    status = subscription.get('status')
    if status != StripeSubscriptionStatus.PAST_DUE:
        logger.info(
            'Renewal failed payment email not sent: Stripe subscription %s is no longer past due (status=%s)',
            stripe_subscription_id, status,
        )
        return

    latest_invoice = subscription.get('latest_invoice') or {}
    first_item = get_subscription_first_item(subscription) or {}
    renewal_period_start = first_item.get('current_period_start')
    is_renewal_invoice = latest_invoice.get('billing_reason') == StripeInvoiceBillingReason.SUBSCRIPTION_CYCLE
    if not (is_renewal_invoice and renewal_period_start):
        logger.info(
            'Stripe subscription %s is past due on invoice %s (billing_reason=%s), not on its renewal invoice: '
            'queuing the billing error email instead of the renewal failed payment email',
            stripe_subscription_id, latest_invoice.get('id'), latest_invoice.get('billing_reason'),
        )
        send_billing_error_email_task.delay(checkout_intent_id=checkout_intent_id)
        return

    if not CheckoutIntent.objects.filter(id=checkout_intent_id, in_renewal_grace_period=True).exists():
        if self.request.retries < RENEWAL_GRACE_PERIOD_WAIT_RETRIES:
            logger.info(
                'Renewal failed payment email for Stripe subscription %s waits for its grace period to start '
                '(CheckoutIntent %s, attempt %s)', stripe_subscription_id, checkout_intent_id, self.request.retries + 1,
            )
            # Not max_retries=...: Celery keeps it on the task as override_max_retries, and so would cap the
            # autoretries of every later run of this task in the worker.
            raise self.retry(countdown=RENEWAL_GRACE_PERIOD_WAIT_SECONDS)
        logger.warning(
            'Stripe subscription %s is past due on its renewal invoice %s, but its grace period never started '
            '(CheckoutIntent %s): queuing the billing error email instead of the renewal failed payment email',
            stripe_subscription_id, latest_invoice.get('id'), checkout_intent_id,
        )
        send_billing_error_email_task.delay(checkout_intent_id=checkout_intent_id)
        return

    # What is left to pay: less than amount_due after a partial payment or a credit.
    amount_due = latest_invoice.get('amount_remaining')
    if amount_due is None:
        amount_due = latest_invoice.get('amount_due')
    _send_paid_lifecycle_campaign(
        checkout_intent_id,
        'renewal_failed_payment',
        'renewal failed payment email',
        renewal_date=_format_braze_date(renewal_period_start),
        grace_end_date=_format_braze_date(renewal_period_start, offset=ANNUAL_RENEWAL_GRACE_PERIOD),
        new_term_end_date=_format_braze_date(first_item.get('current_period_end')),
        license_count=first_item.get('quantity'),
        amount_due=format_cents_for_user_display(amount_due) if amount_due is not None else None,
        invoice_url=latest_invoice.get('hosted_invoice_url'),
        payment_method=_get_renewal_payment_method_display(subscription),
    )


@shared_task(base=LoggedTaskWithRetry, autoretry_for=(*LoggedTaskWithRetry.autoretry_for, *TRANSIENT_STRIPE_ERRORS))
def send_renewal_receipt_email_task(checkout_intent_id: int, invoice_data: dict):
    """
    Send the renewal receipt once a paid annual renewal is processed, i.e. next year's plan exists. It confirms the
    charge, the payment method it was charged to (read from Stripe) and the new term. A renewal paid late in the
    grace week keeps its original term dates, so its payment date can be after the renewal date. A first paid year
    gets ``send_payment_receipt_email`` instead.

    The handler queues it only after renewing the term the invoice's subscription line bills, so an invoice without
    that line is a bug: it is logged as an error and no receipt is sent, rather than one without its term and licenses.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        invoice_data (dict): The Stripe payload of the paid renewal invoice.
    """
    term_line = get_subscription_term_line(invoice_data)
    if not term_line:
        logger.error(
            'Renewal receipt not sent: Stripe invoice %s has no subscription term line (CheckoutIntent %s)',
            invoice_data.get('id'), checkout_intent_id,
        )
        return
    period = term_line.get('period') or {}
    amount_paid = invoice_data.get('amount_paid')
    _send_paid_lifecycle_campaign(
        checkout_intent_id,
        'renewal_receipt',
        'renewal receipt email',
        renewal_date=_format_braze_date(period.get('start')),
        new_term_end_date=_format_braze_date(period.get('end')),
        payment_date=_format_braze_date((invoice_data.get('status_transitions') or {}).get('paid_at')),
        license_count=term_line.get('quantity'),
        amount_paid=format_cents_for_user_display(amount_paid) if amount_paid is not None else None,
        price_per_license=_format_price_per_license(invoice_data),
        payment_method=_get_invoice_payment_method_display(invoice_data['id']),
        invoice_number=invoice_data.get('number'),
        invoice_url=invoice_data.get('hosted_invoice_url'),
        invoice_pdf_url=invoice_data.get('invoice_pdf'),
    )


@shared_task(base=LoggedTaskWithRetry)
def send_billing_error_email_task(checkout_intent_id: int):
    """
    Send Braze email notification when a subscription encounters a billing error
    (e.g., transitions to past_due).

    The email includes a link to the Stripe billing portal so admins can fix their
    payment method and restart the subscription.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
    """
    checkout_intent = _get_checkout_intent_with_product(checkout_intent_id)
    enterprise_slug = checkout_intent.enterprise_slug

    braze_client = BrazeApiClient()
    admin_users = get_enterprise_admins(enterprise_slug, raise_if_empty=False)
    if not admin_users:
        logger.warning(
            'Billing error email not sent: no admin users found for enterprise slug: %s',
            enterprise_slug,
        )
        return
    # Use tolerant recipient creation so individual failures don't abort the send
    recipients = prepare_admin_braze_recipients(
        braze_client,
        admin_users,
        enterprise_slug,
        raise_if_empty=True,
    )
    if not recipients:
        logger.warning(
            'Billing error email not sent: no Braze recipients created for CheckoutIntent %s (enterprise slug: %s)',
            checkout_intent_id,
            enterprise_slug,
        )
        raise BrazeClientError(
            f'No Braze recipients created for enterprise {enterprise_slug}'
        )

    logger.info(
        "Sending billing error email for CheckoutIntent %s (enterprise slug: %s)",
        checkout_intent_id,
        enterprise_slug,
    )

    campaign_id = get_campaign_id('billing_error', checkout_intent.ssp_product)

    trigger_properties = _build_common_trigger_properties(
        ssp_product=checkout_intent.ssp_product,
        organization_name=checkout_intent.enterprise_name,
        next_retry_date=None,
        enterprise_slug=enterprise_slug,
        enterprise_admin_portal_url=f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}',
        restart_subscription_url=f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}',
        customer_portal_url=getattr(settings, 'STRIPE_CUSTOMER_PORTAL_URL', None),
    )

    send_campaign_message(
        braze_client,
        campaign_id,
        recipients=recipients,
        trigger_properties=trigger_properties,
        organization_name=checkout_intent.enterprise_name,
        email_description='billing error email',
    )


def _send_reinstatement_campaign(checkout_intent_id: int, campaign_id: str, email_description: str):
    """
    Shared logic for sending a Braze reinstatement email for a given campaign.

    Not itself a Celery task; must be called from one (e.g. send_trial_reinstatement_email_task,
    send_paid_reinstatement_email_task).

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
        campaign_id (str): Braze campaign UUID to trigger
        email_description (str): Human-readable description used for logging
    """
    checkout_intent = _get_checkout_intent_with_product(checkout_intent_id)
    enterprise_slug = checkout_intent.enterprise_slug

    admin_users = get_enterprise_admins(enterprise_slug, raise_if_empty=True)
    braze_client = BrazeApiClient()
    recipients = prepare_admin_braze_recipients(
        braze_client, admin_users, enterprise_slug, raise_if_empty=True,
    )

    logger.info(
        "Sending %s for CheckoutIntent %s (enterprise slug: %s). "
        "Campaign ID: %r (type: %s)",
        email_description,
        checkout_intent_id,
        enterprise_slug,
        campaign_id,
        type(campaign_id).__name__,
    )

    product_type = get_product_type(checkout_intent.ssp_product)

    braze_trigger_properties = _build_common_trigger_properties(
        ssp_product=checkout_intent.ssp_product,
        organization_name=checkout_intent.enterprise_name,
        product_type=product_type,
        product_type_display=product_type.capitalize(),
        enterprise_admin_portal_url=f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}',
    )

    send_campaign_message(
        braze_client,
        campaign_id,
        recipients=recipients,
        trigger_properties=braze_trigger_properties,
        organization_name=checkout_intent.enterprise_name,
        email_description=email_description,
    )


@shared_task(base=LoggedTaskWithRetry)
def send_trial_reinstatement_email_task(checkout_intent_id: int):
    """
    Send Braze email notification when a trial subscription is reinstated after a scheduled cancellation.

    This task handles sending a confirmation email to enterprise admins when their
    trial subscription cancellation is reversed (i.e., the trial is restored).

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
    """
    _send_reinstatement_campaign(
        checkout_intent_id,
        settings.BRAZE_ENTERPRISE_SSP_TRIAL_SUBSCRIPTION_REINSTATED_CAMPAIGN,
        'trial subscription reinstatement email',
    )


@shared_task(base=LoggedTaskWithRetry)
def send_paid_reinstatement_email_task(checkout_intent_id: int):
    """
    Send Braze email notification when a paid subscription is reinstated after a scheduled cancellation.

    This task handles sending a confirmation email to enterprise admins when their
    paid subscription cancellation is reversed (i.e., the subscription is restored).

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record
    """
    _send_reinstatement_campaign(
        checkout_intent_id,
        settings.BRAZE_ENTERPRISE_SSP_PAID_SUBSCRIPTION_REINSTATED_CAMPAIGN,
        'paid subscription reinstatement email',
    )


@shared_task(base=LoggedTaskWithRetry)
def send_trial_ending_reminder_email_task(checkout_intent_id):
    """
    Send Braze email notification 72 hours before trial subscription ends.

    This task handles sending a reminder email to enterprise admins when their
    trial subscription is about to end. The email includes subscription details,
    renewal information, and a link to manage their subscription.

    Args:
        checkout_intent_id (int): ID of the CheckoutIntent record

    Raises:
        BrazeClientError: If there's an error communicating with Braze
        Exception: For any other unexpected errors during email sending
    """
    try:
        checkout_intent = _get_checkout_intent_with_product(checkout_intent_id)
    except CheckoutIntent.DoesNotExist:
        logger.error(
            "Email not sent: CheckoutIntent %s not found for trial ending reminder email",
            checkout_intent_id,
        )
        return

    enterprise_slug = checkout_intent.enterprise_slug

    admin_users = get_enterprise_admins(enterprise_slug, raise_if_empty=True)

    braze_client = BrazeApiClient()
    recipients = prepare_admin_braze_recipients(
        braze_client,
        admin_users,
        enterprise_slug,
        raise_if_empty=True,
    )
    if not recipients:
        logger.warning(
            (
                'Trial ending reminder email not sent: no Braze recipients created '
                'for CheckoutIntent %s (enterprise slug: %s)'
            ),
            checkout_intent_id,
            enterprise_slug,
        )
        raise BrazeClientError(
            f'No Braze recipients created for enterprise {enterprise_slug}'
        )

    logger.info(
        (
            "Sending trial ending reminder email for CheckoutIntent %s "
            "(enterprise slug: %s)"
        ),
        checkout_intent_id,
        enterprise_slug,
    )

    # Retrieve subscription details from Stripe
    try:
        if not checkout_intent.stripe_customer_id:
            logger.error(
                "Trial ending reminder email not sent: No Stripe customer ID for CheckoutIntent %s",
                checkout_intent_id,
            )
            return

        # Get the trialing subscription using the existing utility method
        subscription = get_stripe_trialing_subscription(
            checkout_intent.stripe_customer_id
        )

        if not subscription:
            logger.error(
                "Trial ending reminder email not sent: No active trial subscription found for customer %s",
                checkout_intent.stripe_customer_id,
            )
            return

        if not subscription["items"].data:
            logger.error(
                "Trial ending reminder email not sent: Subscription %s has no items",
                subscription.id,
            )
            return

        first_item = subscription["items"].data[0]
        renewal_date_formatted = format_datetime_obj(
            datetime_from_timestamp(first_item.current_period_end),
            output_pattern=BRAZE_TIMESTAMP_FORMAT,
        )
        license_count = first_item.quantity

        # Get payment method details with card brand
        payment_method_info = ""
        if subscription.default_payment_method:
            payment_method = stripe.PaymentMethod.retrieve(
                subscription.default_payment_method
            )
            if payment_method.type == "card":
                brand = (
                    payment_method.card.brand.capitalize()
                )  # e.g., "Visa", "Mastercard"
                last4 = payment_method.card.last4
                payment_method_info = f"{brand} ending in {last4}"

        total_paid_amount_formatted = "$0.00 USD"
        if subscription.id:
            subscription_created_summary = StripeEventSummary.get_latest_subscription_created(
                subscription.id
            )

            if subscription_created_summary and (
                    upcoming_invoice_amount_due := subscription_created_summary.upcoming_invoice_amount_due
            ) is not None:
                total_paid_amount_formatted = format_cents_for_user_display(
                    upcoming_invoice_amount_due
                )
            else:
                logger.warning(
                    "No invoice summary found for invoice %s, falling back to $0.00 USD",
                    subscription.latest_invoice,
                )

    except stripe.StripeError as exc:
        logger.error(
            "Stripe API error while fetching subscription details for CheckoutIntent %s: %s",
            checkout_intent_id,
            str(exc),
        )
        return
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error(
            "Error retrieving subscription details for CheckoutIntent %s: %s",
            checkout_intent_id,
            str(exc),
        )
        return

    campaign_id = get_campaign_id('trial_ending_soon', checkout_intent.ssp_product)

    trigger_properties = _build_common_trigger_properties(
        ssp_product=checkout_intent.ssp_product,
        organization_name=checkout_intent.enterprise_name,
        trial_end_date=renewal_date_formatted,
        number_of_licenses=license_count,
        enterprise_slug=enterprise_slug,
        enterprise_admin_portal_url=f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}/admin/subscriptions',
        # Backwards-compatible keys expected by tests/templates
        renewal_datetime=renewal_date_formatted,
        payment_method=payment_method_info,
        total_paid_amount=total_paid_amount_formatted,
        license_count=license_count,
        subscription_management_url=f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}/admin/subscriptions',
    )

    send_campaign_message(
        braze_client,
        campaign_id,
        recipients=recipients,
        trigger_properties=trigger_properties,
        organization_name=checkout_intent.enterprise_name,
        email_description='trial ending reminder email',
    )


@shared_task(base=LoggedTaskWithRetry)
def send_trial_end_and_subscription_started_email_task(
    subscription_id: str,
    checkout_intent_id: int,
):
    """
    Send an email to all enterprise admins notifying about trial end and subscription start.

    Args:
        subscription_id (str): Stripe subscription ID
        checkout_intent_id (int): CheckoutIntent DB ID
    """
    logger.info(
        "Sending trial end and subscription started email for subscription %s and checkout_intent %s",
        subscription_id, checkout_intent_id
    )

    subscription = get_stripe_subscription(subscription_id).to_dict()
    checkout_intent = _get_checkout_intent_with_product(checkout_intent_id)

    total_license = subscription.get('quantity')
    plan = subscription.get('plan', {})
    amount_cents = plan.get('amount', 0)
    billing_amount = str(cents_to_dollars(amount_cents)) if amount_cents else None
    total_billing_amount = amount_cents * total_license if amount_cents and total_license else None

    period_start, period_end = get_subscription_period(subscription)
    subscription_start_period = None
    subscription_end_period = None
    next_payment_date = None
    if period_start and period_end:
        subscription_start_period = format_datetime_obj(period_start, BRAZE_TIMESTAMP_FORMAT)
        subscription_end_period = format_datetime_obj(period_end, BRAZE_TIMESTAMP_FORMAT)
        next_payment_date = subscription_end_period

    organization_name = checkout_intent.enterprise_name
    enterprise_slug = checkout_intent.enterprise_slug

    invoice_url = None
    latest_invoice = subscription.get('latest_invoice')
    if latest_invoice:
        invoice_url = getattr(latest_invoice, 'hosted_invoice_url', None)
        if not invoice_url and isinstance(latest_invoice, dict):
            invoice_url = latest_invoice.get('hosted_invoice_url')

    braze_client = BrazeApiClient()
    # Create braze recipients for admin users; this flow should raise when no admins
    admin_users = get_enterprise_admins(enterprise_slug, raise_if_empty=True)
    recipients = prepare_admin_braze_recipients(braze_client, admin_users, enterprise_slug, raise_if_empty=True)

    campaign_id = get_campaign_id('trial_end_subscription_started', checkout_intent.ssp_product)

    trigger_properties = _build_common_trigger_properties(
        ssp_product=checkout_intent.ssp_product,
        organization_name=organization_name,
        subscription_start_date=subscription_start_period,
        number_of_licenses=total_license,
        enterprise_slug=enterprise_slug,
        enterprise_admin_portal_url=f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}',
        invoice_url=invoice_url,
        total_billing_amount_formatted=_format_currency_for_braze(total_billing_amount),
    )

    # Backwards-compatible aliases expected by existing tests/templates
    if subscription_start_period:
        trigger_properties['subscription_start_period'] = subscription_start_period
    if subscription_end_period:
        trigger_properties['subscription_end_period'] = subscription_end_period
    if next_payment_date:
        trigger_properties['next_payment_date'] = next_payment_date
    trigger_properties['total_license'] = total_license
    trigger_properties['billing_amount'] = billing_amount
    billing_amount_formatted = _format_currency_for_braze(total_billing_amount)
    if billing_amount_formatted is not None:
        trigger_properties['billing_amount_formatted'] = billing_amount_formatted
    if total_billing_amount is not None:
        trigger_properties['total_billing_amount'] = total_billing_amount

    send_campaign_message(
        braze_client,
        campaign_id,
        recipients=recipients,
        trigger_properties=trigger_properties,
        organization_name=organization_name,
        email_description='trial end and subscription started email',
    )


@shared_task(base=LoggedTaskWithRetry)
def send_payment_receipt_email(
    invoice_id,
    invoice_data,
    enterprise_customer_name,
    enterprise_slug,
):
    """
    Send payment receipt emails to enterprise admins after successful payment.

    Args:
        invoice_id (str): The Stripe invoice ID used to look up the StripeEventSummary
        invoice_data (dict): The Stripe invoice data containing payment details
        enterprise_customer_name (str): Name of the enterprise organization
        enterprise_slug (str): URL-friendly slug for the enterprise

    Raises:
        BrazeClientError: If there's an error communicating with Braze
        Exception: For any other unexpected errors during email sending
    """
    # Get invoice summary from StripeEventSummary for accurate quantity and amount data
    invoice_summary = StripeEventSummary.get_latest_invoice_paid(invoice_id)
    if not invoice_summary:
        logger.error(
            'Payment receipt confirmation email not sent: No invoice summary found for invoice %s (enterprise: %s)',
            invoice_id,
            enterprise_customer_name,
        )
        return

    admin_users = get_enterprise_admins(enterprise_slug, raise_if_empty=False)
    if not admin_users:
        # The customer might not yet be provisioned. If so, fall back to using the
        # email address associated with the CheckoutIntent.
        user = invoice_summary.checkout_intent.user
        admin_users = [{
            'email': user.email,
            'lms_user_id': user.lms_user_id,
        }]

    braze_client = BrazeApiClient()
    # Create braze recipients for admin users, tolerating per-recipient failures
    recipients = prepare_admin_braze_recipients(braze_client, admin_users, enterprise_slug, raise_if_empty=False)
    if not recipients:
        logger.warning(
            'Payment receipt confirmation email not sent: no Braze recipients created for enterprise %s (slug: %s)',
            enterprise_customer_name,
            enterprise_slug,
        )
        return

    logger.info(
        'Sending payment receipt confirmation email for enterprise %s (slug: %s)',
        enterprise_customer_name,
        enterprise_slug,
    )

    # Format the payment date
    formatted_payment_date = format_datetime_obj(
        datetime_from_timestamp(invoice_data.get('created', 0)), BRAZE_DATE_FORMAT_1
    )

    # Get payment method details by fetching from Stripe API
    # The payment_intent in invoice_data is a string ID, not an object
    payment_method_display = "Card - ****"
    billing_address = ""
    customer_name = ""

    payment_intent_id = invoice_data.get('payment_intent')
    if payment_intent_id:
        try:
            # Fetch the PaymentIntent object from Stripe
            payment_intent = get_stripe_payment_intent(payment_intent_id).to_dict()
            payment_method_id = payment_intent.get('payment_method')

            if payment_method_id:
                # Fetch the PaymentMethod object from Stripe
                payment_method = get_stripe_payment_method(payment_method_id).to_dict()

                # Extract card details
                card_details = payment_method.get('card', {})
                brand = card_details.get('brand', 'Card')
                last4 = card_details.get('last4', '****')
                payment_method_display = f"{brand} - {last4}"

                # Extract billing details
                billing_details = payment_method.get('billing_details', {})
                customer_name = billing_details.get('name', '')
                address = billing_details.get('address', {})
                billing_address = '\n'.join(filter(None, [
                    address.get('line1', ''),
                    address.get('line2', ''),
                    f"{address.get('city', '')}, {address.get('state', '')} {address.get('postal_code', '')}",
                    address.get('country', '')
                ]))
        except stripe.StripeError as exc:
            logger.warning(
                'Failed to fetch payment method details for invoice %s: %s',
                invoice_id,
                str(exc)
            )

    # Get subscription details from invoice summary
    quantity = invoice_summary.invoice_quantity or 0
    price_per_license_cents = invoice_summary.invoice_unit_amount or 0
    total_amount = invoice_summary.invoice_amount_paid or 0

    # Legacy/consumer-friendly values expected by existing Braze templates/tests
    total_paid_amount = float(cents_to_dollars(total_amount)) if total_amount else 0.0
    price_per_license = float(cents_to_dollars(price_per_license_cents)) if price_per_license_cents else 0.0
    total_amount_formatted = _format_currency_for_braze(total_amount)
    price_per_license_formatted = _format_currency_for_braze(price_per_license_cents, '/license')

    # (payment_method_display, billing_address, customer_name) are already
    # set to sensible defaults above and may have been overridden by Stripe data.

    campaign_id = get_campaign_id('payment_receipt', invoice_summary.checkout_intent.ssp_product)

    # Build trigger properties matching existing template expectations
    trigger_properties = _build_common_trigger_properties(
        ssp_product=invoice_summary.checkout_intent.ssp_product,
        organization_name=enterprise_customer_name,
        enterprise_admin_portal_url=f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/{enterprise_slug}',
        # Backwards-compatible keys expected by tests/templates
        total_paid_amount=total_paid_amount,
        total_paid_amount_formatted=total_amount_formatted,
        amount_paid_formatted=total_amount_formatted,
        date_paid=formatted_payment_date,
        payment_method=payment_method_display,
        license_count=int(quantity),
        price_per_license=price_per_license,
        price_per_license_formatted=price_per_license_formatted,
        price_per_license_display=price_per_license_formatted,
        total_formatted=total_amount_formatted,
        customer_name=customer_name,
        billing_address=billing_address,
        receipt_number=invoice_data.get('number') or invoice_id,
    )

    send_campaign_message(
        braze_client,
        campaign_id,
        recipients=recipients,
        trigger_properties=trigger_properties,
        organization_name=enterprise_customer_name,
        email_description='payment receipt email',
    )


class OrderInvoiceSummaryNotFoundError(Exception):
    """
    The order's ``invoice.paid`` StripeEventSummary is not readable yet. Retried: the StripeEventData signal that
    creates it logs and swallows its own errors, and the webhook's write may not be visible to the worker yet.
    """


def _build_properties(event_name, checkout_intent, subscription_id, invoice_id, subscription_data) -> tuple[str, dict]:
    """
    The event's ``order_id`` and Segment properties. Raises if they can't be built; see the task. Revenue comes from
    the ``invoice.paid`` StripeEventSummary of the order's first invoice, which the webhook persisted: for
    ``order_completed`` the invoice it was queued for, for ``order_cancelled`` the subscription's earliest paid one.
    """
    completed = event_name == CheckoutSegmentEvents.ORDER_COMPLETED
    # The Checkout Session ID of the purchase, the same order_id the checkout MFE sends.
    order_id = checkout_intent.stripe_checkout_session_id
    if not order_id:
        raise IncompleteOrderPayloadError(
            f'CheckoutIntent {checkout_intent.id} has no Stripe Checkout Session ID to use as the order_id'
        )
    if not completed and not subscription_data:
        raise IncompleteOrderPayloadError(f'order_cancelled for subscription {subscription_id} has no subscription')
    if completed:
        invoice_summary = StripeEventSummary.get_latest_invoice_paid(invoice_id)
    else:
        invoice_summary = StripeEventSummary.get_first_invoice_paid(subscription_id)
    if invoice_summary is None:
        raise OrderInvoiceSummaryNotFoundError(
            f'Found no invoice.paid summary for invoice {invoice_id} of subscription {subscription_id}'
        )
    if completed:
        subscription = get_stripe_subscription(subscription_id)
        return order_id, build_order_completed_properties(checkout_intent, order_id, subscription, invoice_summary)
    return order_id, build_order_cancelled_properties(checkout_intent, order_id, subscription_data, invoice_summary)


# Logged whenever an event is dropped, so an alert can match it; see docs/references/checkout_segment_events.md to
# resend.
SEGMENT_EVENT_DROPPED_LOG_PREFIX = '[CheckoutSegmentEventDropped]'


def _is_retryable(exc):
    """
    Transient Stripe errors, and Segment unreachable or answering 429/5xx. Not a Segment 4xx other than 429 (e.g. a
    wrong SEGMENT_KEY): retrying sends the same request and gets the same answer.
    """
    if isinstance(exc, TRANSIENT_STRIPE_ERRORS):
        return True
    status = getattr(exc, 'status', None)
    rejected = isinstance(status, int) and 400 <= status < 500 and status != 429
    return isinstance(exc, SEGMENT_DELIVERY_ERRORS) and not rejected


class CheckoutSegmentEventTask(LoggedTaskWithRetry):  # pylint: disable=abstract-method
    """
    Logs ``SEGMENT_EVENT_DROPPED_LOG_PREFIX`` when the task fails for good: its retries ran out, or it raised an error
    that isn't retried. LoggedTask's own failure log has no prefix, so an alert on the prefix would miss these.
    """

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        names = ('event_name', 'checkout_intent_id', 'subscription_id')
        values = dict(zip(names, args or ()))
        values.update({name: (kwargs or {})[name] for name in names if name in (kwargs or {})})
        logger.error(
            '%s Segment event %s for CheckoutIntent %s (subscription %s) failed after %s retries: %r',
            SEGMENT_EVENT_DROPPED_LOG_PREFIX, values.get('event_name'), values.get('checkout_intent_id'),
            values.get('subscription_id'), self.request.retries, exc,
        )
        super().on_failure(exc, task_id, args, kwargs, einfo)


# autoretry_for replaces the base class's list, so the DB OperationalError it retries is listed again.
@shared_task(
    base=CheckoutSegmentEventTask,
    autoretry_for=(
        *TRANSIENT_STRIPE_ERRORS,
        *SEGMENT_DELIVERY_ERRORS,
        OperationalError,
        OrderInvoiceSummaryNotFoundError,
        AcademyTitleUnavailableError,
    ),
)
def send_checkout_segment_event_task(
    event_name, checkout_intent_id, subscription_id, invoice_id=None, subscription_data=None,
):
    """
    Send ``order_completed`` (with ``invoice_id``, the order's first invoice) or ``order_cancelled`` (with
    ``subscription_data``, the cancelled subscription's id and items) to Segment.

    The webhook handlers queue it once per handled Stripe event, and each order has one such event, so it is not
    deduplicated here; the ``messageId`` is deterministic, so Segment drops a resend after a redelivered webhook.
    The event is posted to Segment before the task returns. Transient Stripe errors, DB errors, a not-yet-readable
    invoice summary or Academy title, and Segment being unreachable or answering 429/5xx are retried. An event that
    can't be built, that Segment rejects with another 4xx, or whose retries run out is logged with
    ``SEGMENT_EVENT_DROPPED_LOG_PREFIX`` and never sent.
    """
    if not settings.FEATURE_SSP_CHECKOUT_SEGMENT_EVENTS_V2:
        logger.info('Checkout Segment events are disabled; not sending %s for CheckoutIntent %s',
                    event_name, checkout_intent_id)
        return

    try:
        checkout_intent = CheckoutIntent.objects.select_related('user', 'ssp_product').filter(
            id=checkout_intent_id,
        ).first()
        if checkout_intent is None:
            raise IncompleteOrderPayloadError(f'CheckoutIntent {checkout_intent_id} does not exist')
        lms_user_id = checkout_intent.user.lms_user_id
        if not lms_user_id:
            # The local DB user id is not an LMS user id, so it is never used instead.
            raise IncompleteOrderPayloadError(f'CheckoutIntent {checkout_intent.id} has no lms_user_id')
        order_id, properties = _build_properties(
            event_name, checkout_intent, subscription_id, invoice_id, subscription_data,
        )
        # Raises if Segment did not accept the event, so it is retried; the fixed messageId makes a retry safe.
        sent = track_event_or_raise(
            lms_user_id=str(lms_user_id),
            event_name=event_name,
            properties=properties,
            message_id=f'{event_name}:{order_id}',
        )
    except (IncompleteOrderPayloadError, stripe.StripeError, *SEGMENT_DELIVERY_ERRORS) as exc:
        if _is_retryable(exc):
            raise
        logger.error('%s Cannot send Segment event %s for CheckoutIntent %s (subscription %s): %s',
                     SEGMENT_EVENT_DROPPED_LOG_PREFIX, event_name, checkout_intent_id, subscription_id, exc)
        return
    if sent:
        logger.info('Sent Segment event %s for order %s', event_name, order_id)
