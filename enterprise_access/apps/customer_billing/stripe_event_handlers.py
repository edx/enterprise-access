"""
Stripe event handlers
"""
import logging
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from functools import wraps
from typing import NoReturn
from uuid import UUID

import stripe
from django.conf import settings
from django.utils import timezone
from simple_history.utils import bulk_update_with_history

from enterprise_access.apps.api_client.exceptions import RenewalProcessingError
from enterprise_access.apps.api_client.license_manager_client import LicenseManagerApiClient
from enterprise_access.apps.customer_billing.constants import (
    ANNUAL_RENEWAL_GRACE_PERIOD,
    CheckoutSegmentEvents,
    StripeInvoiceBillingReason,
    StripeSegmentEvents,
    StripeSubscriptionStatus
)
from enterprise_access.apps.customer_billing.models import (
    CheckoutIntent,
    SelfServiceSubscriptionRenewal,
    SspProduct,
    StripeEventData,
    StripeEventSummary
)
from enterprise_access.apps.customer_billing.stripe_event_types import StripeEventType
from enterprise_access.apps.customer_billing.tasks import (
    send_billing_error_email_task,
    send_checkout_segment_event_task,
    send_finalized_cancelation_email_task,
    send_paid_cancellation_email_task,
    send_paid_reinstatement_email_task,
    send_paid_subscription_ended_email_task,
    send_paid_subscription_renewal_notice_email_task,
    send_payment_receipt_email,
    send_renewal_cancellation_confirmation_email_task,
    send_renewal_failed_payment_email_task,
    send_renewal_receipt_email_task,
    send_renewal_reinstatement_email_task,
    send_trial_cancellation_email_task,
    send_trial_end_and_subscription_started_email_task,
    send_trial_ended_cancellation_email_task,
    send_trial_ending_reminder_email_task,
    send_trial_reinstatement_email_task
)
from enterprise_access.apps.customer_billing.utils import (
    datetime_from_timestamp,
    get_subscription_item_lines,
    get_subscription_period,
    get_subscription_term_line,
    is_renewed_term
)
from enterprise_access.apps.track.segment import track_event
from enterprise_access.toggles import ssp_paid_renewal_enabled

logger = logging.getLogger(__name__)

# Invoice events whose payload carries the subscription details, under ``invoice.parent``.
INVOICE_EVENT_TYPES = ('invoice.paid', 'invoice.created', 'invoice.payment_failed')

# Stripe cancellation reasons for a subscription whose current period was not paid for.
UNPAID_CANCELLATION_REASONS = ('payment_disputed', 'payment_failed')


class CheckoutIntentLookupError(Exception):
    """Raised when CheckoutIntent cannot be found by UUID or ID."""


class AnnualRenewalError(Exception):
    """
    Raised when an annual renewal cannot be processed. The webhook fails so Stripe retries it, and the
    ``outcome=halted`` audit log alerts engineering and CS. Always raised by ``_halt_annual_renewal``, which
    writes that log.
    """


# Central registry for event handlers.
#
# Needs to be in module scope instead of class scope because the decorator
# didn't have access to the class name soon enough during runtime initialization.
_handlers_by_type: dict[StripeEventType, Callable[[stripe.Event], None]] = {}


def get_invoice_and_subscription(event: stripe.Event):
    """
    Given a stripe invoice event, return the invoice and related subscription records.
    """
    invoice = event.data.object
    subscription_details = invoice.parent.subscription_details
    return invoice, subscription_details


def get_checkout_intent_identifier_from_subscription(stripe_subscription) -> tuple[str | None, int | None]:
    """
    Returns the CheckoutIntent identifiers stored in the given
    stripe subscription's metadata.

    Returns:
        tuple: (uuid_str, id_int) - Either may be None. UUID is preferred if both present.
    """
    metadata = stripe_subscription.metadata.to_dict()
    # The stripe subscription object may actually be a SubscriptionDetails
    # record from an invoice.
    stripe_subscription_id = (
        getattr(stripe_subscription, 'id', None) or getattr(stripe_subscription, 'subscription', None)
    )

    uuid_str = metadata.get('checkout_intent_uuid')
    id_str = metadata.get('checkout_intent_id')
    id_int = None

    if id_str:
        try:
            id_int = int(id_str)
        except (ValueError, TypeError):
            logger.warning(
                'Invalid checkout_intent_id format in metadata: %s for subscription=%s',
                id_str, stripe_subscription_id,
            )

    if uuid_str:
        logger.info(
            'Found checkout_intent_uuid=%s from subscription=%s',
            uuid_str, stripe_subscription_id,
        )
    elif id_int is not None:
        logger.info(
            'Found checkout_intent_id=%s from subscription=%s (UUID not present - legacy record)',
            id_int, stripe_subscription_id,
        )

    return uuid_str, id_int


def persist_stripe_event(event: stripe.Event) -> StripeEventData | None:
    """
    Creates and returns a new ``StripeEventData`` object, or ``None`` if no
    related subscription can be found for the given event.
    """
    stripe_subscription = None
    if event.type in INVOICE_EVENT_TYPES:
        _, stripe_subscription = get_invoice_and_subscription(event)
    elif event.type.startswith('customer.subscription'):
        stripe_subscription = event.data.object

    if not stripe_subscription:
        logger.error(
            'Cannot persist StripeEventData, no subscription found for event %s with type %s',
            event.id,
            event.type,
        )
        return None

    uuid_str, id_int = get_checkout_intent_identifier_from_subscription(stripe_subscription)
    checkout_intent = None
    stripe_customer_id = event.data.object.to_dict().get('customer')

    # Prefer UUID lookup, fall back to ID for legacy records
    if uuid_str:
        try:
            uuid_value = UUID(uuid_str)
            checkout_intent = CheckoutIntent.objects.filter(
                uuid=uuid_value,
                stripe_customer_id=stripe_customer_id,
            ).first()
        except (ValueError, TypeError) as exc:
            logger.warning('Invalid UUID format in metadata: %s, error: %s', uuid_str, exc)

    if not checkout_intent and id_int is not None:
        checkout_intent = CheckoutIntent.objects.filter(
            id=id_int,
            stripe_customer_id=stripe_customer_id,
        ).first()

    record, created = StripeEventData.objects.get_or_create(
        event_id=event.id,
        defaults={
            'event_type': event.type,
            'checkout_intent': checkout_intent,
            'data': event.to_dict(),
        },
    )
    # Stripe redelivers a failed webhook with the same event id, so only its first delivery creates the record.
    event._is_first_delivery = created  # pylint: disable=protected-access
    logger.info('Persisted StripeEventData %s', record)
    return record


def get_checkout_intent_or_raise(
    uuid_str: str | None,
    id_int: int | None,
    event_id: str,
) -> CheckoutIntent:
    """
    Returns a CheckoutIntent by UUID (preferred) or ID (fallback).

    Args:
        uuid_str: The UUID string from metadata, may be None
        id_int: The integer ID from metadata, may be None
        event_id: The Stripe event ID for logging

    Returns:
        CheckoutIntent: The found record

    Raises:
        CheckoutIntentLookupError: If no matching record found
    """
    root_cause = None

    # Prefer UUID lookup
    if uuid_str:
        try:
            uuid_value = UUID(uuid_str)
            return CheckoutIntent.objects.select_related('ssp_product').get(uuid=uuid_value)
        except (ValueError, TypeError) as exc:
            logger.warning(
                'Invalid UUID format %s for event %s: %s',
                uuid_str, event_id, exc,
            )
            root_cause = exc
        except CheckoutIntent.DoesNotExist as exc:
            logger.warning(
                'CheckoutIntent with uuid=%s not found for event %s',
                uuid_str, event_id,
            )
            root_cause = exc

    # Fall back to ID lookup
    if id_int is not None:
        try:
            return CheckoutIntent.objects.select_related('ssp_product').get(id=id_int)
        except CheckoutIntent.DoesNotExist as exc:
            logger.warning(
                'CheckoutIntent with id=%s not found for event %s',
                id_int, event_id,
            )
            root_cause = exc

    # Both lookups failed
    raise CheckoutIntentLookupError(
        f'No CheckoutIntent found for uuid={uuid_str} or id={id_int} (event {event_id})'
    ) from root_cause


def handle_pending_update(subscription_id: str, checkout_intent_id: int, pending_update):
    """
    Log pending update information for visibility.
    Assumes a pending_update is present.
    """
    # TODO: take necessary action on the actual SubscriptionPlan and update the CheckoutIntent.
    logger.warning(
        "Subscription %s has pending update: %s. checkout_intent_id: %s",
        subscription_id,
        pending_update,
        checkout_intent_id,
    )


def link_event_data_to_checkout_intent(event, checkout_intent):
    """
    Set the StripeEventData record for the given event to point at the provided CheckoutIntent.
    """
    event_data = StripeEventData.objects.get(event_id=event.id)
    if not event_data.checkout_intent:
        event_data.checkout_intent = checkout_intent
        event_data.save()  # this triggers a post_save signal that updates the related summary record


def cancel_all_future_plans(checkout_intent, include_processed=True):
    """
    Deactivate (cancel) the renewed plans of this checkout intent's renewals.

    By default this includes processed renewals, whose renewed plan is the one currently in effect, which is
    what a canceled subscription needs. Pass ``include_processed=False`` to only deactivate plans that have not
    started yet, keeping the current paid plan active (e.g. through an annual renewal's grace period, or until
    period end after an early deletion). License Manager expires kept plans on their expiration date.
    Renewals without a renewed plan yet are skipped.
    """
    renewals = checkout_intent.renewals.filter(renewed_subscription_plan_uuid__isnull=False)
    if not include_processed:
        renewals = renewals.filter(processed_at__isnull=True)
    if not renewals.exists():
        logger.warning('No renewals to cancel for Checkout Intent %s', checkout_intent.uuid)
        return []

    client = LicenseManagerApiClient()
    deactivated: list[UUID] = []

    for renewal in renewals:
        client.update_subscription_plan(
            str(renewal.renewed_subscription_plan_uuid),
            is_active=False,
        )
        deactivated_plan_uuid = renewal.renewed_subscription_plan_uuid
        deactivated.append(deactivated_plan_uuid)
        logger.info('Future plan %s de-activated for Checkout Intent %s', deactivated_plan_uuid, checkout_intent.uuid)

    return deactivated


def _get_deletion_time(subscription: dict) -> datetime:
    """Return when Stripe ended the subscription, falling back to now."""
    ended_at = subscription.get('ended_at')
    return datetime_from_timestamp(ended_at) if ended_at else timezone.now()


def _current_period_was_paid(subscription: dict) -> bool:
    """
    Return True if a processed renewal starts the subscription's current period, i.e. that period was paid.

    Stripe moves the period to the next term before charging it: about an hour before a renewal invoice is
    charged, and at trial end before the first paid invoice is charged.
    """
    period_start, _ = get_subscription_period(subscription)
    if not period_start:
        return False
    renewals = SelfServiceSubscriptionRenewal.for_stripe_period(subscription['id'], period_start)
    return renewals.filter(processed_at__isnull=False).exists()


def _was_paid_up_when_deleted(checkout_intent: CheckoutIntent, previous_summary, subscription: dict) -> bool:
    """
    Return True if the deleted subscription was active and its current period was paid (switch on only).

    False for a trial, a renewal grace period, a period not charged yet, or a deletion for a failed or
    disputed payment. The stored grace flag also catches a failed renewal charge whose ``past_due`` update
    has not been processed yet; Stripe has then already moved ``current_period_end`` to the unpaid next term.
    """
    if not ssp_paid_renewal_enabled() or checkout_intent.in_renewal_grace_period:
        return False
    if not previous_summary or previous_summary.subscription_status != StripeSubscriptionStatus.ACTIVE:
        return False
    if (subscription.get('cancellation_details') or {}).get('reason') in UNPAID_CANCELLATION_REASONS:
        return False
    return _current_period_was_paid(subscription)


def _get_paid_access_end_after_early_deletion(subscription: dict, paid_up: bool) -> datetime | None:
    """
    Return when paid access ends for a paid-up subscription Stripe deleted before its period end, or None.

    Compares with Stripe's ``ended_at``, not now, so a late or replayed webhook gives the same answer.
    """
    if not paid_up:
        return None
    _, current_period_end = get_subscription_period(subscription)
    if current_period_end and current_period_end > _get_deletion_time(subscription):
        return current_period_end
    return None


def _get_cancel_date_after_deletion(
    subscription: dict, paid_up: bool, access_ends_at: datetime | None,
) -> datetime | None:
    """
    Return the cancel date to keep on the renewals after a deletion, or None to clear it.

    The admin portal card shows Pending Cancellation until this date and Canceled after it. Kept only with the
    switch on for a paid-up subscription: ``access_ends_at`` after an early deletion, else the deletion time.
    """
    if not paid_up:
        return None
    return access_ends_at or _get_deletion_time(subscription)


def _update_renewal_cancellation_state(
    checkout_intent: CheckoutIntent,
    is_canceled: bool,
    subscription_cancel_at=None,
) -> None:
    """Set cancellation state on all renewals for a checkout intent."""
    renewals = list(checkout_intent.renewals.all())
    for renewal in renewals:
        renewal.is_canceled = is_canceled
        renewal.subscription_cancel_at = subscription_cancel_at
        renewal.modified = timezone.now()

    updated = bulk_update_with_history(
        renewals,
        SelfServiceSubscriptionRenewal,
        ['is_canceled', 'subscription_cancel_at', 'modified'],
        batch_size=100,
    )
    logger.info(
        'Updated %d renewal(s) for CheckoutIntent %s: is_canceled=%s, subscription_cancel_at=%s',
        updated, checkout_intent.id, is_canceled, subscription_cancel_at,
    )


def _try_enable_pending_updates(stripe_subscription_id):
    """
    We rely on Stripe’s Pending Updates feature to help prevent subscriptions from becoming active
    before a payment is *successfully* processed
    See: https://docs.stripe.com/billing/subscriptions/pending-updates
    and https://docs.stripe.com/api/subscriptions/update
    """
    try:
        # Update the subscription to enable pending updates for future modifications,
        # notably, with the proration_behavior set to "always_invoice".
        # This ensures that quantity changes through the billing portal will only
        # be applied if payment succeeds, preventing license count drift
        logger.info(f'Enabling pending updates for created subscription {stripe_subscription_id}')
        stripe.Subscription.modify(
            stripe_subscription_id,
            payment_behavior='pending_if_incomplete',
            proration_behavior='always_invoice',
        )

        logger.info('Successfully enabled pending updates for subscription %s', stripe_subscription_id)
    except stripe.StripeError as e:
        logger.error('Failed to enable pending updates for subscription %s: %s', stripe_subscription_id, e)


def _event_already_handled(event: stripe.Event) -> bool:
    """
    Whether this Stripe event was already handled, i.e. this delivery repeats one that succeeded (e.g. when our
    response was lost). A delivery whose handler failed is not marked handled, so its retry is not a repeat
    (architecture pattern #27).
    """
    return StripeEventData.objects.filter(event_id=event.id, handled_at__isnull=False).exists()


def _queue_checkout_segment_event(event, event_name, checkout_intent, subscription_id, **task_kwargs):
    """
    Queue a server-side checkout Segment event, if FEATURE_SSP_CHECKOUT_SEGMENT_EVENTS_V2 is on.

    Each order has one such Stripe event, so the event is queued once per Stripe event: a redelivery of an event that
    was already handled queues nothing. Call it as the handler's last step, after any work that can raise: a
    delivery whose handler failed is not marked handled and Stripe redelivers it for days, longer than Segment
    de-duplicates a messageId. A broker error is not caught, so the webhook fails and Stripe redelivers it; the
    task's fixed messageId lets Segment drop the rare repeat.
    """
    if not settings.FEATURE_SSP_CHECKOUT_SEGMENT_EVENTS_V2:
        return
    if _event_already_handled(event):
        logger.info('Stripe event %s was already handled; not queuing Segment event %s again', event.id, event_name)
        return
    send_checkout_segment_event_task.delay(event_name, checkout_intent.id, subscription_id, **task_kwargs)


def track_subscription_cancellation(checkout_intent: CheckoutIntent, cancellation_details: dict):
    """
    Track subscription cancellation event to Segment with cancellation details.

    This function extracts relevant cancellation information (reason, comment, feedback)
    from Stripe's cancellation_details and sends it to Segment for analytics.

    Args:
        checkout_intent: The CheckoutIntent associated with the subscription
        cancellation_details: The cancellation_details dict from Stripe subscription object,
                            containing 'reason', 'comment', and 'feedback' fields
    """
    if not cancellation_details:
        logger.info(
            'No cancellation_details provided for CheckoutIntent %s, skipping cancellation tracking',
            checkout_intent.id
        )
        return

    properties = {
        'checkout_intent_id': checkout_intent.id,
        'reason': cancellation_details.get('reason'),
        'comment': cancellation_details.get('comment'),
        'feedback': cancellation_details.get('feedback'),
    }

    logger.info(
        'Tracking subscription cancellation event for CheckoutIntent %s: reason=%s, comment=%s, feedback=%s',
        checkout_intent.id,
        properties['reason'],
        properties['comment'],
        properties['feedback']
    )

    track_event(
        lms_user_id=str(checkout_intent.user.id),
        event_name=StripeSegmentEvents.SUBSCRIPTION_CANCELED,
        properties=properties,
    )


def _valid_invoice_event_type(event: stripe.Event):
    """
    Determine whether an ``invoice.*`` Stripe event belongs to the SSP workflow.

    Stripe emits ``invoice.*`` events for multiple billing workflows. This helper
    acts as a guard to identify only those invoices that were generated from a
    subscription-based SSP checkout flow.

    The check verifies that at least one invoice line's parent type matches
    ``SUBSCRIPTION_ITEM_TYPE`` to confirm this invoice was created by a subscription,
    as opposed to a one-off invoice or other non-SSP invoicing scenarios. Not only the
    first line: Stripe lists pending invoice items (e.g. a CS adjustment) before the
    subscription lines.

    The function is intentionally defensive:
    - If the invoice payload is missing expected fields
      (e.g., no lines, no parent, or no type), the event is treated as invalid.
    - Any structural mismatch results in ``False`` rather than raising, allowing
      webhook handling to safely NOOP while still returning HTTP 200 to Stripe.

    Args:
        event (stripe.Event): A Stripe ``invoice.*`` webhook event.

    Returns:
        bool: ``True`` if the event represents an SSP-related subscription invoice,
        otherwise ``False``.
    """
    invoice = event.data.object
    try:
        return bool(get_subscription_item_lines(invoice.to_dict()))
    except (AttributeError, KeyError, IndexError, TypeError):
        return False


def _is_annual_renewal_invoice(invoice, subscription_details) -> bool:
    """
    Determine whether a paid invoice renews an already paid subscription (its second or later paid term).

    Stripe also uses ``billing_reason == 'subscription_cycle'`` for the first paid invoice, issued when
    the trial ends, so the reason alone is not enough. The subscription must also have been paid by an
    earlier invoice, otherwise the trial→paid transition (or its retry) would be skipped.
    """
    if invoice.to_dict().get('billing_reason') != StripeInvoiceBillingReason.SUBSCRIPTION_CYCLE:
        return False
    return StripeEventSummary.objects.filter(
        stripe_subscription_id=subscription_details.to_dict().get('subscription'),
        event_type='invoice.paid',
        invoice_amount_paid__gt=0,
    ).exclude(stripe_invoice_id=invoice['id']).exists()


def _subscription_is_canceled(checkout_intent: CheckoutIntent, invoice) -> bool:
    """
    Whether the invoice's subscription has ended. customer.subscription.deleted sets ``is_canceled`` on the
    renewals, but a late customer.subscription.updated (Stripe doesn't guarantee event order) can set it back.
    A recorded deletion is terminal, since Stripe never revives a deleted subscription. Filtering on the
    subscription id lets a new subscription on the same checkout intent still renew.
    """
    stripe_subscription_id = invoice.parent.subscription_details.subscription
    if checkout_intent.renewals.filter(stripe_subscription_id=stripe_subscription_id, is_canceled=True).exists():
        return True
    return StripeEventSummary.objects.filter(
        stripe_subscription_id=stripe_subscription_id,
        event_type='customer.subscription.deleted',
    ).exists()


def _renewal_invoice_line(invoice_dict: dict, checkout_intent: CheckoutIntent) -> dict:
    """
    Return the invoice line that bills the renewed subscription term: the first subscription item line that is
    not a proration.
    """
    if line := get_subscription_term_line(invoice_dict):
        return line
    _halt_annual_renewal('the invoice has no subscription term line', checkout_intent, invoice_dict['id'])


def _ssp_product_slugs_for_price(price_id: str) -> set[str]:
    """
    Return the SspProduct slugs a Stripe Price points at: its ``ssp_product_slug`` metadata, and the product
    whose ``stripe_price_lookup_key`` it carries. Two different slugs means the Price and our product
    table disagree.
    """
    price = stripe.Price.retrieve(price_id).to_dict()
    # No is_active filter: grandfathered products must still renew.
    slugs = set(SspProduct.objects.filter(
        stripe_price_lookup_key__isnull=False, stripe_price_lookup_key=price.get('lookup_key'),
    ).values_list('slug', flat=True))
    if metadata_slug := (price.get('metadata') or {}).get('ssp_product_slug'):
        slugs.add(metadata_slug)
    return slugs


def _log_renewal(level: int, outcome: str, checkout_intent: CheckoutIntent, invoice_id: str, detail: str = '',
                 exc_info: bool = False) -> None:
    """
    Write an annual renewal audit log line.

    Every renewal step logs in this one format, so Datadog can monitor on ``[SSPAnnualRenewal]`` and
    ``outcome``: ``halted`` and ``failed`` (errors, the customer may have paid without getting next year's
    plan) and ``switch_off``; the other outcomes are the audit trail.
    """
    logger.log(
        level,
        '[SSPAnnualRenewal] outcome=%s checkout_intent_uuid=%s enterprise_slug=%s invoice_id=%s %s',
        outcome, checkout_intent.uuid, checkout_intent.enterprise_slug, invoice_id, detail,
        exc_info=exc_info,
    )


@contextmanager
def _audit_renewal_failures(step: str, checkout_intent: CheckoutIntent, invoice_id: str):
    """
    Log any unexpected error in an annual renewal step (e.g. a License Manager API error) as ``outcome=failed``,
    then re-raise it. Halts are logged by ``_halt_annual_renewal`` and are not logged twice.
    """
    try:
        yield
    except Exception as exc:
        if not isinstance(exc, AnnualRenewalError):
            _log_renewal(logging.ERROR, 'failed', checkout_intent, invoice_id, f'step={step} error={exc!r}',
                         exc_info=True)
        raise


def _halt_annual_renewal(message: str, checkout_intent: CheckoutIntent, invoice_id: str) -> NoReturn:
    """
    Log an annual renewal that cannot proceed with enough context for engineering and CS, then raise. The caller
    decides whether the webhook fails.
    """
    _log_renewal(logging.ERROR, 'halted', checkout_intent, invoice_id, f'reason={message!r}')
    raise AnnualRenewalError(message)


def resolve_renewal_product(checkout_intent: CheckoutIntent, invoice) -> SspProduct:
    """
    Resolve and validate the SspProduct an annual renewal invoice bills.

    The product comes from the Stripe Price on the renewal invoice (its ``ssp_product_slug`` metadata, or
    its lookup key), and must be the product the customer bought at checkout. Unlike first-time
    provisioning, a renewal never falls back to ``teams-yearly``. Inactive products are accepted so
    grandfathered customers can still renew.

    Raises:
        AnnualRenewalError: if a Price resolves to no product, to more than one, or to one other than the
            purchased product, or if an academy product's title cannot be resolved for the renewed plan.
    """
    invoice_dict = invoice.to_dict()
    invoice_id = invoice_dict['id']

    def halt(message):
        _halt_annual_renewal(message, checkout_intent, invoice_id)

    # Lines carry only the Price ID, not a Price object (see "Gotchas" in docs/references/ssp_annual_renewals.md).
    price_ids = {
        price_id
        for line in get_subscription_item_lines(invoice_dict)
        if (price_id := ((line.get('pricing') or {}).get('price_details') or {}).get('price'))
    }
    if not price_ids:
        halt('the renewal invoice has no Stripe Price')

    purchased_slug = checkout_intent.ssp_product_id
    for price_id in sorted(price_ids):
        price_slugs = _ssp_product_slugs_for_price(price_id)
        if price_slugs != {purchased_slug}:
            halt(
                f'Stripe Price {price_id} resolves to SSP products {sorted(price_slugs)}, '
                f'not the purchased product {purchased_slug!r}'
            )

    product = checkout_intent.ssp_product
    if product.academy_uuid and not product.academy_title:
        halt(f'could not resolve the academy title of {purchased_slug!r} to name the renewed plan')
    return product


def _renewed_plan_title(
    checkout_intent: CheckoutIntent,
    product: SspProduct,
    term_end: datetime,
    number_of_licenses: int,
) -> str:
    """
    Return the title of the plan an annual renewal creates.

    Both products follow the ENT-12202 naming convention, with the month and year the renewed term ends (as the
    admin portal shows it): "[Company Name] [# licenses] SUBS [Month YYYY] - Essentials [Academy Name] PAID", and
    "[Company Name] [# licenses] SUBS [Month YYYY] - Teams PAID". License Manager requires plan titles to be unique
    per customer agreement, and the month and year make each term's title unique.
    """
    product_name = f'Essentials {product.academy_title}' if product.academy_uuid else 'Teams'
    return f'{checkout_intent.enterprise_name} {number_of_licenses} SUBS {term_end:%B %Y} - {product_name} PAID'


def _current_paid_plan_uuid(checkout_intent: CheckoutIntent) -> UUID | None:
    """
    Return the paid plan currently in effect for the checkout intent: the renewed plan of its most recently
    processed renewal (the first paid plan after trial->paid, then each annual renewal's plan).
    """
    return checkout_intent.renewals.filter(
        processed_at__isnull=False,
        renewed_subscription_plan_uuid__isnull=False,
    ).order_by('-processed_at').values_list('renewed_subscription_plan_uuid', flat=True).first()


def keep_current_plan_active_for_renewal(checkout_intent: CheckoutIntent, invoice) -> bool:
    """
    Keep the paid plan that is ending (year 1) active until a week after its original end date.

    Year 1 expires at the renewal period start, but year 2 is only created once the renewal invoice is paid:
    some time after that, or up to a week later while Stripe retries a failed charge. The expiration is set
    to an absolute date (renewal period start + grace period), so repeated events do not keep pushing it out.
    Once the renewal is processed, ``_process_annual_renewal`` moves it back to the period start.

    Returns:
        bool: True if year 1 was extended. False if the invoice is already renewed, the subscription is
        canceled, or the extension halted (already audit logged: a retry can't fix it, so callers don't fail
        the webhook).
    """
    invoice_id = invoice['id']
    already_renewed = SelfServiceSubscriptionRenewal.objects.filter(
        stripe_invoice_id=invoice_id, processed_at__isnull=False,
    ).exists()
    if already_renewed:
        _log_renewal(logging.INFO, 'grace_skipped_already_renewed', checkout_intent, invoice_id)
        return False
    if _subscription_is_canceled(checkout_intent, invoice):
        # A late event after customer.subscription.deleted: the plans are deactivated, don't extend year 1.
        _log_renewal(logging.INFO, 'grace_skipped_canceled', checkout_intent, invoice_id)
        return False

    try:
        with _audit_renewal_failures('grace_extension', checkout_intent, invoice_id):
            current_plan_uuid = _current_paid_plan_uuid(checkout_intent)
            if current_plan_uuid is None:
                _halt_annual_renewal(
                    'no processed paid subscription plan to keep active', checkout_intent, invoice_id,
                )

            line = _renewal_invoice_line(invoice.to_dict(), checkout_intent)
            grace_expiration = datetime_from_timestamp(line['period']['start']) + ANNUAL_RENEWAL_GRACE_PERIOD
            LicenseManagerApiClient().update_subscription_plan(
                str(current_plan_uuid),
                expiration_date=grace_expiration.isoformat(),
            )
            _log_renewal(
                logging.INFO, 'grace_extended', checkout_intent, invoice_id,
                f'plan_uuid={current_plan_uuid} expiration_date={grace_expiration.isoformat()}',
            )
    except AnnualRenewalError:
        return False
    return True


def _set_renewal_grace_period(checkout_intent: CheckoutIntent, invoice_id: str | None, in_grace_period: bool):
    """
    Record whether the customer is in the renewal grace period (a failed renewal charge, year 1 kept active).
    Saves and audit logs only on a change, so replayed events do nothing.
    """
    if checkout_intent.in_renewal_grace_period == in_grace_period:
        return
    checkout_intent.in_renewal_grace_period = in_grace_period
    checkout_intent.save(update_fields=['in_renewal_grace_period', 'modified'])
    outcome = 'grace_period_started' if in_grace_period else 'grace_period_ended'
    _log_renewal(logging.INFO, outcome, checkout_intent, invoice_id)


def _queue_email_once_per_event(event: stripe.Event, task, **task_kwargs) -> None:
    """
    Queue an email task unless this Stripe event was already handled.

    Stripe can deliver an event more than once (e.g. when our response is lost), and the handlers decide most
    emails by comparing with the event before it, which a redelivery repeats, so the email would be sent again.
    A delivery whose handler failed is not marked handled, so its retry still queues the email; queue it as late
    as the handler allows (architecture pattern #27). Used for the renewal campaigns of a renewed term.
    """
    if _event_already_handled(event):
        logger.info('Stripe event %s was already handled; not queuing %s again', event.id, task.name)
        return
    task.delay(**task_kwargs)


def _sends_renewal_term_emails(subscription: dict) -> bool:
    """
    Whether a paid subscription's cancellation, reinstatement and failed payment emails use the renewal campaigns:
    it is in a renewed term (year 2 or later) and the ``ssp_paid_renewal`` switch is on. The trial and the first
    paid year always get the emails from before automated renewals, as does every term with the switch off.
    """
    return is_renewed_term(subscription) and ssp_paid_renewal_enabled()


def _send_payment_receipt(invoice, checkout_intent: CheckoutIntent) -> None:
    send_payment_receipt_email.delay(
        invoice_id=invoice.id,
        invoice_data=invoice.to_dict(),
        enterprise_customer_name=checkout_intent.enterprise_name,
        enterprise_slug=checkout_intent.enterprise_slug,
    )


def _send_payment_receipt_once(event: stripe.Event, invoice, checkout_intent: CheckoutIntent) -> None:
    """
    Queue the payment receipt on the first delivery of this Stripe event only.

    ``persist_stripe_event()`` marks the delivery that created the event's ``StripeEventData`` record; Stripe's
    redeliveries of a failed webhook, and replays from the Django admin, find the record and skip the receipt.
    Trade-off: if queuing fails on the first delivery (a broker error), the webhook fails and the redelivery does
    not queue it, so that receipt is lost; it's logged at ERROR so it can be resent by hand.
    """
    if not getattr(event, '_is_first_delivery', True):
        logger.info('Stripe event %s was delivered before; not sending its payment receipt again', event.id)
        return
    try:
        _send_payment_receipt(invoice, checkout_intent)
    except Exception:
        logger.exception(
            'Could not queue the payment receipt for Stripe event %s, invoice %s, checkout intent %s; '
            'redeliveries will not retry it, so resend it by hand',
            event.id, invoice.id, checkout_intent.uuid,
        )
        raise


def _send_annual_renewal_emails(invoice, checkout_intent: CheckoutIntent) -> None:
    """
    Email the admins the payment receipt and the renewal notice for a paid annual renewal invoice that the
    ``ssp_paid_renewal`` switch left unprocessed. A processed renewal sends the renewal receipt instead.
    """
    _send_payment_receipt(invoice, checkout_intent)
    send_paid_subscription_renewal_notice_email_task.delay(
        checkout_intent_id=checkout_intent.id,
        invoice_data=invoice.to_dict(),
    )


def _process_annual_renewal(
    event: stripe.Event,
    checkout_intent: CheckoutIntent,
    invoice,
    subscription_details,
) -> None:
    """
    Move a paid subscription onto next year's paid plan, for a paid ``subscription_cycle`` invoice.

    Creates a License Manager SubscriptionPlanRenewal without a renewed plan (License Manager creates it from
    year 1 when processing: same product, enterprise catalog and catalog query), tracks it in a
    SelfServiceSubscriptionRenewal keyed by the invoice, processes it, activates the new plan and emails the
    admins the renewal receipt.

    Year 2 runs over the invoice line's period: it starts at year 1's original end date and ends at Stripe's
    term end, so a payment that clears during the grace period keeps the original dates.

    Idempotent on ``stripe_invoice_id``: a processed renewal is skipped, and an unprocessed one resumes at the
    processing step.
    """
    invoice_dict = invoice.to_dict()
    stripe_invoice_id = invoice_dict['id']
    client = LicenseManagerApiClient()

    renewal = SelfServiceSubscriptionRenewal.objects.filter(stripe_invoice_id=stripe_invoice_id).first()
    if renewal and renewal.processed_at:
        _log_renewal(logging.INFO, 'already_processed', checkout_intent, stripe_invoice_id, f'renewal_id={renewal.id}')
        return
    if _subscription_is_canceled(checkout_intent, invoice):
        # customer.subscription.deleted already ended the subscription. Don't renew
        # it, and don't fail the webhook: retries can't change this. The customer may have paid, so CS has to
        # refund or reinstate by hand.
        _log_renewal(
            logging.ERROR, 'halted', checkout_intent, stripe_invoice_id,
            "reason='the subscription is canceled, so the paid renewal invoice was not processed'",
        )
        return

    product = resolve_renewal_product(checkout_intent, invoice)
    line = _renewal_invoice_line(invoice_dict, checkout_intent)
    effective_date = datetime_from_timestamp(line['period']['start'])
    # Stripe's term end, which is also the next renewal invoice's period start.
    term_end = datetime_from_timestamp(line['period']['end'])
    if renewal is None:
        prior_plan_uuid = _current_paid_plan_uuid(checkout_intent)
        if prior_plan_uuid is None:
            _halt_annual_renewal('no processed paid subscription plan to renew', checkout_intent, stripe_invoice_id)

        plan_renewal = client.create_subscription_plan_renewal(
            prior_subscription_plan_uuid=str(prior_plan_uuid),
            salesforce_opportunity_line_item_id=None,
            effective_date=effective_date.isoformat(),
            renewed_expiration_date=term_end.isoformat(),
            number_of_licenses=line['quantity'],
            renewed_plan_title=_renewed_plan_title(checkout_intent, product, term_end, line['quantity']),
            # This handler processes the renewal itself, the License Manager batch job must not.
            exempt_from_batch_processing=True,
        )
        # Logged before the local record is saved, so the License Manager renewal can be found if that save
        # fails (see "Runbook" in docs/references/ssp_annual_renewals.md).
        _log_renewal(
            logging.INFO, 'lm_renewal_created', checkout_intent, stripe_invoice_id,
            f'license_manager_renewal_id={plan_renewal["id"]} prior_plan_uuid={prior_plan_uuid}',
        )
        renewal = SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=checkout_intent,
            subscription_plan_renewal_id=plan_renewal['id'],
            prior_subscription_plan_uuid=prior_plan_uuid,
            stripe_event_data=StripeEventData.objects.get(event_id=event.id),
            stripe_subscription_id=subscription_details.to_dict().get('subscription'),
            stripe_invoice_id=stripe_invoice_id,
            effective_date=effective_date,
        )
        _log_renewal(
            logging.INFO, 'created', checkout_intent, stripe_invoice_id,
            f'renewal_id={renewal.id} license_manager_renewal_id={plan_renewal["id"]} product={product.slug} '
            f'prior_plan_uuid={prior_plan_uuid} licenses={line["quantity"]}',
        )

    result = client.process_subscription_plan_renewal(renewal.subscription_plan_renewal_id)
    renewed_plan_uuid = result.get('renewed_subscription_plan')
    if not renewed_plan_uuid:
        _halt_annual_renewal(
            f'License Manager returned no renewed plan for renewal {renewal.subscription_plan_renewal_id}',
            checkout_intent, stripe_invoice_id,
        )

    renewal.renewed_subscription_plan_uuid = renewed_plan_uuid
    renewal.save(update_fields=['renewed_subscription_plan_uuid', 'modified'])
    client.update_subscription_plan(str(renewed_plan_uuid), is_active=True)
    # Undo any grace period extension, so year 1 ends exactly where year 2 starts.
    client.update_subscription_plan(
        str(renewal.prior_subscription_plan_uuid),
        expiration_date=renewal.effective_date.isoformat(),
    )
    # Before the processed checkpoint, so a failure in between (e.g. a broker error queuing the email) is
    # retried: a replay of a processed renewal does nothing. A retry repeats the receipt if it was queued and
    # the checkpoint save then failed (pattern #27).
    _set_renewal_grace_period(checkout_intent, stripe_invoice_id, False)
    # Only once next year's plan exists, so the receipt never confirms a renewal that failed to provision. It
    # replaces the payment receipt and renewal notice that a first paid year, or a renewal with the switch off, gets.
    _queue_email_once_per_event(
        event, send_renewal_receipt_email_task,
        checkout_intent_id=checkout_intent.id, invoice_data=invoice.to_dict(),
    )
    renewal.mark_as_processed()
    _log_renewal(
        logging.INFO, 'processed', checkout_intent, stripe_invoice_id,
        f'renewal_id={renewal.id} prior_plan_uuid={renewal.prior_subscription_plan_uuid} '
        f'renewed_plan_uuid={renewed_plan_uuid}',
    )


def _handle_annual_renewal_invoice_paid(
    event: stripe.Event,
    checkout_intent: CheckoutIntent,
    invoice,
    subscription_details,
) -> None:
    """
    Handle a paid annual renewal invoice.

    With the ``ssp_paid_renewal`` switch on, renew onto next year's plan, then email the admins the renewal receipt
    (see ``_process_annual_renewal`` for when it goes out on a retry).

    With the switch off, keep the behaviour from before automated renewals: email the admins the payment receipt
    and renewal notice and log an error, so the renewal is noticed and handled by hand.
    """
    if not ssp_paid_renewal_enabled():
        _log_renewal(
            logging.ERROR, 'switch_off', checkout_intent, invoice.id,
            'reason=\'annual renewal not processed, the ssp_paid_renewal switch is off\'',
        )
        _send_annual_renewal_emails(invoice, checkout_intent)
        return

    with _audit_renewal_failures('process', checkout_intent, invoice.id):
        _process_annual_renewal(event, checkout_intent, invoice, subscription_details)


def _handle_invoice_paid_status_updated(
    event: stripe.Event,
    checkout_intent: CheckoutIntent,
) -> None:
    """
    Handling of subscription status changes coming from an invoice.paid Stripe event.
    This is ONLY called for invoice.total > 0, meaning we're in the paid phase.

    Looks up the ``SelfServiceSubscriptionRenewal`` by ``stripe_invoice_id`` (linked
    during ``invoice.created`` processing). If the renewal is not found — typically
    because ``invoice.created`` was delivered after ``invoice.paid`` — an exception is
    raised so that Stripe retries the webhook.

    When an invoice is paid:
    - If the renewal is already processed, idempotently reactivate the paid plan
    - If the renewal is not yet processed, run the trial→paid transition

    Args:
        event (stripe.Event): A Stripe ``invoice.paid`` webhook event.
        checkout_intent (CheckoutIntent): The CheckoutIntent associated with the subscription.
    """

    invoice, subscription_details = get_invoice_and_subscription(event)
    subscription_details = subscription_details.to_dict()
    stripe_subscription_id = subscription_details.get('subscription')
    stripe_invoice_id = invoice['id']

    # Look up the renewal by stripe_invoice_id (linked during invoice.created).
    renewal = SelfServiceSubscriptionRenewal.objects.filter(
        stripe_invoice_id=stripe_invoice_id,
    ).first()

    if not renewal:
        # If invoice.created hasn't linked the renewal yet (out-of-order delivery),
        # raise an error to force Stripe to retry the webhook.
        error_msg = (
            f"No SelfServiceSubscriptionRenewal found for checkout_intent {checkout_intent.id} "
            f"with stripe_invoice_id {stripe_invoice_id}"
        )
        logger.error(error_msg)
        raise SelfServiceSubscriptionRenewal.DoesNotExist(error_msg)

    client = LicenseManagerApiClient()

    if renewal.processed_at:
        # Already processed — idempotently reactivate the paid plan in case
        # it was deactivated during a past_due episode.
        plan_to_reactivate = renewal.renewed_subscription_plan_uuid
        if plan_to_reactivate:
            logger.info(
                "Activating PAID subscription plan %s for Stripe subscription %s (post-trial)",
                plan_to_reactivate,
                stripe_subscription_id,
            )
            client.update_subscription_plan(str(plan_to_reactivate), is_active=True)
        else:
            logger.error(
                "SelfServiceSubscriptionRenewal %s record does not have renewed_subscription_plan_uuid",
                renewal,
            )
    else:
        # First paid invoice — process the trial→paid transition.
        logger.info(
            "Processing trial→paid transition for Stripe subscription %s",
            stripe_subscription_id,
        )
        # The invoice is paid, so activate the paid plan before the renewal runs: if License Manager can't
        # process the renewal, the plan (and the licenses already on it) still works while it's fixed by hand.
        if renewal.renewed_subscription_plan_uuid:
            client.update_subscription_plan(str(renewal.renewed_subscription_plan_uuid), is_active=True)
        else:
            logger.error(
                "SelfServiceSubscriptionRenewal %s record does not have renewed_subscription_plan_uuid",
                renewal,
            )

        _process_trial_to_paid_renewal(renewal, stripe_subscription_id, event, checkout_intent)

        # Send the trial-end email
        send_trial_end_and_subscription_started_email_task.delay(
            subscription_id=stripe_subscription_id,
            checkout_intent_id=checkout_intent.id,
        )


def _handle_subscription_updated_status_updates(
        event: stripe.Event,
        prior_status: StripeSubscriptionStatus,
        current_status: StripeSubscriptionStatus,
        checkout_intent: CheckoutIntent,
) -> None:
    """
    Handling of a status change coming from a customer.subscription.updated Stripe event.

    Stripe has many different statuses that need to be handled differently, including trialing,
    active, past_due, canceled, unpaid, and paused. When a subscription transitions from one to the other,
    we need to update our system and sources of truth to reflect this status change.

    Args:
        event (stripe.Event): A Stripe ``customer.subscription.updated`` webhook event.
        prior_status (StripeSubscriptionStatus): The subscription's status we have stored before this event
            Must be a ``StripeSubscriptionStatus`` or string matching the enum values.
        current_status (StripeSubscriptionStatus): The subscription's status of this event.
            Must be a ``StripeSubscriptionStatus`` or string matching the enum values.
        checkout_intent (CheckoutIntent): The CheckoutIntent associated with the subscription.
    """
    subscription = event.data.object
    # Past due transition
    if current_status != prior_status and current_status == StripeSubscriptionStatus.PAST_DUE:
        logger.warning(
            'Stripe subscription %s was %s but is now past_due. '
            'Checkout intent: %s',
            subscription.id, prior_status, checkout_intent.id,
        )
        enterprise_uuid = checkout_intent.enterprise_uuid
        if enterprise_uuid:
            # With ssp_paid_renewal on, keep the paid plan in effect for any failed invoice. For a failed annual
            # renewal charge, the grace period sets the plan to expire at period start + 7 days. For a failed
            # mid-term invoice (e.g. a seat change), the plan runs to its term end, since seats only change once
            # an invoice is paid. If Stripe cancels the subscription, customer.subscription.deleted ends it.
            cancel_all_future_plans(checkout_intent, include_processed=not ssp_paid_renewal_enabled())
        else:
            logger.error(
                (
                    "Cannot deactivate future plans for subscription %s: "
                    "missing enterprise_uuid on CheckoutIntent %s"
                ),
                subscription.id,
                checkout_intent.id,
            )
        if _sends_renewal_term_emails(subscription.to_dict()):
            # A failed charge in a renewed term starts the grace week. The task falls back to the billing error
            # email if the failing invoice isn't the renewal invoice (e.g. a mid-term change).
            _queue_email_once_per_event(
                event, send_renewal_failed_payment_email_task,
                checkout_intent_id=checkout_intent.id,
                stripe_subscription_id=subscription.id,
            )
        else:
            send_billing_error_email_task.delay(checkout_intent_id=checkout_intent.id)


class StripeEventHandler:
    """
    Container for Stripe event handler logic.
    """
    @classmethod
    def dispatch(cls, event: stripe.Event) -> None:
        """
        Dispatches an event to the appropriate handler.
        """
        if event.type not in _handlers_by_type:
            logger.warning('No stripe event handler configured for event type %s', event.type)
            return
        _handlers_by_type[event.type](event)

    @staticmethod
    def on_stripe_event(event_type: StripeEventType):
        """
        Decorator to register a function as an event handler.
        """
        def decorator(handler_method: Callable[[stripe.Event], None]):

            # Wrap the handler to add helpful logging.
            @wraps(handler_method)
            def wrapper(event: stripe.Event) -> None:
                # The default __repr__ is really long because it just barfs out the entire payload.
                event_short_repr = f'<stripe.Event id={event.id} type={event.type}>'
                logger.info(f'[StripeEventHandler] handling {event_short_repr}.')
                if event.type in INVOICE_EVENT_TYPES and not _valid_invoice_event_type(event):
                    logger.warning(
                        f'[StripeEventHandler] event {event_short_repr} is not a valid invoice type'
                    )
                    return
                event_record = persist_stripe_event(event)
                handler_method(event)
                # Mark event as handled if we persisted it successfully and no exception was raised
                if event_record is not None:
                    event_record.refresh_from_db()
                    event_record.mark_as_handled()
                logger.info(f'[StripeEventHandler] handler for {event_short_repr} complete.')

            # Register the wrapped handler method.
            _handlers_by_type[event_type] = wrapper

            return wrapper
        return decorator

    ##################
    # BEGIN HANDLERS #
    ##################

    @on_stripe_event('invoice.paid')
    @staticmethod
    def invoice_paid(event: stripe.Event) -> None:
        """
        Handle invoice.paid events.
        If the amount is greater than zero (i.e. no longer in free trial),
        send a receipt email.
        """
        invoice, subscription_details = get_invoice_and_subscription(event)
        stripe_customer_id = invoice['customer']

        uuid_str, id_int = get_checkout_intent_identifier_from_subscription(subscription_details)
        try:
            checkout_intent = get_checkout_intent_or_raise(uuid_str, id_int, event.id)
        except CheckoutIntentLookupError:
            logger.error(
                '[StripeEventHandler] invoice.paid event %s could not find Checkout Intent '
                'uuid=%s id=%s to mark as paid',
                event.id, uuid_str, id_int,
            )
            return

        link_event_data_to_checkout_intent(event, checkout_intent)
        if invoice.total > 0:
            if _is_annual_renewal_invoice(invoice, subscription_details):
                _handle_annual_renewal_invoice_paid(event, checkout_intent, invoice, subscription_details)
                return
            # The receipt goes first, so it's sent even when the status update below keeps failing (e.g. a
            # seat-change invoice has no renewal to process), and once per event, so redeliveries skip it.
            _send_payment_receipt_once(event, invoice, checkout_intent)
            # only update status for non-trial invoice.paid events
            _handle_invoice_paid_status_updated(event, checkout_intent)
            return

        try:
            checkout_intent.mark_as_paid(stripe_customer_id=stripe_customer_id)
            logger.info(
                'Marked checkout_intent uuid=%s as paid via invoice=%s',
                checkout_intent.uuid, invoice.id,
            )
        except ValueError as exc:
            logger.warning(
                'Could not mark checkout intent %s as paid via invoice %s, because %s',
                checkout_intent.uuid, invoice.id, exc,
            )
        # order_completed for the subscription's first invoice, paid at checkout. Every SSP checkout starts a trial
        # (SSP_TRIAL_PERIOD_DAYS), so that invoice is always $0 and handled here, not on the paid path above. Last,
        # after mark_as_paid, so a broker outage never holds up the checkout; redelivery repeats it harmlessly.
        if invoice.to_dict().get('billing_reason') == StripeInvoiceBillingReason.SUBSCRIPTION_CREATE:
            _queue_checkout_segment_event(
                event, CheckoutSegmentEvents.ORDER_COMPLETED, checkout_intent,
                subscription_details.to_dict().get('subscription'), invoice_id=invoice.id,
            )

    @on_stripe_event('invoice.payment_failed')
    @staticmethod
    def invoice_payment_failed(event: stripe.Event) -> None:
        """
        Handle invoice.payment_failed events.

        When an annual renewal charge fails, keep the current paid plan (year 1) active for the grace period
        while Stripe retries, and flag the checkout intent as ``in_renewal_grace_period``. Other failed invoices
        are left to the ``customer.subscription.updated`` handling.
        """
        invoice, subscription_details = get_invoice_and_subscription(event)
        uuid_str, id_int = get_checkout_intent_identifier_from_subscription(subscription_details)
        try:
            checkout_intent = get_checkout_intent_or_raise(uuid_str, id_int, event.id)
        except CheckoutIntentLookupError:
            logger.error(
                '[StripeEventHandler] invoice.payment_failed event %s could not find Checkout Intent uuid=%s id=%s',
                event.id, uuid_str, id_int,
            )
            return

        link_event_data_to_checkout_intent(event, checkout_intent)

        if not ssp_paid_renewal_enabled() or not _is_annual_renewal_invoice(invoice, subscription_details):
            return
        if keep_current_plan_active_for_renewal(checkout_intent, invoice):
            _set_renewal_grace_period(checkout_intent, invoice['id'], True)

    @on_stripe_event('invoice.created')
    @staticmethod
    def invoice_created(event: stripe.Event) -> None:
        """
        Handle invoice.created events.

        Links the Stripe invoice to the corresponding SelfServiceSubscriptionRenewal
        by matching on stripe_subscription_id and effective_date. This linkage enables
        the invoice.paid handler to perform a direct lookup by stripe_invoice_id.
        """
        invoice, subscription_details = get_invoice_and_subscription(event)
        uuid_str, id_int = get_checkout_intent_identifier_from_subscription(subscription_details)
        subscription_details = subscription_details.to_dict()
        stripe_subscription_id = subscription_details.get('subscription')
        try:
            checkout_intent = get_checkout_intent_or_raise(uuid_str, id_int, event.id)
        except CheckoutIntentLookupError:
            logger.error(
                '[StripeEventHandler] invoice.created event %s could not find Checkout Intent uuid=%s id=%s',
                event.id, uuid_str, id_int,
            )
            return

        link_event_data_to_checkout_intent(event, checkout_intent)

        if ssp_paid_renewal_enabled() and _is_annual_renewal_invoice(invoice, invoice.parent.subscription_details):
            # Year 1 ends at this invoice's period start, before the invoice can be paid. Cover the gap.
            keep_current_plan_active_for_renewal(checkout_intent, invoice)
            return

        # Extract the invoice period start from line items to match against renewal effective_date
        try:
            # Not lines[0]: Stripe lists pending invoice items, such as adjustments, first.
            invoice_period_start = get_subscription_item_lines(invoice.to_dict())[0]['period']['start']
        except (KeyError, IndexError, TypeError):
            logger.error(
                '[StripeEventHandler] invoice.created event %s missing period start in line items',
                event.id,
            )
            return

        invoice_period_start_dt = datetime_from_timestamp(invoice_period_start)

        # Find the renewal that matches this invoice's subscription and effective date
        renewal = SelfServiceSubscriptionRenewal.for_stripe_period(
            stripe_subscription_id, invoice_period_start_dt,
        ).first()

        if not renewal:
            logger.warning(
                '[StripeEventHandler] invoice.created event %s: no SelfServiceSubscriptionRenewal found '
                'for subscription %s with effective_date matching %s',
                event.id, stripe_subscription_id, invoice_period_start_dt.date(),
            )
            return

        # Immutability guard: don't overwrite an existing stripe_invoice_id
        if renewal.stripe_invoice_id:
            logger.info(
                '[StripeEventHandler] invoice.created event %s: renewal %s already has '
                'stripe_invoice_id=%s, skipping',
                event.id, renewal.id, renewal.stripe_invoice_id,
            )
            if renewal.stripe_invoice_id != invoice['id']:
                logger.warning(
                    '[StripeEventHandler] invoice.created event %s: blocked attempt to write different '
                    'invoice ID %s to renewal %s with stripe_invoice_id=%s',
                    event.id, invoice['id'], renewal.id, renewal.stripe_invoice_id,
                )
            return

        renewal.stripe_invoice_id = invoice['id']
        renewal.save(update_fields=['stripe_invoice_id', 'modified'])
        logger.info(
            '[StripeEventHandler] invoice.created event %s: linked invoice %s to renewal %s',
            event.id, invoice['id'], renewal.id,
        )

    @on_stripe_event('customer.subscription.trial_will_end')
    @staticmethod
    def trial_will_end(event: stripe.Event) -> None:
        """
        Handle customer.subscription.trial_will_end events.
        Send reminder email 72 hours before trial ends.
        """
        subscription = event.data.object
        uuid_str, id_int = get_checkout_intent_identifier_from_subscription(subscription)
        try:
            checkout_intent = get_checkout_intent_or_raise(uuid_str, id_int, event.id)
        except CheckoutIntentLookupError:
            logger.error(
                "[StripeEventHandler] trial_will_end event %s could not find CheckoutIntent uuid=%s id=%s",
                event.id,
                uuid_str,
                id_int,
            )
            return

        link_event_data_to_checkout_intent(event, checkout_intent)

        logger.info(
            "Subscription %s trial ending in 72 hours. "
            "Queuing trial ending reminder email for checkout_intent uuid=%s",
            subscription.id,
            checkout_intent.uuid,
        )

        # Queue the trial ending reminder email task
        send_trial_ending_reminder_email_task.delay(
            checkout_intent_id=checkout_intent.id,
        )

    @on_stripe_event('payment_method.attached')
    @staticmethod
    def payment_method_attached(event: stripe.Event) -> None:
        pass

    @on_stripe_event('customer.subscription.created')
    @staticmethod
    def subscription_created(event: stripe.Event) -> None:
        """
        Handle customer.subscription.created events.
        Enable pending updates to prevent license count drift on failed payments.
        """
        subscription = event.data.object
        uuid_str, id_int = get_checkout_intent_identifier_from_subscription(subscription)
        checkout_intent = get_checkout_intent_or_raise(uuid_str, id_int, event.id)
        link_event_data_to_checkout_intent(event, checkout_intent)
        # Explicitly mark as not canceled on subscription creation rather than relying on the model default.
        # This ensures consistency since cancellations can be triggered by both updates and deletions.
        _update_renewal_cancellation_state(checkout_intent, is_canceled=False)

        subscription = subscription.to_dict()
        checkout_intent.stripe_customer_id = subscription.get('customer', None)
        checkout_intent.save()

        _try_enable_pending_updates(subscription['id'])

        summary = StripeEventSummary.objects.get(event_id=event.id)
        try:
            summary.update_upcoming_invoice_amount_due()
        except stripe.StripeError as exc:
            logger.warning('Error updating upcoming invoice amount due: %s', exc)

    @on_stripe_event('customer.subscription.updated')
    @staticmethod
    def subscription_updated(event: stripe.Event) -> None:
        """
        Handle customer.subscription.updated events.
        Track when subscriptions have pending updates and update related CheckoutIntent state.
        Send cancellation notification email when a subscription cancellation is scheduled.

        See https://docs.stripe.com/api/subscriptions/object#subscription_object-status for
        important information about allowed state transitions.
        """
        subscription = event.data.object
        uuid_str, id_int = get_checkout_intent_identifier_from_subscription(subscription)
        checkout_intent = get_checkout_intent_or_raise(uuid_str, id_int, event.id)
        link_event_data_to_checkout_intent(event, checkout_intent)

        subscription = subscription.to_dict()

        # Pending update
        pending_update = subscription.get("pending_update")
        if pending_update:
            handle_pending_update(subscription['id'], checkout_intent.id, pending_update)

        current_status = subscription.get("status")
        current_cancel_at = subscription.get('cancel_at')
        current_cancel_at_datetime = datetime_from_timestamp(current_cancel_at) if current_cancel_at else None

        if current_status in [StripeSubscriptionStatus.ACTIVE, StripeSubscriptionStatus.TRIALING]:
            # Proactively mark as not canceled whenever the subscription is active/trialing.
            # This guards against edge cases where cancellation state is not cleared on creation
            # and ensures correctness when a previously-canceled subscription is re-activated.
            # Also keeps subscription_cancel_at in sync: set it when cancel_at is present,
            # clear it when the subscription is active with no scheduled cancellation.
            # Note that this also handles the reinstatement of a stripe subscription (that is,
            # when a user clears the `cancel_at` time of a subscription record.
            # 1. User reinstates (to either active or trialing) ->
            #    Stripe sends customer.subscription.updated with cancel_at=null
            # 2. Handler extracts cancel_at -> gets None
            # 3. We call _update_renewal_cancellation_state(is_canceled=False, subscription_cancel_at=None)
            # 4. Renewal record's subscription_cancel_at is cleared to None
            _update_renewal_cancellation_state(
                checkout_intent,
                is_canceled=False,
                subscription_cancel_at=current_cancel_at_datetime,
            )

        previous_summary = checkout_intent.previous_summary(event, stripe_object_type='subscription')
        if not previous_summary:
            logger.warning(
                'No previous subscription summary for stripe subscription %s, event %s',
                subscription['id'], event.id,
            )
            return

        # Handle changes to the default payment method on the subscription
        # Changing the default payment method of a subscription can cause the
        # payment_behavior to reset to the default. We need to force it to be "pending_if_incomplete"
        # again, as we do on subscription creation (see above).
        prior_default_payment_method = previous_summary.stripe_event_data.object_data.get('default_payment_method')
        new_default_payment_method = subscription.get('default_payment_method')
        if new_default_payment_method != prior_default_payment_method:
            logger.warning(
                'The default_payment_method for subscription %s has changed from %s to %s',
                subscription['id'], prior_default_payment_method, new_default_payment_method,
            )
            _try_enable_pending_updates(subscription['id'])

        prior_status = previous_summary.subscription_status

        # Handle subscription cancellation scheduling (when user clicks cancel in Stripe)
        # This triggers before the subscription status actually changes
        prior_cancel_at = previous_summary.subscription_cancel_at

        # Detect when cancellation is newly scheduled (was None, now has value)
        if prior_cancel_at is None and current_cancel_at_datetime is not None:
            logger.info(
                f"Subscription {subscription['id']} was scheduled for cancellation at {current_cancel_at_datetime}. "
                f"Processing cancellation notification for checkout_intent uuid={checkout_intent.uuid}"
            )
            if current_status == StripeSubscriptionStatus.TRIALING:
                logger.info(f"Queuing trial cancellation email for checkout_intent uuid={checkout_intent.uuid}")
                send_trial_cancellation_email_task.delay(
                    checkout_intent_id=checkout_intent.id,
                    cancel_at_timestamp=current_cancel_at,
                )
            elif current_status == StripeSubscriptionStatus.ACTIVE and _sends_renewal_term_emails(subscription):
                logger.info(f"Queuing renewal cancellation email for checkout_intent.id={checkout_intent.id}")
                _queue_email_once_per_event(
                    event, send_renewal_cancellation_confirmation_email_task,
                    checkout_intent_id=checkout_intent.id,
                    stripe_subscription_id=subscription['id'],
                    canceled_at_timestamp=event.created,
                )
            elif current_status == StripeSubscriptionStatus.ACTIVE:
                logger.info(f"Queuing paid cancellation email for checkout_intent.id={checkout_intent.id}")
                send_paid_cancellation_email_task.delay(
                    checkout_intent_id=checkout_intent.id,
                    cancel_at_timestamp=current_cancel_at,
                )

        # Detect when cancellation is reversed/reinstated (had value, now None)
        if prior_cancel_at is not None and current_cancel_at_datetime is None:
            logger.info(
                f"Subscription {subscription['id']} was reinstated (cancellation reversed). "
                f"Processing reinstatement notification for checkout_intent uuid={checkout_intent.uuid}"
            )
            # Other statuses (e.g. past_due, paused, unpaid) are intentionally not notified.
            if current_status == StripeSubscriptionStatus.TRIALING:
                send_trial_reinstatement_email_task.delay(checkout_intent_id=checkout_intent.id)
            elif current_status == StripeSubscriptionStatus.ACTIVE and _sends_renewal_term_emails(subscription):
                _queue_email_once_per_event(
                    event, send_renewal_reinstatement_email_task,
                    checkout_intent_id=checkout_intent.id,
                    stripe_subscription_id=subscription['id'],
                    reinstated_at_timestamp=event.created,
                )
            elif current_status == StripeSubscriptionStatus.ACTIVE:
                send_paid_reinstatement_email_task.delay(checkout_intent_id=checkout_intent.id)

        # Everything belows handles a subscription state change. If the status
        # hasn't changed, we're all done.
        if prior_status == current_status:
            return
        else:
            _handle_subscription_updated_status_updates(event, prior_status, current_status, checkout_intent)

    @on_stripe_event("customer.subscription.deleted")
    @staticmethod
    def subscription_deleted(event: stripe.Event) -> None:
        """
        Handle customer.subscription.deleted events.
        """
        subscription = event.data.object
        uuid_str, id_int = get_checkout_intent_identifier_from_subscription(subscription)
        checkout_intent = get_checkout_intent_or_raise(uuid_str, id_int, event.id)
        link_event_data_to_checkout_intent(event, checkout_intent)

        subscription = subscription.to_dict()

        logger.info(
            "Subscription %s status was deleted via event %s", subscription['id'], event.id,
        )

        previous_summary = checkout_intent.previous_summary(event, stripe_object_type='subscription')
        paid_up = _was_paid_up_when_deleted(checkout_intent, previous_summary, subscription)
        access_ends_at = _get_paid_access_end_after_early_deletion(subscription, paid_up)
        if access_ends_at:
            logger.info(
                "Subscription %s was deleted before its current period end (CheckoutIntent %s). "
                "The current paid plan stays active until %s; after that, enrollments move to Audit.",
                subscription['id'], checkout_intent.uuid, access_ends_at,
            )

        cancellation_details = subscription.get('cancellation_details')
        # Track cancellation event if cancellation details are present
        if cancellation_details:
            track_subscription_cancellation(checkout_intent, cancellation_details)

        enterprise_uuid = checkout_intent.enterprise_uuid
        if enterprise_uuid:
            # paid_up already implies the switch is on; the grace flag can outlive the switch, so check it here.
            if paid_up or (ssp_paid_renewal_enabled() and checkout_intent.in_renewal_grace_period):
                # Keep the current paid plan until its expiration date (the grace end in a grace period);
                # deactivate only plans not started yet. Anything else, e.g. a failed mid-term invoice, ends now.
                cancel_all_future_plans(checkout_intent, include_processed=False)
            else:
                cancel_all_future_plans(checkout_intent)
        else:
            logger.error(
                (
                    "Cannot deactivate future plans for subscription %s: "
                    "missing enterprise_uuid on CheckoutIntent %s"
                ),
                subscription['id'],
                checkout_intent.id,
            )
        _update_renewal_cancellation_state(
            checkout_intent,
            is_canceled=True,
            subscription_cancel_at=_get_cancel_date_after_deletion(subscription, paid_up, access_ends_at),
        )
        _set_renewal_grace_period(checkout_intent, None, False)

        if previous_summary:
            if previous_summary.subscription_status == StripeSubscriptionStatus.ACTIVE:
                # https://docs.stripe.com/api/subscriptions/object#subscription_object-ended_at
                # After an early deletion the emails give the date access actually ends.
                ended_at = (access_ends_at or _get_deletion_time(subscription)).timestamp()
                logger.info(
                    "Queuing cancelation finalization email for checkout_intent uuid=%s",
                    checkout_intent.uuid,
                )
                send_finalized_cancelation_email_task.delay(
                    checkout_intent_id=checkout_intent.id,
                    ended_at_timestamp=ended_at,
                )
                # Only when the customer cancelled (not e.g. a failed payment).
                if (cancellation_details or {}).get('reason') == 'cancellation_requested':
                    logger.info(
                        "Queuing paid subscription ended email for checkout_intent uuid=%s",
                        checkout_intent.uuid,
                    )
                    send_paid_subscription_ended_email_task.delay(
                        checkout_intent_id=checkout_intent.id,
                        ended_at_timestamp=ended_at,
                    )
            elif previous_summary.subscription_status == StripeSubscriptionStatus.TRIALING:
                logger.info(
                    "Queuing trial ended cancellation email for checkout_intent uuid=%s",
                    checkout_intent.uuid,
                )
                send_trial_ended_cancellation_email_task.delay(
                    checkout_intent_id=checkout_intent.id,
                )

        # Last, after the license-manager call and renewal updates that can raise, so a failed delivery queues
        # nothing. Only the subscription's id and final items are passed on from the payload.
        _queue_checkout_segment_event(
            event,
            CheckoutSegmentEvents.ORDER_CANCELLED,
            checkout_intent,
            subscription['id'],
            subscription_data={'id': subscription['id'], 'items': subscription.get('items')},
        )


def _process_trial_to_paid_renewal(
    renewal: SelfServiceSubscriptionRenewal,
    stripe_subscription_id: str,
    event: stripe.Event,
    checkout_intent: CheckoutIntent,
):
    """
    Process the trial-to-paid renewal for a subscription.

    This function:
    1. Updates the renewal with the Stripe event data and subscription ID
    2. Calls license manager to process the renewal
    3. Marks the renewal as processed

    If License Manager refuses the renewal (``RenewalProcessingError``), redelivering the event can't fix it, so
    this logs an ``[SSPTrialToPaidRenewal] outcome=halted`` error for its own alert and returns, leaving the
    renewal unprocessed for a manual fix. Any other error is raised, so Stripe redelivers the event.

    Args:
        renewal: The SelfServiceSubscriptionRenewal to process (already looked up
            by stripe_invoice_id in the caller).
        stripe_subscription_id: The Stripe subscription ID
        event: The Stripe event that triggered the renewal
        checkout_intent: The renewal's CheckoutIntent, for logging
    """
    try:
        # Get the StripeEventData record for this event
        event_data = StripeEventData.objects.get(event_id=event.id)

        # Update the renewal record with event data and subscription ID
        renewal.stripe_event_data = event_data
        renewal.stripe_subscription_id = stripe_subscription_id
        renewal.save(update_fields=['stripe_event_data', 'stripe_subscription_id', 'modified'])

        logger.info(
            f"Updated SelfServiceSubscriptionRenewal {renewal.id} with event data {event_data.event_id} "
            f"and subscription {stripe_subscription_id}"
        )

        # Process the renewal via license manager
        license_manager_client = LicenseManagerApiClient()
        result = license_manager_client.process_subscription_plan_renewal(renewal.subscription_plan_renewal_id)

        logger.info(
            f"Successfully processed subscription plan renewal {renewal.subscription_plan_renewal_id} "
            f"via license manager. Result: {result}"
        )

        # Mark the renewal as processed
        renewal.mark_as_processed()

        logger.info(
            f"Marked SelfServiceSubscriptionRenewal {renewal.id} as processed for "
            f"subscription {stripe_subscription_id}"
        )

    except RenewalProcessingError as exc:
        logger.error(
            '[SSPTrialToPaidRenewal] outcome=halted checkout_intent=%s renewal_id=%s '
            'subscription_plan_renewal_id=%s stripe_event_id=%s stripe_subscription_id=%s error=%r',
            checkout_intent.uuid, renewal.id, renewal.subscription_plan_renewal_id, event.id,
            stripe_subscription_id, exc,
        )
    except Exception as exc:
        logger.exception(
            f"Failed to process trial-to-paid renewal {renewal.id} for "
            f"subscription {stripe_subscription_id}: {exc}"
        )
        raise
