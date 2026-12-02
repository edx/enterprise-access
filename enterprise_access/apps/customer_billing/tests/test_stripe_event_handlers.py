"""
Unit tests for Stripe event handlers.
"""
import uuid
from contextlib import nullcontext
from datetime import timedelta
from decimal import Decimal
from random import randint
from typing import Type, cast
from unittest import mock

import ddt
import stripe
from django.contrib.auth.models import AbstractUser
from django.test import TestCase, override_settings
from django.utils import timezone
from edx_django_utils.cache import RequestCache
from edx_toggles.toggles.testutils import override_waffle_switch
from freezegun import freeze_time
from kombu.utils.json import dumps as json_dumps
from kombu.utils.json import loads as json_loads

from enterprise_access.apps.core.tests.factories import UserFactory
from enterprise_access.apps.customer_billing.constants import (
    SUBSCRIPTION_ITEM_TYPE,
    CheckoutIntentState,
    CheckoutSegmentEvents,
    StripeSubscriptionStatus
)
from enterprise_access.apps.customer_billing.models import (
    CheckoutIntent,
    SelfServiceSubscriptionRenewal,
    StripeEventData,
    StripeEventSummary
)
from enterprise_access.apps.customer_billing.stripe_event_handlers import (
    CheckoutIntentLookupError,
    StripeEventHandler,
    _valid_invoice_event_type,
    cancel_all_future_plans,
    get_checkout_intent_identifier_from_subscription,
    get_checkout_intent_or_raise,
    persist_stripe_event
)
from enterprise_access.apps.customer_billing.tests.factories import (
    SelfServiceSubscriptionRenewalFactory,
    StripeEventDataFactory,
    StripeEventSummaryFactory,
    get_stripe_object_for_event_type
)
from enterprise_access.apps.customer_billing.tests.utils import AttrDict
from enterprise_access.apps.customer_billing.utils import datetime_from_timestamp
from enterprise_access.apps.provisioning.models import (
    GetCreateFirstPaidSubscriptionPlanStep,
    GetCreateTrialSubscriptionPlanStep
)
from enterprise_access.apps.provisioning.tests.factories import ProvisionNewCustomerWorkflowFactory
from enterprise_access.toggles import SSP_PAID_RENEWAL

HANDLERS_MODULE = 'enterprise_access.apps.customer_billing.stripe_event_handlers'
SEGMENT_TASK = f'{HANDLERS_MODULE}.send_checkout_segment_event_task'


def _rand_numeric_string():
    return str(randint(1, 100000)).zfill(6)


def _rand_created_at():
    return timezone.now() - timedelta(seconds=randint(1, 30))


def _build_salesforce_style_invoice_data(
    *,
    invoice_id,
    subscription_id,
    customer_id,
    customer_email,
    customer_name,
    checkout_intent_id,
    checkout_intent_uuid,
    enterprise_customer_slug,
    enterprise_customer_name,
    lms_user_id,
    catalog_title,
    catalog_query_id,
    period_start,
    total=0,
    amount_paid=0,
):
    """Build a Salesforce-style invoice payload for invoice event tests."""
    period_end = period_start + (14 * 86400)

    return {
        'id': invoice_id,
        'object': 'invoice',
        'number': 'MYSUPERCOOLS-0002',
        'customer': customer_id,
        'customer_email': customer_email,
        'customer_name': customer_name,
        'amount_paid': amount_paid,
        'currency': 'usd',
        'total': total,
        'parent': {
            'subscription_details': {
                'subscription': subscription_id,
                'metadata': {
                    'enterprise_customer_slug': enterprise_customer_slug,
                    'enterprise_customer_name': enterprise_customer_name,
                    'lms_user_id': lms_user_id,
                    'enterprise_catalog': {
                        'title': catalog_title,
                        'catalog_query_id': catalog_query_id,
                    },
                    'checkout_intent_id': str(checkout_intent_id),
                    'checkout_intent_uuid': str(checkout_intent_uuid),
                },
            }
        },
        'lines': {
            'data': [
                {
                    'parent': {'type': SUBSCRIPTION_ITEM_TYPE},
                    'amount': 0,
                    'currency': 'usd',
                    'quantity': 6,
                    'price': {
                        'product': 'prod_RnxwBMaYC6Dp4W',
                    },
                    'pricing': {
                        'unit_amount': 0,
                        'unit_amount_decimal': '0.0',
                    },
                    'period': {
                        'start': period_start,
                        'end': period_end,
                    },
                },
            ],
        },
    }


@ddt.ddt
class TestStripeEventHandler(TestCase):
    """
    Tests for the StripeEventHandler class and its event handling framework.
    """

    def setUp(self):
        """Set up test data."""
        # override_waffle_switch (as a method decorator or context manager) leaves its value in the
        # request cache, which would leak into later tests.
        self.addCleanup(RequestCache.clear_all_namespaces)
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=cast(Type[AbstractUser], self.user),
            slug='test-enterprise',
            name='Test Enterprise',
            quantity=10,
            country='US',
            terms_metadata={'version': '1.0', 'test_mode': True}
        )
        self.stripe_checkout_session_id = 'cs_test_1234'

    def tearDown(self):
        """Clean up after tests."""
        CheckoutIntent.objects.all().delete()
        StripeEventData.objects.all().delete()
        StripeEventSummary.objects.all().delete()

    def _create_mock_stripe_event(self, event_type, event_data, previous_attributes=None, **event_attrs):
        """
        Creates an honest-to-goodness ``stripe.Event`` object with the given
        type and data.
        """
        event = stripe.Event()
        event.id = f'evt_test_{event_type.replace(".", "_")}_{_rand_numeric_string()}'
        event.created = int(_rand_created_at().timestamp())
        event.type = event_type
        event.data = stripe.StripeObject()

        if event_type == 'invoice.paid' and 'total' not in event_data:
            event_data['total'] = 0
        event.data.object = AttrDict.wrap(event_data)

        for k, v in event_attrs.items():
            setattr(event, k, v)

        if event_type == 'customer.subscription.updated' and previous_attributes:
            event.data.previous_attributes = AttrDict.wrap(previous_attributes)

        return event

    def _create_mock_stripe_subscription(
        self,
        checkout_intent_id=None,
        checkout_intent_uuid=None,
        include_both=True,
    ):
        """
        Helper to create a mock Stripe subscription metadata.

        Args:
            checkout_intent_id: Integer ID to include in metadata (or CheckoutIntent object)
            checkout_intent_uuid: UUID to include in metadata
            include_both: If True and a CheckoutIntent is passed as checkout_intent_id,
                         include both id and uuid for realistic data
        """
        metadata = {
            'id': randint(1, 100000),
            'enterprise_customer_name': 'Test Enterprise',
            'enterprise_customer_slug': 'test-enterprise',
            'lms_user_id': str(self.user.lms_user_id),
        }

        # Handle the case where a CheckoutIntent object is passed
        if hasattr(checkout_intent_id, 'id') and hasattr(checkout_intent_id, 'uuid'):
            checkout_intent = checkout_intent_id
            if include_both:
                metadata['checkout_intent_uuid'] = str(checkout_intent.uuid)
            metadata['checkout_intent_id'] = str(checkout_intent.id)
        else:
            # Raw values passed
            if checkout_intent_uuid:
                metadata['checkout_intent_uuid'] = str(checkout_intent_uuid)
            if checkout_intent_id is not None:
                metadata['checkout_intent_id'] = str(checkout_intent_id)

        return metadata

    def _create_existing_event_data_records(
        self,
        stripe_subscription_id,
        event_type='customer.subscription.created',
        subscription_status=StripeSubscriptionStatus.TRIALING,
        stripe_object_type='subscription',
        unhandled=False,
        **extra_object_data,
    ):
        """
        Helper to create a test StripeEventData/Summary corresponding to a past
        event of a given type. The event counts as handled unless ``unhandled`` (its handler failed).
        """
        earlier_time = timezone.now() - timedelta(hours=1)
        event_data = StripeEventDataFactory(
            checkout_intent=self.checkout_intent,
            event_type=event_type,
            handled_at=None if unhandled else earlier_time,
        )
        object_data = event_data.data['data']['object']
        object_data['status'] = subscription_status
        object_data['id'] = stripe_subscription_id
        object_data['default_payment_method'] = None
        object_data.update(**extra_object_data)
        event_data.save()

        # The summary record should already exist by virtue of the signal handler
        summary_record = event_data.summary
        summary_record.subscription_status = subscription_status
        summary_record.stripe_event_created_at = earlier_time
        summary_record.stripe_subscription_id = stripe_subscription_id
        summary_record.stripe_object_type = stripe_object_type
        summary_record.save()
        return event_data, summary_record

    def test_dispatch_unknown_event_type(self):
        """Test that dispatching an unknown event type doesn't raise."""
        mock_event = self._create_mock_stripe_event('unknown.event.type', {})

        StripeEventHandler.dispatch(mock_event)

    @ddt.data(
        # (name, include_uuid, include_id, id_value, expect_uuid, expect_id)
        ('uuid_and_id_both_present', True, True, 'valid', True, True),
        ('id_only_legacy', False, True, 'valid', False, True),
        ('uuid_only', True, False, None, True, False),
        ('neither_present', False, False, None, False, False),
        ('invalid_id_format', True, True, 'not_an_integer', True, False),
    )
    @ddt.unpack
    def test_get_checkout_intent_identifier_from_subscription(
        self, name, include_uuid, include_id, id_value, expect_uuid, expect_id
    ):
        """Test get_checkout_intent_identifier_from_subscription with various metadata combinations."""
        metadata = {}
        if include_uuid:
            metadata['checkout_intent_uuid'] = str(self.checkout_intent.uuid)
        if include_id:
            metadata['checkout_intent_id'] = (
                str(self.checkout_intent.id) if id_value == 'valid' else id_value
            )

        subscription = AttrDict({'id': 'sub_test_123', 'metadata': metadata})
        uuid_str, id_int = get_checkout_intent_identifier_from_subscription(subscription)

        if expect_uuid:
            self.assertEqual(uuid_str, str(self.checkout_intent.uuid), msg=f'Assertion failed on case {name}')
        else:
            self.assertIsNone(uuid_str, msg=f'Assertion failed on case {name}')

        if expect_id:
            self.assertEqual(id_int, self.checkout_intent.id, msg=f'Assertion failed on case {name}')
        else:
            self.assertIsNone(id_int, msg=f'Assertion failed on case {name}')

    @ddt.data(
        # (name, uuid_type, id_type, should_find)
        ('uuid_lookup', 'valid', None, True),
        ('id_fallback', None, 'valid', True),
        ('invalid_uuid_falls_back_to_id', 'invalid', 'valid', True),
        ('not_found', 'nonexistent', 'nonexistent', False),
    )
    @ddt.unpack
    def test_get_checkout_intent_or_raise(self, name, uuid_type, id_type, should_find):
        """Test get_checkout_intent_or_raise with various identifier combinations."""
        uuid_str = {
            'valid': str(self.checkout_intent.uuid),
            'invalid': 'not-a-valid-uuid',
            'nonexistent': str(uuid.uuid4()),
            None: None,
        }[uuid_type]

        id_int = {
            'valid': self.checkout_intent.id,
            'nonexistent': 99999,
            None: None,
        }[id_type]

        if should_find:
            result = get_checkout_intent_or_raise(uuid_str, id_int, 'evt_test')
            self.assertEqual(result.id, self.checkout_intent.id, msg=f'Assertion failed on case {name}')
        else:
            with self.assertRaises(CheckoutIntentLookupError, msg=f'Assertion failed on case {name}'):
                get_checkout_intent_or_raise(uuid_str, id_int, 'evt_test')

    def test_get_checkout_intent_or_raise_uuid_preferred_over_id(self):
        """Test UUID is preferred when both present and point to different records."""
        second_intent = CheckoutIntent.create_intent(
            user=cast(Type[AbstractUser], self.user),
            slug='second-enterprise',
            name='Second Enterprise',
            quantity=5,
            country='US',
            terms_metadata={'version': '1.0'}
        )

        # Pass UUID of second intent but ID of first intent - should return second
        result = get_checkout_intent_or_raise(
            uuid_str=str(second_intent.uuid),
            id_int=self.checkout_intent.id,
            event_id='evt_test',
        )
        self.assertEqual(result.id, second_intent.id)

    def test_persist_stripe_event_unsupported_event_type_returns_none(self):
        """Test persist_stripe_event returns None for unsupported event types."""
        # Create an event with an unsupported type so persist_stripe_event
        # returns None without creating StripeEventData.
        mock_event = self._create_mock_stripe_event(
            'payment_intent.succeeded',  # Not a supported event type
            {'id': 'pi_test_123', 'customer': 'cus_test_123'},
        )

        result = persist_stripe_event(mock_event)

        self.assertIsNone(result)
        # Verify no StripeEventData was created
        self.assertFalse(StripeEventData.objects.filter(event_id=mock_event.id).exists())

    def test_persist_stripe_event_invalid_uuid_format_falls_back_to_id(self):
        """Test persist_stripe_event handles invalid UUID format gracefully."""
        # Set up checkout intent with stripe customer ID
        self.checkout_intent.stripe_customer_id = 'cus_test_456'
        self.checkout_intent.save()

        # Create a subscription event whose metadata includes an invalid UUID and
        # a valid checkout intent ID so the handler falls back to ID lookup.
        subscription_data = {
            'id': 'sub_test_789',
            'status': 'active',
            'customer': 'cus_test_456',
            'metadata': {
                'checkout_intent_uuid': 'not-a-valid-uuid-format',  # Invalid UUID
                'checkout_intent_id': str(self.checkout_intent.id),  # Valid ID fallback
            },
        }
        mock_event = self._create_mock_stripe_event(
            'customer.subscription.created',
            subscription_data,
        )

        result = persist_stripe_event(mock_event)

        # Should succeed by falling back to ID lookup
        self.assertIsNotNone(result)
        self.assertEqual(result.checkout_intent, self.checkout_intent)
        self.assertEqual(result.event_id, mock_event.id)

    def test_invoice_paid_handles_salesforce_style_invoice_payload(self):
        """Test invoice.paid ingestion with the Salesforce-style payload shape."""
        stripe_customer_id = 'cus_salesforce_invoice_paid'
        self.checkout_intent.stripe_customer_id = stripe_customer_id
        self.checkout_intent.save()

        invoice_data = _build_salesforce_style_invoice_data(
            invoice_id='in_salesforce_paid_001',
            subscription_id='sub_salesforce_paid_001',
            customer_id=stripe_customer_id,
            customer_email='jake.doe@example.com',
            customer_name='Jake Doe',
            checkout_intent_id=self.checkout_intent.id,
            checkout_intent_uuid=self.checkout_intent.uuid,
            enterprise_customer_slug='my-super-cool-slug',
            enterprise_customer_name='My Super Cool Name',
            lms_user_id='123456',
            catalog_title='Open Courses',
            catalog_query_id=30,
            period_start=int(timezone.now().timestamp()),
            total=0,
            amount_paid=0,
        )
        mock_event = self._create_mock_stripe_event('invoice.paid', invoice_data)

        StripeEventHandler.dispatch(mock_event)

        self.checkout_intent.refresh_from_db()
        self.assertEqual(self.checkout_intent.state, CheckoutIntentState.PAID)

        event_data = StripeEventData.objects.get(event_id=mock_event.id)
        self.assertEqual(event_data.checkout_intent, self.checkout_intent)
        self.assertEqual(event_data.summary.stripe_invoice_id, 'in_salesforce_paid_001')
        self.assertEqual(event_data.summary.stripe_subscription_id, 'sub_salesforce_paid_001')
        self.assertEqual(event_data.summary.invoice_quantity, 6)
        self.assertEqual(event_data.summary.invoice_currency, 'usd')

    @ddt.data(
        # Happy path: correct parent type at lines.data[0].parent.type
        {
            'name': 'valid_parent_type',
            'invoice': {
                'object': 'invoice',
                'lines': {'data': [{'parent': {'type': SUBSCRIPTION_ITEM_TYPE}}]},
            },
            'expected': True,
        },
        # wrong parent type
        {
            'name': 'wrong_parent_type',
            'invoice': {
                'object': 'invoice',
                'lines': {'data': [{'parent': {'type': 'invoice_item_details'}}]},
            },
            'expected': False,
        },
        # Stripe lists pending invoice items (e.g. an adjustment) before the subscription lines
        {
            'name': 'adjustment_before_subscription_item',
            'invoice': {
                'object': 'invoice',
                'lines': {'data': [
                    {'parent': {'type': 'invoice_item_details'}},
                    {'parent': {'type': SUBSCRIPTION_ITEM_TYPE}},
                ]},
            },
            'expected': True,
        },
        # missing lines key
        {
            'name': 'missing_lines',
            'invoice': {'object': 'invoice'},
            'expected': False,
        },
        # lines.data empty
        {
            'name': 'empty_lines_data',
            'invoice': {'object': 'invoice', 'lines': {'data': []}},
            'expected': False,
        },
        # first line missing parent
        {
            'name': 'missing_parent',
            'invoice': {'object': 'invoice', 'lines': {'data': [{}]}},
            'expected': False,
        },
        # parent present but missing type
        {
            'name': 'missing_parent_type',
            'invoice': {'object': 'invoice', 'lines': {'data': [{'parent': {}}]}},
            'expected': False,
        },
        # lines wrong shape -> should hit TypeError protection
        {
            'name': 'lines_wrong_shape',
            'invoice': {'object': 'invoice', 'lines': 'not-a-dict'},
            'expected': False,
        },
    )
    @ddt.unpack
    def test__valid_invoice_event_type_cases(self, name, invoice, expected):
        mock_event = self._create_mock_stripe_event('invoice.paid', invoice)
        self.assertEqual(_valid_invoice_event_type(mock_event), expected, msg=name)

    @ddt.data(
        {
            'name': 'wrapper_noops_on_invalid_parent_type',
            'invoice': {'object': 'invoice', 'lines': {'data': [{'parent': {'type': 'invoice_item_details'}}]}},
            'should_persist': False,
        },
        {
            'name': 'wrapper_proceeds_on_valid_parent_type',
            'invoice': {
                'object': 'invoice',
                'customer': 'cus_test_customer_456',
                'parent': {'subscription_details': {'metadata': {}, 'subscription': 'subs_uuid'}},
                'lines': {'data': [{'parent': {'type': SUBSCRIPTION_ITEM_TYPE}}]},
            },
            'should_persist': True,
        },
    )
    @ddt.unpack
    def test_wrapper_gates_invoice_paid_before_persist(self, name, invoice, should_persist):
        mock_event = self._create_mock_stripe_event('invoice.paid', invoice)

        with mock.patch(
                'enterprise_access.apps.customer_billing.stripe_event_handlers.persist_stripe_event',
                autospec=True,
        ) as mock_persist:
            mock_persist.return_value = None
            StripeEventHandler.dispatch(mock_event)

        self.assertEqual(
            mock_persist.called,
            should_persist,
            msg=f'{name}: persist_stripe_event called mismatch',
        )

    @ddt.data(
        # Happy Test case: successful invoice.paid handling
        {
            'checkout_intent_state': CheckoutIntentState.CREATED,  # Simulate a typical scenario.
            'expected_final_state': CheckoutIntentState.PAID,  # Changed!
        },
        # Happy Test case: successful invoice.paid handling, zero total
        {
            'checkout_intent_state': CheckoutIntentState.CREATED,  # Simulate a typical scenario.
            'expected_final_state': CheckoutIntentState.PAID,  # Changed!
            'invoice_total': 0,  # Non-zero total means email is sent
        },
        # Happy Test case: successful invoice.paid handling after fulfillment
        {
            'checkout_intent_state': CheckoutIntentState.FULFILLED,  # Simulate a typical scenario.
            'expected_final_state': CheckoutIntentState.FULFILLED,  # Not changed
            'invoice_total': 67,  # Non-zero total means email is sent
            'create_renewal': True,
            'renewal_processed': False,  # Simulates first paid invoice
        },
        # Happy Test case: successful invoice.paid handling after fulfillment (processed renewal)
        {
            'checkout_intent_state': CheckoutIntentState.FULFILLED,
            'expected_final_state': CheckoutIntentState.FULFILLED,
            'invoice_total': 67,
            'create_renewal': True,
            'renewal_processed': True,  # Simulates subsequent paid invoice
        },
        # Happy Test case: CheckoutIntent already paid - result should be idempotent w/ no errors.
        {
            'checkout_intent_state': CheckoutIntentState.PAID,  # Network outage led to redundant webhook retries.
            'expected_final_state': CheckoutIntentState.PAID,  # Unchanged.
        },
        # Sad Test case: CheckoutIntent not found
        {
            'intent_id_override': '99999',  # certainly does not exist.
            'expected_final_state': CheckoutIntentState.CREATED,  # Unchanged.
            'expect_matching_intent': False,
        },
        # Sad Test case: invalid checkout_intent_id format - now handled gracefully (no exception)
        {
            'intent_id_override': 'not_an_integer',
            'expect_matching_intent': False,
            'expected_final_state': CheckoutIntentState.CREATED,  # Unchanged - checkout intent not found.
        },
    )
    @ddt.unpack
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers."
        "send_trial_end_and_subscription_started_email_task"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_payment_receipt_email"
    )
    def test_invoice_paid_handler(
        self,
        mock_send_payment_receipt_email,
        mock_send_trial_end_email,
        mock_license_manager_client,
        checkout_intent_state=CheckoutIntentState.CREATED,
        intent_id_override=None,
        expected_exception=None,
        expect_matching_intent=True,
        expected_final_state=CheckoutIntentState.PAID,
        invoice_total=0,
        create_renewal=False,
        renewal_processed=False,
    ):
        """Test various scenarios for the invoice.paid event handler."""
        stripe_customer_id = 'cus_test_customer_456'

        # Set up the mock License Manager client
        mock_client_instance = mock_license_manager_client.return_value
        mock_client_instance.update_subscription_plan.return_value = None

        if checkout_intent_state == CheckoutIntentState.PAID:
            self.checkout_intent.mark_as_paid(
                stripe_session_id=self.stripe_checkout_session_id,
                stripe_customer_id=stripe_customer_id,
            )
        elif checkout_intent_state == CheckoutIntentState.FULFILLED:
            self.checkout_intent.state = CheckoutIntentState.FULFILLED
            self.checkout_intent.stripe_customer_id = stripe_customer_id
            self.checkout_intent.save()

        # Create SelfServiceSubscriptionRenewal if needed
        renewal = None
        if create_renewal:
            renewed_plan_uuid = uuid.uuid4()
            stripe_event_data = StripeEventData.objects.create(
                event_id='evt_test_renewal_setup',
                event_type='customer.subscription.created',
                checkout_intent=self.checkout_intent,
            )
            renewal = SelfServiceSubscriptionRenewal.objects.create(
                checkout_intent=self.checkout_intent,
                prior_subscription_plan_uuid=uuid.uuid4(),
                subscription_plan_renewal_id=1234,
                renewed_subscription_plan_uuid=renewed_plan_uuid,
                processed_at=timezone.now() if renewal_processed else None,
                stripe_event_data=stripe_event_data,
                stripe_invoice_id='in_test_123456',
            )

        subscription_id = 'sub_test_123456'
        mock_subscription = self._create_mock_stripe_subscription(intent_id_override or self.checkout_intent.id)
        invoice_line_data = {
            'data': [
                {
                    'parent': {
                        'type': SUBSCRIPTION_ITEM_TYPE
                    },
                    'pricing': {
                        'unit_amount': 42,
                        'unit_amount_decimal': 42.0
                    },
                    'quantity': 12,
                },
            ]
        }
        invoice_data = {
            'id': 'in_test_123456',
            'customer': stripe_customer_id,
            'object': 'invoice',
            'parent': {
                'subscription_details': {
                    'metadata': mock_subscription,
                    'subscription': subscription_id,
                },
            },
            'lines': invoice_line_data,
            'total': invoice_total,
        }

        mock_event = self._create_mock_stripe_event('invoice.paid', invoice_data)

        with self.assertRaises(expected_exception) if expected_exception else nullcontext():
            StripeEventHandler.dispatch(mock_event)

        # Verify the final state
        self.checkout_intent.refresh_from_db()
        self.assertEqual(self.checkout_intent.state, expected_final_state)

        if expect_matching_intent:
            event_data = StripeEventData.objects.get(event_id=mock_event.id)
            self.assertEqual(event_data.checkout_intent, self.checkout_intent)
            self.assertEqual(event_data.summary.checkout_intent, self.checkout_intent)
            self.assertIsNotNone(event_data.handled_at)
            self.assertEqual(self.checkout_intent.stripe_customer_id, stripe_customer_id)

        if invoice_total:
            # Validate the payment receipt task was queued with expected core kwargs.
            mock_send_payment_receipt_email.delay.assert_called_once()
            call_kwargs = mock_send_payment_receipt_email.delay.call_args.kwargs
            self.assertEqual(call_kwargs.get('invoice_id'), invoice_data['id'])
            self.assertEqual(call_kwargs.get('invoice_data'), mock_event.data.object.to_dict())
            self.assertEqual(call_kwargs.get('enterprise_customer_name'), self.checkout_intent.enterprise_name)
            self.assertEqual(call_kwargs.get('enterprise_slug'), self.checkout_intent.enterprise_slug)
            # Verify License Manager API calls for non-zero invoices
            if create_renewal:
                if renewal_processed:
                    # Already processed renewal - should reactivate the paid plan
                    mock_client_instance.update_subscription_plan.assert_called_once_with(
                        str(renewal.renewed_subscription_plan_uuid),
                        is_active=True
                    )
                    # No trial end email for already-processed renewals
                    mock_send_trial_end_email.delay.assert_not_called()
                else:
                    # First paid invoice - should process renewal and send email
                    mock_send_trial_end_email.delay.assert_called_once()
                    mock_client_instance.update_subscription_plan.assert_called_once_with(
                        str(renewal.renewed_subscription_plan_uuid),
                        is_active=True,
                    )
                    renewal.refresh_from_db()
                    self.assertIsNotNone(renewal.processed_at)
        else:
            self.assertFalse(mock_send_payment_receipt_email.delay.called)

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_payment_receipt_email"
    )
    def test_invoice_paid_handler_idempotent_with_same_customer_id(self, mock_send_payment_receipt_email):
        """Test that invoice.paid handler is idempotent when called with same stripe_customer_id."""
        subscription_id = 'sub_test_idempotent_123'
        stripe_customer_id = 'cus_test_idempotent_456'
        mock_subscription = self._create_mock_stripe_subscription(self.checkout_intent)

        # First mark the intent as paid with the customer_id
        self.checkout_intent.mark_as_paid(stripe_customer_id=stripe_customer_id)
        self.assertEqual(self.checkout_intent.state, CheckoutIntentState.PAID)
        self.assertEqual(self.checkout_intent.stripe_customer_id, stripe_customer_id)

        invoice_line_data = {
            'data': [
                {
                    'parent': {
                        'type': SUBSCRIPTION_ITEM_TYPE
                    }
                },
            ]
        }
        invoice_data = {
            'id': 'in_test_idempotent_123',
            'object': 'invoice',
            'customer': stripe_customer_id,
            'parent': {
                'subscription_details': {
                    'metadata': mock_subscription,
                    'subscription': subscription_id
                }
            },
            'lines': invoice_line_data,
            'total': 0,
        }

        mock_event = self._create_mock_stripe_event('invoice.paid', invoice_data)

        # Handle the event - should be idempotent
        StripeEventHandler.dispatch(mock_event)

        # Verify the checkout intent state remains unchanged
        self.checkout_intent.refresh_from_db()
        self.assertEqual(self.checkout_intent.state, CheckoutIntentState.PAID)
        self.assertEqual(self.checkout_intent.stripe_customer_id, stripe_customer_id)
        event_data = StripeEventData.objects.get(event_id=mock_event.id)
        self.assertEqual(event_data.checkout_intent, self.checkout_intent)

        self.assertFalse(mock_send_payment_receipt_email.delay.called)

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_cancellation_email_task"
    )
    def test_subscription_updated_sends_email_when_cancel_at_set(self, mock_email_task):
        """Test that subscription_updated sends email when cancel_at is newly set."""
        subscription_id = "sub_test_cancel_at_123"
        trial_end_timestamp = int((timezone.now() + timedelta(days=14)).timestamp())
        cancel_at_timestamp = int((timezone.now() + timedelta(hours=1)).timestamp())

        # Create prior event WITHOUT cancel_at (subscription is active/trialing)
        _, prior_summary = self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.TRIALING,
        )
        # Explicitly set cancel_at to None on prior summary
        prior_summary.subscription_cancel_at = None
        prior_summary.save()

        # Create new event WITH cancel_at (user just clicked cancel)
        subscription_data = {
            "id": subscription_id,
            "status": "trialing",  # Status hasn't changed yet
            "trial_end": trial_end_timestamp,
            "cancel_at": cancel_at_timestamp,
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        # Ensure the task was queued with the expected identifiers.
        mock_email_task.delay.assert_called_once()
        call_kwargs = mock_email_task.delay.call_args.kwargs
        self.assertEqual(call_kwargs.get('checkout_intent_id'), self.checkout_intent.id)
        self.assertEqual(call_kwargs.get('cancel_at_timestamp'), cancel_at_timestamp)

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_cancellation_email_task"
    )
    def test_subscription_updated_no_duplicate_email_when_cancel_at_already_set(self, mock_email_task):
        """Test that we don't send duplicate email if cancel_at was already set."""
        subscription_id = "sub_test_cancel_at_dupe_123"
        trial_end_timestamp = int((timezone.now() + timedelta(days=14)).timestamp())
        cancel_at_timestamp = int((timezone.now() + timedelta(hours=1)).timestamp())

        # Create prior event WITH cancel_at already set
        _, prior_summary = self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.TRIALING,
        )
        # Set cancel_at on the prior summary
        cancel_at_datetime = timezone.now() + timedelta(hours=1)
        prior_summary.subscription_cancel_at = cancel_at_datetime
        prior_summary.save()

        # Create new event with same cancel_at (some other field changed)
        subscription_data = {
            "id": subscription_id,
            "status": "trialing",
            "trial_end": trial_end_timestamp,
            "cancel_at": cancel_at_timestamp,
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        # Should NOT send email since cancel_at was already set
        mock_email_task.delay.assert_not_called()

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_reinstatement_email_task"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_reinstatement_email_task"
    )
    def test_subscription_updated_sends_email_when_reinstated(self, mock_paid_email_task, mock_email_task):
        """Test that subscription_updated sends reinstatement email when cancel_at is cleared."""
        subscription_id = "sub_test_reinstate_123"
        trial_end_timestamp = int((timezone.now() + timedelta(days=14)).timestamp())

        # Create prior event WITH cancel_at set (subscription was scheduled for cancellation)
        _, prior_summary = self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.TRIALING,
        )
        # Set cancel_at on the prior summary (subscription was pending cancellation)
        prior_summary.subscription_cancel_at = timezone.now() + timedelta(days=7)
        prior_summary.save()

        # Create new event WITHOUT cancel_at (user reinstated/un-cancelled)
        subscription_data = {
            "id": subscription_id,
            "status": "trialing",
            "trial_end": trial_end_timestamp,
            # No cancel_at field - cancellation was reversed
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        # Ensure the trial task was queued with the expected identifiers, and the paid task was not.
        mock_email_task.delay.assert_called_once()
        self.assertEqual(mock_email_task.delay.call_args.kwargs.get('checkout_intent_id'), self.checkout_intent.id)
        mock_paid_email_task.delay.assert_not_called()

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_reinstatement_email_task"
    )
    def test_subscription_updated_no_reinstatement_email_when_never_cancelled(self, mock_email_task):
        """Test that we don't send reinstatement email if cancel_at was already None."""
        subscription_id = "sub_test_no_reinstate_123"
        trial_end_timestamp = int((timezone.now() + timedelta(days=14)).timestamp())

        # Create prior event WITHOUT cancel_at (subscription was never scheduled for cancellation)
        _, prior_summary = self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.TRIALING,
        )
        prior_summary.subscription_cancel_at = None
        prior_summary.save()

        # Create new event also WITHOUT cancel_at (normal update, not a reinstatement)
        subscription_data = {
            "id": subscription_id,
            "status": "trialing",
            "trial_end": trial_end_timestamp,
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        # Should NOT send reinstatement email since cancel_at was never set
        mock_email_task.delay.assert_not_called()

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_reinstatement_email_task"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_reinstatement_email_task"
    )
    def test_subscription_updated_sends_paid_reinstatement_email_for_paid_subscription(
        self, mock_paid_email_task, mock_trial_email_task,
    ):
        """Test that the paid reinstatement email is sent when the reinstated subscription is paid (active)."""
        subscription_id = "sub_test_paid_reinstate_123"

        # Create prior event WITH cancel_at set (paid subscription was scheduled for cancellation)
        _, prior_summary = self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        prior_summary.subscription_cancel_at = timezone.now() + timedelta(days=7)
        prior_summary.save()

        # Create new event WITHOUT cancel_at (paid subscription reinstated/un-cancelled)
        subscription_data = {
            "id": subscription_id,
            "status": "active",
            # No cancel_at field - cancellation was reversed
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        # Paid subscriptions get the paid reinstatement email, not the trial one.
        mock_paid_email_task.delay.assert_called_once()
        self.assertEqual(
            mock_paid_email_task.delay.call_args.kwargs.get('checkout_intent_id'), self.checkout_intent.id,
        )
        mock_trial_email_task.delay.assert_not_called()

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_reinstatement_email_task"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_reinstatement_email_task"
    )
    def test_subscription_updated_no_reinstatement_email_for_other_status(
        self, mock_paid_email_task, mock_trial_email_task,
    ):
        """Test that no reinstatement email is sent when the reinstated subscription is neither trialing nor active."""
        subscription_id = "sub_test_past_due_reinstate_123"

        # Create prior event WITH cancel_at set (subscription was scheduled for cancellation)
        _, prior_summary = self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.PAST_DUE,
        )
        prior_summary.subscription_cancel_at = timezone.now() + timedelta(days=7)
        prior_summary.save()

        # Create new event WITHOUT cancel_at (cancellation reversed), but still past_due.
        subscription_data = {
            "id": subscription_id,
            "status": "past_due",
            # No cancel_at field - cancellation was reversed
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        # Neither reinstatement email applies to a past_due subscription.
        mock_paid_email_task.delay.assert_not_called()
        mock_trial_email_task.delay.assert_not_called()

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_cancellation_email_task"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_cancellation_email_task"
    )
    def test_subscription_updated_active_sends_paid_cancellation_email_when_cancel_at_set(
        self, mock_paid_email_task, mock_trial_email_task,
    ):
        """Test that subscription_updated sends paid cancellation email when cancel_at is newly set on an active sub."""
        subscription_id = "sub_test_active_cancel_at_123"
        cancel_at_timestamp = int((timezone.now() + timedelta(days=30)).timestamp())

        _, prior_summary = self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        prior_summary.subscription_cancel_at = None
        prior_summary.save()

        subscription_data = {
            "id": subscription_id,
            "status": StripeSubscriptionStatus.ACTIVE,
            "cancel_at": cancel_at_timestamp,
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent.id),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        # Ensure the task was queued with the expected identifiers.
        mock_paid_email_task.delay.assert_called_once()
        call_kwargs = mock_paid_email_task.delay.call_args.kwargs
        self.assertEqual(call_kwargs.get('checkout_intent_id'), self.checkout_intent.id)
        self.assertEqual(call_kwargs.get('cancel_at_timestamp'), cancel_at_timestamp)
        mock_trial_email_task.delay.assert_not_called()

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_cancellation_email_task"
    )
    def test_subscription_updated_active_no_duplicate_paid_cancellation_email_when_cancel_at_already_set(
        self, mock_paid_email_task,
    ):
        """Test that we don't send a duplicate paid cancellation email if cancel_at was already set."""
        subscription_id = "sub_test_active_cancel_at_dupe_123"
        cancel_at_timestamp = int((timezone.now() + timedelta(days=30)).timestamp())

        _, prior_summary = self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        prior_summary.subscription_cancel_at = timezone.now() + timedelta(days=30)
        prior_summary.save()

        subscription_data = {
            "id": subscription_id,
            "status": StripeSubscriptionStatus.ACTIVE,
            "cancel_at": cancel_at_timestamp,
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent.id),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        mock_paid_email_task.delay.assert_not_called()

    @ddt.data(
        # Before automated renewals: every renewal's plan is deactivated, including the paid plan in effect.
        {'renewal_switch_on': False, 'expected_kwargs': {'include_processed': True}},
        # With automated renewals, the paid plan in effect stays active through a failed renewal's grace period.
        {'renewal_switch_on': True, 'expected_kwargs': {'include_processed': False}},
    )
    @ddt.unpack
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.cancel_all_future_plans"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_billing_error_email_task"
    )
    def test_subscription_updated_past_due_cancels_future_plans(
        self, mock_send_billing_error, mock_cancel, renewal_switch_on, expected_kwargs,
    ):
        """Past-due transition triggers cancel_all_future_plans with expected args."""
        subscription_id = "sub_test_past_due_123"
        subscription_data = {
            "id": subscription_id,
            "status": "past_due",
            "default_payment_method": None,
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        self._create_existing_event_data_records(
            subscription_id,
            subscription_status="trialing",
        )

        # Ensure enterprise_uuid is present so handler proceeds with cancellation
        self.checkout_intent.enterprise_uuid = uuid.uuid4()
        self.checkout_intent.save(update_fields=["enterprise_uuid"])

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated", subscription_data
        )

        # override_waffle_switch leaves its value in the request cache, which would leak into later tests.
        self.addCleanup(RequestCache.clear_all_namespaces)
        with override_waffle_switch(SSP_PAID_RENEWAL, renewal_switch_on):
            StripeEventHandler.dispatch(mock_event)

        mock_cancel.assert_called_once_with(self.checkout_intent, **expected_kwargs)
        mock_send_billing_error.delay.assert_called_once()
        call_kwargs = mock_send_billing_error.delay.call_args.kwargs
        self.assertEqual(call_kwargs.get('checkout_intent_id'), self.checkout_intent.id)

    @ddt.data(True, False)
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient",
        autospec=True,
    )
    def test_cancel_all_future_plans_deactivates_all(self, include_processed, mock_lms_client):
        """
        cancel_all_future_plans() patches all future plans, including the ones on processed renewals unless
        include_processed is False (past_due during a renewal grace period keeps the plan in effect), and
        returns their uuids. Renewals whose plan License Manager has not created yet are skipped.
        """
        mock_client = mock_lms_client.return_value
        trial_plan_uuid = uuid.uuid4()
        paid_plan_a_uuid = uuid.uuid4()
        paid_plan_b_uuid = uuid.uuid4()
        SelfServiceSubscriptionRenewalFactory.create(
            checkout_intent=self.checkout_intent,
            prior_subscription_plan_uuid=trial_plan_uuid,
            renewed_subscription_plan_uuid=paid_plan_a_uuid,
            processed_at=timezone.now(),
        )
        SelfServiceSubscriptionRenewalFactory.create(
            checkout_intent=self.checkout_intent,
            prior_subscription_plan_uuid=paid_plan_a_uuid,
            renewed_subscription_plan_uuid=paid_plan_b_uuid,
            processed_at=None,
        )
        SelfServiceSubscriptionRenewalFactory.create(
            checkout_intent=self.checkout_intent,
            prior_subscription_plan_uuid=paid_plan_b_uuid,
            renewed_subscription_plan_uuid=None,
            processed_at=None,
        )

        deactivated = cancel_all_future_plans(self.checkout_intent, include_processed=include_processed)

        expected = {paid_plan_a_uuid, paid_plan_b_uuid} if include_processed else {paid_plan_b_uuid}
        self.assertEqual(set(deactivated), expected)
        self.assertCountEqual(
            mock_client.update_subscription_plan.call_args_list,
            [mock.call(str(plan_uuid), is_active=False) for plan_uuid in expected],
        )

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient",
        autospec=True,
    )
    def test_cancel_all_future_plans_nothing_to_deactivate(self, mock_lms_client):
        """cancel_all_future_plans returns an empty list if nothing exists to deactivate."""
        mock_client = mock_lms_client.return_value

        deactivated = cancel_all_future_plans(self.checkout_intent)

        self.assertEqual([], deactivated)
        self.assertFalse(mock_client.called)

    @mock.patch('stripe.Subscription.modify')
    def test_subscription_updated_handles_default_payment_method_change(self, mock_subs_modify):
        """
        Changes to the default payment method should result in us re-setting pending updates on the subscription.
        """
        subscription_id = 'sub_test_payment_method_123'
        subscription_data = {
            'id': subscription_id,
            'status': StripeSubscriptionStatus.TRIALING,
            'default_payment_method': 'new_payment_method',
            'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
        }

        self._create_existing_event_data_records(
            subscription_id,
            default_payment_method='old_payment_method',
        )

        mock_event = self._create_mock_stripe_event(
            'customer.subscription.updated', subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        mock_subs_modify.assert_called_once_with(
            subscription_id,
            payment_behavior='pending_if_incomplete',
            proration_behavior='always_invoice',
        )

    @ddt.data(
        # Switch off: an early deletion still ends the current plan now, as before.
        {'switch_on': False, 'keeps_current_plan': False, 'cancel_at': None, 'email_at': 'ended_at'},
        # Paid up, deleted before the period end (e.g. an immediate cancel in the Stripe Dashboard): access, the
        # portal's cancel date and the emails all run to the period end.
        {'keeps_current_plan': True, 'cancel_at': 'period_end', 'email_at': 'period_end'},
        # Same, but the last event predates handled_at (migration 0021), so it was never marked handled.
        {'prior_handled': False, 'keeps_current_plan': True, 'cancel_at': 'period_end', 'email_at': 'period_end'},
        # Same, but the webhook arrives after the period end: still early, compared with Stripe's ended_at.
        {
            'ended_at': -timedelta(days=10), 'period_end': -timedelta(days=5),
            'keeps_current_plan': True, 'cancel_at': 'period_end', 'email_at': 'period_end',
        },
        # Paid up, deleted at the period end after a scheduled cancel: keeps the deletion time, so the
        # card shows the expired plan as Canceled rather than Ended.
        {
            'period_end': -timedelta(minutes=1),
            'keeps_current_plan': True, 'cancel_at': 'ended_at', 'email_at': 'ended_at',
        },
        # Renewal grace period lapsed: year 1 runs to its grace end. Stripe has already moved the period to the
        # unpaid next term, so no cancel date is kept, and a past_due subscription gets no finalization email.
        {
            'prior_status': StripeSubscriptionStatus.PAST_DUE, 'in_grace_period': True,
            'keeps_current_plan': True, 'cancel_at': None, 'email_at': None,
        },
        # Renewal charge failed but the past_due update is not processed yet: same as a lapsed grace period.
        {'in_grace_period': True, 'keeps_current_plan': True, 'cancel_at': None, 'email_at': 'ended_at'},
        # Past due outside a grace period (e.g. a failed mid-term invoice): unpaid, so access ends now.
        {
            'prior_status': StripeSubscriptionStatus.PAST_DUE,
            'keeps_current_plan': False, 'cancel_at': None, 'email_at': None,
        },
        # Renewal invoice created but not charged yet: Stripe has moved the period to the next term, while the
        # latest paid renewal started the previous one.
        {
            'renewal_effective_date': -timedelta(days=365),
            'keeps_current_plan': False, 'cancel_at': None, 'email_at': 'ended_at',
        },
        # Trial ended, first paid invoice not charged yet: its trial -> paid renewal is not processed.
        {'renewal_processed': False, 'keeps_current_plan': False, 'cancel_at': None, 'email_at': 'ended_at'},
        # Deleted over a disputed or failed payment.
        {'reason': 'payment_disputed', 'keeps_current_plan': False, 'cancel_at': None, 'email_at': 'ended_at'},
        {'reason': 'payment_failed', 'keeps_current_plan': False, 'cancel_at': None, 'email_at': 'ended_at'},
        # Only another subscription on the checkout intent has a processed renewal for this period.
        {
            'renewal_on_other_subscription': True,
            'keeps_current_plan': False, 'cancel_at': None, 'email_at': 'ended_at',
        },
        # Deleted during the trial: the first paid plan has not started, so it is deactivated; no finalization email.
        {
            'prior_status': StripeSubscriptionStatus.TRIALING, 'renewal_processed': False,
            'keeps_current_plan': False, 'cancel_at': None, 'email_at': None,
        },
        # No ended_at in the payload: the deletion time falls back to when the webhook is processed.
        {
            'ended_at': None, 'period_end': -timedelta(minutes=1),
            'keeps_current_plan': True, 'cancel_at': 'ended_at', 'email_at': 'ended_at',
        },
        {'ended_at': None, 'keeps_current_plan': True, 'cancel_at': 'period_end', 'email_at': 'period_end'},
        # No subscription items: the current period is unknown, so it is not treated as paid.
        {'with_items': False, 'keeps_current_plan': False, 'cancel_at': None, 'email_at': 'ended_at'},
    )
    @ddt.unpack
    @freeze_time('2026-06-01 12:00:00')
    @mock.patch(f'{HANDLERS_MODULE}.cancel_all_future_plans')
    @mock.patch(f'{HANDLERS_MODULE}.send_trial_ended_cancellation_email_task')
    @mock.patch(f'{HANDLERS_MODULE}.send_paid_subscription_ended_email_task')
    @mock.patch(f'{HANDLERS_MODULE}.send_finalized_cancelation_email_task')
    def test_subscription_deleted_cancels_future_plans(
        self, mock_send_cancelation_email, mock_send_ended_email, _mock_trial_ended_email, mock_cancel,
        keeps_current_plan, cancel_at, email_at,
        switch_on=True,
        prior_status=StripeSubscriptionStatus.ACTIVE,
        prior_handled=True,
        in_grace_period=False,
        reason='cancellation_requested',
        ended_at=timedelta(0),
        period_end=timedelta(days=200),
        with_items=True,
        renewal_processed=True,
        renewal_effective_date=timedelta(0),
        renewal_on_other_subscription=False,
    ):
        """
        On deletion the current paid plan is kept until its expiration date (only plans that haven't started are
        deactivated) when the switch is on and the subscription was paid up or in a renewal grace period.
        Otherwise every plan is deactivated now. ``ended_at``, ``period_end`` and ``renewal_effective_date`` are
        offsets: from now, from now, and from the current period start.

        ``cancel_at`` and ``email_at`` name the date expected on the renewal and in the emails: Stripe's deletion
        time, the period end, or None for no cancel date / no finalization email.
        """
        subscription_id = 'sub_test_deleted'
        now = timezone.now()
        period_end_at = now + period_end
        period_start_at = period_end_at - timedelta(days=365)
        deleted_at = now + ended_at if ended_at is not None else now
        renewal = SelfServiceSubscriptionRenewalFactory.create(
            checkout_intent=self.checkout_intent,
            stripe_subscription_id='sub_test_other' if renewal_on_other_subscription else subscription_id,
            renewed_subscription_plan_uuid=uuid.uuid4(),
            processed_at=period_start_at if renewal_processed else None,
            effective_date=period_start_at + renewal_effective_date,
            subscription_cancel_at=now,
        )
        self._create_existing_event_data_records(
            subscription_id, subscription_status=prior_status, unhandled=not prior_handled,
        )
        self.checkout_intent.enterprise_uuid = uuid.uuid4()
        self.checkout_intent.in_renewal_grace_period = in_grace_period
        self.checkout_intent.save(update_fields=['enterprise_uuid', 'in_renewal_grace_period'])
        subscription_data = {
            'id': subscription_id,
            'status': 'canceled',
            'cancellation_details': {'reason': reason},
            'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
        }
        if ended_at is not None:
            subscription_data['ended_at'] = int(deleted_at.timestamp())
        if with_items:
            subscription_data['items'] = {'data': [{
                'current_period_start': int(period_start_at.timestamp()),
                'current_period_end': int(period_end_at.timestamp()),
            }]}
        mock_event = self._create_mock_stripe_event('customer.subscription.deleted', subscription_data)

        with override_waffle_switch(SSP_PAID_RENEWAL, switch_on), self.assertLogs(
            HANDLERS_MODULE, level='INFO',
        ) as logs:
            StripeEventHandler.dispatch(mock_event)

        expected_dates = {'ended_at': deleted_at, 'period_end': period_end_at, None: None}
        mock_cancel.assert_called_once_with(
            self.checkout_intent, **({'include_processed': False} if keeps_current_plan else {}),
        )
        renewal.refresh_from_db()
        if renewal_on_other_subscription:
            # The deletion only updates the deleted subscription's renewals.
            self.assertFalse(renewal.is_canceled)
            self.assertEqual(renewal.subscription_cancel_at, now)
        else:
            self.assertTrue(renewal.is_canceled)
            self.assertEqual(renewal.subscription_cancel_at, expected_dates[cancel_at])
        self.checkout_intent.refresh_from_db()
        self.assertFalse(self.checkout_intent.in_renewal_grace_period)
        self.assertEqual(
            any('deleted before its current period end' in line for line in logs.output),
            cancel_at == 'period_end',
        )
        if email_at:
            expected_email_kwargs = {
                'checkout_intent_id': self.checkout_intent.id,
                'ended_at_timestamp': expected_dates[email_at].timestamp(),
            }
            mock_send_cancelation_email.delay.assert_called_once_with(**expected_email_kwargs)
            if reason == 'cancellation_requested':
                mock_send_ended_email.delay.assert_called_once_with(**expected_email_kwargs)
        else:
            mock_send_cancelation_email.delay.assert_not_called()

    def _subscription_deletion_event(self, subscription_id):
        """A ``customer.subscription.deleted`` event for the subscription, with its final item."""
        return self._create_mock_stripe_event('customer.subscription.deleted', {
            'id': subscription_id,
            'object': 'subscription',
            'status': 'canceled',
            'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
            'items': {'object': 'list', 'data': [{
                'object': 'subscription_item',
                'quantity': 12,
                'price': {'object': 'price', 'id': 'price_1', 'unit_amount_decimal': '1250'},
            }]},
        })

    def _paid_invoice_event(self, total, billing_reason):
        return self._create_mock_stripe_event('invoice.paid', {
            'id': 'in_1',
            'object': 'invoice',
            'customer': 'cus_1',
            'total': total,
            'billing_reason': billing_reason,
            'parent': {'subscription_details': {
                'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
                'subscription': 'sub_1',
            }},
            'lines': {'data': [{'parent': {'type': SUBSCRIPTION_ITEM_TYPE}}]},
        })

    @override_settings(FEATURE_SSP_CHECKOUT_SEGMENT_EVENTS_V2=True)
    @mock.patch(SEGMENT_TASK)
    @mock.patch("enterprise_access.apps.customer_billing.stripe_event_handlers.cancel_all_future_plans")
    def test_subscription_deleted_queues_order_cancelled(self, _mock_cancel, mock_segment_task):
        """
        The task gets the subscription's id and final items, and nothing else from the payload. In a real Stripe
        event ``unit_amount_decimal`` is a ``Decimal``, which must survive Celery's JSON serializer.
        """
        subscription_id = 'sub_cancel_segment'
        self._create_existing_event_data_records(subscription_id, subscription_status=StripeSubscriptionStatus.ACTIVE)
        event = self._subscription_deletion_event(subscription_id)

        StripeEventHandler.dispatch(stripe.Event.construct_from(event.to_dict(), stripe.api_key))

        mock_segment_task.delay.assert_called_once()
        self.assertEqual(
            mock_segment_task.delay.call_args.args,
            (CheckoutSegmentEvents.ORDER_CANCELLED, self.checkout_intent.id, subscription_id),
        )
        subscription_data = json_loads(json_dumps(mock_segment_task.delay.call_args.kwargs))['subscription_data']
        self.assertEqual(set(subscription_data), {'id', 'items'})
        item = subscription_data['items']['data'][0]
        self.assertEqual((item['quantity'], item['price']['unit_amount_decimal']), (12, Decimal('1250')))

    @ddt.data(
        # (total, billing_reason, expect_order_completed)
        (0, 'subscription_create', True),  # the free-trial checkout
        # Other $0 invoices also take the $0 path, so only the billing_reason filter keeps them from sending a second
        # order_completed: e.g. a license change during the trial (proration_behavior='always_invoice').
        (0, 'subscription_update', False),
        (0, 'subscription_cycle', False),
        (0, None, False),
        # Never happens (every SSP checkout starts a trial), and must not queue: the paid path raises without a renewal.
        (5000, 'subscription_create', False),
        (5000, 'subscription_cycle', False),  # trial-end payment and renewals
        (5000, 'subscription_update', False),  # paid license changes
        (5000, None, False),
    )
    @ddt.unpack
    @override_settings(FEATURE_SSP_CHECKOUT_SEGMENT_EVENTS_V2=True)
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_subscription_renewal_notice_email_task"
    )
    @mock.patch("enterprise_access.apps.customer_billing.stripe_event_handlers._handle_invoice_paid_status_updated")
    @mock.patch("enterprise_access.apps.customer_billing.stripe_event_handlers.send_payment_receipt_email")
    @mock.patch(SEGMENT_TASK)
    def test_invoice_paid_queues_order_completed_for_the_first_invoice_only(
        self, total, billing_reason, expect_order_completed, mock_segment_task, *_mocks,
    ):
        """Queued when Stripe confirms the order at checkout, not when the trial ends."""
        event = self._paid_invoice_event(total, billing_reason)
        StripeEventHandler.dispatch(stripe.Event.construct_from(event.to_dict(), stripe.api_key))

        if expect_order_completed:
            mock_segment_task.delay.assert_called_once_with(
                CheckoutSegmentEvents.ORDER_COMPLETED, self.checkout_intent.id, 'sub_1', invoice_id='in_1',
            )
        else:
            mock_segment_task.delay.assert_not_called()

    @override_settings(FEATURE_SSP_CHECKOUT_SEGMENT_EVENTS_V2=True)
    @mock.patch(SEGMENT_TASK)
    @mock.patch("enterprise_access.apps.customer_billing.stripe_event_handlers._update_renewal_cancellation_state")
    def test_order_cancelled_is_queued_once_across_redeliveries(self, mock_update_renewal, mock_segment_task):
        """
        A delivery whose handler fails queues nothing (Stripe redelivers for days, longer than Segment de-duplicates a
        messageId); the delivery that succeeds queues the event, and redeliveries after it queue nothing.
        """
        self._create_existing_event_data_records('sub_redelivered', subscription_status=StripeSubscriptionStatus.ACTIVE)
        event = self._subscription_deletion_event('sub_redelivered')
        mock_update_renewal.side_effect = [Exception('cancellation work failed'), None, None]

        with self.assertRaises(Exception):
            StripeEventHandler.dispatch(event)
        mock_segment_task.delay.assert_not_called()

        StripeEventHandler.dispatch(event)
        StripeEventHandler.dispatch(event)

        mock_segment_task.delay.assert_called_once()
        self.assertIsNotNone(StripeEventData.objects.get(event_id=event.id).handled_at)

    @mock.patch(SEGMENT_TASK)
    @mock.patch("enterprise_access.apps.customer_billing.stripe_event_handlers.cancel_all_future_plans")
    def test_flag_off_queues_no_checkout_segment_event(self, _mock_cancel, mock_segment_task):
        StripeEventHandler.dispatch(self._paid_invoice_event(0, 'subscription_create'))
        StripeEventHandler.dispatch(self._subscription_deletion_event('sub_flag_off'))
        mock_segment_task.delay.assert_not_called()

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.cancel_all_future_plans"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_finalized_cancelation_email_task"
    )
    def test_subscription_deleted_marks_renewals_canceled(
        self, mock_send_cancelation_email, mock_cancel,
    ):
        """Subscription deleted event marks related renewal records as canceled and ends any grace period."""
        event_data = StripeEventDataFactory(
            checkout_intent=self.checkout_intent,
            event_type='customer.subscription.created',
        )
        renewal = SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=42,
            stripe_event_data=event_data,
            stripe_subscription_id='sub_test_deleted_marks_renewal',
            renewed_subscription_plan_uuid=uuid.uuid4(),
            is_canceled=False,
            subscription_cancel_at=timezone.now() + timedelta(days=30),
        )
        # Another subscription on the same checkout intent isn't the one that ended.
        other_renewal = SelfServiceSubscriptionRenewalFactory(
            checkout_intent=self.checkout_intent, stripe_subscription_id='sub_test_other', is_canceled=False,
        )

        self._create_existing_event_data_records(
            'sub_test_deleted_marks_renewal',
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )

        self.checkout_intent.enterprise_uuid = uuid.uuid4()
        # Stripe cancels a subscription whose renewal charge kept failing, ending the grace period.
        self.checkout_intent.in_renewal_grace_period = True
        self.checkout_intent.save(update_fields=['enterprise_uuid', 'in_renewal_grace_period'])

        mock_event = self._create_mock_stripe_event(
            'customer.subscription.deleted',
            {
                'id': 'sub_test_deleted_marks_renewal',
                'status': 'canceled',
                'ended_at': 1700000000,
                'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
            },
        )

        StripeEventHandler.dispatch(mock_event)

        renewal.refresh_from_db()
        self.assertTrue(renewal.is_canceled)
        self.assertIsNone(renewal.subscription_cancel_at)
        other_renewal.refresh_from_db()
        self.assertFalse(other_renewal.is_canceled)
        self.checkout_intent.refresh_from_db()
        self.assertFalse(self.checkout_intent.in_renewal_grace_period)
        mock_cancel.assert_called_once_with(self.checkout_intent)
        mock_send_cancelation_email.delay.assert_called_once()
        call_kwargs = mock_send_cancelation_email.delay.call_args.kwargs
        self.assertEqual(call_kwargs.get('checkout_intent_id'), self.checkout_intent.id)
        self.assertEqual(call_kwargs.get('ended_at_timestamp'), 1700000000)

    def test_subscription_updated_active_marks_renewals_uncanceled(self):
        """
        Restored subscriptions should flip renewal records back to is_canceled=False and clear subscription_cancel_at.
        """
        event_data = StripeEventDataFactory(
            checkout_intent=self.checkout_intent,
            event_type='customer.subscription.created',
        )
        renewal = SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=43,
            stripe_event_data=event_data,
            stripe_subscription_id='sub_test_uncancel',
            renewed_subscription_plan_uuid=uuid.uuid4(),
            is_canceled=True,
            subscription_cancel_at=timezone.now() + timedelta(days=30),
        )
        # An ended subscription on the same checkout intent stays canceled.
        other_renewal = SelfServiceSubscriptionRenewalFactory(
            checkout_intent=self.checkout_intent, stripe_subscription_id='sub_test_other', is_canceled=True,
        )

        mock_event = self._create_mock_stripe_event(
            'customer.subscription.updated',
            {
                'id': 'sub_test_uncancel',
                'status': StripeSubscriptionStatus.ACTIVE,
                'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
            },
        )

        StripeEventHandler.dispatch(mock_event)

        renewal.refresh_from_db()
        self.assertFalse(renewal.is_canceled)
        self.assertIsNone(renewal.subscription_cancel_at)
        other_renewal.refresh_from_db()
        self.assertTrue(other_renewal.is_canceled)

    @ddt.data(
        # A cancellation scheduled before a reinstatement, delivered after it.
        {'newer_event_type': 'customer.subscription.updated', 'is_canceled': False, 'cancel_at': None,
         'stale_cancel_at': 1900000000},
        # An update from before a deletion, delivered after it.
        {'newer_event_type': 'customer.subscription.deleted', 'is_canceled': True, 'cancel_at': None,
         'stale_cancel_at': None},
    )
    @ddt.unpack
    def test_subscription_updated_older_event_keeps_newer_cancellation_state(
        self, newer_event_type, is_canceled, cancel_at, stale_cancel_at,
    ):
        """
        Stripe can deliver an older customer.subscription.updated after a newer event for the same subscription.
        Its cancellation state is out of date, so the renewals keep the state the newer event set.
        """
        subscription_id = 'sub_test_out_of_order'
        renewal = SelfServiceSubscriptionRenewalFactory(
            checkout_intent=self.checkout_intent,
            stripe_subscription_id=subscription_id,
            is_canceled=is_canceled,
            subscription_cancel_at=cancel_at,
        )
        _, newer_summary = self._create_existing_event_data_records(
            subscription_id, event_type=newer_event_type, subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        newer_summary.stripe_event_created_at = timezone.now() - timedelta(minutes=5)
        newer_summary.save()

        subscription_data = {
            'id': subscription_id,
            'status': StripeSubscriptionStatus.ACTIVE,
            'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
        }
        if stale_cancel_at:
            subscription_data['cancel_at'] = stale_cancel_at
        stale_event = self._create_mock_stripe_event(
            'customer.subscription.updated',
            subscription_data,
            created=int((timezone.now() - timedelta(minutes=10)).timestamp()),
        )

        StripeEventHandler.dispatch(stale_event)

        renewal.refresh_from_db()
        self.assertEqual(renewal.is_canceled, is_canceled)
        self.assertEqual(renewal.subscription_cancel_at, cancel_at)

    @ddt.data(
        # A newer event for a different subscription on the same checkout intent.
        ('sub_test_other', 'customer.subscription.updated', 'subscription'),
        # A newer invoice event for the same subscription, e.g. the renewal invoice.
        ('sub_test_current', 'invoice.paid', 'invoice'),
    )
    @ddt.unpack
    def test_subscription_updated_older_event_not_blocked_by_unrelated_newer_event(
        self, newer_subscription_id, newer_event_type, newer_object_type,
    ):
        """Only a newer subscription event for the same subscription makes this subscription's event out of date."""
        renewal = SelfServiceSubscriptionRenewalFactory(
            checkout_intent=self.checkout_intent,
            stripe_subscription_id='sub_test_current',
            is_canceled=False,
            subscription_cancel_at=timezone.now() + timedelta(days=30),
        )
        _, other_summary = self._create_existing_event_data_records(
            newer_subscription_id, event_type=newer_event_type,
            subscription_status=StripeSubscriptionStatus.ACTIVE, stripe_object_type=newer_object_type,
        )
        other_summary.stripe_event_created_at = timezone.now()
        other_summary.save()

        StripeEventHandler.dispatch(self._create_mock_stripe_event(
            'customer.subscription.updated',
            {
                'id': 'sub_test_current',
                'status': StripeSubscriptionStatus.ACTIVE,
                'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
            },
            created=int((timezone.now() - timedelta(minutes=10)).timestamp()),
        ))

        renewal.refresh_from_db()
        self.assertIsNone(renewal.subscription_cancel_at)

    @mock.patch('enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_reinstatement_email_task')
    def test_subscription_updated_compares_with_its_own_subscription_only(self, mock_reinstatement_email):
        """
        A subscription's update is compared with that subscription's last event, not with another subscription's on
        the same checkout intent. An ended subscription that was scheduled to cancel doesn't make a new
        subscription's first update look like a reinstatement.
        """
        _, ended_summary = self._create_existing_event_data_records(
            'sub_test_ended', event_type='customer.subscription.updated',
            subscription_status=StripeSubscriptionStatus.ACTIVE,
            cancel_at=1700000000,
        )
        ended_summary.subscription_cancel_at = datetime_from_timestamp(1700000000)
        ended_summary.save()

        StripeEventHandler.dispatch(self._create_mock_stripe_event(
            'customer.subscription.updated',
            {
                'id': 'sub_test_new',
                'status': StripeSubscriptionStatus.ACTIVE,
                'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
            },
        ))

        mock_reinstatement_email.delay.assert_not_called()

    @ddt.data(
        # A cancellation scheduled before a reinstatement, delivered after it: no cancellation email.
        {'prior_cancel_at': None, 'newer_cancel_at': None, 'stale_cancel_at': 1900000000,
         'stale_status': StripeSubscriptionStatus.ACTIVE},
        # A reinstatement from before a new cancellation, delivered after it: no reinstatement email.
        {'prior_cancel_at': 1900000000, 'newer_cancel_at': 1900000000, 'stale_cancel_at': None,
         'stale_status': StripeSubscriptionStatus.ACTIVE},
        # A past_due update from before the subscription recovered, delivered after it: no status change handling.
        {'prior_cancel_at': None, 'newer_cancel_at': None, 'stale_cancel_at': None,
         'stale_status': StripeSubscriptionStatus.PAST_DUE},
    )
    @ddt.unpack
    @mock.patch(
        'enterprise_access.apps.customer_billing.stripe_event_handlers._handle_subscription_updated_status_updates'
    )
    @mock.patch('enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_reinstatement_email_task')
    @mock.patch('enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_cancellation_email_task')
    def test_subscription_updated_older_event_sends_no_notifications(
        self, mock_cancellation_email, mock_reinstatement_email, mock_status_updates,
        prior_cancel_at, newer_cancel_at, stale_cancel_at, stale_status,
    ):
        """
        An older customer.subscription.updated delivered after a newer one describes a change the newer event has
        already superseded, so it doesn't send the cancellation or reinstatement email or handle a status change.
        """
        subscription_id = 'sub_test_out_of_order_notifications'
        _, prior_summary = self._create_existing_event_data_records(
            subscription_id, subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        prior_summary.stripe_event_created_at = timezone.now() - timedelta(minutes=20)
        prior_summary.subscription_cancel_at = datetime_from_timestamp(prior_cancel_at) if prior_cancel_at else None
        prior_summary.save()
        _, newer_summary = self._create_existing_event_data_records(
            subscription_id, event_type='customer.subscription.updated',
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        newer_summary.stripe_event_created_at = timezone.now() - timedelta(minutes=5)
        newer_summary.subscription_cancel_at = datetime_from_timestamp(newer_cancel_at) if newer_cancel_at else None
        newer_summary.save()

        subscription_data = {
            'id': subscription_id,
            'status': stale_status,
            'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
        }
        if stale_cancel_at:
            subscription_data['cancel_at'] = stale_cancel_at
        StripeEventHandler.dispatch(self._create_mock_stripe_event(
            'customer.subscription.updated',
            subscription_data,
            created=int((timezone.now() - timedelta(minutes=10)).timestamp()),
        ))

        mock_cancellation_email.delay.assert_not_called()
        mock_reinstatement_email.delay.assert_not_called()
        mock_status_updates.assert_not_called()

    @ddt.data(StripeSubscriptionStatus.PAST_DUE, StripeSubscriptionStatus.UNPAID, StripeSubscriptionStatus.PAUSED)
    @mock.patch(f'{HANDLERS_MODULE}._handle_subscription_updated_status_updates')
    def test_subscription_updated_nonterminal_status_clears_cancel_at_before_late_reinstatement(
        self, status, _mock_status_updates,
    ):
        """
        A cancelled subscription is reinstated and then goes past_due (or unpaid/paused), and the past_due update
        is delivered first. The past_due update clears the old cancel date itself, because the reinstatement
        delivered after it is ignored as superseded.
        """
        subscription_id = 'sub_test_reinstated_then_past_due'
        old_cancel_at = datetime_from_timestamp(1900000000)
        renewal = SelfServiceSubscriptionRenewalFactory.create(
            checkout_intent=self.checkout_intent,
            stripe_subscription_id=subscription_id,
            is_canceled=False,
            subscription_cancel_at=old_cancel_at,
        )
        _, cancel_summary = self._create_existing_event_data_records(
            subscription_id, event_type='customer.subscription.updated',
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        cancel_summary.stripe_event_created_at = timezone.now() - timedelta(minutes=30)
        cancel_summary.subscription_cancel_at = old_cancel_at
        cancel_summary.save()
        metadata = self._create_mock_stripe_subscription(self.checkout_intent)

        StripeEventHandler.dispatch(self._create_mock_stripe_event(
            'customer.subscription.updated',
            {'id': subscription_id, 'object': 'subscription', 'status': status, 'metadata': metadata},
            created=int((timezone.now() - timedelta(minutes=5)).timestamp()),
        ))

        renewal.refresh_from_db()
        self.assertFalse(renewal.is_canceled)
        self.assertIsNone(renewal.subscription_cancel_at)

        # The reinstatement, older than the past_due update, arrives last and is ignored.
        with self.assertLogs(HANDLERS_MODULE, level='WARNING') as logs:
            StripeEventHandler.dispatch(self._create_mock_stripe_event(
                'customer.subscription.updated',
                {
                    'id': subscription_id, 'object': 'subscription', 'status': StripeSubscriptionStatus.ACTIVE,
                    'metadata': metadata,
                },
                created=int((timezone.now() - timedelta(minutes=10)).timestamp()),
            ))

        self.assertTrue(any('Ignoring event' in line for line in logs.output))
        renewal.refresh_from_db()
        self.assertIsNone(renewal.subscription_cancel_at)

    @mock.patch(f'{HANDLERS_MODULE}._handle_subscription_updated_status_updates')
    def test_subscription_updated_canceled_status_keeps_cancellation_state(self, _mock_status_updates):
        """
        An update for a subscription that no longer exists (status canceled) doesn't sync the cancellation state:
        it must not mark the deleted subscription's renewals as not canceled or clear their cancel date.
        """
        subscription_id = 'sub_test_updated_after_cancel'
        cancel_at = datetime_from_timestamp(1900000000)
        renewal = SelfServiceSubscriptionRenewalFactory.create(
            checkout_intent=self.checkout_intent,
            stripe_subscription_id=subscription_id,
            is_canceled=True,
            subscription_cancel_at=cancel_at,
        )
        self._create_existing_event_data_records(
            subscription_id, event_type='customer.subscription.updated',
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )

        StripeEventHandler.dispatch(self._create_mock_stripe_event(
            'customer.subscription.updated',
            {
                'id': subscription_id, 'object': 'subscription', 'status': StripeSubscriptionStatus.CANCELED,
                'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
            },
        ))

        renewal.refresh_from_db()
        self.assertTrue(renewal.is_canceled)
        self.assertEqual(renewal.subscription_cancel_at, cancel_at)

    @ddt.data(
        # Cancellation scheduled: paid cancellation email.
        {'prior_cancel_at': None, 'cancel_at': 1900000000, 'status': StripeSubscriptionStatus.ACTIVE,
         'expect': 'cancellation'},
        # Cancellation reversed: paid reinstatement email.
        {'prior_cancel_at': 1900000000, 'cancel_at': None, 'status': StripeSubscriptionStatus.ACTIVE,
         'expect': 'reinstatement'},
        # Status change, e.g. a failed renewal charge: handled.
        {'prior_cancel_at': None, 'cancel_at': None, 'status': StripeSubscriptionStatus.PAST_DUE,
         'expect': 'status_change'},
    )
    @ddt.unpack
    @mock.patch(f'{HANDLERS_MODULE}._handle_subscription_updated_status_updates')
    @mock.patch(f'{HANDLERS_MODULE}.send_paid_reinstatement_email_task')
    @mock.patch(f'{HANDLERS_MODULE}.send_paid_cancellation_email_task')
    def test_subscription_updated_compares_with_event_from_before_handled_at(
        self, mock_cancellation_email, mock_reinstatement_email, mock_status_updates,
        prior_cancel_at, cancel_at, status, expect,
    ):
        """
        Events received before handled_at was added (migration 0021) were never marked handled. When the
        subscription has no handled event, the update compares with its last received event, as it did before
        handled_at was used, and still sends the email or handles the status change.
        """
        subscription_id = 'sub_test_legacy_history'
        _, legacy_summary = self._create_existing_event_data_records(
            subscription_id, event_type='customer.subscription.updated',
            subscription_status=StripeSubscriptionStatus.ACTIVE, unhandled=True,
        )
        legacy_summary.subscription_cancel_at = datetime_from_timestamp(prior_cancel_at) if prior_cancel_at else None
        legacy_summary.save()
        subscription_data = {
            'id': subscription_id,
            'status': status,
            'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
        }
        if cancel_at:
            subscription_data['cancel_at'] = cancel_at

        StripeEventHandler.dispatch(self._create_mock_stripe_event('customer.subscription.updated', subscription_data))

        self.assertEqual(mock_cancellation_email.delay.called, expect == 'cancellation')
        self.assertEqual(mock_reinstatement_email.delay.called, expect == 'reinstatement')
        self.assertEqual(mock_status_updates.called, expect == 'status_change')

    @mock.patch(f'{HANDLERS_MODULE}._handle_subscription_updated_status_updates')
    def test_subscription_updated_ignored_event_is_not_marked_handled(self, mock_status_updates):
        """
        An update ignored as superseded isn't marked handled: its state was never applied, so a later update
        doesn't compare with it. Here the newer past_due update failed, an older past_due update arrives after it
        and is ignored, and the recovery to active is compared with the last applied state (active), not past_due.
        """
        subscription_id = 'sub_test_ignored_not_handled'
        _, active_summary = self._create_existing_event_data_records(
            subscription_id, event_type='customer.subscription.updated',
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        active_summary.stripe_event_created_at = timezone.now() - timedelta(minutes=30)
        active_summary.save()
        _, failed_summary = self._create_existing_event_data_records(
            subscription_id, event_type='customer.subscription.updated',
            subscription_status=StripeSubscriptionStatus.PAST_DUE, unhandled=True,
        )
        failed_summary.stripe_event_created_at = timezone.now() - timedelta(minutes=10)
        failed_summary.save()
        metadata = self._create_mock_stripe_subscription(self.checkout_intent)

        ignored_event = self._create_mock_stripe_event(
            'customer.subscription.updated',
            {'id': subscription_id, 'status': StripeSubscriptionStatus.PAST_DUE, 'metadata': metadata},
            created=int((timezone.now() - timedelta(minutes=20)).timestamp()),
        )
        StripeEventHandler.dispatch(ignored_event)

        self.assertIsNone(StripeEventData.objects.get(event_id=ignored_event.id).handled_at)

        StripeEventHandler.dispatch(self._create_mock_stripe_event(
            'customer.subscription.updated',
            {'id': subscription_id, 'status': StripeSubscriptionStatus.ACTIVE, 'metadata': metadata},
            created=int((timezone.now() - timedelta(minutes=5)).timestamp()),
        ))

        mock_status_updates.assert_not_called()

    @mock.patch(f'{HANDLERS_MODULE}.send_paid_reinstatement_email_task')
    def test_subscription_updated_reinstatement_writes_audit_log(self, _mock_reinstatement_email):
        """A reinstatement writes a structured audit line with outcome=reinstated and the subscription id."""
        subscription_id = 'sub_test_reinstate_audit'
        _, prior_summary = self._create_existing_event_data_records(
            subscription_id, subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        prior_summary.subscription_cancel_at = timezone.now() + timedelta(days=30)
        prior_summary.save()
        event = self._create_mock_stripe_event('customer.subscription.updated', {
            'id': subscription_id,
            'status': StripeSubscriptionStatus.ACTIVE,
            'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
        })

        with self.assertLogs(HANDLERS_MODULE, level='INFO') as logs:
            StripeEventHandler.dispatch(event)

        audit_lines = [line for line in logs.output if 'outcome=reinstated' in line]
        self.assertEqual(len(audit_lines), 1)
        self.assertIn(f'checkout_intent_uuid={self.checkout_intent.uuid}', audit_lines[0])
        self.assertIn(f'stripe_subscription_id={subscription_id}', audit_lines[0])
        self.assertIn(f'event_id={event.id}', audit_lines[0])

    @mock.patch(f'{HANDLERS_MODULE}.send_billing_error_email_task')
    @mock.patch(f'{HANDLERS_MODULE}.cancel_all_future_plans')
    def test_subscription_updated_redoes_failed_past_due_transition(self, mock_cancel, mock_billing_error_email):
        """
        The active -> past_due update failed after its summary was saved. A later update compares with the last
        successfully handled event (active), not the failed one (past_due), so it handles the past_due transition.
        The failed event's retry is then superseded and skipped, without handling the transition twice.
        """
        subscription_id = 'sub_test_failed_past_due'
        self.checkout_intent.enterprise_uuid = uuid.uuid4()
        self.checkout_intent.save(update_fields=['enterprise_uuid'])
        _, active_summary = self._create_existing_event_data_records(
            subscription_id, event_type='customer.subscription.updated',
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        active_summary.stripe_event_created_at = timezone.now() - timedelta(minutes=30)
        active_summary.save()
        failed_event_data, failed_summary = self._create_existing_event_data_records(
            subscription_id, event_type='customer.subscription.updated',
            subscription_status=StripeSubscriptionStatus.PAST_DUE, unhandled=True,
        )
        failed_created_at = timezone.now() - timedelta(minutes=20)
        failed_summary.stripe_event_created_at = failed_created_at
        failed_summary.save()
        subscription_data = {
            'id': subscription_id,
            'object': 'subscription',
            'status': StripeSubscriptionStatus.PAST_DUE,
            'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
        }

        StripeEventHandler.dispatch(self._create_mock_stripe_event(
            'customer.subscription.updated', dict(subscription_data),
            created=int((timezone.now() - timedelta(minutes=5)).timestamp()),
        ))

        mock_cancel.assert_called_once()
        mock_billing_error_email.delay.assert_called_once_with(checkout_intent_id=self.checkout_intent.id)

        # Stripe retries the failed event.
        StripeEventHandler.dispatch(self._create_mock_stripe_event(
            'customer.subscription.updated', dict(subscription_data),
            id=failed_event_data.event_id, created=int(failed_created_at.timestamp()),
        ))

        mock_cancel.assert_called_once()
        mock_billing_error_email.delay.assert_called_once()

    def test_subscription_updated_sets_subscription_cancel_at(self):
        """subscription_updated with cancel_at should set subscription_cancel_at on the renewal."""
        event_data = StripeEventDataFactory(
            checkout_intent=self.checkout_intent,
            event_type='customer.subscription.created',
        )
        renewal = SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=44,
            stripe_event_data=event_data,
            stripe_subscription_id='sub_test_set_cancel_at',
            renewed_subscription_plan_uuid=uuid.uuid4(),
            is_canceled=False,
            subscription_cancel_at=None,
        )

        cancel_at_timestamp = 1700000000
        mock_event = self._create_mock_stripe_event(
            'customer.subscription.updated',
            {
                'id': 'sub_test_set_cancel_at',
                'status': StripeSubscriptionStatus.TRIALING,
                'cancel_at': cancel_at_timestamp,
                'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
            },
        )

        StripeEventHandler.dispatch(mock_event)

        renewal.refresh_from_db()
        self.assertFalse(renewal.is_canceled)
        self.assertEqual(renewal.subscription_cancel_at, datetime_from_timestamp(cancel_at_timestamp))

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.handle_pending_update"
    )
    def test_subscription_updated_with_pending_update(self, mock_handle_pending_update):
        """subscription_updated with pending_update present should call handle_pending_update."""
        subscription_id = "sub_test_pending_update_123"
        pending_update = {"subscription_items": [{"price": "price_new_plan"}]}

        self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated",
            {
                "id": subscription_id,
                "status": StripeSubscriptionStatus.ACTIVE,
                "pending_update": pending_update,
                "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
            },
        )

        StripeEventHandler.dispatch(mock_event)

        mock_handle_pending_update.assert_called_once_with(
            subscription_id,
            self.checkout_intent.id,
            pending_update,
        )

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.cancel_all_future_plans"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_finalized_cancelation_email_task"
    )
    def test_subscription_deleted_sends_email_for_active_subscription(
        self, mock_send_cancelation_email, mock_cancel,
    ):
        """Subscription deleted event sends finalized cancellation email for ACTIVE subscriptions too."""
        subscription_id = "sub_test_active_deleted_123"
        subscription_data = {
            "id": subscription_id,
            "status": "canceled",
            "trial_end": 987654321,
            "ended_at": 1234567890,
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        # Create prior event with ACTIVE status (not TRIALING)
        self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )

        # Ensure enterprise_uuid is present so handler proceeds with cancellation
        self.checkout_intent.enterprise_uuid = uuid.uuid4()
        self.checkout_intent.save(update_fields=["enterprise_uuid"])

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.deleted", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        mock_cancel.assert_called_once_with(self.checkout_intent)
        mock_send_cancelation_email.delay.assert_called_once()
        call_kwargs = mock_send_cancelation_email.delay.call_args.kwargs
        self.assertEqual(call_kwargs.get('checkout_intent_id'), self.checkout_intent.id)
        self.assertEqual(call_kwargs.get('ended_at_timestamp'), 1234567890)

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.cancel_all_future_plans"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_ended_cancellation_email_task"
    )
    def test_subscription_deleted_queues_trial_ended_cancellation_email(
        self, mock_send_trial_ended_email, mock_cancel,
    ):
        """Subscription deleted event sends the trial ended cancellation email for TRIALING subscriptions."""
        subscription_id = "sub_test_trialing_deleted_123"
        subscription_data = {
            "id": subscription_id,
            "status": "canceled",
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        # Create prior event with TRIALING status.
        self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.TRIALING,
        )

        self.checkout_intent.enterprise_uuid = uuid.uuid4()
        self.checkout_intent.save(update_fields=["enterprise_uuid"])

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.deleted", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        mock_cancel.assert_called_once_with(self.checkout_intent)
        mock_send_trial_ended_email.delay.assert_called_once_with(checkout_intent_id=self.checkout_intent.id)

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.cancel_all_future_plans"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_ended_cancellation_email_task"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_finalized_cancelation_email_task"
    )
    def test_subscription_deleted_email_uses_only_its_own_subscription_history(
        self, mock_send_cancelation_email, mock_send_trial_ended_email, _mock_cancel,
    ):
        """
        The ended email is chosen from the deleted subscription's own previous status, not from a newer summary
        of another subscription on the same checkout intent.
        """
        subscription_id = "sub_test_own_history_deleted"
        self._create_existing_event_data_records(
            subscription_id, subscription_status=StripeSubscriptionStatus.TRIALING,
        )
        _, other_summary = self._create_existing_event_data_records(
            "sub_test_other_active", subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        other_summary.stripe_event_created_at = timezone.now() - timedelta(minutes=30)
        other_summary.save()

        self.checkout_intent.enterprise_uuid = uuid.uuid4()
        self.checkout_intent.save(update_fields=["enterprise_uuid"])

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.deleted",
            {
                "id": subscription_id,
                "status": "canceled",
                "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
            },
        )

        StripeEventHandler.dispatch(mock_event)

        mock_send_trial_ended_email.delay.assert_called_once_with(checkout_intent_id=self.checkout_intent.id)
        mock_send_cancelation_email.delay.assert_not_called()

    @ddt.data(
        # Switch off: previous behaviour.
        {'switch_enabled': False},
        # Switch on: an unknown last status is not treated as paid up.
        {'switch_enabled': True},
    )
    @ddt.unpack
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.cancel_all_future_plans"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_ended_cancellation_email_task"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_finalized_cancelation_email_task"
    )
    def test_subscription_deleted_no_previous_summary_sends_no_email(
        self, mock_send_cancelation_email, mock_send_trial_ended_email, mock_cancel, switch_enabled,
    ):
        """
        Subscription deleted event with no prior summary sends no email and does not raise. With the switch on
        too, an unknown last status is not treated as paid up: every plan is deactivated and no cancel date kept.
        """
        subscription_id = "sub_test_no_prior_summary_123"
        subscription_data = {
            "id": subscription_id,
            "status": "canceled",
            "ended_at": 1234567890,
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }
        renewal = SelfServiceSubscriptionRenewalFactory.create(
            checkout_intent=self.checkout_intent,
            stripe_subscription_id=subscription_id,
            processed_at=timezone.now(),
            subscription_cancel_at=timezone.now(),
        )

        # Deliberately do not create any prior StripeEventSummary records.

        self.checkout_intent.enterprise_uuid = uuid.uuid4()
        self.checkout_intent.save(update_fields=["enterprise_uuid"])

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.deleted", subscription_data
        )

        with override_waffle_switch(SSP_PAID_RENEWAL, switch_enabled):
            StripeEventHandler.dispatch(mock_event)

        mock_cancel.assert_called_once_with(self.checkout_intent)
        renewal.refresh_from_db()
        self.assertTrue(renewal.is_canceled)
        self.assertIsNone(renewal.subscription_cancel_at)
        mock_send_cancelation_email.delay.assert_not_called()
        mock_send_trial_ended_email.delay.assert_not_called()

    @ddt.data(
        # Happy path
        {
            'cancellation_details': {
                'reason': 'cancellation_requested',
                'comment': 'No longer need the service',
                'feedback': 'too_expensive'
            }
        },
        # Not cancelled by the customer
        {
            'cancellation_details': {
                'reason': 'payment_failed',
                'comment': None,
                'feedback': None
            }
        },
        {
            'cancellation_details': {
                'reason': None,
                'comment': None,
                'feedback': None
            }
        },
        {
            'cancellation_details': {}
        },
        {
            'cancellation_details': None,
        },
    )
    @ddt.unpack
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.track_subscription_cancellation"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.cancel_all_future_plans"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_finalized_cancelation_email_task"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_subscription_ended_email_task"
    )
    def test_subscription_deleted_tracks_cancellation_event_when_cancel_at_set(
        self, mock_send_ended_email, mock_send_cancelation_email, mock_cancel, mock_track_cancellation,
        cancellation_details,
    ):
        """Subscription deleted event tracks cancellation event when cancellation_details are present."""
        subscription_id = "sub_test_track_cancellation_123"
        subscription_data = {
            "id": subscription_id,
            "status": "canceled",
            "trial_end": 987654321,
            "ended_at": 1234567890,
            "cancellation_details": cancellation_details,
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        # Create prior event with ACTIVE status
        self._create_existing_event_data_records(
            subscription_id,
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )

        # Ensure enterprise_uuid is present so handler proceeds with cancellation
        self.checkout_intent.enterprise_uuid = uuid.uuid4()
        self.checkout_intent.save(update_fields=["enterprise_uuid"])

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.deleted", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        # Verify track_subscription_cancellation was called with correct arguments
        if cancellation_details:
            mock_track_cancellation.assert_called_once_with(
                self.checkout_intent,
                cancellation_details,
            )
        else:
            mock_track_cancellation.assert_not_called()

        # Verify other cancellation actions still occurred
        mock_cancel.assert_called_once_with(self.checkout_intent)
        # Allow extra kwargs like `ssp_product_slug` added to task signature.
        mock_send_cancelation_email.delay.assert_called_once()
        call_kwargs = mock_send_cancelation_email.delay.call_args.kwargs
        self.assertEqual(call_kwargs.get('checkout_intent_id'), self.checkout_intent.id)
        self.assertEqual(call_kwargs.get('ended_at_timestamp'), 1234567890)

        # The paid subscription ended email is only for subscriptions the customer cancelled.
        if (cancellation_details or {}).get('reason') == 'cancellation_requested':
            mock_send_ended_email.delay.assert_called_once_with(
                checkout_intent_id=self.checkout_intent.id,
                ended_at_timestamp=1234567890,
            )
        else:
            mock_send_ended_email.delay.assert_not_called()

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_ending_reminder_email_task"
    )
    def test_trial_will_end_handler_success(self, mock_email_task):
        """Test successful trial_will_end event handling."""
        trial_end_timestamp = 1640995200
        subscription_data = {
            "id": "sub_test_trial_will_end_123",
            "trial_end": trial_end_timestamp,
            "object": "subscription",
            "metadata": self._create_mock_stripe_subscription(
                self.checkout_intent.id
            ),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.trial_will_end", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        # Allow extra kwargs like `ssp_product_slug` added to task signature.
        mock_email_task.delay.assert_called_once()
        self.assertEqual(mock_email_task.delay.call_args.kwargs.get('checkout_intent_id'), self.checkout_intent.id)

        event_data = StripeEventData.objects.get(event_id=mock_event.id)
        self.assertEqual(event_data.checkout_intent, self.checkout_intent)

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_ending_reminder_email_task"
    )
    def test_trial_will_end_handler_checkout_intent_not_found(
        self, mock_email_task
    ):
        """Test trial_will_end when CheckoutIntent is not found."""
        trial_end_timestamp = 1640995200
        subscription_data = {
            "id": "sub_test_not_found_123",
            "trial_end": trial_end_timestamp,
            "metadata": self._create_mock_stripe_subscription(99999),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.trial_will_end", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        mock_email_task.delay.assert_not_called()

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_trial_ending_reminder_email_task"
    )
    def test_trial_will_end_handler_no_checkout_intent_metadata(
        self, mock_email_task
    ):
        """Test trial_will_end when subscription has no checkout_intent_id in metadata."""
        subscription_data = {
            "id": "sub_test_no_metadata_123",
            "metadata": {},
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.trial_will_end", subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        mock_email_task.delay.assert_not_called()

    @mock.patch('enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient')
    def test_subscription_updated_trial_to_active_no_renewal_record(self, mock_license_manager_client):
        """Test trial -> active transition gracefully handles missing renewal record (no longer triggers renewal)."""
        # Create previous summary with trial status but NO renewal record
        StripeEventSummaryFactory(
            checkout_intent=self.checkout_intent,
            subscription_status=StripeSubscriptionStatus.TRIALING,
            stripe_subscription_id='sub_test_456'
        )

        subscription_data = {
            "id": "sub_test_456",
            "status": StripeSubscriptionStatus.ACTIVE,
            "metadata": self._create_mock_stripe_subscription(self.checkout_intent),
        }

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated", subscription_data
        )

        # This should not raise an exception - should be gracefully handled
        StripeEventHandler.dispatch(mock_event)

        # Verify license manager client was NOT called since renewal is now handled via invoice.paid
        mock_license_manager_client.assert_not_called()

    @mock.patch('enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient')
    def test_subscription_updated_trial_to_active_already_processed(self, mock_license_manager_client):
        """Test that subscription.updated no longer processes renewals (moved to invoice.paid)."""
        # Create provisioning workflow (simulates renewal record creation during provisioning)
        workflow = ProvisionNewCustomerWorkflowFactory()
        self.checkout_intent.workflow = workflow
        self.checkout_intent.save()

        stripe_subscription_id = 'sub_test_222'
        trial_event_data, _ = self._create_existing_event_data_records(stripe_subscription_id)

        expected_renewal_id = 999
        renewal_record = SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=expected_renewal_id,
            stripe_subscription_id='',
            stripe_event_data=trial_event_data,
            processed_at=timezone.now(),
        )

        # Simulate the trial -> active transition event
        subscription_data = get_stripe_object_for_event_type(
            'customer.subscription.updated',
            id=stripe_subscription_id,
            status=StripeSubscriptionStatus.ACTIVE,
            metadata=self._create_mock_stripe_subscription(self.checkout_intent),
        )

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated",
            subscription_data,
        )

        # Ensure the mock event has a timestamp after the trial summary
        mock_event.created = int((timezone.now() + timedelta(hours=2)).timestamp())

        # Dispatch the event
        StripeEventHandler.dispatch(mock_event)

        # Verify license manager client was NOT called since renewal is now handled via invoice.paid
        mock_license_manager_client.assert_not_called()

        # Verify renewal record remains processed
        renewal_record.refresh_from_db()
        self.assertIsNotNone(renewal_record.processed_at)

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient",
        autospec=True,
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers."
        "_process_trial_to_paid_renewal"
    )
    def test_invoice_paid_reactivates_subscription(
        self,
        mock_process_renewal,
        mock_license_manager_client,
    ):
        """
        Test that invoice.paid reactivates subscription plans and future plans.

        This test simulates a recovery scenario where:
        1. A subscription has already transitioned from trial to paid
        2. The subscription went past_due (plans were deactivated)
        3. Customer updates payment method
        4. Invoice is paid successfully
        5. System should reactivate the PAID plan (not the trial plan)
        """
        stripe_subscription_id = 'sub_test_recovery'
        stripe_invoice_id = 'in_test_recovery'
        trial_subscription_plan_uuid = uuid.uuid4()
        first_paid_subscription_plan_uuid = uuid.uuid4()

        # Create a workflow and link it to checkout intent
        workflow = ProvisionNewCustomerWorkflowFactory()
        self.checkout_intent.workflow = workflow
        self.checkout_intent.save()

        # Create trial subscription plan step with output containing subscription_plan_uuid
        _ = GetCreateTrialSubscriptionPlanStep.objects.create(
            workflow_record_uuid=workflow.uuid,
            input_data={
                'title': 'Test Trial Plan',
                'salesforce_opportunity_line_item': 'test-oli-123',
                'start_date': '2024-01-01T00:00:00Z',
                'expiration_date': '2025-01-01T00:00:00Z',
                'desired_num_licenses': 5,
                'product_id': 123,
            },
            output_data={
                'uuid': str(trial_subscription_plan_uuid),
                'title': 'Test Trial Plan',
                'salesforce_opportunity_line_item': 'test-oli-123',
                'created': '2024-01-01T00:00:00Z',
                'start_date': '2024-01-01T00:00:00Z',
                'expiration_date': '2025-01-01T00:00:00Z',
                'is_active': True,
                'is_current': True,
                'plan_type': 'Subscription',
                'enterprise_catalog_uuid': str(uuid.uuid4()),
                'product': 123,
                'desired_num_licenses': 5,
            }
        )

        # Create first paid subscription plan step
        _ = GetCreateFirstPaidSubscriptionPlanStep.objects.create(
            workflow_record_uuid=workflow.uuid,
            input_data={
                'title': 'First Paid Plan',
                'salesforce_opportunity_line_item': None,
                'start_date': '2025-01-01T00:00:00Z',
                'expiration_date': '2026-01-01T00:00:00Z',
                'desired_num_licenses': 5,
                'product_id': 456,
            },
            output_data={
                'uuid': str(first_paid_subscription_plan_uuid),
                'title': 'First Paid Plan',
                'salesforce_opportunity_line_item': None,
                'created': '2024-01-01T00:00:00Z',
                'start_date': '2025-01-01T00:00:00Z',
                'expiration_date': '2026-01-01T00:00:00Z',
                'is_active': False,  # Currently deactivated (past_due scenario)
                'is_current': True,
                'plan_type': 'Subscription',
                'enterprise_catalog_uuid': str(uuid.uuid4()),
                'product': 456,
                'desired_num_licenses': 5,
            }
        )

        # Create mock customer.subscription.created event data (from 31 days ago when trial started)
        subscription_created_event_data = {
            'id': 'evt_subscription_created',
            'type': 'customer.subscription.created',
            'created': int((timezone.now() - timedelta(days=31)).timestamp()),
            'data': {
                'object': {
                    'object': 'subscription',
                    'id': stripe_subscription_id,
                    'customer': self.checkout_intent.stripe_customer_id,
                    'currency': 'usd',
                    'status': 'trialing',
                    'metadata': {
                        'checkout_intent_id': str(self.checkout_intent.id),
                        'checkout_intent_uuid': str(self.checkout_intent.uuid),
                    },
                    'items': {
                        'data': [
                            {
                                'current_period_start': int((timezone.now() - timedelta(days=31)).timestamp()),
                                'current_period_end': int((timezone.now() + timedelta(days=335)).timestamp()),
                            }
                        ]
                    }
                }
            }
        }

        # Create StripeEventData for subscription.created (linked to the checkout intent)
        stripe_event_data_created = StripeEventData.objects.create(
            event_id='evt_subscription_created',
            event_type='customer.subscription.created',
            checkout_intent=self.checkout_intent,
            data=subscription_created_event_data
        )

        # Create a renewal record to simulate that trial->paid has already been processed
        SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=12345,
            prior_subscription_plan_uuid=trial_subscription_plan_uuid,
            renewed_subscription_plan_uuid=first_paid_subscription_plan_uuid,
            processed_at=timezone.now() - timedelta(days=30),  # Processed 30 days ago
            stripe_subscription_id=stripe_subscription_id,
            stripe_event_data=stripe_event_data_created,
            stripe_invoice_id=stripe_invoice_id,
        )

        # Populate the summary to get subscription_plan_uuid set
        summary_created = StripeEventSummary.objects.get(stripe_event_data=stripe_event_data_created)
        summary_created.populate_with_summary_data()
        summary_created.save()

        # Verify that trial subscription_plan_uuid was extracted from the workflow
        self.assertEqual(summary_created.subscription_plan_uuid, trial_subscription_plan_uuid)

        # Now create the invoice.paid event (recovery scenario - paying after past_due)
        invoice_data = {
            'object': 'invoice',
            'id': stripe_invoice_id,
            'customer': self.checkout_intent.stripe_customer_id,
            'subscription': stripe_subscription_id,
            'amount_paid': 5000,  # $50.00 - NON-ZERO means this is a paid invoice
            'currency': 'usd',
            'total': 5000,  # This is > 0, so it's NOT a trial invoice
            'lines': {
                'data': [
                    {
                        'quantity': 10,
                        'pricing': {
                            'unit_amount_decimal': '500.0'
                        },
                        'parent': {
                            'type': SUBSCRIPTION_ITEM_TYPE  # "subscription_item_details"
                        }
                    }
                ]
            },
            'parent': {
                'subscription_details': {
                    'subscription': stripe_subscription_id,
                    'status': StripeSubscriptionStatus.ACTIVE,  # Back to active after payment
                    'metadata': {
                        'checkout_intent_id': str(self.checkout_intent.id),
                        'checkout_intent_uuid': str(self.checkout_intent.uuid),
                    },
                }
            }
        }

        # Create the mock Stripe event
        mock_event = self._create_mock_stripe_event('invoice.paid', invoice_data)
        mock_event.id = 'evt_invoice_paid_recovery'
        mock_event.created = int(timezone.now().timestamp())

        # Mock the license manager API client
        mock_client_instance = mock_license_manager_client.return_value
        mock_client_instance.update_subscription_plan.return_value = {'success': True}

        # Dispatch the event - this should trigger reactivation
        StripeEventHandler.dispatch(mock_event)

        # Verify that the PAID subscription plan was reactivated (not the trial plan)
        mock_client_instance.update_subscription_plan.assert_called_once_with(
            str(first_paid_subscription_plan_uuid),  # The PAID plan UUID
            is_active=True
        )

        # Verify that _process_trial_to_paid_renewal was NOT called
        # (renewal already processed, we're in recovery path)
        mock_process_renewal.assert_not_called()

        # Verify the invoice.paid event was persisted and linked correctly
        invoice_event_data = StripeEventData.objects.get(event_id='evt_invoice_paid_recovery')
        self.assertEqual(invoice_event_data.checkout_intent, self.checkout_intent)
        self.assertEqual(invoice_event_data.event_type, 'invoice.paid')

        # Verify the summary was created and has the trial plan UUID
        invoice_summary = StripeEventSummary.objects.get(event_id='evt_invoice_paid_recovery')
        self.assertEqual(invoice_summary.subscription_plan_uuid, trial_subscription_plan_uuid)
        self.assertEqual(invoice_summary.stripe_subscription_id, stripe_subscription_id)
        self.assertEqual(invoice_summary.invoice_amount_paid, 5000)

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient",
        autospec=True,
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers."
        "send_trial_end_and_subscription_started_email_task"
    )
    def test_invoice_paid_first_trial_to_paid_sends_email(
        self,
        mock_send_email_task,
        mock_license_manager_client,
    ):
        """
        Test that invoice.paid processes first trial→paid transition and sends email.

        This test simulates the scenario where a subscription finishes trial, an invoice
        is paid, and the system should process the renewal, reactivate paid plan, and send
        trial-end email.
        """
        stripe_subscription_id = 'sub_test_first_paid'
        stripe_invoice_id = 'in_test_first_paid'
        trial_subscription_plan_uuid = uuid.uuid4()
        first_paid_subscription_plan_uuid = uuid.uuid4()

        # Create a workflow and link it to checkout intent
        workflow = ProvisionNewCustomerWorkflowFactory()
        self.checkout_intent.workflow = workflow
        self.checkout_intent.save()

        # Create trial subscription plan step with output containing subscription_plan_uuid
        _ = GetCreateTrialSubscriptionPlanStep.objects.create(
            workflow_record_uuid=workflow.uuid,
            input_data={
                'title': 'Test Trial Plan',
                'salesforce_opportunity_line_item': 'test-oli-123',
                'start_date': '2024-01-01T00:00:00Z',
                'expiration_date': '2025-01-01T00:00:00Z',
                'desired_num_licenses': 5,
                'product_id': 123,
            },
            output_data={
                'uuid': str(trial_subscription_plan_uuid),
                'title': 'Test Trial Plan',
                'salesforce_opportunity_line_item': 'test-oli-123',
                'created': '2024-01-01T00:00:00Z',
                'start_date': '2024-01-01T00:00:00Z',
                'expiration_date': '2025-01-01T00:00:00Z',
                'is_active': True,
                'is_current': True,
                'plan_type': 'Subscription',
                'enterprise_catalog_uuid': str(uuid.uuid4()),
                'product': 123,
                'desired_num_licenses': 5,
            }
        )

        # Create first paid subscription plan step
        _ = GetCreateFirstPaidSubscriptionPlanStep.objects.create(
            workflow_record_uuid=workflow.uuid,
            input_data={
                'title': 'First Paid Plan',
                'salesforce_opportunity_line_item': None,
                'start_date': '2025-01-01T00:00:00Z',
                'expiration_date': '2026-01-01T00:00:00Z',
                'desired_num_licenses': 5,
                'product_id': 456,
            },
            output_data={
                'uuid': str(first_paid_subscription_plan_uuid),
                'title': 'First Paid Plan',
                'salesforce_opportunity_line_item': None,
                'created': '2024-01-01T00:00:00Z',
                'start_date': '2025-01-01T00:00:00Z',
                'expiration_date': '2026-01-01T00:00:00Z',
                'is_active': False,  # Not yet active (trial still running)
                'is_current': True,
                'plan_type': 'Subscription',
                'enterprise_catalog_uuid': str(uuid.uuid4()),
                'product': 456,
                'desired_num_licenses': 5,
            }
        )

        # Create mock customer.subscription.created event data
        subscription_created_event_data = {
            'id': 'evt_subscription_created_first_paid',
            'type': 'customer.subscription.created',
            'created': int((timezone.now() - timedelta(days=14)).timestamp()),
            'data': {
                'object': {
                    'object': 'subscription',
                    'id': stripe_subscription_id,
                    'customer': self.checkout_intent.stripe_customer_id,
                    'currency': 'usd',
                    'status': 'trialing',
                    'metadata': {
                        'checkout_intent_id': str(self.checkout_intent.id),
                        'checkout_intent_uuid': str(self.checkout_intent.uuid),
                    },
                    'items': {
                        'data': [
                            {
                                'current_period_start': int((timezone.now() - timedelta(days=30)).timestamp()),
                                'current_period_end': int((timezone.now() + timedelta(days=335)).timestamp()),
                            }
                        ]
                    }
                }
            }
        }

        # Create StripeEventData for subscription.created (linked to the checkout intent)
        stripe_event_data_created = StripeEventData.objects.create(
            event_id='evt_subscription_created_first_paid',
            event_type='customer.subscription.created',
            checkout_intent=self.checkout_intent,
            data=subscription_created_event_data
        )

        # Create an UNPROCESSED renewal record
        renewal = SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=12345,
            prior_subscription_plan_uuid=trial_subscription_plan_uuid,
            renewed_subscription_plan_uuid=first_paid_subscription_plan_uuid,
            processed_at=None,  # NOT YET PROCESSED - this is the key difference
            stripe_subscription_id=stripe_subscription_id,
            stripe_event_data=stripe_event_data_created,
            stripe_invoice_id=stripe_invoice_id,
        )

        # Populate the summary to set subscription_plan_uuid
        summary_created = StripeEventSummary.objects.get(stripe_event_data=stripe_event_data_created)
        summary_created.populate_with_summary_data()
        summary_created.save()

        # Verify that trial subscription_plan_uuid was extracted from the workflow
        self.assertEqual(summary_created.subscription_plan_uuid, trial_subscription_plan_uuid)

        # Now create the invoice.paid event (first paid invoice after trial)
        invoice_data = {
            'object': 'invoice',
            'id': stripe_invoice_id,
            'customer': self.checkout_intent.stripe_customer_id,
            'subscription': stripe_subscription_id,
            'amount_paid': 5000,  # $50.00 - NON-ZERO means this is a paid invoice
            'currency': 'usd',
            'total': 5000,  # This is > 0, so it's NOT a trial invoice
            'lines': {
                'data': [
                    {
                        'quantity': 10,
                        'pricing': {
                            'unit_amount_decimal': '500.0'
                        },
                        'parent': {
                            'type': SUBSCRIPTION_ITEM_TYPE  # "subscription_item_details"
                        }
                    }
                ]
            },
            'parent': {
                'subscription_details': {
                    'subscription': stripe_subscription_id,
                    'status': StripeSubscriptionStatus.ACTIVE,  # Now active after first payment
                    'metadata': {
                        'checkout_intent_id': str(self.checkout_intent.id),
                        'checkout_intent_uuid': str(self.checkout_intent.uuid),
                    },
                }
            }
        }

        # Create the mock Stripe event
        mock_event = self._create_mock_stripe_event('invoice.paid', invoice_data)
        mock_event.id = 'evt_invoice_paid_first_paid'
        mock_event.created = int(timezone.now().timestamp())

        # Mock the license manager API client
        mock_client_instance = mock_license_manager_client.return_value

        # Mock the process_subscription_plan_renewal call that happens inside _process_trial_to_paid_renewal
        mock_client_instance.process_subscription_plan_renewal.return_value = {
            'uuid': str(first_paid_subscription_plan_uuid),
            'prior_subscription_plan': str(trial_subscription_plan_uuid),
            'title': 'First Paid Plan',
            'start_date': '2025-01-01T00:00:00Z',
            'expiration_date': '2026-01-01T00:00:00Z',
        }

        # Dispatch the event - this should trigger first trial→paid processing
        StripeEventHandler.dispatch(mock_event)

        # Verify that the license manager was called to process the renewal
        mock_client_instance.process_subscription_plan_renewal.assert_called_once_with(
            renewal.subscription_plan_renewal_id
        )

        # Verify the renewal was marked as processed
        renewal.refresh_from_db()
        self.assertIsNotNone(renewal.processed_at)
        self.assertEqual(renewal.stripe_subscription_id, stripe_subscription_id)

        # Verify that the paid subscription plan was reactivated after processing
        mock_client_instance.update_subscription_plan.assert_called_once_with(
            str(first_paid_subscription_plan_uuid),
            is_active=True
        )

        # Verify trial-end email task WAS queued (first trial→paid transition)
        mock_send_email_task.delay.assert_called_once()
        call_kwargs = mock_send_email_task.delay.call_args.kwargs
        self.assertEqual(call_kwargs.get('subscription_id'), stripe_subscription_id)
        self.assertEqual(call_kwargs.get('checkout_intent_id'), self.checkout_intent.id)

        # Verify the invoice.paid event was persisted and linked correctly
        invoice_event_data = StripeEventData.objects.get(event_id='evt_invoice_paid_first_paid')
        self.assertEqual(invoice_event_data.checkout_intent, self.checkout_intent)
        self.assertEqual(invoice_event_data.event_type, 'invoice.paid')

        # Verify the summary was created and has the trial plan UUID
        invoice_summary = StripeEventSummary.objects.get(event_id='evt_invoice_paid_first_paid')
        self.assertEqual(invoice_summary.subscription_plan_uuid, trial_subscription_plan_uuid)
        self.assertEqual(invoice_summary.stripe_subscription_id, stripe_subscription_id)
        self.assertEqual(invoice_summary.invoice_amount_paid, 5000)

    @mock.patch('enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient')
    def test_full_subscription_renewal_flow(self, mock_license_manager_client):
        """Test that subscription.updated event is handled without calling License Manager (moved to invoice.paid)."""
        # Create provisioning workflow (simulates renewal record creation during provisioning)
        workflow = ProvisionNewCustomerWorkflowFactory()
        self.checkout_intent.workflow = workflow
        self.checkout_intent.save()

        stripe_subscription_id = 'sub_test_789'

        # Create existing StripeEventData and summary in a "trialing" state
        trial_event_data, _ = self._create_existing_event_data_records(stripe_subscription_id)

        expected_renewal_id = 555
        SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=expected_renewal_id,
            stripe_subscription_id=stripe_subscription_id,
            stripe_event_data=trial_event_data,
        )

        # Simulate the trial -> active transition event
        subscription_data = get_stripe_object_for_event_type(
            'customer.subscription.updated',
            id=stripe_subscription_id,
            status=StripeSubscriptionStatus.ACTIVE,
            metadata=self._create_mock_stripe_subscription(self.checkout_intent),
        )

        mock_event = self._create_mock_stripe_event(
            "customer.subscription.updated",
            subscription_data,
        )

        # Ensure the mock event has a timestamp after the trial summary
        mock_event.created = int((timezone.now() + timedelta(hours=2)).timestamp())

        # Process the trial -> active event
        StripeEventHandler.dispatch(mock_event)

        # Since trial->active no longer triggers renewal processing in subscription.updated,
        # verify license manager was NOT called
        mock_license_manager_client.assert_not_called()

        # Verify event was processed successfully
        event_data = StripeEventData.objects.get(event_id=mock_event.id)
        self.assertIsNotNone(event_data.handled_at)

        # Verify StripeEventSummary was created for the new event
        new_summary = event_data.summary
        self.assertEqual(new_summary.subscription_status, StripeSubscriptionStatus.ACTIVE)

    @mock.patch('enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient')
    @mock.patch(
        'enterprise_access.apps.customer_billing.stripe_event_handlers.'
        'send_trial_end_and_subscription_started_email_task'
    )
    def test_full_subscription_renewal_flow_via_invoice_paid(
        self,
        mock_send_email,
        mock_license_manager_client
    ):
        """Test the complete subscription renewal flow via invoice.paid event."""
        # Create provisioning workflow
        workflow = ProvisionNewCustomerWorkflowFactory()
        self.checkout_intent.workflow = workflow
        self.checkout_intent.save()

        stripe_subscription_id = 'sub_test_renewal_789'
        stripe_invoice_id = 'in_test_renewal_789'
        trial_plan_uuid = uuid.uuid4()
        renewed_plan_uuid = uuid.uuid4()

        _ = GetCreateTrialSubscriptionPlanStep.objects.create(
            workflow_record_uuid=workflow.uuid,
            input_data={
                'title': 'Test Trial Plan',
                'salesforce_opportunity_line_item': 'test-oli-123',
                'start_date': '2024-01-01T00:00:00Z',
                'expiration_date': '2025-01-01T00:00:00Z',
                'desired_num_licenses': 5,
                'product_id': 123,
            },
            output_data={
                'uuid': str(trial_plan_uuid),
                'title': 'Test Trial Plan',
                'salesforce_opportunity_line_item': 'test-oli-123',
                'created': '2024-01-01T00:00:00Z',
                'start_date': '2024-01-01T00:00:00Z',
                'expiration_date': '2025-01-01T00:00:00Z',
                'is_active': True,
                'is_current': True,
                'plan_type': 'Subscription',
                'enterprise_catalog_uuid': str(uuid.uuid4()),
                'product': 123,
                'desired_num_licenses': 5,
            }
        )

        _ = GetCreateFirstPaidSubscriptionPlanStep.objects.create(
            workflow_record_uuid=workflow.uuid,
            input_data={
                'title': 'First Paid Plan',
                'salesforce_opportunity_line_item': None,
                'start_date': '2025-01-01T00:00:00Z',
                'expiration_date': '2026-01-01T00:00:00Z',
                'desired_num_licenses': 5,
                'product_id': 456,
            },
            output_data={
                'uuid': str(renewed_plan_uuid),
                'title': 'First Paid Plan',
                'salesforce_opportunity_line_item': None,
                'created': '2024-01-01T00:00:00Z',
                'start_date': '2025-01-01T00:00:00Z',
                'expiration_date': '2026-01-01T00:00:00Z',
                'is_active': False,
                'is_current': True,
                'plan_type': 'Subscription',
                'enterprise_catalog_uuid': str(uuid.uuid4()),
                'product': 456,
                'desired_num_licenses': 5,
            }
        )

        # Create initial trial event (subscription.created)
        trial_event_data, trial_summary = self._create_existing_event_data_records(
            stripe_subscription_id,
            subscription_status=StripeSubscriptionStatus.TRIALING
        )

        # Populate trial summary with subscription_plan_uuid from workflow
        trial_summary.populate_with_summary_data()
        trial_summary.save()

        # Create renewal record with prior and renewed plan UUIDs
        expected_renewal_id = 555
        renewal_record = SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=expected_renewal_id,
            stripe_subscription_id=stripe_subscription_id,
            stripe_event_data=trial_event_data,
            prior_subscription_plan_uuid=trial_plan_uuid,
            renewed_subscription_plan_uuid=renewed_plan_uuid,
            processed_at=None,  # Not yet processed
            stripe_invoice_id=stripe_invoice_id,
        )

        # Create invoice.paid event (first paid invoice after trial)
        invoice_data = {
            'object': 'invoice',
            'id': stripe_invoice_id,
            'customer': self.checkout_intent.stripe_customer_id,
            'subscription': stripe_subscription_id,
            'amount_paid': 5000,
            'currency': 'usd',
            'total': 5000,
            'lines': {
                'data': [{
                    'quantity': 10,
                    'pricing': {'unit_amount_decimal': '500.0'},
                    'parent': {'type': SUBSCRIPTION_ITEM_TYPE}
                }]
            },
            'parent': {
                'subscription_details': {
                    'subscription': stripe_subscription_id,
                    'status': StripeSubscriptionStatus.ACTIVE,
                    'metadata': {
                        'checkout_intent_id': str(self.checkout_intent.id),
                        'checkout_intent_uuid': str(self.checkout_intent.uuid),
                    },
                }
            }
        }

        mock_event = self._create_mock_stripe_event('invoice.paid', invoice_data)
        mock_event.id = 'evt_renewal_invoice_paid_123'
        mock_event.created = int((timezone.now() + timedelta(hours=2)).timestamp())

        # Mock license manager responses
        mock_client_instance = mock_license_manager_client.return_value
        mock_client_instance.process_subscription_plan_renewal.return_value = {
            'uuid': str(renewed_plan_uuid),
            'prior_subscription_plan': str(trial_plan_uuid),
            'title': 'First Paid Plan',
            'start_date': '2025-01-01T00:00:00Z',
            'expiration_date': '2026-01-01T00:00:00Z',
        }
        mock_client_instance.update_subscription_plan.return_value = {'success': True}

        StripeEventHandler.dispatch(mock_event)

        # Verify the renewal was processed and marked as so
        mock_client_instance.process_subscription_plan_renewal.assert_called_once_with(expected_renewal_id)
        renewal_record.refresh_from_db()
        self.assertIsNotNone(renewal_record.processed_at)
        self.assertEqual(renewal_record.stripe_subscription_id, stripe_subscription_id)

        # Verify the paid subscription plan was reactivated
        mock_client_instance.update_subscription_plan.assert_called_once_with(
            str(renewed_plan_uuid),
            is_active=True
        )

        # Verify trial-end email was sent
        mock_send_email.delay.assert_called_once()
        call_kwargs = mock_send_email.delay.call_args.kwargs
        self.assertEqual(call_kwargs.get('subscription_id'), stripe_subscription_id)
        self.assertEqual(call_kwargs.get('checkout_intent_id'), self.checkout_intent.id)

        # Verify event was linked properly
        event_data = StripeEventData.objects.get(event_id=mock_event.id)
        self.assertEqual(event_data.checkout_intent, self.checkout_intent)
        self.assertIsNotNone(event_data.handled_at)

        # Verify StripeEventSummary has correct data
        invoice_summary = StripeEventSummary.objects.get(event_id=mock_event.id)
        self.assertEqual(invoice_summary.stripe_subscription_id, stripe_subscription_id)
        self.assertEqual(invoice_summary.subscription_plan_uuid, trial_plan_uuid)  # Should have trial plan UUID

    @mock.patch('enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient')
    def test_invoice_paid_license_manager_api_error(self, mock_license_manager_client):
        """Test error handling when license manager API fails during invoice.paid renewal processing."""
        workflow = ProvisionNewCustomerWorkflowFactory()
        self.checkout_intent.workflow = workflow
        self.checkout_intent.save()

        stripe_subscription_id = 'sub_test_error_789'
        stripe_invoice_id = 'in_test_error_789'
        trial_event_data, _ = self._create_existing_event_data_records(stripe_subscription_id)

        expected_renewal_id = 999
        renewal_record = SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=expected_renewal_id,
            stripe_subscription_id=stripe_subscription_id,
            stripe_event_data=trial_event_data,
            stripe_invoice_id=stripe_invoice_id,
        )

        # Create invoice.paid event
        invoice_paid_event_id = 'evt_error_invoice_paid'
        subscription_plan_uuid = uuid.uuid4()

        StripeEventData.objects.create(
            event_id=invoice_paid_event_id,
            event_type='invoice.paid',
            checkout_intent=self.checkout_intent,
            data={
                'id': invoice_paid_event_id,
                'type': 'invoice.paid',
                'created': int((timezone.now() + timedelta(hours=2)).timestamp()),
                'data': {
                    'object': {
                        'object': 'invoice',
                        'id': stripe_invoice_id,
                        'customer': self.checkout_intent.stripe_customer_id,
                        'subscription': stripe_subscription_id,
                        'amount_paid': 5000,
                        'currency': 'usd',
                        'total': 5000,
                        'lines': {
                            'data': [{
                                'quantity': 10,
                                'pricing': {'unit_amount_decimal': '500.0'},
                                'parent': {'type': SUBSCRIPTION_ITEM_TYPE}
                            }]
                        },
                        'parent': {
                            'subscription_details': {
                                'subscription': stripe_subscription_id,
                                'status': StripeSubscriptionStatus.ACTIVE,
                                'metadata': {
                                    'checkout_intent_id': str(self.checkout_intent.id),
                                    'checkout_intent_uuid': str(self.checkout_intent.uuid),
                                },
                            }
                        }
                    }
                }
            }
        )

        invoice_summary = StripeEventSummary.objects.get(event_id=invoice_paid_event_id)
        invoice_summary.subscription_plan_uuid = subscription_plan_uuid
        invoice_summary.save()

        # Create mock event
        invoice_data = {
            'object': 'invoice',
            'id': stripe_invoice_id,
            'customer': self.checkout_intent.stripe_customer_id,
            'subscription': stripe_subscription_id,
            'amount_paid': 5000,
            'currency': 'usd',
            'total': 5000,
            'lines': {
                'data': [{
                    'quantity': 10,
                    'pricing': {'unit_amount_decimal': '500.0'},
                    'parent': {'type': SUBSCRIPTION_ITEM_TYPE}
                }]
            },
            'parent': {
                'subscription_details': {
                    'subscription': stripe_subscription_id,
                    'status': StripeSubscriptionStatus.ACTIVE,
                    'metadata': {
                        'checkout_intent_id': str(self.checkout_intent.id),
                        'checkout_intent_uuid': str(self.checkout_intent.uuid),
                    },
                }
            }
        }

        mock_event = self._create_mock_stripe_event('invoice.paid', invoice_data)
        mock_event.id = invoice_paid_event_id
        mock_event.created = int((timezone.now() + timedelta(hours=2)).timestamp())

        # Mock license manager API failure
        mock_client_instance = mock_license_manager_client.return_value
        mock_client_instance.process_subscription_plan_renewal.side_effect = Exception("API Error")

        # Dispatch should raise the exception
        with self.assertRaises(Exception) as context:
            StripeEventHandler.dispatch(mock_event)

        self.assertIn("API Error", str(context.exception))

        # Verify renewal was NOT marked as processed
        renewal_record.refresh_from_db()
        self.assertIsNone(renewal_record.processed_at)

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_payment_receipt_email"
    )
    def test_invoice_paid_raises_when_no_renewal_linked(self, mock_send_payment_receipt_email):
        """
        Test that invoice.paid raises DoesNotExist when no renewal has been linked
        via stripe_invoice_id (e.g. out-of-order delivery where invoice.created
        hasn't been processed yet), forcing Stripe to retry the webhook.
        """
        stripe_subscription_id = 'sub_test_no_renewal'
        mock_subscription = self._create_mock_stripe_subscription(self.checkout_intent)

        invoice_data = {
            'id': 'in_test_no_renewal',
            'customer': 'cus_test_customer_456',
            'object': 'invoice',
            'parent': {
                'subscription_details': {
                    'metadata': mock_subscription,
                    'subscription': stripe_subscription_id,
                },
            },
            'lines': {
                'data': [{
                    'parent': {'type': SUBSCRIPTION_ITEM_TYPE},
                    'pricing': {'unit_amount': 42, 'unit_amount_decimal': 42.0},
                    'quantity': 10,
                }],
            },
            'total': 5000,  # Non-zero to trigger _handle_invoice_paid_status_updated
        }

        mock_event = self._create_mock_stripe_event('invoice.paid', invoice_data)

        with self.assertLogs('enterprise_access.apps.customer_billing.stripe_event_handlers', level='ERROR') as cm:
            with self.assertRaises(SelfServiceSubscriptionRenewal.DoesNotExist):
                StripeEventHandler.dispatch(mock_event)

        self.assertTrue(
            any('No SelfServiceSubscriptionRenewal found' in msg for msg in cm.output),
        )

        # Receipt email is still sent before the renewal lookup
        mock_send_payment_receipt_email.delay.assert_called_once()

    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient",
        autospec=True,
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_payment_receipt_email"
    )
    def test_invoice_paid_processed_renewal_missing_renewed_plan_uuid(
        self,
        _mock_send_payment_receipt_email,
        mock_license_manager_client,
    ):
        """
        Test that invoice.paid logs an error when the processed renewal has no
        renewed_subscription_plan_uuid (instead of crashing or calling the API
        with None).
        """
        stripe_subscription_id = 'sub_test_no_plan_uuid'
        stripe_invoice_id = 'in_test_no_plan_uuid'

        stripe_event_data = StripeEventData.objects.create(
            event_id='evt_test_setup_no_plan',
            event_type='customer.subscription.created',
            checkout_intent=self.checkout_intent,
        )
        # Create a processed renewal WITHOUT renewed_subscription_plan_uuid
        SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=1234,
            stripe_event_data=stripe_event_data,
            stripe_subscription_id=stripe_subscription_id,
            stripe_invoice_id=stripe_invoice_id,
            renewed_subscription_plan_uuid=None,
            processed_at=timezone.now(),
        )

        mock_subscription = self._create_mock_stripe_subscription(self.checkout_intent)
        invoice_data = {
            'id': stripe_invoice_id,
            'customer': 'cus_test_customer_456',
            'object': 'invoice',
            'parent': {
                'subscription_details': {
                    'metadata': mock_subscription,
                    'subscription': stripe_subscription_id,
                },
            },
            'lines': {
                'data': [{
                    'parent': {'type': SUBSCRIPTION_ITEM_TYPE},
                    'pricing': {'unit_amount': 42, 'unit_amount_decimal': 42.0},
                    'quantity': 10,
                }],
            },
            'total': 5000,
        }

        mock_event = self._create_mock_stripe_event('invoice.paid', invoice_data)

        # Should not raise — logs error instead
        StripeEventHandler.dispatch(mock_event)

        # License Manager should NOT be called (no plan UUID to reactivate)
        mock_client_instance = mock_license_manager_client.return_value
        mock_client_instance.update_subscription_plan.assert_not_called()

    @ddt.data(
        # Annual renewal: a cycle invoice after an earlier paid invoice of the same subscription
        {'billing_reason': 'subscription_cycle', 'earlier_paid_subscription': 'same', 'expect_notice': True},
        # First paid invoice at trial end has the same billing reason but no earlier paid invoice
        {'billing_reason': 'subscription_cycle', 'earlier_paid_subscription': None, 'expect_notice': False},
        # Earlier paid invoice belongs to another subscription
        {'billing_reason': 'subscription_cycle', 'earlier_paid_subscription': 'other', 'expect_notice': False},
        # Not a billing cycle invoice
        {'billing_reason': 'subscription_update', 'earlier_paid_subscription': 'same', 'expect_notice': False},
    )
    @ddt.unpack
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_paid_subscription_renewal_notice_email_task"
    )
    @mock.patch(
        "enterprise_access.apps.customer_billing.stripe_event_handlers.send_payment_receipt_email"
    )
    def test_invoice_paid_annual_renewal_sends_renewal_notice(
        self, mock_send_payment_receipt_email, mock_send_renewal_notice,
        billing_reason, earlier_paid_subscription, expect_notice,
    ):
        """
        A paid billing cycle invoice of an already paid subscription sends the renewal notice (and the
        receipt) instead of failing on the missing renewal record. Anything else keeps the existing
        behavior of raising for a Stripe retry.
        """
        stripe_subscription_id = 'sub_test_annual_renewal'
        if earlier_paid_subscription:
            _, earlier_summary = self._create_existing_event_data_records(
                'sub_test_annual_renewal' if earlier_paid_subscription == 'same' else 'sub_test_other',
                event_type='invoice.paid',
                stripe_object_type='invoice',
            )
            earlier_summary.stripe_invoice_id = 'in_test_first_paid'
            earlier_summary.invoice_amount_paid = 5000
            earlier_summary.save()

        invoice_data = {
            'id': 'in_test_annual_renewal',
            'customer': 'cus_test_customer_456',
            'object': 'invoice',
            'billing_reason': billing_reason,
            'parent': {
                'subscription_details': {
                    'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
                    'subscription': stripe_subscription_id,
                },
            },
            'lines': {
                'data': [{
                    'parent': {'type': SUBSCRIPTION_ITEM_TYPE},
                    'pricing': {'unit_amount': 42, 'unit_amount_decimal': 42.0},
                    'quantity': 10,
                }],
            },
            'total': 5000,
        }
        mock_event = self._create_mock_stripe_event('invoice.paid', invoice_data)

        if expect_notice:
            StripeEventHandler.dispatch(mock_event)
            mock_send_renewal_notice.delay.assert_called_once()
            call_kwargs = mock_send_renewal_notice.delay.call_args.kwargs
            self.assertEqual(call_kwargs['checkout_intent_id'], self.checkout_intent.id)
            self.assertEqual(call_kwargs['invoice_data']['id'], 'in_test_annual_renewal')
        else:
            with self.assertRaises(SelfServiceSubscriptionRenewal.DoesNotExist):
                StripeEventHandler.dispatch(mock_event)
            mock_send_renewal_notice.delay.assert_not_called()

        mock_send_payment_receipt_email.delay.assert_called_once()

    @mock.patch('stripe.Subscription.modify')
    def test_subscription_created_handler_success(self, mock_stripe_modify):
        """Test successful customer.subscription.created event handling."""
        subscription_id = 'sub_test_created_123'
        # An ended subscription on the same checkout intent stays canceled.
        other_renewal = SelfServiceSubscriptionRenewalFactory(
            checkout_intent=self.checkout_intent, stripe_subscription_id='sub_test_other', is_canceled=True,
        )
        subscription_data = {
            'id': subscription_id,
            'status': StripeSubscriptionStatus.TRIALING,
            'object': 'subscription',
            'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
        }

        mock_event = self._create_mock_stripe_event(
            'customer.subscription.created', subscription_data
        )

        StripeEventHandler.dispatch(mock_event)

        # Verify stripe.Subscription.modify was called to enable pending updates
        mock_stripe_modify.assert_called_once_with(
            subscription_id,
            payment_behavior='pending_if_incomplete',
            proration_behavior='always_invoice',
        )

        # Verify event data was created and linked to checkout intent
        event_data = StripeEventData.objects.get(event_id=mock_event.id)
        self.assertEqual(event_data.checkout_intent, self.checkout_intent)
        self.assertEqual(event_data.event_type, 'customer.subscription.created')
        self.assertIsNotNone(event_data.handled_at)

        # Verify summary was created and updated
        summary = event_data.summary
        self.assertEqual(summary.checkout_intent, self.checkout_intent)
        self.assertEqual(summary.subscription_status, StripeSubscriptionStatus.TRIALING)
        other_renewal.refresh_from_db()
        self.assertTrue(other_renewal.is_canceled)

    @ddt.data(
        # A created event retried or replayed after a later update scheduled a cancellation: keep it.
        {'update_minutes_ago': 5, 'expect_cancel_kept': True},
        # An update from before the created event doesn't block the reset.
        {'update_minutes_ago': 15, 'expect_cancel_kept': False},
    )
    @ddt.unpack
    @mock.patch('stripe.Subscription.modify')
    def test_subscription_created_late_event_keeps_newer_cancellation_state(
        self, mock_stripe_modify, update_minutes_ago, expect_cancel_kept,
    ):
        """
        A customer.subscription.created handled after a later update of the same subscription (a retry or a
        Dashboard replay) doesn't clear the cancellation that update scheduled.
        """
        subscription_id = 'sub_test_created_late'
        cancel_at = timezone.now() + timedelta(days=30)
        renewal = SelfServiceSubscriptionRenewalFactory(
            checkout_intent=self.checkout_intent,
            stripe_subscription_id=subscription_id,
            is_canceled=False,
            subscription_cancel_at=cancel_at,
        )
        _, update_summary = self._create_existing_event_data_records(
            subscription_id, event_type='customer.subscription.updated',
            subscription_status=StripeSubscriptionStatus.ACTIVE,
        )
        update_summary.stripe_event_created_at = timezone.now() - timedelta(minutes=update_minutes_ago)
        update_summary.save()

        StripeEventHandler.dispatch(self._create_mock_stripe_event(
            'customer.subscription.created',
            {
                'id': subscription_id,
                'status': StripeSubscriptionStatus.TRIALING,
                'object': 'subscription',
                'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
            },
            created=int((timezone.now() - timedelta(minutes=10)).timestamp()),
        ))

        renewal.refresh_from_db()
        self.assertFalse(renewal.is_canceled)
        self.assertEqual(renewal.subscription_cancel_at, cancel_at if expect_cancel_kept else None)
        # The rest of the handler still runs.
        mock_stripe_modify.assert_called_once()

    @mock.patch('stripe.Subscription.modify')
    def test_subscription_created_handler_checkout_intent_not_found(self, mock_stripe_modify):
        """Test customer.subscription.created when CheckoutIntent is not found."""
        subscription_data = {
            'id': 'sub_test_not_found_123',
            'status': StripeSubscriptionStatus.TRIALING,
            'object': 'subscription',
            'metadata': self._create_mock_stripe_subscription(99999),  # Non-existent ID
        }

        mock_event = self._create_mock_stripe_event(
            'customer.subscription.created', subscription_data
        )

        # Should raise CheckoutIntentLookupError
        with self.assertRaises(CheckoutIntentLookupError):
            StripeEventHandler.dispatch(mock_event)

        # Verify stripe.Subscription.modify was NOT called
        mock_stripe_modify.assert_not_called()

    @mock.patch('stripe.Subscription.modify', side_effect=stripe.StripeError("API error"))
    def test_subscription_created_handler_stripe_error(self, mock_stripe_modify):
        """Test customer.subscription.created when Stripe API fails."""
        subscription_id = 'sub_test_stripe_error_123'
        subscription_data = {
            'id': subscription_id,
            'status': StripeSubscriptionStatus.TRIALING,
            'object': 'subscription',
            'metadata': self._create_mock_stripe_subscription(self.checkout_intent),
        }

        mock_event = self._create_mock_stripe_event(
            'customer.subscription.created', subscription_data
        )

        # Should complete successfully despite Stripe error (error is logged but not re-raised)
        StripeEventHandler.dispatch(mock_event)

        # Verify stripe.Subscription.modify was called
        mock_stripe_modify.assert_called_once_with(
            subscription_id,
            payment_behavior='pending_if_incomplete',
            proration_behavior='always_invoice',
        )

        # Verify event data was still created and linked to checkout intent
        event_data = StripeEventData.objects.get(event_id=mock_event.id)
        self.assertEqual(event_data.checkout_intent, self.checkout_intent)
        self.assertIsNotNone(event_data.handled_at)


@ddt.ddt
class TestInvoiceCreatedHandler(TestCase):
    """
    Tests for the invoice.created event handler that links Stripe invoices
    to SelfServiceSubscriptionRenewal records.
    """

    def setUp(self):
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=cast(Type[AbstractUser], self.user),
            slug='test-enterprise',
            name='Test Enterprise',
            quantity=10,
            country='US',
            terms_metadata={'version': '1.0', 'test_mode': True}
        )
        self.stripe_customer_id = 'cus_test_invoice_created'
        self.checkout_intent.stripe_customer_id = self.stripe_customer_id
        self.checkout_intent.save()

        self.subscription_id = 'sub_test_inv_created_123'
        self.invoice_id = 'in_test_inv_created_456'
        # Use a stable effective date for matching
        self.effective_date = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=30)
        self.period_start_ts = int(self.effective_date.timestamp())

    def tearDown(self):
        SelfServiceSubscriptionRenewal.objects.all().delete()
        CheckoutIntent.objects.all().delete()
        StripeEventData.objects.all().delete()
        StripeEventSummary.objects.all().delete()

    def _create_invoice_created_event(self, subscription_id=None, period_start=None, invoice_id=None,
                                      billing_reason=None, leading_adjustment=False):
        """
        Create a stripe.Event for invoice.created. ``leading_adjustment`` lists a one-off invoice item with a
        different period before the subscription line, as Stripe does for pending invoice items.
        """
        subscription_id = subscription_id or self.subscription_id
        period_start = period_start or self.period_start_ts
        invoice_id = invoice_id or self.invoice_id

        mock_subscription = {
            'id': subscription_id,
            'checkout_intent_id': str(self.checkout_intent.id),
            'checkout_intent_uuid': str(self.checkout_intent.uuid),
            'enterprise_customer_name': 'Test Enterprise',
            'enterprise_customer_slug': 'test-enterprise',
            'lms_user_id': str(self.user.lms_user_id),
        }
        invoice_data = {
            'id': invoice_id,
            'customer': self.stripe_customer_id,
            'object': 'invoice',
            'billing_reason': billing_reason,
            'parent': {
                'subscription_details': {
                    'metadata': mock_subscription,
                    'subscription': subscription_id,
                },
            },
            'lines': {
                'data': [
                    {
                        'parent': {'type': SUBSCRIPTION_ITEM_TYPE},
                        'period': {
                            'start': period_start,
                            'end': period_start + (365 * 86400),
                        },
                    },
                ]
            },
        }
        if leading_adjustment:
            invoice_data['lines']['data'].insert(0, {
                'parent': {'type': 'invoice_item_details'},
                'period': {'start': period_start - 30 * 86400, 'end': period_start - 30 * 86400},
            })
        event = stripe.Event()
        event.id = f'evt_test_invoice_created_{_rand_numeric_string()}'
        event.created = int(timezone.now().timestamp())
        event.type = 'invoice.created'
        event.data = stripe.StripeObject()
        event.data.object = AttrDict.wrap(invoice_data)
        return event

    def _create_renewal_with_effective_date(self, effective_date=None, stripe_invoice_id=None):
        """Helper to create a SelfServiceSubscriptionRenewal with effective_date."""
        event_data = StripeEventDataFactory.create(
            checkout_intent=self.checkout_intent,
            event_type='customer.subscription.created',
        )
        return SelfServiceSubscriptionRenewal.objects.create(
            checkout_intent=self.checkout_intent,
            subscription_plan_renewal_id=1234,
            stripe_event_data=event_data,
            stripe_subscription_id=self.subscription_id,
            effective_date=effective_date or self.effective_date,
            stripe_invoice_id=stripe_invoice_id,
        )

    @ddt.data(False, True)
    def test_invoice_created_links_invoice_to_renewal(self, leading_adjustment):
        """
        Test that invoice.created handler links invoice ID to matching renewal, using the subscription line's
        period even when an adjustment is listed first.
        """
        renewal = self._create_renewal_with_effective_date()
        event = self._create_invoice_created_event(leading_adjustment=leading_adjustment)

        StripeEventHandler.dispatch(event)

        renewal.refresh_from_db()
        self.assertEqual(renewal.stripe_invoice_id, self.invoice_id)

    @mock.patch('enterprise_access.apps.customer_billing.stripe_event_handlers.LicenseManagerApiClient')
    def test_invoice_created_links_trial_to_paid_invoice_with_renewal_switch_on(self, mock_lm_client):
        """
        Stripe also bills the first paid invoice, when the trial ends, as a subscription_cycle. With no earlier
        paid invoice it is not an annual renewal, so the ssp_paid_renewal switch must not stop it being linked.
        """
        renewal = self._create_renewal_with_effective_date()
        event = self._create_invoice_created_event(billing_reason='subscription_cycle')

        # override_waffle_switch leaves its value in the request cache, which would leak into later tests.
        self.addCleanup(RequestCache.clear_all_namespaces)
        with override_waffle_switch(SSP_PAID_RENEWAL, True):
            StripeEventHandler.dispatch(event)

        renewal.refresh_from_db()
        self.assertEqual(renewal.stripe_invoice_id, self.invoice_id)
        mock_lm_client.return_value.update_subscription_plan.assert_not_called()

    def test_invoice_created_handles_salesforce_style_invoice_payload(self):
        """Test invoice.created ingestion with the Salesforce-style payload shape."""
        renewal = self._create_renewal_with_effective_date()
        invoice_data = _build_salesforce_style_invoice_data(
            invoice_id='in_salesforce_created_001',
            subscription_id=self.subscription_id,
            customer_id=self.stripe_customer_id,
            customer_email='jake.doe@example.com',
            customer_name='Jake Doe',
            checkout_intent_id=self.checkout_intent.id,
            checkout_intent_uuid=self.checkout_intent.uuid,
            enterprise_customer_slug='my-super-cool-slug',
            enterprise_customer_name='My Super Cool Name',
            lms_user_id='123456',
            catalog_title='Open Courses',
            catalog_query_id=30,
            period_start=self.period_start_ts,
            total=0,
            amount_paid=0,
        )
        event = stripe.Event()
        event.id = f'evt_test_invoice_created_salesforce_{_rand_numeric_string()}'
        event.created = int(timezone.now().timestamp())
        event.type = 'invoice.created'
        event.data = stripe.StripeObject()
        event.data.object = AttrDict.wrap(invoice_data)

        StripeEventHandler.dispatch(event)

        renewal.refresh_from_db()
        self.assertEqual(renewal.stripe_invoice_id, 'in_salesforce_created_001')

        event_data = StripeEventData.objects.get(event_id=event.id)
        self.assertEqual(event_data.checkout_intent, self.checkout_intent)
        self.assertEqual(event_data.summary.stripe_invoice_id, 'in_salesforce_created_001')
        self.assertEqual(event_data.summary.stripe_subscription_id, self.subscription_id)
        self.assertEqual(event_data.summary.invoice_quantity, 6)

    def test_invoice_created_idempotent_does_not_overwrite(self):
        """Test immutability guard: existing stripe_invoice_id is not overwritten when a different ID arrives."""
        existing_invoice_id = 'in_existing_previous'
        renewal = self._create_renewal_with_effective_date(stripe_invoice_id=existing_invoice_id)
        event = self._create_invoice_created_event()

        with self.assertLogs('enterprise_access.apps.customer_billing.stripe_event_handlers', level='WARNING') as cm:
            StripeEventHandler.dispatch(event)

        renewal.refresh_from_db()
        self.assertEqual(renewal.stripe_invoice_id, existing_invoice_id)
        # The warning should mention the blocked attempt with mismatched invoice IDs
        self.assertTrue(
            any('blocked attempt to write different' in msg for msg in cm.output),
            f"Expected mismatch warning in logs, got: {cm.output}",
        )

    def test_invoice_created_idempotent_same_id_no_warning(self):
        """Test immutability guard: re-sending the same invoice ID logs info but no warning."""
        renewal = self._create_renewal_with_effective_date(stripe_invoice_id=self.invoice_id)
        event = self._create_invoice_created_event()

        with self.assertLogs('enterprise_access.apps.customer_billing.stripe_event_handlers', level='INFO') as cm:
            StripeEventHandler.dispatch(event)

        renewal.refresh_from_db()
        self.assertEqual(renewal.stripe_invoice_id, self.invoice_id)
        # Should NOT contain the mismatch warning
        self.assertFalse(
            any('blocked attempt to write different' in msg for msg in cm.output),
            f"Did not expect mismatch warning in logs, got: {cm.output}",
        )

    def test_invoice_created_no_matching_renewal(self):
        """Test that handler gracefully handles no matching renewal."""
        # Create renewal with a different effective date (won't match)
        different_date = self.effective_date + timedelta(days=60)
        self._create_renewal_with_effective_date(effective_date=different_date)
        event = self._create_invoice_created_event()

        # Should not raise
        StripeEventHandler.dispatch(event)

        # Renewal should be unchanged
        renewal = SelfServiceSubscriptionRenewal.objects.first()
        self.assertIsNone(renewal.stripe_invoice_id)

    def test_invoice_created_missing_period_start(self):
        """Test that handler handles missing period start gracefully."""
        self._create_renewal_with_effective_date()

        mock_subscription = {
            'id': self.subscription_id,
            'checkout_intent_id': str(self.checkout_intent.id),
            'checkout_intent_uuid': str(self.checkout_intent.uuid),
            'enterprise_customer_name': 'Test Enterprise',
            'enterprise_customer_slug': 'test-enterprise',
            'lms_user_id': str(self.user.lms_user_id),
        }
        invoice_data = {
            'id': self.invoice_id,
            'customer': self.stripe_customer_id,
            'object': 'invoice',
            'parent': {
                'subscription_details': {
                    'metadata': mock_subscription,
                    'subscription': self.subscription_id,
                },
            },
            'lines': {
                'data': [
                    {
                        'parent': {'type': SUBSCRIPTION_ITEM_TYPE},
                        # No 'period' key
                    },
                ]
            },
        }
        event = stripe.Event()
        event.id = f'evt_test_no_period_{_rand_numeric_string()}'
        event.created = int(timezone.now().timestamp())
        event.type = 'invoice.created'
        event.data = stripe.StripeObject()
        event.data.object = AttrDict.wrap(invoice_data)

        StripeEventHandler.dispatch(event)

        # Renewal should be unchanged
        renewal = SelfServiceSubscriptionRenewal.objects.first()
        self.assertIsNone(renewal.stripe_invoice_id)

    def test_invoice_created_persists_event_data(self):
        """Test that invoice.created event is persisted as StripeEventData."""
        self._create_renewal_with_effective_date()
        event = self._create_invoice_created_event()

        StripeEventHandler.dispatch(event)

        event_data = StripeEventData.objects.get(event_id=event.id)
        self.assertEqual(event_data.event_type, 'invoice.created')
        self.assertEqual(event_data.checkout_intent, self.checkout_intent)
        self.assertIsNotNone(event_data.handled_at)

    def test_invoice_created_non_subscription_invoice_ignored(self):
        """Test that non-subscription invoices are filtered out by the wrapper."""
        self._create_renewal_with_effective_date()

        mock_subscription = {
            'id': self.subscription_id,
            'checkout_intent_id': str(self.checkout_intent.id),
            'checkout_intent_uuid': str(self.checkout_intent.uuid),
        }
        invoice_data = {
            'id': self.invoice_id,
            'customer': self.stripe_customer_id,
            'object': 'invoice',
            'parent': {
                'subscription_details': {
                    'metadata': mock_subscription,
                    'subscription': self.subscription_id,
                },
            },
            'lines': {
                'data': [
                    {
                        'parent': {'type': 'some_other_type'},
                        'period': {'start': self.period_start_ts, 'end': self.period_start_ts + 86400},
                    },
                ]
            },
        }
        event = stripe.Event()
        event.id = f'evt_test_non_sub_{_rand_numeric_string()}'
        event.created = int(timezone.now().timestamp())
        event.type = 'invoice.created'
        event.data = stripe.StripeObject()
        event.data.object = AttrDict.wrap(invoice_data)

        StripeEventHandler.dispatch(event)

        # No event data should be persisted (wrapper short-circuits)
        self.assertFalse(StripeEventData.objects.filter(event_id=event.id).exists())
        # Renewal unchanged
        renewal = SelfServiceSubscriptionRenewal.objects.first()
        self.assertIsNone(renewal.stripe_invoice_id)

    def test_invoice_created_checkout_intent_not_found(self):
        """Test that invoice.created handler gracefully handles missing CheckoutIntent."""
        self._create_renewal_with_effective_date()
        event = self._create_invoice_created_event()
        # Override both checkout_intent_id and checkout_intent_uuid to non-existent values
        metadata = event.data.object['parent']['subscription_details']['metadata']
        metadata['checkout_intent_id'] = '99999'
        metadata['checkout_intent_uuid'] = str(uuid.uuid4())  # Random non-existent UUID

        # Should not raise
        StripeEventHandler.dispatch(event)

        # Renewal should be unchanged
        renewal = SelfServiceSubscriptionRenewal.objects.first()
        self.assertIsNone(renewal.stripe_invoice_id)
