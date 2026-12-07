"""
Tests for customer_billing tasks.
"""
import json
from datetime import datetime
from datetime import timezone as dt_timezone
from unittest import mock
from uuid import uuid4

import ddt
import stripe
from braze.exceptions import BrazeClientError
from celery.exceptions import Retry
from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone
from edx_django_utils.cache import TieredCache

from enterprise_access.apps.core.tests.factories import UserFactory
from enterprise_access.apps.customer_billing.constants import BRAZE_TIMESTAMP_FORMAT, SUBSCRIPTION_ITEM_TYPE
from enterprise_access.apps.customer_billing.models import (
    CheckoutIntent,
    SspProduct,
    StripeEventData,
    StripeEventSummary
)
from enterprise_access.apps.customer_billing.tasks import (
    RENEWAL_GRACE_PERIOD_WAIT_RETRIES,
    RENEWAL_GRACE_PERIOD_WAIT_SECONDS,
    _build_common_trigger_properties,
    _format_currency_for_braze,
    _send_cancelation_campaign,
    get_enterprise_admins,
    prepare_admin_braze_recipients,
    send_billing_error_email_task,
    send_enterprise_provision_signup_confirmation_email,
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
    send_renewal_reminder_email_task,
    send_trial_cancellation_email_task,
    send_trial_end_and_subscription_started_email_task,
    send_trial_ended_cancellation_email_task,
    send_trial_ending_reminder_email_task,
    send_trial_reinstatement_email_task
)
from enterprise_access.apps.customer_billing.tests.utils import AttrDict
from enterprise_access.utils import format_datetime_obj


class TestBuildCommonTriggerProperties(TestCase):
    """Tests for the _build_common_trigger_properties helper."""

    def test_provided_academy_name_is_used_without_db_lookup(self):
        """When academy_name is in extra kwargs, it is used directly."""
        ssp_product = SspProduct.objects.create(
            slug='essentials-ai',
            stripe_price_lookup_key='essentials-ai-key',
            catalog_query_uuid=uuid4(),
            academy_uuid=uuid4(),
            is_active=True,
        )
        result = _build_common_trigger_properties(
            ssp_product=ssp_product,
            organization_name='Acme',
            academy_name='Provided Academy',
        )
        self.assertEqual(result['academy_name'], 'Provided Academy')

    def test_academy_name_resolved_from_db_when_not_provided(self):
        """When academy_name is absent, the SspProduct academy_title is used."""
        ssp_product = SspProduct.objects.create(
            slug='essentials-ai',
            stripe_price_lookup_key='essentials-ai-key',
            catalog_query_uuid=uuid4(),
            academy_uuid=uuid4(),
            is_active=True,
        )
        with mock.patch.object(SspProduct, 'academy_title', new_callable=mock.PropertyMock, return_value='DB Academy'):
            result = _build_common_trigger_properties(
                ssp_product=ssp_product,
                organization_name='Acme',
            )
        self.assertEqual(result['academy_name'], 'DB Academy')

    def test_none_values_are_filtered_from_extra_kwargs(self):
        """Extra kwargs with None values should be omitted from trigger properties."""
        result = _build_common_trigger_properties(
            organization_name='Acme',
            optional_value=None,
            included_value='included',
        )

        self.assertNotIn('optional_value', result)
        self.assertEqual(result['included_value'], 'included')
        # organization_name should be added as `organization` key
        self.assertEqual(result.get('organization'), 'Acme')

    def test_academy_uuid_without_title_does_not_set_academy_name(self):
        """If ssp_product has an academy_uuid but academy_title is falsy, no academy_name is set."""
        ssp_product = SspProduct.objects.create(
            slug='no-academy-title',
            stripe_price_lookup_key='no_academy_key',
            catalog_query_uuid=uuid4(),
            academy_uuid=uuid4(),
            is_active=True,
        )
        # academy_title property returns None
        with mock.patch.object(SspProduct, 'academy_title', new_callable=mock.PropertyMock, return_value=None):
            result = _build_common_trigger_properties(
                ssp_product=ssp_product,
                organization_name='Org',
            )
        self.assertNotIn('academy_name', result)


class TestFormatCurrencyNoCents(TestCase):
    """Tests for the shared Braze currency formatter."""

    def test_formats_cents_without_fractional_digits(self):
        self.assertEqual(_format_currency_for_braze(1200000), '$12,000')
        self.assertEqual(_format_currency_for_braze(39600), '$396')
        self.assertEqual(_format_currency_for_braze(12345), '$123.45')

    def test_returns_none_for_missing_amount(self):
        self.assertIsNone(_format_currency_for_braze(None))


class TestBillingTaskHelpers(TestCase):
    """Tests for shared helper functions in customer billing tasks."""

    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    def test_get_enterprise_admins_raises_when_empty_and_required(self, mock_lms_client):
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {'admin_users': []}

        with self.assertRaisesRegex(Exception, 'No admin users'):
            get_enterprise_admins('test-enterprise', raise_if_empty=True)

    def test_prepare_admin_braze_recipients_raises_when_all_recipients_fail(self):
        braze_client = mock.Mock()
        braze_client.create_braze_recipient.side_effect = RuntimeError('braze fail')

        with self.assertRaisesRegex(Exception, 'No Braze recipients created'):
            prepare_admin_braze_recipients(
                braze_client,
                [{'email': 'admin@example.com', 'lms_user_id': 1}],
                'test-enterprise',
                raise_if_empty=True,
            )


class TestSendTrialCancellationEmailTask(TestCase):
    """Tests for send_trial_cancellation_email_task."""

    def setUp(self):
        """Set up test data."""
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=self.user,
            slug="test-enterprise",
            name="Test Enterprise",
            quantity=10,
        )
        self.checkout_intent.stripe_customer_id = "cus_test_123"
        self.checkout_intent.save()

        self.trial_end_datetime = datetime(2021, 1, 1)
        self.trial_end_timestamp = int(self.trial_end_datetime.timestamp())

        self.cancel_at_datetime = datetime(2021, 4, 1)
        self.cancel_at_timestamp = int(self.cancel_at_datetime.timestamp())

    @mock.patch(
        "enterprise_access.apps.customer_billing.tasks.BrazeApiClient"
    )
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_trial_cancellation_email_success(
        self, mock_lms_client, mock_braze_client
    ):
        """Test successful trial cancellation email send."""
        # Mock LMS response with admin users
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [
                {"email": "admin1@example.com", "lms_user_id": 123},
                {"email": "admin2@example.com", "lms_user_id": 456},
            ]
        }

        # Mock Braze client
        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.side_effect = [
            {"external_user_id": "123"},
            {"external_user_id": "456"},
        ]

        # Run the task
        send_trial_cancellation_email_task(
            checkout_intent_id=str(self.checkout_intent.id),
            cancel_at_timestamp=self.cancel_at_timestamp,
        )

        # Verify Braze campaign was sent
        mock_braze_instance.send_campaign_message.assert_called_once()
        call_args = mock_braze_instance.send_campaign_message.call_args

        # Check campaign ID
        self.assertEqual(
            call_args[0][0],
            settings.BRAZE_TRIAL_CANCELLATION_CAMPAIGN
        )

        # Check recipients
        recipients = call_args[1]["recipients"]
        self.assertEqual(len(recipients), 2)

        # Check trigger properties
        trigger_props = call_args[1]["trigger_properties"]
        self.assertIn("trial_end_date", trigger_props)
        self.assertIn("period_end_date", trigger_props)
        self.assertIn("restart_subscription_url", trigger_props)

    @mock.patch(
        "enterprise_access.apps.customer_billing.tasks.BrazeApiClient"
    )
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_trial_cancellation_email_braze_exception(
        self, mock_lms_client, mock_braze_client
    ):
        """Test that Braze API exception is raised and logged."""
        # Mock LMS response with admin users
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [
                {"email": "admin1@example.com", "lms_user_id": 123},
            ]
        }

        # Mock Braze client to raise exception when sending campaign
        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.return_value = {
            "external_user_id": "123"
        }
        mock_braze_instance.send_campaign_message.side_effect = Exception(
            "Braze API error"
        )

        # Run the task and expect exception to be raised
        with self.assertRaises(Exception) as context:
            send_trial_cancellation_email_task(
                checkout_intent_id=self.checkout_intent.id,
                cancel_at_timestamp=self.cancel_at_timestamp,
            )

        # Verify the exception message
        self.assertIn("Braze API error", str(context.exception))

    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_cancellation_includes_product_info_when_ssp_product_set(
        self, mock_lms_client, mock_braze_client
    ):
        """When checkout_intent has an ssp_product, product_slug and academy_name are in trigger props."""
        ssp_product = SspProduct.objects.create(
            slug='essentials-ai-2025',
            stripe_price_lookup_key='essentials_ai_2025_key',
            catalog_query_uuid=uuid4(),
            academy_uuid=uuid4(),
            is_active=True,
        )
        self.checkout_intent.ssp_product = ssp_product
        self.checkout_intent.save()

        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [{'email': 'admin@example.com', 'lms_user_id': 1}]
        }
        mock_braze_client.return_value.create_braze_recipient.return_value = {'external_user_id': '1'}

        with mock.patch.object(SspProduct, 'academy_title', new_callable=mock.PropertyMock, return_value='AI Academy'):
            send_trial_cancellation_email_task(
                checkout_intent_id=self.checkout_intent.id,
                cancel_at_timestamp=self.cancel_at_timestamp,
            )

        call_kwargs = mock_braze_client.return_value.send_campaign_message.call_args[1]
        trigger_props = call_kwargs['trigger_properties']
        self.assertEqual(trigger_props.get('product_slug'), 'essentials-ai-2025')
        self.assertEqual(trigger_props.get('academy_name'), 'AI Academy')

    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_cancellation_without_academy_uuid_still_sends_without_academy_name(
        self,
        mock_lms_client,
        mock_braze_client,
    ):
        """Non-academy products should still send cancellation emails without academy metadata."""
        ssp_product = SspProduct.objects.create(
            slug='teams-cancellation-test',
            stripe_price_lookup_key='teams_cancellation_test_key',
            catalog_query_uuid=uuid4(),
            is_active=True,
        )
        self.checkout_intent.ssp_product = ssp_product
        self.checkout_intent.save()

        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [{'email': 'admin@example.com', 'lms_user_id': 1}]
        }
        mock_braze_client.return_value.create_braze_recipient.return_value = {'external_user_id': '1'}

        send_trial_cancellation_email_task(
            checkout_intent_id=self.checkout_intent.id,
            cancel_at_timestamp=self.cancel_at_timestamp,
        )

        mock_braze_client.return_value.send_campaign_message.assert_called_once()
        trigger_props = mock_braze_client.return_value.send_campaign_message.call_args[1]['trigger_properties']
        self.assertEqual(trigger_props['product_slug'], 'teams-cancellation-test')
        self.assertEqual(trigger_props['product_type'], 'teams')
        self.assertNotIn('academy_name', trigger_props)

    @mock.patch('enterprise_access.apps.customer_billing.tasks._send_cancelation_campaign')
    @mock.patch('enterprise_access.apps.customer_billing.tasks._get_checkout_intent_with_product')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_campaign_id')
    def test_trial_cancellation_fetches_checkout_intent_once_and_passes_object(
        self,
        _mock_get_campaign_id,
        mock_get_checkout_intent,
        mock_send_cancelation_campaign,
    ):
        mock_checkout_intent = mock.Mock()
        mock_checkout_intent.ssp_product = mock.Mock()
        mock_get_checkout_intent.return_value = mock_checkout_intent

        send_trial_cancellation_email_task(
            checkout_intent_id=self.checkout_intent.id,
            cancel_at_timestamp=self.cancel_at_timestamp,
        )

        mock_get_checkout_intent.assert_called_once_with(self.checkout_intent.id)
        call_args = mock_send_cancelation_campaign.call_args[0]
        self.assertIs(call_args[0], mock_checkout_intent)


class TestSendTrialEndedCancellationEmailTask(TestCase):
    """Tests for send_trial_ended_cancellation_email_task."""

    def setUp(self):
        """Set up test data."""
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=self.user,
            slug="test-enterprise",
            name="Test Enterprise",
            quantity=10,
        )
        self.checkout_intent.stripe_customer_id = "cus_test_123"
        self.checkout_intent.save()

    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_trial_ended_cancellation_email_task_teams(
        self, mock_lms_client, mock_braze_client
    ):
        """Teams checkout intents route to the shared campaign with product_type='teams'."""
        ssp_product = SspProduct.objects.create(
            slug='teams-trial-ended-test',
            stripe_price_lookup_key='teams_trial_ended_test_key',
            catalog_query_uuid=uuid4(),
            is_active=True,
        )
        self.checkout_intent.ssp_product = ssp_product
        self.checkout_intent.save()

        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [{'email': 'admin@example.com', 'lms_user_id': 1}]
        }
        mock_braze_client.return_value.create_braze_recipient.return_value = {'external_user_id': '1'}

        send_trial_ended_cancellation_email_task(checkout_intent_id=self.checkout_intent.id)

        mock_braze_client.return_value.send_campaign_message.assert_called_once()
        call_args = mock_braze_client.return_value.send_campaign_message.call_args
        self.assertEqual(call_args[0][0], settings.BRAZE_ENTERPRISE_PROVISION_TRIAL_END_SUBSCRIPTION_ENDED_CAMPAIGN)
        trigger_props = call_args[1]['trigger_properties']
        self.assertEqual(trigger_props['product_type'], 'teams')
        self.assertEqual(trigger_props['product_type_display'], 'Teams')

    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_trial_ended_cancellation_email_task_essentials(
        self, mock_lms_client, mock_braze_client
    ):
        """Essentials checkout intents route to the same shared campaign with product_type='essentials'."""
        ssp_product = SspProduct.objects.create(
            slug='essentials-trial-ended-test',
            stripe_price_lookup_key='essentials_trial_ended_test_key',
            catalog_query_uuid=uuid4(),
            academy_uuid=uuid4(),
            is_active=True,
        )
        self.checkout_intent.ssp_product = ssp_product
        self.checkout_intent.save()

        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [{'email': 'admin@example.com', 'lms_user_id': 1}]
        }
        mock_braze_client.return_value.create_braze_recipient.return_value = {'external_user_id': '1'}

        send_trial_ended_cancellation_email_task(checkout_intent_id=self.checkout_intent.id)

        mock_braze_client.return_value.send_campaign_message.assert_called_once()
        call_args = mock_braze_client.return_value.send_campaign_message.call_args
        self.assertEqual(call_args[0][0], settings.BRAZE_ENTERPRISE_PROVISION_TRIAL_END_SUBSCRIPTION_ENDED_CAMPAIGN)
        trigger_props = call_args[1]['trigger_properties']
        self.assertEqual(trigger_props['product_type'], 'essentials')
        self.assertEqual(trigger_props['product_type_display'], 'Essentials')

    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_trial_ended_cancellation_email_braze_exception(
        self, mock_lms_client, mock_braze_client
    ):
        """Braze API exceptions are propagated."""
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [{'email': 'admin@example.com', 'lms_user_id': 1}]
        }
        mock_braze_client.return_value.create_braze_recipient.return_value = {'external_user_id': '1'}
        mock_braze_client.return_value.send_campaign_message.side_effect = Exception('Braze API error')

        with self.assertRaises(Exception) as context:
            send_trial_ended_cancellation_email_task(checkout_intent_id=self.checkout_intent.id)

        self.assertIn('Braze API error', str(context.exception))


class SetProductMixin:
    """For test cases with a ``self.checkout_intent``."""

    def _set_product(self, academy_uuid):
        """Give the checkout intent a Teams (no academy) or Essentials (academy) product."""
        self.checkout_intent.ssp_product = SspProduct.objects.create(
            slug=f'lifecycle-test-{uuid4()}',
            stripe_price_lookup_key=f'lifecycle_test_{uuid4()}',
            catalog_query_uuid=uuid4(),
            academy_uuid=academy_uuid,
            is_active=True,
        )
        self.checkout_intent.save()


@ddt.ddt
class TestSendPaidSubscriptionLifecycleEmailTasks(SetProductMixin, TestCase):
    """Tests for send_paid_subscription_ended_email_task and send_paid_subscription_renewal_notice_email_task."""

    INVOICE_DATA = {
        'created': 1767225600,  # 2026-01-01
        'amount_paid': 500000,
        'hosted_invoice_url': 'https://invoice.stripe.com/i/test',
        'lines': {'data': [{'quantity': 10, 'period': {'start': 1767225600, 'end': 1798761600}}]},
    }

    def setUp(self):
        """Set up test data."""
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=self.user, slug="test-enterprise", name="Test Enterprise", quantity=10,
        )

    @ddt.data(
        # Teams: no academy on the product
        {'academy_uuid': None, 'product_type': 'teams', 'product_type_display': 'Teams'},
        # Essentials: product tied to an academy
        {'academy_uuid': uuid4(), 'product_type': 'essentials', 'product_type_display': 'Essentials'},
    )
    @ddt.unpack
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_tasks_send_shared_campaign_with_product_type(
        self, mock_lms_client, mock_braze_client, academy_uuid, product_type, product_type_display,
    ):
        """Both tasks use their shared campaign for either plan, told apart by product_type."""
        self._set_product(academy_uuid)
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [{'email': 'admin@example.com', 'lms_user_id': 1}]
        }
        mock_braze_client.return_value.create_braze_recipient.return_value = {'external_user_id': '1'}
        send_message = mock_braze_client.return_value.send_campaign_message

        send_paid_subscription_ended_email_task(self.checkout_intent.id, 1798761600)
        send_paid_subscription_renewal_notice_email_task(self.checkout_intent.id, self.INVOICE_DATA)

        self.assertEqual(send_message.call_count, 2)
        ended_call, renewal_call = send_message.call_args_list
        self.assertEqual(
            ended_call[0][0], settings.BRAZE_ENTERPRISE_PROVISION_SUBSCRIPTION_ENDED_AND_CANCELLED_CAMPAIGN,
        )
        self.assertEqual(renewal_call[0][0], settings.BRAZE_ENTERPRISE_PROVISION_SUBSCRIPTION_RENEWAL_NOTICE_CAMPAIGN)

        ended_props = ended_call[1]['trigger_properties']
        self.assertEqual(ended_props['product_type'], product_type)
        self.assertEqual(ended_props['product_type_display'], product_type_display)
        self.assertEqual(ended_props['organization'], 'Test Enterprise')
        self.assertEqual(ended_props['subscription_end_date'], 'Jan 01, 2027')
        billing_url = f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/test-enterprise/admin/billing'
        self.assertEqual(ended_props['billing_url'], billing_url)

        renewal_props = renewal_call[1]['trigger_properties']
        self.assertEqual(renewal_props['product_type'], product_type)
        self.assertEqual(renewal_props['renewal_date'], 'Jan 01, 2026')
        self.assertEqual(renewal_props['subscription_start_period'], '2026-01-01T00:00:00Z')
        self.assertEqual(renewal_props['subscription_end_period'], '2027-01-01T00:00:00Z')
        self.assertEqual(renewal_props['next_payment_date'], '2027-01-01T00:00:00Z')
        self.assertEqual(renewal_props['number_of_licenses'], 10)
        self.assertEqual(renewal_props['total_billing_amount_formatted'], '$5,000')
        self.assertEqual(renewal_props['invoice_url'], 'https://invoice.stripe.com/i/test')
        self.assertEqual(renewal_props['billing_url'], billing_url)

    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_renewal_notice_omits_properties_missing_from_invoice(self, mock_lms_client, mock_braze_client):
        """An invoice without line items or period still sends, leaving those properties out."""
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [{'email': 'admin@example.com', 'lms_user_id': 1}]
        }
        mock_braze_client.return_value.create_braze_recipient.return_value = {'external_user_id': '1'}

        send_paid_subscription_renewal_notice_email_task(self.checkout_intent.id, {'created': 1767225600})

        props = mock_braze_client.return_value.send_campaign_message.call_args[1]['trigger_properties']
        self.assertEqual(props['renewal_date'], 'Jan 01, 2026')
        for key in ('subscription_start_period', 'subscription_end_period', 'next_payment_date', 'number_of_licenses'):
            self.assertNotIn(key, props)

    @ddt.data(
        {'task': send_paid_subscription_ended_email_task, 'args': (1798761600,)},
        {'task': send_paid_subscription_renewal_notice_email_task, 'args': ({'created': 1767225600},)},
    )
    @ddt.unpack
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_braze_exception_is_propagated(self, mock_lms_client, mock_braze_client, task, args):
        """Braze API exceptions are propagated so the task retries."""
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [{'email': 'admin@example.com', 'lms_user_id': 1}]
        }
        mock_braze_client.return_value.create_braze_recipient.return_value = {'external_user_id': '1'}
        mock_braze_client.return_value.send_campaign_message.side_effect = Exception('Braze API error')

        with self.assertRaisesRegex(Exception, 'Braze API error'):
            task(self.checkout_intent.id, *args)


# The renewal email tests' subscription is in its second paid year: it renewed on 2026-01-01 (RENEWED_AT) and renews
# again on 2027-01-01 (RENEWS_AT), the term end the reminder command passes to the task.
RENEWED_AT = 1767225600
RENEWS_AT = 1798761600


class RenewalEmailTaskMixin(SetProductMixin):
    """
    For the tasks that email the admins about a paid subscription's renewal: one admin recipient, the default
    subscription and its upcoming invoice, a Visa card on file, and an Essentials product's academy title.
    """

    def setUp(self):
        super().setUp()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=UserFactory(), slug="test-enterprise", name="Test Enterprise", quantity=10,
        )
        tasks_path = 'enterprise_access.apps.customer_billing.tasks'
        mock_lms_client = self.enterContext(mock.patch(f'{tasks_path}.LmsApiClient'))
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [{'email': 'admin@example.com', 'lms_user_id': 1}]
        }
        mock_braze_client = self.enterContext(mock.patch(f'{tasks_path}.BrazeApiClient'))
        mock_braze_client.return_value.create_braze_recipient.return_value = {'external_user_id': '1'}
        self.send_message = mock_braze_client.return_value.send_campaign_message
        self.mock_get_subscription = self.enterContext(mock.patch(f'{tasks_path}.stripe.Subscription.retrieve'))
        self.mock_get_subscription.return_value = self._subscription()
        # The real, cached get_upcoming_invoice runs on a fake preview: a 10% coupon off the $12,000 list price, plus
        # a $50 adjustment, which Stripe lists before the subscription's line.
        TieredCache.dangerous_clear_all_tiers()
        self.addCleanup(TieredCache.dangerous_clear_all_tiers)
        self.mock_create_preview = self.enterContext(mock.patch('stripe.Invoice.create_preview'))
        self.mock_create_preview.return_value = stripe.Invoice.construct_from({
            'amount_due': 1085000, 'lines': {'data': [
                {'parent': {'type': 'invoice_item_details'}, 'amount': 5000, 'quantity': 1},
                {
                    'parent': {'type': SUBSCRIPTION_ITEM_TYPE, 'subscription_item_details': {'proration': False}},
                    'amount': 1200000, 'quantity': 10, 'discount_amounts': [{'amount': 120000}],
                },
            ]},
        }, stripe.api_key)
        self.mock_get_customer = self.enterContext(mock.patch(f'{tasks_path}.get_stripe_customer'))
        self.mock_payment_method = self.enterContext(mock.patch(f'{tasks_path}.get_stripe_payment_method'))
        self.mock_payment_method.return_value = stripe.PaymentMethod.construct_from(
            {'type': 'card', 'card': {'brand': 'visa', 'last4': '1234'}}, stripe.api_key,
        )
        # Not the catalog call: an Essentials product's academy title.
        self.enterContext(mock.patch.object(
            SspProduct, 'academy_title', new_callable=mock.PropertyMock, return_value='AI Academy',
        ))

    @staticmethod
    def _subscription(**overrides):
        """An active subscription of 10 licenses at $1,200 each, in its second paid year (RENEWED_AT to RENEWS_AT)."""
        return AttrDict.wrap({
            'id': 'sub_test', 'status': 'active', 'cancel_at': None, 'cancel_at_period_end': False,
            'customer': 'cus_test', 'default_payment_method': 'pm_subscription',
            'items': {'data': [{
                'quantity': 10, 'price': {'unit_amount': 120000, 'currency': 'usd'},
                'current_period_start': RENEWED_AT, 'current_period_end': RENEWS_AT,
            }]},
            **overrides,
        })

    def _sent_properties(self, expected_campaign):
        """The trigger properties of the one email sent, after checking it went to the admin on the campaign."""
        self.send_message.assert_called_once()
        self.assertEqual(self.send_message.call_args[0][0], expected_campaign)
        self.assertEqual(self.send_message.call_args[1]['recipients'], [{'external_user_id': '1'}])
        props = self.send_message.call_args[1]['trigger_properties']
        self.assertEqual(props['organization'], 'Test Enterprise')
        self.assertEqual(props['billing_url'], f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/test-enterprise/admin/billing')
        return props


@ddt.ddt
class TestSendRenewalReminderEmailTask(RenewalEmailTaskMixin, TestCase):
    """Tests for send_renewal_reminder_email_task."""

    @ddt.data(
        # 40-day reminder for a Teams plan (no academy).
        {
            'email_type': 'renewal_reminder_40_day', 'academy_uuid': None,
            'campaign_setting': 'BRAZE_SSP_RENEWAL_REMINDER_40_DAY_CAMPAIGN_UUID',
            'product_type': 'teams', 'product_type_display': 'Teams',
        },
        # 40-day reminder for an Essentials plan (an academy), on the same campaign.
        {
            'email_type': 'renewal_reminder_40_day', 'academy_uuid': uuid4(),
            'campaign_setting': 'BRAZE_SSP_RENEWAL_REMINDER_40_DAY_CAMPAIGN_UUID',
            'product_type': 'essentials', 'product_type_display': 'Essentials',
        },
        # 72-hour reminder for a Teams plan, on its own campaign.
        {
            'email_type': 'renewal_reminder_72_hour', 'academy_uuid': None,
            'campaign_setting': 'BRAZE_SSP_RENEWAL_REMINDER_72_HOUR_CAMPAIGN_UUID',
            'product_type': 'teams', 'product_type_display': 'Teams',
        },
        # 72-hour reminder for an Essentials plan.
        {
            'email_type': 'renewal_reminder_72_hour', 'academy_uuid': uuid4(),
            'campaign_setting': 'BRAZE_SSP_RENEWAL_REMINDER_72_HOUR_CAMPAIGN_UUID',
            'product_type': 'essentials', 'product_type_display': 'Essentials',
        },
    )
    @ddt.unpack
    def test_sends_reminder_campaign_with_renewal_details(
        self, email_type, academy_uuid, campaign_setting, product_type, product_type_display,
    ):
        """Each reminder uses its own campaign, shared by Teams and Essentials, with the renewal details."""
        self._set_product(academy_uuid)

        send_renewal_reminder_email_task(self.checkout_intent.id, 'sub_test', email_type, RENEWS_AT)

        props = self._sent_properties(getattr(settings, campaign_setting))
        self.assertEqual(props['product_type'], product_type)
        self.assertEqual(props['product_type_display'], product_type_display)
        # Tells apart the same-day reminders for an enterprise's Essentials academies.
        self.assertEqual(props.get('academy_name'), 'AI Academy' if academy_uuid else None)
        self.assertEqual(props['renewal_date'], 'Jan 01, 2027')
        self.assertEqual(props['new_term_end_date'], 'Jan 01, 2028')
        self.assertEqual(props['license_count'], 10)
        # The upcoming invoice's amount due, after the coupon and adjustment, not licenses x list price.
        self.assertEqual(props['renewal_amount'], '$10,850.00 USD')
        self.assertEqual(props['payment_method'], 'Visa ending in 1234')
        self.mock_get_subscription.assert_called_once_with('sub_test')
        self.mock_create_preview.assert_called_once_with(customer='cus_test', subscription='sub_test')
        self.mock_payment_method.assert_called_once_with('pm_subscription')
        self.mock_get_customer.assert_not_called()

    @ddt.data(
        # The new term holds Feb 29, 2028, so it is 366 days long and still ends on the same date a year later.
        {'renews_on': datetime(2027, 3, 1), 'renewal_date': 'Mar 01, 2027', 'new_term_end_date': 'Mar 01, 2028'},
        # Renewing on Feb 29: the next year has none, so the new term ends on Feb 28.
        {'renews_on': datetime(2028, 2, 29), 'renewal_date': 'Feb 29, 2028', 'new_term_end_date': 'Feb 28, 2029'},
    )
    @ddt.unpack
    def test_new_term_end_date_across_leap_years(self, renews_on, renewal_date, new_term_end_date):
        """The new term ends a calendar year after the renewal date, not a fixed number of days."""
        period_end = int(renews_on.replace(tzinfo=dt_timezone.utc).timestamp())
        self.mock_get_subscription.return_value = self._subscription(
            items={'data': [{'quantity': 10, 'current_period_end': period_end}]},
        )

        send_renewal_reminder_email_task(self.checkout_intent.id, 'sub_test', 'renewal_reminder_40_day', period_end)

        props = self.send_message.call_args[1]['trigger_properties']
        self.assertEqual(props['renewal_date'], renewal_date)
        self.assertEqual(props['new_term_end_date'], new_term_end_date)

    @ddt.data(
        # The subscription's own card.
        {'subscription_payment_method': 'pm_subscription', 'expected': 'Visa ending in 1234'},
        # Without one, the Stripe customer's default card, which is what Stripe charges.
        {'customer_payment_method': 'pm_customer', 'expected': 'Visa ending in 1234'},
        # A US bank account, which admins can add on the Billing tab.
        {
            'subscription_payment_method': 'pm_subscription',
            'payment_method': {'type': 'us_bank_account', 'us_bank_account': {'last4': '6789'}},
            'expected': 'Bank account ending in 6789',
        },
        # Neither has a payment method: the property is left out, so the Braze template shows its fallback text.
        {'expected': None},
        # A kind neither checkout nor the Billing tab saves is left out too.
        {'subscription_payment_method': 'pm_subscription', 'payment_method': {'type': 'link'}, 'expected': None},
        # So is one Stripe can't find, rather than stopping the reminder.
        {
            'subscription_payment_method': 'pm_subscription',
            'lookup_error': stripe.InvalidRequestError('No such PaymentMethod', param='id'),
            'expected': None,
        },
        # Or one Stripe won't give, e.g. to an API key restricted without that permission: not retried either.
        {
            'subscription_payment_method': 'pm_subscription',
            'lookup_error': stripe.PermissionError('The provided key does not have the required permissions'),
            'expected': None,
        },
    )
    @ddt.unpack
    def test_payment_method(
        self, expected, subscription_payment_method=None, customer_payment_method=None, payment_method=None,
        lookup_error=None,
    ):
        """The email describes the card or bank account Stripe will charge, and is never blank."""
        self.mock_get_subscription.return_value = self._subscription(default_payment_method=subscription_payment_method)
        self.mock_get_customer.return_value = stripe.Customer.construct_from(
            {'invoice_settings': {'default_payment_method': customer_payment_method}}, stripe.api_key,
        )
        if payment_method:
            self.mock_payment_method.return_value = stripe.PaymentMethod.construct_from(payment_method, stripe.api_key)
        self.mock_payment_method.side_effect = lookup_error

        send_renewal_reminder_email_task(self.checkout_intent.id, 'sub_test', 'renewal_reminder_40_day', RENEWS_AT)

        self.assertEqual(self.mock_get_customer.called, subscription_payment_method is None)
        payment_method_id = subscription_payment_method or customer_payment_method
        expected_lookups = [mock.call(payment_method_id)] if payment_method_id else []
        self.assertEqual(self.mock_payment_method.call_args_list, expected_lookups)
        props = self.send_message.call_args[1]['trigger_properties']
        # None is left out of the trigger properties, and a blank value would fail here.
        self.assertEqual(props.get('payment_method'), expected)

    @ddt.data(
        # Its last payment failed.
        {'overrides': {'status': 'past_due'}},
        # It has already ended.
        {'overrides': {'status': 'canceled'}},
        # A cancellation is scheduled for a date.
        {'overrides': {'cancel_at': RENEWS_AT}},
        # A cancellation is scheduled for the end of the term.
        {'overrides': {'cancel_at_period_end': True}},
        # It has no item, so no renewal date.
        {'overrides': {'items': {'data': []}}},
        # Its term ends a day earlier than the command selected it by: the summary was stale.
        {'overrides': {'items': {'data': [{'quantity': 10, 'current_period_end': RENEWS_AT - 24 * 3600}]}}},
        # It already renewed, so its term ends a year later.
        {'overrides': {'items': {'data': [{'quantity': 10, 'current_period_end': RENEWS_AT + 365 * 24 * 3600}]}}},
    )
    @ddt.unpack
    def test_not_sent_when_subscription_will_not_renew(self, overrides):
        """
        Stripe is checked again before sending, so a subscription that won't renew on the date the command selected it
        by gets no reminder.
        """
        self.mock_get_subscription.return_value = self._subscription(**overrides)

        send_renewal_reminder_email_task(self.checkout_intent.id, 'sub_test', 'renewal_reminder_72_hour', RENEWS_AT)

        self.send_message.assert_not_called()
        self.mock_create_preview.assert_not_called()
        self.mock_get_customer.assert_not_called()

    def test_each_subscription_of_a_customer_gets_its_own_amount(self):
        """Two subscriptions on one Stripe customer renew together; each email has its own invoice's amount."""
        self.mock_get_subscription.side_effect = lambda subscription_id: self._subscription(id=subscription_id)
        amounts_due = {'sub_academy_a': 1080000, 'sub_academy_b': 500000}
        self.mock_create_preview.side_effect = lambda customer, subscription: stripe.Invoice.construct_from(
            {'amount_due': amounts_due[subscription]}, stripe.api_key,
        )

        for subscription_id in amounts_due:
            send_renewal_reminder_email_task(
                self.checkout_intent.id, subscription_id, 'renewal_reminder_40_day', RENEWS_AT,
            )

        self.assertEqual(
            [call.kwargs['trigger_properties']['renewal_amount'] for call in self.send_message.call_args_list],
            ['$10,800.00 USD', '$5,000.00 USD'],
        )

    def test_cancellation_between_runs_stops_the_next_reminder(self):
        """Each run reads the subscription from Stripe uncached, so a cancellation stops the following reminder."""
        send_renewal_reminder_email_task(self.checkout_intent.id, 'sub_test', 'renewal_reminder_40_day', RENEWS_AT)
        self.mock_get_subscription.return_value = self._subscription(cancel_at_period_end=True)

        send_renewal_reminder_email_task(self.checkout_intent.id, 'sub_test', 'renewal_reminder_72_hour', RENEWS_AT)

        self.send_message.assert_called_once()

    @ddt.data(
        # Stripe is unreachable while the subscription is read: retried.
        {
            'failing_mock': 'mock_get_subscription',
            'error': stripe.APIConnectionError('Stripe unreachable'),
            'raised': Retry,
        },
        # Stripe rate-limits the invoice preview: retried.
        {'failing_mock': 'mock_create_preview', 'error': stripe.RateLimitError('Too many requests'), 'raised': Retry},
        # Braze fails to send: retried.
        {'failing_mock': 'send_message', 'error': BrazeClientError('Braze API error'), 'raised': Retry},
        # Stripe rejects the request, and would reject it again: not retried.
        {
            'failing_mock': 'mock_get_subscription',
            'error': stripe.InvalidRequestError('No such subscription', param='id'),
            'raised': stripe.InvalidRequestError,
        },
    )
    @ddt.unpack
    def test_only_transient_errors_are_retried(self, failing_mock, error, raised):
        """A brief Stripe or Braze outage is retried, since the command never sends a missed reminder again."""
        getattr(self, failing_mock).side_effect = error

        with mock.patch.object(send_renewal_reminder_email_task, 'retry', side_effect=Retry('retry')) as mock_retry:
            with self.assertRaises(raised):
                send_renewal_reminder_email_task.apply(
                    args=(self.checkout_intent.id, 'sub_test', 'renewal_reminder_40_day', RENEWS_AT), throw=True,
                ).get()

        self.assertEqual(mock_retry.called, raised is Retry)


@ddt.ddt
class TestSendRenewalTermEmailTasks(RenewalEmailTaskMixin, TestCase):
    """
    Tests for the emails of a paid subscription in a renewed term: send_renewal_cancellation_confirmation_email_task,
    send_renewal_reinstatement_email_task, send_renewal_failed_payment_email_task and send_renewal_receipt_email_task.
    """

    def setUp(self):
        """The renewal email setup, plus the billing error fallback and the invoice payments Stripe lists."""
        super().setUp()
        tasks_path = 'enterprise_access.apps.customer_billing.tasks'
        self.mock_billing_error = self.enterContext(mock.patch(f'{tasks_path}.send_billing_error_email_task'))
        # No payment by default, as for an invoice paid from the customer's credit balance.
        self.mock_list_invoice_payments = self.enterContext(mock.patch('stripe.InvoicePayment.list'))
        self.mock_list_invoice_payments.return_value = self._invoice_payments()

    # When the admin scheduled the cancellation, and later reversed it: the Stripe events' ``created``.
    CANCELED_AT = RENEWED_AT + 165 * 24 * 3600  # Jun 15, 2026
    REINSTATED_AT = RENEWED_AT + 200 * 24 * 3600  # Jul 20, 2026

    @staticmethod
    def _invoice_payments(*payment_method_ids):
        """Stripe's list of an invoice's paid payments, one PaymentIntent (expanded) per payment method id."""
        return stripe.ListObject.construct_from({
            'object': 'list', 'has_more': False, 'url': '/v1/invoice_payments',
            'data': [
                {
                    'object': 'invoice_payment', 'status': 'paid',
                    'payment': {
                        'type': 'payment_intent',
                        'payment_intent': {'id': f'pi_{index}', 'object': 'payment_intent', 'payment_method': pm_id},
                    },
                }
                for index, pm_id in enumerate(payment_method_ids)
            ],
        }, stripe.api_key)

    @ddt.data(
        # Scheduled through the admin portal's cancel: Stripe sets both.
        {'cancel_at': RENEWS_AT, 'cancel_at_period_end': True},
        # Either one alone still ends the term on that date.
        {'cancel_at': RENEWS_AT, 'cancel_at_period_end': False},
        {'cancel_at': None, 'cancel_at_period_end': True},
    )
    def test_cancellation_confirmation_gives_the_end_date(self, cancellation):
        """
        The renewal cancellation email says when the admin canceled, when the renewed term ends, the licenses it
        keeps until then, and the renewal that won't be charged: the licenses at the plan's own Stripe Price.
        """
        self.mock_get_subscription.return_value = self._subscription(**cancellation)

        send_renewal_cancellation_confirmation_email_task(self.checkout_intent.id, 'sub_test', self.CANCELED_AT)

        props = self._sent_properties(settings.BRAZE_SSP_RENEWAL_CANCELLATION_CONFIRMATION_CAMPAIGN_UUID)
        self.assertEqual(props['cancellation_date'], 'Jun 15, 2026')
        self.assertEqual(props['access_end_date'], 'Jan 01, 2027')
        self.assertNotIn('period_end_date', props)
        self.assertEqual(props['license_count'], 10)
        self.assertEqual(props['renewal_amount'], '$12,000.00 USD')
        self.assertEqual(props['product_type'], 'teams')
        self.mock_get_subscription.assert_called_once_with('sub_test')

    # Subscription items the renewal amount can't be priced from: a tiered Price has no unit amount.
    UNPRICED_ITEMS = (
        {'quantity': 10, 'price': {'unit_amount': None}},
        {'quantity': 10},
        {'price': {'unit_amount': 120000}},
    )

    @ddt.data(*UNPRICED_ITEMS)
    def test_cancellation_confirmation_omits_a_renewal_amount_it_cannot_price(self, item):
        """Without a per-license price or a license count, the email is sent without the renewal amount."""
        self.mock_get_subscription.return_value = self._subscription(
            cancel_at=RENEWS_AT, items={'data': [{'current_period_start': RENEWED_AT, **item}]},
        )

        send_renewal_cancellation_confirmation_email_task(self.checkout_intent.id, 'sub_test', self.CANCELED_AT)

        props = self._sent_properties(settings.BRAZE_SSP_RENEWAL_CANCELLATION_CONFIRMATION_CAMPAIGN_UUID)
        self.assertNotIn('renewal_amount', props)
        self.assertEqual(props['access_end_date'], 'Jan 01, 2027')

    @ddt.data(
        # Reinstated before the email was sent.
        {},
        {'status': 'canceled', 'cancel_at': RENEWS_AT},
    )
    def test_cancellation_confirmation_not_sent_when_no_longer_canceling(self, overrides):
        """Stripe is checked again before sending, so a reversed cancellation gets no cancellation email."""
        self.mock_get_subscription.return_value = self._subscription(**overrides)

        send_renewal_cancellation_confirmation_email_task(self.checkout_intent.id, 'sub_test', self.CANCELED_AT)

        self.send_message.assert_not_called()

    def test_reinstatement_gives_the_next_renewal(self):
        """
        The renewal reinstatement email says when the admin reinstated, and gives the next renewal date and its
        amount: the licenses at the plan's Stripe Price (ENT-12496).
        """
        self.mock_get_subscription.return_value = self._subscription()

        send_renewal_reinstatement_email_task(self.checkout_intent.id, 'sub_test', self.REINSTATED_AT)

        props = self._sent_properties(settings.BRAZE_SSP_RENEWAL_REINSTATEMENT_CAMPAIGN_UUID)
        self.assertEqual(props['reinstatement_date'], 'Jul 20, 2026')
        self.assertEqual(props['renewal_date'], 'Jan 01, 2027')
        self.assertEqual(props['new_term_end_date'], 'Jan 01, 2028')
        self.assertEqual(props['license_count'], 10)
        self.assertEqual(props['renewal_amount'], '$12,000.00 USD')
        self.assertEqual(props['payment_method'], 'Visa ending in 1234')
        # Not in ENT-12496 or its Figma.
        self.assertNotIn('price_per_license', props)
        self.mock_get_subscription.assert_called_once_with('sub_test')

    def test_reinstatement_gives_the_cancellation_email_renewal_amount(self):
        """
        One subscription's cancellation and reinstatement emails give the same renewal amount, the licenses at the
        plan's Stripe Price, as ENT-11275 and ENT-12496 both define it: not Stripe's preview, which takes off the
        coupon in this test's fixture and adds its $50 adjustment.
        """
        self.mock_get_subscription.return_value = self._subscription(cancel_at=RENEWS_AT)
        send_renewal_cancellation_confirmation_email_task(self.checkout_intent.id, 'sub_test', self.CANCELED_AT)
        canceled = self._sent_properties(settings.BRAZE_SSP_RENEWAL_CANCELLATION_CONFIRMATION_CAMPAIGN_UUID)
        self.send_message.reset_mock()

        self.mock_get_subscription.return_value = self._subscription()
        send_renewal_reinstatement_email_task(self.checkout_intent.id, 'sub_test', self.REINSTATED_AT)
        reinstated = self._sent_properties(settings.BRAZE_SSP_RENEWAL_REINSTATEMENT_CAMPAIGN_UUID)

        self.assertEqual(reinstated['renewal_amount'], '$12,000.00 USD')
        self.assertEqual(reinstated['renewal_amount'], canceled['renewal_amount'])
        self.mock_create_preview.assert_not_called()

    @ddt.data(*UNPRICED_ITEMS)
    def test_reinstatement_omits_a_renewal_amount_it_cannot_price(self, item):
        """Without a per-license price or a license count, the email is sent without the renewal amount."""
        self.mock_get_subscription.return_value = self._subscription(items={'data': [{
            'current_period_start': RENEWED_AT, 'current_period_end': RENEWS_AT, **item,
        }]})

        send_renewal_reinstatement_email_task(self.checkout_intent.id, 'sub_test', self.REINSTATED_AT)

        props = self._sent_properties(settings.BRAZE_SSP_RENEWAL_REINSTATEMENT_CAMPAIGN_UUID)
        self.assertNotIn('renewal_amount', props)
        self.assertEqual(props['renewal_date'], 'Jan 01, 2027')

    @ddt.data(
        # Canceled again before the email was sent.
        {'cancel_at': RENEWS_AT},
        {'cancel_at_period_end': True},
        {'status': 'past_due'},
        # No current period to renew from.
        {'items': {'data': []}},
    )
    def test_reinstatement_not_sent_when_it_will_not_renew(self, overrides):
        """Stripe is checked again before sending, so a subscription that won't renew gets no reinstatement email."""
        self.mock_get_subscription.return_value = self._subscription(**overrides)

        send_renewal_reinstatement_email_task(self.checkout_intent.id, 'sub_test', self.REINSTATED_AT)

        self.send_message.assert_not_called()
        self.mock_create_preview.assert_not_called()

    def _past_due_subscription(self, billing_reason='subscription_cycle', invoice=None, **overrides):
        """
        The subscription after its renewal charge failed, with its unpaid renewal invoice expanded (updated with
        ``invoice``).
        """
        return self._subscription(**{
            'status': 'past_due',
            'latest_invoice': {
                'id': 'in_renewal', 'billing_reason': billing_reason, 'amount_due': 1080000,
                'amount_remaining': 1080000, 'hosted_invoice_url': 'https://invoice.stripe.com/i/renewal',
                **(invoice or {}),
            },
            **overrides,
        })

    def _start_grace_period(self):
        """Do what invoice.payment_failed does once it has kept year 1 active for the grace week."""
        self.checkout_intent.in_renewal_grace_period = True
        self.checkout_intent.save(update_fields=['in_renewal_grace_period', 'modified'])

    def _run_failed_payment_task(self):
        """
        Run the failed payment task as a worker would, its retries included (eager, so without their countdown), and
        return the mock that wraps its ``retry``.
        """
        task = send_renewal_failed_payment_email_task
        with mock.patch.object(task, 'retry', wraps=task.retry) as mock_retry:
            task.apply(args=(self.checkout_intent.id, 'sub_test'), throw=False).get()
        return mock_retry

    def test_failed_payment_gives_the_grace_week_deadline(self):
        """
        The renewal failed payment email gives the grace week's end, a week after the renewal date, the amount due,
        the card that was declined and where to pay.
        """
        self.mock_get_subscription.return_value = self._past_due_subscription()
        self._start_grace_period()

        mock_retry = self._run_failed_payment_task()

        mock_retry.assert_not_called()
        props = self._sent_properties(settings.BRAZE_SSP_RENEWAL_FAILED_PAYMENT_CAMPAIGN_UUID)
        self.assertEqual(props['renewal_date'], 'Jan 01, 2026')
        self.assertEqual(props['grace_end_date'], 'Jan 08, 2026')
        self.assertEqual(props['new_term_end_date'], 'Jan 01, 2027')
        self.assertEqual(props['license_count'], 10)
        self.assertEqual(props['renewal_amount'], '$10,800.00 USD')
        self.assertNotIn('amount_due', props)
        self.assertEqual(props['invoice_url'], 'https://invoice.stripe.com/i/renewal')
        self.assertEqual(props['payment_method'], 'Visa ending in 1234')
        self.mock_get_subscription.assert_called_once_with('sub_test', expand=['latest_invoice'])
        self.mock_billing_error.delay.assert_not_called()

    @ddt.data(
        # Part of the renewal invoice was already paid (e.g. a partial payment or a credit): only the rest is due.
        ({'amount_remaining': 580000}, '$5,800.00 USD'),
        # A payload without amount_remaining falls back to amount_due.
        ({'amount_remaining': None}, '$10,800.00 USD'),
    )
    @ddt.unpack
    def test_failed_payment_gives_what_is_left_to_pay(self, invoice, renewal_amount):
        """The failed payment email's renewal amount is what the admin still has to pay on the renewal invoice."""
        self.mock_get_subscription.return_value = self._past_due_subscription(invoice=invoice)
        self._start_grace_period()

        self._run_failed_payment_task()

        props = self._sent_properties(settings.BRAZE_SSP_RENEWAL_FAILED_PAYMENT_CAMPAIGN_UUID)
        self.assertEqual(props['renewal_amount'], renewal_amount)

    @ddt.data('active', 'canceled')
    def test_failed_payment_not_sent_once_paid_or_ended(self, status):
        """Stripe is checked again before sending, so a renewal paid (or ended) meanwhile gets no email."""
        self.mock_get_subscription.return_value = self._past_due_subscription(status=status)

        self._run_failed_payment_task()

        self.send_message.assert_not_called()
        self.mock_billing_error.delay.assert_not_called()

    @ddt.data('subscription_update', 'manual', None)
    def test_failed_payment_of_another_invoice_sends_the_billing_error_email(self, billing_reason):
        """
        A renewed term past due on an invoice other than its renewal invoice (e.g. a mid-term change) has no grace
        week, so the billing error email is queued instead.
        """
        self.mock_get_subscription.return_value = self._past_due_subscription(billing_reason=billing_reason)

        mock_retry = self._run_failed_payment_task()

        # No grace week to wait for.
        mock_retry.assert_not_called()
        self.send_message.assert_not_called()
        self.mock_billing_error.delay.assert_called_once_with(checkout_intent_id=self.checkout_intent.id)

    def test_failed_payment_without_a_renewal_date_sends_the_billing_error_email(self):
        """
        A failed renewal invoice on a subscription with no current period has no renewal date to count the grace
        week from, so the billing error email is queued rather than a renewal email with no dates.
        """
        self.mock_get_subscription.return_value = self._past_due_subscription(items={'data': []})

        mock_retry = self._run_failed_payment_task()

        mock_retry.assert_not_called()
        self.send_message.assert_not_called()
        self.mock_billing_error.delay.assert_called_once_with(checkout_intent_id=self.checkout_intent.id)

    def test_failed_payment_waits_for_the_grace_period_to_start(self):
        """
        Stripe can deliver invoice.payment_failed, which starts the grace period, after the past_due update that
        queued the email. The task retries until the grace period has started, then sends the email once.
        """
        reads = []

        def read_past_due_subscription(*args, **kwargs):
            reads.append(args)
            if len(reads) == 2:
                # invoice.payment_failed was handled after the first attempt.
                self._start_grace_period()
            return self._past_due_subscription()
        self.mock_get_subscription.side_effect = read_past_due_subscription

        mock_retry = self._run_failed_payment_task()

        mock_retry.assert_called_once_with(countdown=RENEWAL_GRACE_PERIOD_WAIT_SECONDS)
        self.assertEqual(len(reads), 2)
        props = self._sent_properties(settings.BRAZE_SSP_RENEWAL_FAILED_PAYMENT_CAMPAIGN_UUID)
        self.assertEqual(props['grace_end_date'], 'Jan 08, 2026')
        self.mock_billing_error.delay.assert_not_called()

    def test_failed_payment_without_a_grace_period_sends_the_billing_error_email(self):
        """
        If the grace period never starts (e.g. keeping year 1 active halted), year 1 ends on the renewal date, so the
        email must not promise a grace week: once the task has waited for it, it queues the billing error email.
        """
        self.mock_get_subscription.return_value = self._past_due_subscription()

        mock_retry = self._run_failed_payment_task()

        self.assertEqual(
            mock_retry.call_args_list,
            [mock.call(countdown=RENEWAL_GRACE_PERIOD_WAIT_SECONDS)] * RENEWAL_GRACE_PERIOD_WAIT_RETRIES,
        )
        self.assertEqual(self.mock_get_subscription.call_count, RENEWAL_GRACE_PERIOD_WAIT_RETRIES + 1)
        self.send_message.assert_not_called()
        self.mock_billing_error.delay.assert_called_once_with(checkout_intent_id=self.checkout_intent.id)

    def test_failed_payment_paid_while_waiting_for_the_grace_period_sends_nothing(self):
        """A renewal paid while the task waits for the grace period gets neither email."""
        self.mock_get_subscription.side_effect = [
            self._past_due_subscription(),
            self._past_due_subscription(status='active'),
        ]

        mock_retry = self._run_failed_payment_task()

        mock_retry.assert_called_once_with(countdown=RENEWAL_GRACE_PERIOD_WAIT_SECONDS)
        self.send_message.assert_not_called()
        self.mock_billing_error.delay.assert_not_called()

    RENEWAL_INVOICE = {
        'id': 'in_renewal', 'number': 'TEST-0002', 'amount_paid': 1085000,
        'hosted_invoice_url': 'https://invoice.stripe.com/i/renewal',
        'invoice_pdf': 'https://pay.stripe.com/invoice/renewal/pdf',
        # Paid during the grace week, four days after the renewal date.
        'status_transitions': {'paid_at': RENEWED_AT + 4 * 24 * 3600},
        'lines': {'data': [
            # A one-off $50 adjustment, which Stripe lists before the subscription's line.
            {'parent': {'type': 'invoice_item_details'}, 'amount': 5000, 'quantity': 1},
            {
                'parent': {'type': SUBSCRIPTION_ITEM_TYPE, 'subscription_item_details': {'proration': False}},
                'amount': 1200000, 'quantity': 10, 'discount_amounts': [{'amount': 120000}],
                'period': {'start': RENEWED_AT, 'end': RENEWS_AT},
            },
        ]},
    }

    @ddt.data(
        (None, 'teams'),
        (uuid4(), 'essentials'),
    )
    @ddt.unpack
    def test_renewal_receipt_confirms_the_charge_and_new_term(self, academy_uuid, product_type):
        """
        The renewal receipt gives the amount paid and the new term from the invoice's subscription line. A renewal
        paid late in the grace week keeps the original term dates, with the later payment date.
        """
        self._set_product(academy_uuid)
        # Paid on Stripe's hosted invoice page with a card other than the subscription's default.
        self.mock_list_invoice_payments.return_value = self._invoice_payments('pm_paid_with')

        send_renewal_receipt_email_task(self.checkout_intent.id, self.RENEWAL_INVOICE)

        props = self._sent_properties(settings.BRAZE_SSP_RENEWAL_RECEIPT_CAMPAIGN_UUID)
        self.assertEqual(props['product_type'], product_type)
        self.assertEqual(props.get('academy_name'), 'AI Academy' if academy_uuid else None)
        self.assertEqual(props['renewal_date'], 'Jan 01, 2026')
        self.assertEqual(props['new_term_end_date'], 'Jan 01, 2027')
        self.assertEqual(props['payment_date'], 'Jan 05, 2026')
        self.assertEqual(props['license_count'], 10)
        self.assertEqual(props['renewal_amount'], '$10,850.00 USD')
        self.assertNotIn('amount_paid', props)
        # Not in ENT-12495, and this campaign doesn't extend the first paid year's payment receipt.
        self.assertNotIn('price_per_license', props)
        self.assertEqual(props['payment_method'], 'Visa ending in 1234')
        self.assertEqual(props['invoice_number'], 'TEST-0002')
        self.assertEqual(props['invoice_url'], 'https://invoice.stripe.com/i/renewal')
        self.assertEqual(props['invoice_pdf_url'], 'https://pay.stripe.com/invoice/renewal/pdf')
        self.mock_list_invoice_payments.assert_called_once_with(
            invoice='in_renewal', status='paid', expand=['data.payment.payment_intent'],
        )
        self.mock_payment_method.assert_called_once_with('pm_paid_with')
        self.mock_get_subscription.assert_not_called()

    def test_renewal_receipt_paid_from_credit_balance_omits_the_payment_method(self):
        """An invoice no PaymentIntent paid (e.g. from the customer's credit balance) gets a receipt without one."""
        send_renewal_receipt_email_task(self.checkout_intent.id, self.RENEWAL_INVOICE)

        props = self._sent_properties(settings.BRAZE_SSP_RENEWAL_RECEIPT_CAMPAIGN_UUID)
        self.assertNotIn('payment_method', props)
        self.assertEqual(props['license_count'], 10)
        self.assertEqual(props['new_term_end_date'], 'Jan 01, 2027')
        self.mock_payment_method.assert_not_called()

    def test_renewal_receipt_without_a_term_line_is_not_sent(self):
        """
        The handler queues the receipt only after renewing the term its invoice's subscription line bills, so an
        invoice without that line is a bug: it is logged as an error, and no receipt goes out without its term and
        licenses.
        """
        with self.assertLogs('enterprise_access.apps.customer_billing.tasks', level='ERROR') as logs:
            send_renewal_receipt_email_task(self.checkout_intent.id, {'id': 'in_renewal', 'amount_paid': 1085000})

        self.send_message.assert_not_called()
        self.mock_list_invoice_payments.assert_not_called()
        self.assertIn('in_renewal', logs.output[0])

    @ddt.data(
        # The payment method was deleted since.
        {'lookup_error': stripe.InvalidRequestError('No such PaymentMethod', 'id')},
        # Stripe refuses to list the invoice's payments, e.g. for an API key restricted without that permission.
        {'list_error': stripe.PermissionError('The provided key does not have the required permissions')},
        {'list_error': stripe.InvalidRequestError('No such invoice', 'invoice')},
    )
    @ddt.unpack
    def test_renewal_receipt_sent_without_a_payment_method_stripe_cannot_give(self, list_error=None, lookup_error=None):
        """
        A payment method Stripe won't give leaves it out, rather than losing the receipt: the task doesn't retry these
        errors, so raising them would never send it.
        """
        self.mock_list_invoice_payments.return_value = self._invoice_payments('pm_paid_with')
        self.mock_list_invoice_payments.side_effect = list_error
        self.mock_payment_method.side_effect = lookup_error

        send_renewal_receipt_email_task(self.checkout_intent.id, self.RENEWAL_INVOICE)

        props = self._sent_properties(settings.BRAZE_SSP_RENEWAL_RECEIPT_CAMPAIGN_UUID)
        self.assertNotIn('payment_method', props)
        self.assertEqual(props['renewal_amount'], '$10,850.00 USD')

    @ddt.data(
        (send_renewal_cancellation_confirmation_email_task, ('sub_test', CANCELED_AT)),
        (send_renewal_reinstatement_email_task, ('sub_test', REINSTATED_AT)),
        (send_renewal_failed_payment_email_task, ('sub_test',)),
        (send_renewal_receipt_email_task, (RENEWAL_INVOICE,)),
    )
    @ddt.unpack
    def test_transient_stripe_errors_are_retried(self, task, args):
        """A brief Stripe outage while reading the subscription or payment is retried, so the email isn't lost."""
        self.mock_get_subscription.side_effect = stripe.APIConnectionError('Stripe unreachable')
        self.mock_list_invoice_payments.side_effect = stripe.APIConnectionError('Stripe unreachable')

        with mock.patch.object(task, 'retry', side_effect=Retry('retry')) as mock_retry:
            with self.assertRaises(Retry):
                task.apply(args=(self.checkout_intent.id, *args), throw=True).get()

        mock_retry.assert_called_once()
        self.send_message.assert_not_called()


class TestSendBillingErrorEmailTask(TestCase):
    """Tests for send_billing_error_email_task."""

    def setUp(self):
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=self.user,
            slug="test-enterprise",
            name="Test Enterprise",
            quantity=10,
        )
        self.checkout_intent.stripe_customer_id = "cus_billing_err"
        self.checkout_intent.save()

    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_enterprise_admins')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.prepare_admin_braze_recipients')
    def test_send_billing_error_email_no_recipients_raises(self, mock_prepare, mock_get_admins, mock_braze):
        """If all recipient creation fails, task should raise so Celery can retry."""
        mock_get_admins.return_value = [{'email': 'admin@test.com'}]
        mock_prepare.return_value = []

        with self.assertRaises(BrazeClientError):
            send_billing_error_email_task(self.checkout_intent.id)

        mock_braze.return_value.send_campaign_message.assert_not_called()

    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks._get_checkout_intent_with_product')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_enterprise_admins')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.prepare_admin_braze_recipients')
    def test_send_billing_error_uses_checkout_helper_and_non_raising_admin_lookup(
        self,
        mock_prepare,
        mock_get_admins,
        mock_get_checkout_intent,
        mock_braze,
    ):
        """Billing error task should fetch checkout intent via helper and use non-raising admin lookup."""
        mock_checkout_intent = mock.Mock()
        mock_checkout_intent.enterprise_slug = 'test-enterprise'
        mock_checkout_intent.enterprise_name = 'Test Enterprise'
        mock_checkout_intent.ssp_product = self.checkout_intent.ssp_product
        mock_get_checkout_intent.return_value = mock_checkout_intent

        mock_get_admins.return_value = [{'email': 'admin@test.com', 'lms_user_id': 1}]
        mock_prepare.return_value = [{'external_id': 'braze_1'}]

        send_billing_error_email_task(self.checkout_intent.id)

        mock_get_checkout_intent.assert_called_once_with(self.checkout_intent.id)
        mock_get_admins.assert_called_once_with('test-enterprise', raise_if_empty=False)
        mock_braze.return_value.send_campaign_message.assert_called_once()

    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_campaign_id')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_enterprise_admins')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.prepare_admin_braze_recipients')
    @override_settings(STRIPE_CUSTOMER_PORTAL_URL='https://customer.portal')
    def test_send_billing_error_email_sends_campaign(
        self,
        mock_prepare,
        mock_get_admins,
        mock_get_campaign,
        mock_braze,
    ):
        """When recipients exist, should call Braze with campaign from get_campaign_id and
        trigger properties.
        """
        mock_get_admins.return_value = [{'email': 'admin@test.com', 'lms_user_id': 1}]
        mock_recipient = {'external_id': 'braze_1'}
        mock_prepare.return_value = [mock_recipient]
        mock_get_campaign.return_value = 'campaign-uuid-123'

        send_billing_error_email_task(self.checkout_intent.id)

        mock_braze.return_value.send_campaign_message.assert_called_once()
        args, kwargs = mock_braze.return_value.send_campaign_message.call_args
        # campaign id is first positional arg
        self.assertEqual(args[0], 'campaign-uuid-123')
        # recipients passed through
        self.assertEqual(kwargs['recipients'], [mock_recipient])
        # trigger_properties should include enterprise_admin_portal_url and customer_portal_url
        tp = kwargs['trigger_properties']
        self.assertIn('enterprise_admin_portal_url', tp)
        self.assertIn('restart_subscription_url', tp)
        self.assertIn('customer_portal_url', tp)
        self.assertNotIn('next_retry_date', tp)


class TestSendPaidCancellationEmailTask(TestCase):
    """Tests for send_paid_cancellation_email_task."""

    def setUp(self):
        """Set up test data."""
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=self.user,
            slug="test-enterprise",
            name="Test Enterprise",
            quantity=10,
        )
        self.checkout_intent.stripe_customer_id = "cus_test_123"
        self.checkout_intent.save()

        self.cancel_at_datetime = datetime(2025, 6, 1)
        self.cancel_at_timestamp = int(self.cancel_at_datetime.timestamp())

    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_paid_cancellation_email_success(self, mock_lms_client, mock_braze_client):
        """Test successful paid cancellation email send."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [
                {"email": "admin1@example.com", "lms_user_id": 123},
                {"email": "admin2@example.com", "lms_user_id": 456},
            ]
        }

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.side_effect = [
            {"external_user_id": "123"},
            {"external_user_id": "456"},
        ]

        send_paid_cancellation_email_task(
            checkout_intent_id=self.checkout_intent.id,
            cancel_at_timestamp=self.cancel_at_timestamp,
        )

        mock_braze_instance.send_campaign_message.assert_called_once()
        call_args = mock_braze_instance.send_campaign_message.call_args

        # Correct campaign
        self.assertEqual(call_args[0][0], settings.BRAZE_PAID_CANCELLATION_CAMPAIGN)

        # Two recipients
        self.assertEqual(len(call_args[1]["recipients"]), 2)

        # Correct trigger properties
        trigger_props = call_args[1]["trigger_properties"]
        self.assertIn("trial_end_date", trigger_props)
        self.assertIn("period_end_date", trigger_props)
        self.assertIn("restart_subscription_url", trigger_props)

    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_paid_cancellation_email_braze_exception(self, mock_lms_client, mock_braze_client):
        """Test that a Braze API exception propagates."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [{"email": "admin1@example.com", "lms_user_id": 123}]
        }

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.return_value = {"external_user_id": "123"}
        mock_braze_instance.send_campaign_message.side_effect = Exception("Braze API error")

        with self.assertRaises(Exception) as context:
            send_paid_cancellation_email_task(
                checkout_intent_id=self.checkout_intent.id,
                cancel_at_timestamp=self.cancel_at_timestamp,
            )

        self.assertIn("Braze API error", str(context.exception))

    @mock.patch('enterprise_access.apps.customer_billing.tasks._send_cancelation_campaign')
    @mock.patch('enterprise_access.apps.customer_billing.tasks._get_checkout_intent_with_product')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_campaign_id')
    def test_paid_cancellation_fetches_checkout_intent_once_and_passes_object(
        self,
        _mock_get_campaign_id,
        mock_get_checkout_intent,
        mock_send_cancelation_campaign,
    ):
        mock_checkout_intent = mock.Mock()
        mock_checkout_intent.ssp_product = mock.Mock()
        mock_get_checkout_intent.return_value = mock_checkout_intent

        send_paid_cancellation_email_task(
            checkout_intent_id=self.checkout_intent.id,
            cancel_at_timestamp=self.cancel_at_timestamp,
        )

        mock_get_checkout_intent.assert_called_once_with(self.checkout_intent.id)
        call_args = mock_send_cancelation_campaign.call_args[0]
        self.assertIs(call_args[0], mock_checkout_intent)


class TestSendFinalizedCancelationEmailTask(TestCase):
    """Tests for send_finalized_cancelation_email_task."""

    def setUp(self):
        """Set up test data."""
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=self.user,
            slug="test-enterprise",
            name="Test Enterprise",
            quantity=10,
        )
        self.checkout_intent.stripe_customer_id = "cus_test_123"
        self.checkout_intent.save()

        self.trial_end_datetime = datetime(2021, 1, 1)
        self.trial_end_timestamp = int(self.trial_end_datetime.timestamp())

    @mock.patch(
        "enterprise_access.apps.customer_billing.tasks.BrazeApiClient"
    )
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_finalized_cancelation_email_success(
        self, mock_lms_client, mock_braze_client
    ):
        """Test successful finalized cancellation email send."""
        # Mock LMS response with admin users
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [
                {"email": "admin1@example.com", "lms_user_id": 123},
                {"email": "admin2@example.com", "lms_user_id": 456},
            ]
        }

        # Mock Braze client
        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.side_effect = [
            {"external_user_id": "123"},
            {"external_user_id": "456"},
        ]

        # Run the task
        send_finalized_cancelation_email_task(
            checkout_intent_id=str(self.checkout_intent.id),
            ended_at_timestamp=self.trial_end_timestamp,
        )

        # Verify Braze campaign was sent
        mock_braze_instance.send_campaign_message.assert_called_once()
        call_args = mock_braze_instance.send_campaign_message.call_args

        # Check campaign ID - should use the finalization campaign
        self.assertEqual(
            call_args[0][0], settings.BRAZE_SSP_CANCELATION_FINALIZATION_CAMPAIGN
        )

        # Check recipients
        recipients = call_args[1]["recipients"]
        self.assertEqual(len(recipients), 2)

        # Check trigger properties
        trigger_props = call_args[1]["trigger_properties"]
        self.assertIn("trial_end_date", trigger_props)
        self.assertIn("period_end_date", trigger_props)
        self.assertIn("restart_subscription_url", trigger_props)

    @mock.patch(
        "enterprise_access.apps.customer_billing.tasks.BrazeApiClient"
    )
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_finalized_cancelation_email_braze_exception(
        self, mock_lms_client, mock_braze_client
    ):
        """Test that Braze API exception is raised and logged."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [
                {"email": "admin1@example.com", "lms_user_id": 123},
            ]
        }

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.return_value = {
            "external_user_id": "123"
        }
        mock_braze_instance.send_campaign_message.side_effect = Exception(
            "Braze API error"
        )

        with self.assertRaises(Exception) as context:
            send_finalized_cancelation_email_task(
                checkout_intent_id=self.checkout_intent.id,
                ended_at_timestamp=self.trial_end_timestamp,
            )

        # Verify the exception message
        self.assertIn("Braze API error", str(context.exception))


class TestSendCancelationCampaignHelper(TestCase):
    """Tests for the _send_cancelation_campaign helper."""

    @mock.patch('enterprise_access.apps.customer_billing.tasks.send_campaign_message')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.prepare_admin_braze_recipients')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_enterprise_admins')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    def test_academy_title_evaluated_once(
        self,
        _mock_braze_client,
        mock_get_admins,
        mock_prepare_recipients,
        mock_send_campaign,
    ):
        mock_get_admins.return_value = [{'email': 'admin@example.com', 'lms_user_id': 1}]
        mock_prepare_recipients.return_value = [{'external_user_id': '1'}]

        ssp_product = mock.Mock()
        ssp_product.slug = 'essentials-once'
        ssp_product.academy_uuid = uuid4()
        academy_title_property = mock.PropertyMock(return_value='Academy Once')
        type(ssp_product).academy_title = academy_title_property

        checkout_intent = mock.Mock()
        checkout_intent.id = 42
        checkout_intent.enterprise_slug = 'test-enterprise'
        checkout_intent.enterprise_name = 'Test Enterprise'
        checkout_intent.ssp_product = ssp_product

        _send_cancelation_campaign(
            checkout_intent,
            ending_timestamp=int(datetime(2025, 6, 1).timestamp()),
            campaign_identifier='campaign-id',
            email_description='test cancellation email',
        )

        self.assertEqual(academy_title_property.call_count, 1)
        trigger_properties = mock_send_campaign.call_args.kwargs['trigger_properties']
        self.assertEqual(trigger_properties.get('academy_name'), 'Academy Once')
        self.assertEqual(trigger_properties.get('product_key'), 'essentials-once')
        self.assertIn('restart_subscription_url', trigger_properties)


class TestSendReinstatementEmailTask(TestCase):
    """Tests for send_trial_reinstatement_email_task."""

    def setUp(self):
        """Set up test data."""
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=self.user,
            slug="test-enterprise",
            name="Test Enterprise",
            quantity=10,
        )
        self.checkout_intent.stripe_customer_id = "cus_test_123"
        self.checkout_intent.save()

    @mock.patch(
        "enterprise_access.apps.customer_billing.tasks.BrazeApiClient"
    )
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_reinstatement_email_success(
        self, mock_lms_client, mock_braze_client
    ):
        """Test successful reinstatement email send."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [
                {"email": "admin1@example.com", "lms_user_id": 123},
                {"email": "admin2@example.com", "lms_user_id": 456},
            ]
        }

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.side_effect = [
            {"external_user_id": "123"},
            {"external_user_id": "456"},
        ]

        send_trial_reinstatement_email_task(
            checkout_intent_id=self.checkout_intent.id,
        )

        mock_braze_instance.send_campaign_message.assert_called_once()
        call_args = mock_braze_instance.send_campaign_message.call_args
        self.assertEqual(
            call_args[0][0], settings.BRAZE_ENTERPRISE_SSP_TRIAL_SUBSCRIPTION_REINSTATED_CAMPAIGN
        )

        recipients = call_args[1]["recipients"]
        self.assertEqual(len(recipients), 2)

        trigger_props = call_args[1]["trigger_properties"]
        self.assertIn("enterprise_admin_portal_url", trigger_props)
        self.assertEqual(
            trigger_props["enterprise_admin_portal_url"],
            f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/test-enterprise'
        )
        self.assertEqual(trigger_props["product_type"], "teams")
        self.assertEqual(trigger_props["product_type_display"], "Teams")

    @mock.patch(
        "enterprise_access.apps.customer_billing.tasks.BrazeApiClient"
    )
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_reinstatement_email_braze_exception(
        self, mock_lms_client, mock_braze_client
    ):
        """Test that Braze API exception is raised and logged."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [
                {"email": "admin1@example.com", "lms_user_id": 123},
            ]
        }

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.return_value = {
            "external_user_id": "123"
        }
        mock_braze_instance.send_campaign_message.side_effect = Exception(
            "Braze API error"
        )

        with self.assertRaises(Exception) as context:
            send_trial_reinstatement_email_task(
                checkout_intent_id=self.checkout_intent.id,
            )

        self.assertIn("Braze API error", str(context.exception))

    @mock.patch(
        "enterprise_access.apps.customer_billing.tasks.BrazeApiClient"
    )
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_reinstatement_email_no_admin_users(
        self, mock_lms_client, mock_braze_client
    ):
        """Test that exception is raised when no admin users are found."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": []
        }

        with self.assertRaisesRegex(Exception, 'No admin users'):
            send_trial_reinstatement_email_task(
                checkout_intent_id=self.checkout_intent.id,
            )

        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch('enterprise_access.apps.customer_billing.tasks.send_campaign_message')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.prepare_admin_braze_recipients')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_enterprise_admins')
    @mock.patch('enterprise_access.apps.customer_billing.tasks._get_checkout_intent_with_product')
    def test_reinstatement_uses_checkout_helper(
        self, mock_get_checkout_intent, mock_get_admins, mock_prepare, mock_send_campaign
    ):
        """Ensure the task fetches the CheckoutIntent via the helper function."""
        mock_checkout = mock.Mock()
        mock_checkout.enterprise_slug = 'test-enterprise'
        mock_checkout.enterprise_name = 'Test Enterprise'
        mock_get_checkout_intent.return_value = mock_checkout

        mock_get_admins.return_value = [{'email': 'admin@test.com', 'lms_user_id': 1}]
        mock_prepare.return_value = [{'external_user_id': 'braze_1'}]

        # Patch BrazeApiClient instantiation to avoid requiring real settings
        with mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient') as mock_braze_client:
            mock_braze_client.return_value = mock.Mock()
            send_trial_reinstatement_email_task(checkout_intent_id=42)

        mock_get_checkout_intent.assert_called_once_with(42)
        mock_send_campaign.assert_called_once()


class TestSendPaidReinstatementEmailTask(TestCase):
    """Tests for send_paid_reinstatement_email_task."""

    def setUp(self):
        """Set up test data."""
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=self.user,
            slug="test-enterprise",
            name="Test Enterprise",
            quantity=10,
        )
        self.checkout_intent.stripe_customer_id = "cus_test_123"
        self.checkout_intent.save()

    @mock.patch(
        "enterprise_access.apps.customer_billing.tasks.BrazeApiClient"
    )
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_paid_reinstatement_email_success(
        self, mock_lms_client, mock_braze_client
    ):
        """Test successful paid reinstatement email send."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [
                {"email": "admin1@example.com", "lms_user_id": 123},
                {"email": "admin2@example.com", "lms_user_id": 456},
            ]
        }

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.side_effect = [
            {"external_user_id": "123"},
            {"external_user_id": "456"},
        ]

        send_paid_reinstatement_email_task(
            checkout_intent_id=self.checkout_intent.id,
        )

        mock_braze_instance.send_campaign_message.assert_called_once()
        call_args = mock_braze_instance.send_campaign_message.call_args
        self.assertEqual(
            call_args[0][0], settings.BRAZE_ENTERPRISE_SSP_PAID_SUBSCRIPTION_REINSTATED_CAMPAIGN
        )

        recipients = call_args[1]["recipients"]
        self.assertEqual(len(recipients), 2)

        trigger_props = call_args[1]["trigger_properties"]
        self.assertIn("enterprise_admin_portal_url", trigger_props)
        self.assertEqual(
            trigger_props["enterprise_admin_portal_url"],
            f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/test-enterprise'
        )
        self.assertEqual(trigger_props["product_type"], "teams")
        self.assertEqual(trigger_props["product_type_display"], "Teams")

    @mock.patch(
        "enterprise_access.apps.customer_billing.tasks.BrazeApiClient"
    )
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_paid_reinstatement_email_no_admin_users(
        self, mock_lms_client, mock_braze_client
    ):
        """Test that exception is raised when no admin users are found."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": []
        }

        with self.assertRaisesRegex(Exception, 'No admin users'):
            send_paid_reinstatement_email_task(
                checkout_intent_id=self.checkout_intent.id,
            )

        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch('enterprise_access.apps.customer_billing.tasks.send_campaign_message')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.prepare_admin_braze_recipients')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_enterprise_admins')
    @mock.patch('enterprise_access.apps.customer_billing.tasks._get_checkout_intent_with_product')
    def test_paid_reinstatement_uses_checkout_helper(
        self, mock_get_checkout_intent, mock_get_admins, mock_prepare, mock_send_campaign
    ):
        """Ensure the task fetches the CheckoutIntent via the helper function."""
        mock_checkout = mock.Mock()
        mock_checkout.enterprise_slug = 'test-enterprise'
        mock_checkout.enterprise_name = 'Test Enterprise'
        mock_get_checkout_intent.return_value = mock_checkout

        mock_get_admins.return_value = [{'email': 'admin@test.com', 'lms_user_id': 1}]
        mock_prepare.return_value = [{'external_user_id': 'braze_1'}]

        with mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient') as mock_braze_client:
            mock_braze_client.return_value = mock.Mock()
            send_paid_reinstatement_email_task(checkout_intent_id=42)

        mock_get_checkout_intent.assert_called_once_with(42)
        mock_send_campaign.assert_called_once()


class TestSendEnterpriseProvisionSignupConfirmationEmail(TestCase):
    """
    Tests for send_enterprise_provision_signup_confirmation_email task.
    """
    def setUp(self):
        super().setUp()
        self.trial_start = timezone.make_aware(datetime(2025, 1, 1))
        self.trial_end = timezone.make_aware(datetime(2026, 1, 1))
        self.customer_name = 'Test User'
        self.test_data = {
            'subscription_start_date': self.trial_start,
            'subscription_end_date': self.trial_end,
            'number_of_licenses': 100,
            'activation_link': f"{settings.LMS_URL}/activate/some-activation-key",
            'organization_name': 'Test Corp',
            'enterprise_slug': 'test-corp',
        }
        self.mock_subscription = {
            'trial_start': int(self.trial_start.timestamp()),
            'trial_end': int(self.trial_end.timestamp()),
            'plan': {
                'amount': 10000  # $100.00 in cents
            }
        }
        self.mock_admin_users = [
            {
                'email': 'admin1@test.com',
                'lms_user_id': 1,
            },
            {
                'email': 'admin2@test.com',
                'lms_user_id': 2,
            }
        ]
        self.expected_braze_properties = {
            'subscription_start_date': 'Jan 01, 2025',
            'subscription_end_date': 'Jan 01, 2026',
            'number_of_licenses': 100,
            'organization': 'Test Corp',
            'activation_link': f"{settings.LMS_URL}/activate/some-activation-key",
            'enterprise_admin_portal_url': f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/test-corp/admin/subscriptions',
            'trial_start_datetime': format_datetime_obj(self.trial_start, output_pattern=BRAZE_TIMESTAMP_FORMAT),
            'trial_end_datetime': format_datetime_obj(self.trial_end, output_pattern=BRAZE_TIMESTAMP_FORMAT),
            'plan_amount': 100.00,
            'plan_amount_formatted': '$100',
            'total_amount': 100.00 * 100,
            'total_amount_formatted': '$10,000',
        }

    @mock.patch('enterprise_access.apps.customer_billing.tasks.validate_trial_subscription')
    def test_no_valid_trial_subscription(self, mock_validate_trial):
        """
        Test that task exits early when no valid trial subscription exists.
        """
        mock_validate_trial.return_value = (False, None)
        send_enterprise_provision_signup_confirmation_email(**self.test_data)
        mock_validate_trial.assert_called_once_with(self.test_data['enterprise_slug'])

    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.validate_trial_subscription')
    def test_no_admin_users(self, mock_validate_trial, mock_lms_client, mock_braze_client):
        """
        Test that task exits when no admin users are found.
        """
        mock_validate_trial.return_value = (True, self.mock_subscription)
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': []
        }

        with self.assertRaisesRegex(Exception, 'No admin users'):
            send_enterprise_provision_signup_confirmation_email(**self.test_data)

        mock_validate_trial.assert_called_once_with(self.test_data['enterprise_slug'])
        mock_lms_client.return_value.get_enterprise_customer_data.assert_called_once_with(
            enterprise_customer_slug=self.test_data['enterprise_slug']
        )
        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.validate_trial_subscription')
    def test_successful_email_send(self, mock_validate_trial, mock_lms_client, mock_braze_client):
        """
        Test successful email sending to multiple admin users.
        """
        mock_validate_trial.return_value = (True, self.mock_subscription)
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }

        mock_braze = mock_braze_client.return_value
        braze_recipients = []
        actual_calls = []

        def create_recipient_side_effect(user_email, lms_user_id):
            actual_calls.append(mock.call(user_email=user_email, lms_user_id=lms_user_id))
            recipient = {'external_id': f'braze_{lms_user_id}'}
            braze_recipients.append(recipient)
            return recipient
        mock_braze.create_braze_recipient.side_effect = create_recipient_side_effect
        send_enterprise_provision_signup_confirmation_email(**self.test_data)
        expected_calls = [
            mock.call(user_email=admin['email'], lms_user_id=admin.get('lms_user_id'))
            for admin in self.mock_admin_users
        ]
        mock_validate_trial.assert_called_once_with(self.test_data['enterprise_slug'])
        mock_lms_client.return_value.get_enterprise_customer_data.assert_called_once_with(
            enterprise_customer_slug=self.test_data['enterprise_slug']
        )
        mock_braze.create_braze_recipient.assert_has_calls(expected_calls, any_order=True)
        self.assertEqual(mock_braze.create_braze_recipient.call_count, len(self.mock_admin_users))
        mock_braze.send_campaign_message.assert_called_once_with(
            settings.BRAZE_ENTERPRISE_PROVISION_SIGNUP_CONFIRMATION_CAMPAIGN,
            recipients=braze_recipients,
            trigger_properties=self.expected_braze_properties,
        )

    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.validate_trial_subscription')
    def test_braze_campaign_send_failure(self, mock_validate_trial, mock_lms_client, mock_braze_client):
        """
        Test that Braze campaign sending failures raise exceptions.
        """
        mock_validate_trial.return_value = (True, self.mock_subscription)
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }
        mock_braze = mock_braze_client.return_value
        mock_braze.create_braze_recipient.side_effect = [
            {'external_id': 'braze1'},
            {'external_id': 'braze2'},
        ]
        mock_braze.send_campaign_message.side_effect = Exception("Braze Campaign Error")
        with self.assertRaises(Exception) as context:
            send_enterprise_provision_signup_confirmation_email(**self.test_data)

        self.assertEqual(str(context.exception), "Braze Campaign Error")

    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.validate_trial_subscription')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_campaign_id')
    @mock.patch('enterprise_access.apps.customer_billing.tasks._get_checkout_intent_with_product')
    def test_uses_explicit_checkout_intent_when_provided(
        self,
        mock_get_checkout_intent,
        mock_get_campaign_id,
        mock_validate_trial,
        mock_lms_client,
        mock_braze_client,
    ):
        """When checkout_intent_id is provided, the task uses that exact intent for product selection."""
        mock_validate_trial.return_value = (True, self.mock_subscription)
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }
        mock_braze = mock_braze_client.return_value
        mock_braze.create_braze_recipient.side_effect = [
            {'external_id': 'braze1'},
            {'external_id': 'braze2'},
        ]

        ssp_product = mock.Mock()
        checkout_intent = mock.Mock()
        checkout_intent.ssp_product = ssp_product
        mock_get_checkout_intent.return_value = checkout_intent
        mock_get_campaign_id.return_value = 'campaign-id'

        send_enterprise_provision_signup_confirmation_email(
            **self.test_data,
            checkout_intent_id=42,
        )

        mock_get_checkout_intent.assert_called_once_with(42)
        mock_get_campaign_id.assert_called_once_with('signup_confirmation', ssp_product)
        mock_braze.send_campaign_message.assert_called_once_with(
            'campaign-id',
            recipients=mock.ANY,
            trigger_properties=mock.ANY,
        )

    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.validate_trial_subscription')
    def test_uses_checkout_intent_ssp_product_when_present(
        self, mock_validate_trial, mock_lms_client, mock_braze_client
    ):
        """The task resolves the latest CheckoutIntent once and uses its SspProduct."""
        mock_validate_trial.return_value = (True, self.mock_subscription)
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }
        mock_braze = mock_braze_client.return_value
        mock_braze.create_braze_recipient.side_effect = [
            {'external_id': 'braze1'}, {'external_id': 'braze2'}
        ]

        ssp_product = SspProduct.objects.create(
            slug='essentials-signup-lookup',
            stripe_price_lookup_key='essentials_signup_lookup_key',
            catalog_query_uuid=uuid4(),
            is_active=True,
        )
        user = UserFactory()
        user.first_name = 'Test'
        user.last_name = 'User'
        user.save()
        intent = CheckoutIntent.create_intent(user=user, slug='test-corp', name='Test Corp', quantity=1)
        intent.ssp_product = ssp_product
        intent.save()

        send_enterprise_provision_signup_confirmation_email(**self.test_data)

        mock_braze.send_campaign_message.assert_called_once_with(
            settings.BRAZE_ENTERPRISE_PROVISION_SIGNUP_CONFIRMATION_CAMPAIGN,
            recipients=mock.ANY,
            trigger_properties=mock.ANY,
        )
        trigger_properties = mock_braze.send_campaign_message.call_args.kwargs['trigger_properties']
        self.assertEqual(trigger_properties['customer_name'], 'Test User')

    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.validate_trial_subscription')
    def test_omits_customer_name_when_checkout_intent_is_missing(
        self,
        mock_validate_trial,
        mock_lms_client,
        mock_braze_client,
    ):
        """The task omits customer_name when no checkout intent can be resolved."""
        mock_validate_trial.return_value = (True, self.mock_subscription)
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }
        mock_braze = mock_braze_client.return_value
        mock_braze.create_braze_recipient.side_effect = [
            {'external_id': 'braze1'}, {'external_id': 'braze2'}
        ]

        with mock.patch(
            'enterprise_access.apps.customer_billing.tasks._get_latest_checkout_intent_for_enterprise_slug',
            return_value=None,
        ):
            send_enterprise_provision_signup_confirmation_email(**self.test_data)

        trigger_properties = mock_braze.send_campaign_message.call_args.kwargs['trigger_properties']
        self.assertNotIn('customer_name', trigger_properties)


class TestSendPaymentReceiptEmail(TestCase):
    """
    Tests for send_payment_receipt_email task.
    """
    def setUp(self):
        super().setUp()
        self.user = UserFactory(email='hello@world.com')
        self.checkout_intent = CheckoutIntent.create_intent(
            user=self.user,
            slug="test-enterprise",
            name="Test Enterprise",
            quantity=5,
        )
        self.checkout_intent.stripe_customer_id = "cus_test_123"
        self.checkout_intent.save()

        self.invoice_id = 'in_1SNvVOQ60jNALKNUMk8TZucs'
        self.invoice_number = 'MYSHOP-0001'
        self.payment_intent_id = 'pi_test_payment_intent_123'
        self.payment_method_id = 'pm_test_payment_method_456'
        self.mock_invoice_data = {
            'id': self.invoice_id,
            'number': self.invoice_number,
            'created': 1761829387,
            'payment_intent': self.payment_intent_id,  # This is a string ID, not an object
        }
        self.mock_payment_intent = AttrDict.wrap({
            'id': self.payment_intent_id,
            'payment_method': self.payment_method_id,
        })
        self.mock_payment_method = AttrDict.wrap({
            'id': self.payment_method_id,
            'card': {
                'brand': 'visa',
                'last4': '4242'
            },
            'billing_details': {
                'name': 'Test User',
                'address': {
                    'line1': '123 Test St',
                    'line2': 'Suite 100',
                    'city': 'Test City',
                    'state': 'TS',
                    'postal_code': '12345',
                    'country': 'US'
                }
            }
        })
        self.mock_admin_users = [
            {
                'email': 'admin1@test.com',
                'lms_user_id': 1,
            },
            {
                'email': 'admin2@test.com',
                'lms_user_id': 2,
            }
        ]
        self.enterprise_customer_name = 'Test Enterprise'
        self.enterprise_slug = 'test-enterprise'

        # Create StripeEventData and StripeEventSummary for the invoice
        self.stripe_event_data = StripeEventData.objects.create(
            event_id="evt_test_payment_receipt",
            event_type="invoice.paid",
            checkout_intent=self.checkout_intent,
            data={'created': 1700000000},
        )
        # The post_save signal tries to auto-create StripeEventSummary but fails silently
        # when the event data lacks a Stripe object payload. Create it directly here.
        self.invoice_summary, _ = StripeEventSummary.objects.get_or_create(
            stripe_event_data=self.stripe_event_data,
            defaults={
                'event_id': self.stripe_event_data.event_id,
                'event_type': self.stripe_event_data.event_type,
                'stripe_event_created_at': datetime.fromtimestamp(1700000000, tz=dt_timezone.utc),
                'checkout_intent': self.checkout_intent,
                'stripe_invoice_id': self.invoice_id,
                'invoice_amount_paid': 198000,  # $1,980.00 (5 licenses * $396.00)
                'invoice_unit_amount': 39600,   # $396.00 per license
                'invoice_quantity': 5,
                'invoice_currency': 'usd',
            },
        )

    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_method')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_intent')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.format_datetime_obj')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    def test_successful_payment_receipt_email(
        self, mock_lms_client, mock_braze_client, mock_format_datetime,
        mock_get_payment_intent, mock_get_payment_method
    ):
        """
        Test successful payment receipt email sending.
        """
        # Mock the date formatting function
        mock_format_datetime.return_value = '03 November 2025'

        # Mock Stripe API calls
        mock_get_payment_intent.return_value = self.mock_payment_intent
        mock_get_payment_method.return_value = self.mock_payment_method

        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }

        mock_braze = mock_braze_client.return_value
        braze_recipients = []
        actual_calls = []

        def create_recipient_side_effect(user_email, lms_user_id):
            actual_calls.append(mock.call(user_email=user_email, lms_user_id=lms_user_id))
            recipient = {'external_id': f'braze_{lms_user_id}'}
            braze_recipients.append(recipient)
            return recipient
        mock_braze.create_braze_recipient.side_effect = create_recipient_side_effect

        # Call the task
        send_payment_receipt_email(
            invoice_id=self.invoice_id,
            invoice_data=self.mock_invoice_data,
            enterprise_customer_name=self.enterprise_customer_name,
            enterprise_slug=self.enterprise_slug,
        )

        # Verify Stripe API calls
        mock_get_payment_intent.assert_called_once_with(self.payment_intent_id)
        mock_get_payment_method.assert_called_once_with(self.payment_method_id)

        # Verify LMS API was called to get admin users
        mock_lms_client.return_value.get_enterprise_customer_data.assert_called_once_with(
            enterprise_customer_slug=self.enterprise_slug
        )

        # Verify Braze recipients were created for each admin
        expected_recipient_calls = [
            mock.call(user_email=admin['email'], lms_user_id=admin.get('lms_user_id'))
            for admin in self.mock_admin_users
        ]
        mock_braze.create_braze_recipient.assert_has_calls(expected_recipient_calls, any_order=True)

        # Verify the campaign was sent with correct properties
        # Note: total_paid_amount comes from invoice_summary.invoice_amount_paid (198000 cents = $1980.00)
        # price_per_license comes from invoice_summary.invoice_unit_amount (39600 cents = $396.00)
        expected_properties = {
            'product_slug': settings.SSP_DEFAULT_PRODUCT_SLUG,
            'product_key': settings.SSP_DEFAULT_PRODUCT_SLUG,
            'total_paid_amount': 1980.0,  # $396.00 * 5 licenses = $1,980.00
            'date_paid': '03 November 2025',  # Based on mock timestamp
            'payment_method': 'visa - 4242',
            'license_count': 5,
            'price_per_license': 396.0,
            'total_paid_amount_formatted': '$1,980',
            'amount_paid_formatted': '$1,980',
            'price_per_license_formatted': '$396/license',
            'price_per_license_display': '$396/license',
            'total_formatted': '$1,980',
            'customer_name': 'Test User',
            'organization': 'Test Enterprise',
            'billing_address': '123 Test St\nSuite 100\nTest City, TS 12345\nUS',
            'enterprise_admin_portal_url': f'{settings.ENTERPRISE_ADMIN_PORTAL_URL}/test-enterprise',
            'receipt_number': self.invoice_number,
        }

        mock_braze.send_campaign_message.assert_called_once_with(
            settings.BRAZE_ENTERPRISE_PROVISION_PAYMENT_RECEIPT_CAMPAIGN,
            recipients=braze_recipients,
            trigger_properties=expected_properties,
        )
        # ensure the actual properties are JSON-serializable
        actual_trigger_properties = mock_braze.send_campaign_message.call_args_list[0][1]['trigger_properties']
        json.dumps(actual_trigger_properties)

    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_method')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_intent')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.format_datetime_obj')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    def test_receipt_number_falls_back_to_invoice_id_when_number_missing(
        self, mock_lms_client, mock_braze_client, mock_format_datetime,
        mock_get_payment_intent, mock_get_payment_method
    ):
        """
        Test that receipt_number falls back to invoice_id when invoice_data has no 'number'.
        """
        mock_format_datetime.return_value = '03 November 2025'
        mock_get_payment_intent.return_value = self.mock_payment_intent
        mock_get_payment_method.return_value = self.mock_payment_method
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }
        mock_braze = mock_braze_client.return_value
        mock_braze.create_braze_recipient.side_effect = (
            lambda user_email, lms_user_id: {'external_id': f'braze_{lms_user_id}'}
        )

        invoice_data_without_number = dict(self.mock_invoice_data)
        invoice_data_without_number.pop('number')

        send_payment_receipt_email(
            invoice_id=self.invoice_id,
            invoice_data=invoice_data_without_number,
            enterprise_customer_name=self.enterprise_customer_name,
            enterprise_slug=self.enterprise_slug,
        )

        actual_properties = mock_braze.send_campaign_message.call_args.kwargs['trigger_properties']
        self.assertEqual(actual_properties['receipt_number'], self.invoice_id)

    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_method')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_intent')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    def test_payment_receipt_no_admin_users(
        self, mock_lms_client, mock_braze_client, mock_get_payment_intent, mock_get_payment_method
    ):
        """
        Test that exception is not raised when no admin users are found, and instead the email is
        sent to the email address of the CheckoutIntent user.
        """
        # Mock Stripe API calls
        mock_get_payment_intent.return_value = self.mock_payment_intent
        mock_get_payment_method.return_value = self.mock_payment_method

        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': []
        }
        mock_braze = mock_braze_client.return_value

        send_payment_receipt_email(
            invoice_id=self.invoice_id,
            invoice_data=self.mock_invoice_data,
            enterprise_customer_name=self.enterprise_customer_name,
            enterprise_slug=self.enterprise_slug,
        )

        mock_braze.create_braze_recipient.assert_called_once_with(
            user_email=self.checkout_intent.user.email,
            lms_user_id=self.checkout_intent.user.lms_user_id,
        )
        mock_lms_client.return_value.get_enterprise_customer_data.assert_called_once()
        mock_braze_client.return_value.send_campaign_message.assert_called_once_with(
            settings.BRAZE_ENTERPRISE_PROVISION_PAYMENT_RECEIPT_CAMPAIGN,
            recipients=[mock_braze.create_braze_recipient.return_value],
            trigger_properties=mock.ANY,
        )

    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_method')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_intent')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    def test_payment_receipt_braze_recipient_error(
        self, mock_lms_client, mock_braze_client, mock_get_payment_intent, mock_get_payment_method
    ):
        """
        Test handling of Braze recipient creation errors.
        """
        # Mock Stripe API calls
        mock_get_payment_intent.return_value = self.mock_payment_intent
        mock_get_payment_method.return_value = self.mock_payment_method

        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }

        # Make first recipient creation fail, second one succeed
        mock_braze = mock_braze_client.return_value
        mock_braze.create_braze_recipient.side_effect = [
            Exception("Failed to create recipient"),
            {'external_id': 'braze_2'}
        ]

        send_payment_receipt_email(
            invoice_id=self.invoice_id,
            invoice_data=self.mock_invoice_data,
            enterprise_customer_name=self.enterprise_customer_name,
            enterprise_slug=self.enterprise_slug,
        )

        # Verify campaign was still sent for the successful recipient
        mock_braze.send_campaign_message.assert_called_once()
        actual_recipients = mock_braze.send_campaign_message.call_args[1]['recipients']
        self.assertEqual(len(actual_recipients), 1)
        self.assertEqual(actual_recipients[0]['external_id'], 'braze_2')

    @mock.patch('enterprise_access.apps.customer_billing.tasks.prepare_admin_braze_recipients')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    def test_no_braze_recipients_returns_early(
        self, mock_lms_client, mock_braze_client, mock_prepare
    ):
        """When all recipient creations fail, prepare returns [] and task exits before sending."""
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }
        mock_prepare.return_value = []

        send_payment_receipt_email(
            invoice_id=self.invoice_id,
            invoice_data=self.mock_invoice_data,
            enterprise_customer_name=self.enterprise_customer_name,
            enterprise_slug=self.enterprise_slug,
        )

        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_method')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_intent')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    def test_payment_receipt_no_invoice_summary(
        self, mock_lms_client, mock_braze_client, mock_get_payment_intent, mock_get_payment_method
    ):
        """
        Test that email is not sent when no invoice summary is found.
        """
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }

        # Use a different invoice ID that doesn't have a summary
        send_payment_receipt_email(
            invoice_id='in_nonexistent_invoice',
            invoice_data=self.mock_invoice_data,
            enterprise_customer_name=self.enterprise_customer_name,
            enterprise_slug=self.enterprise_slug,
        )

        # Verify Braze campaign was not sent
        mock_braze_client.return_value.send_campaign_message.assert_not_called()
        # Verify Stripe API was not called since we exit early
        mock_get_payment_intent.assert_not_called()
        mock_get_payment_method.assert_not_called()

    @mock.patch('enterprise_access.apps.customer_billing.tasks.get_stripe_payment_intent')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.BrazeApiClient')
    @mock.patch('enterprise_access.apps.customer_billing.tasks.LmsApiClient')
    def test_payment_receipt_stripe_api_error(
        self, mock_lms_client, mock_braze_client, mock_get_payment_intent
    ):
        """
        Test that Stripe API errors are handled gracefully and email is sent with default values.
        """
        # Mock Stripe API to raise an error
        mock_get_payment_intent.side_effect = stripe.StripeError("Stripe API error")

        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': self.mock_admin_users
        }

        mock_braze = mock_braze_client.return_value
        mock_braze.create_braze_recipient.side_effect = [
            {'external_id': 'braze_1'},
            {'external_id': 'braze_2'}
        ]

        send_payment_receipt_email(
            invoice_id=self.invoice_id,
            invoice_data=self.mock_invoice_data,
            enterprise_customer_name=self.enterprise_customer_name,
            enterprise_slug=self.enterprise_slug,
        )

        # Verify the campaign was still sent with default payment method values
        mock_braze.send_campaign_message.assert_called_once()
        call_args = mock_braze.send_campaign_message.call_args
        trigger_props = call_args[1]['trigger_properties']

        # Payment method should fall back to default values
        self.assertEqual(trigger_props['payment_method'], 'Card - ****')
        self.assertEqual(trigger_props['customer_name'], '')
        self.assertEqual(trigger_props['billing_address'], '')

        # Other properties should still be populated from invoice summary
        self.assertEqual(trigger_props['total_paid_amount'], 1980.0)
        self.assertEqual(trigger_props['license_count'], 5)


class TestSendTrialEndingReminderEmailTask(TestCase):
    """Tests for send_trial_ending_reminder_email_task."""

    def setUp(self):
        """Set up test data."""
        self.user = UserFactory()
        self.checkout_intent = CheckoutIntent.create_intent(
            user=self.user,
            slug="test-enterprise",
            name="Test Enterprise",
            quantity=10,
        )
        self.checkout_intent.stripe_customer_id = "cus_test_123"
        self.checkout_intent.save()

        self.mock_subscription = mock.Mock(
            id="sub_test_123",
            default_payment_method="pm_test_456",
            latest_invoice="in_test_789",
        )
        self.mock_subscription.__getitem__ = mock.Mock(return_value=mock.Mock(
            data=[
                mock.Mock(
                    current_period_end=int(datetime(2022, 1, 1).timestamp()),
                    quantity=10,
                )
            ]
        ))

    @mock.patch("enterprise_access.apps.customer_billing.tasks.stripe.PaymentMethod.retrieve")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_send_trial_ending_reminder_email_success(
        self, mock_lms_client, mock_braze_client, mock_get_subscription, mock_payment_method
    ):
        """Test successful trial ending reminder email send."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [
                {"email": "admin1@example.com", "lms_user_id": 123},
                {"email": "admin2@example.com", "lms_user_id": 456},
            ]
        }

        mock_get_subscription.return_value = self.mock_subscription

        mock_payment_method.return_value = mock.Mock(
            type="card",
            card=mock.Mock(brand="visa", last4="4242"),
        )

        stripe_event_data = StripeEventData.objects.create(
            event_id="evt_test_123",
            event_type="customer.subscription.created",
            checkout_intent=self.checkout_intent,
            data={'created': 1700000000},
        )
        StripeEventSummary.objects.get_or_create(
            stripe_event_data=stripe_event_data,
            defaults={
                'event_id': stripe_event_data.event_id,
                'event_type': stripe_event_data.event_type,
                'stripe_event_created_at': datetime.fromtimestamp(1700000000, tz=dt_timezone.utc),
                'checkout_intent': self.checkout_intent,
                'stripe_subscription_id': "sub_test_123",
                'upcoming_invoice_amount_due': 633600,
            },
        )

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.side_effect = [
            {"external_user_id": "123"},
            {"external_user_id": "456"},
        ]

        send_trial_ending_reminder_email_task(
            checkout_intent_id=self.checkout_intent.id,
        )

        mock_braze_instance.send_campaign_message.assert_called_once()
        call_args = mock_braze_instance.send_campaign_message.call_args

        self.assertEqual(
            call_args[0][0], settings.BRAZE_ENTERPRISE_PROVISION_TRIAL_ENDING_SOON_CAMPAIGN
        )

        recipients = call_args[1]["recipients"]
        self.assertEqual(len(recipients), 2)

        trigger_props = call_args[1]["trigger_properties"]
        self.assertIn("renewal_datetime", trigger_props)
        self.assertEqual(
            trigger_props["renewal_datetime"],
            format_datetime_obj(datetime(2022, 1, 1), output_pattern=BRAZE_TIMESTAMP_FORMAT),
        )
        self.assertIn("subscription_management_url", trigger_props)
        self.assertEqual(trigger_props["license_count"], 10)
        self.assertEqual(trigger_props["payment_method"], "Visa ending in 4242")
        self.assertEqual(trigger_props["total_paid_amount"], "$6,336.00 USD")

    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_checkout_intent_not_found(self, mock_lms_client, mock_get_subscription):
        """Test handling of non-existent checkout intent."""
        send_trial_ending_reminder_email_task(checkout_intent_id=99999)

        mock_lms_client.return_value.get_enterprise_customer_data.assert_not_called()
        mock_get_subscription.assert_not_called()

    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_no_admin_users_found(
        self, mock_lms_client, mock_braze_client, mock_get_subscription
    ):
        """Test when no admin users are found."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": []
        }

        with self.assertRaisesRegex(Exception, 'No admin users'):
            send_trial_ending_reminder_email_task(
                checkout_intent_id=self.checkout_intent.id,
            )

        mock_get_subscription.assert_not_called()
        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.prepare_admin_braze_recipients")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_no_braze_recipients_raises_and_retries(
        self, mock_lms_client, mock_braze_client, mock_prepare, mock_get_subscription
    ):
        """When every recipient creation fails, task should raise so Celery can retry."""
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [{'email': 'admin@example.com', 'lms_user_id': 1}]
        }
        mock_prepare.return_value = []

        with self.assertRaises(BrazeClientError):
            send_trial_ending_reminder_email_task(checkout_intent_id=self.checkout_intent.id)

        mock_get_subscription.assert_not_called()
        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_no_stripe_customer_id(
        self, mock_lms_client, mock_braze_client, mock_get_subscription
    ):
        """Test when checkout intent has no Stripe customer ID."""
        self.checkout_intent.stripe_customer_id = None
        self.checkout_intent.save()

        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [{"email": "admin@example.com", "lms_user_id": 123}]
        }

        send_trial_ending_reminder_email_task(
            checkout_intent_id=self.checkout_intent.id,
        )

        mock_get_subscription.assert_not_called()
        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_no_trialing_subscription_found(
        self, mock_lms_client, mock_braze_client, mock_get_subscription
    ):
        """Test when no trialing subscription is found."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [{"email": "admin@example.com", "lms_user_id": 123}]
        }

        mock_get_subscription.return_value = None

        send_trial_ending_reminder_email_task(
            checkout_intent_id=self.checkout_intent.id,
        )

        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_subscription_has_no_items(
        self, mock_lms_client, mock_braze_client, mock_get_subscription
    ):
        """Test when subscription has no items."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [{"email": "admin@example.com", "lms_user_id": 123}]
        }

        mock_subscription = mock.Mock(id="sub_test_123")
        mock_subscription.__getitem__ = mock.Mock(return_value=mock.Mock(data=[]))
        mock_get_subscription.return_value = mock_subscription

        send_trial_ending_reminder_email_task(
            checkout_intent_id=self.checkout_intent.id,
        )

        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch("enterprise_access.apps.customer_billing.tasks.stripe.PaymentMethod.retrieve")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_no_payment_method(
        self, mock_lms_client, mock_braze_client, mock_get_subscription, mock_payment_method
    ):
        """Test when subscription has no payment method."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [{"email": "admin@example.com", "lms_user_id": 123}]
        }

        mock_subscription = mock.Mock(
            id="sub_test_123",
            default_payment_method=None,
            latest_invoice=None,
        )
        mock_subscription.__getitem__ = mock.Mock(return_value=mock.Mock(
            data=[
                mock.Mock(
                    current_period_end=1640995200,
                    quantity=10,
                )
            ]
        ))
        mock_get_subscription.return_value = mock_subscription

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.return_value = {
            "external_user_id": "123"
        }

        send_trial_ending_reminder_email_task(
            checkout_intent_id=self.checkout_intent.id,
        )

        mock_payment_method.assert_not_called()
        mock_braze_instance.send_campaign_message.assert_called_once()
        call_args = mock_braze_instance.send_campaign_message.call_args
        trigger_props = call_args[1]["trigger_properties"]
        self.assertEqual(trigger_props["payment_method"], "")
        self.assertEqual(trigger_props["total_paid_amount"], "$0.00 USD")

    @mock.patch("enterprise_access.apps.customer_billing.tasks.stripe.PaymentMethod.retrieve")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_stripe_error_during_subscription_retrieval(
        self, mock_lms_client, mock_braze_client, mock_get_subscription, _mock_payment_method
    ):
        """Test handling of Stripe API errors."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [{"email": "admin@example.com", "lms_user_id": 123}]
        }

        mock_get_subscription.side_effect = stripe.StripeError("API error")

        send_trial_ending_reminder_email_task(
            checkout_intent_id=self.checkout_intent.id,
        )

        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch("enterprise_access.apps.customer_billing.tasks.stripe.PaymentMethod.retrieve")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_generic_exception_during_subscription_retrieval(
        self, mock_lms_client, mock_braze_client, mock_get_subscription, mock_payment_method
    ):
        """Non-Stripe exceptions during subscription detail assembly are swallowed."""
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            "admin_users": [{"email": "admin@example.com", "lms_user_id": 123}]
        }
        mock_get_subscription.return_value = self.mock_subscription
        mock_payment_method.side_effect = RuntimeError('unexpected failure')

        send_trial_ending_reminder_email_task(
            checkout_intent_id=self.checkout_intent.id,
        )

        mock_braze_client.return_value.send_campaign_message.assert_not_called()

    @mock.patch("enterprise_access.apps.customer_billing.tasks.stripe.PaymentMethod.retrieve")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_braze_exception(
        self, mock_lms_client, mock_braze_client, mock_get_subscription, mock_payment_method
    ):
        """Test that Braze API exception is raised and logged."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [{"email": "admin@example.com", "lms_user_id": 123}]
        }

        mock_get_subscription.return_value = self.mock_subscription

        mock_payment_method.return_value = mock.Mock(
            type="card",
            card=mock.Mock(brand="mastercard", last4="5555"),
        )

        stripe_event_data = StripeEventData.objects.create(
            event_id="evt_test_456",
            event_type="invoice.paid",
            checkout_intent=self.checkout_intent,
            data={'created': 1700000000},
        )
        StripeEventSummary.objects.get_or_create(
            stripe_event_data=stripe_event_data,
            defaults={
                'event_id': stripe_event_data.event_id,
                'event_type': stripe_event_data.event_type,
                'stripe_event_created_at': datetime.fromtimestamp(1700000000, tz=dt_timezone.utc),
                'checkout_intent': self.checkout_intent,
                'stripe_invoice_id': "in_test_789",
                'invoice_amount_paid': 100000,
            },
        )

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.return_value = {
            "external_user_id": "123"
        }
        mock_braze_instance.send_campaign_message.side_effect = Exception(
            "Braze API error"
        )

        with self.assertRaises(Exception) as context:
            send_trial_ending_reminder_email_task(
                checkout_intent_id=self.checkout_intent.id,
            )

        self.assertIn("Braze API error", str(context.exception))

    @mock.patch("enterprise_access.apps.customer_billing.tasks.stripe.PaymentMethod.retrieve")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_subscription_summary_without_upcoming_invoice_uses_default_total(
        self, mock_lms_client, mock_braze_client, mock_get_subscription, _mock_payment_method
    ):
        """If subscription summary exists but upcoming_invoice_amount_due is None, default total is used."""
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            "admin_users": [{"email": "admin@example.com", "lms_user_id": 123}]
        }

        mock_subscription = mock.Mock(
            id="sub_test_123",
            default_payment_method=None,
            latest_invoice="in_test_789",
        )
        mock_subscription.__getitem__ = mock.Mock(return_value=mock.Mock(
            data=[mock.Mock(current_period_end=1640995200, quantity=10)]
        ))
        mock_get_subscription.return_value = mock_subscription

        class DummySummary:
            upcoming_invoice_amount_due = None

        with mock.patch.object(StripeEventSummary, 'get_latest_subscription_created', return_value=DummySummary()):
            mock_braze_instance = mock_braze_client.return_value
            mock_braze_instance.create_braze_recipient.return_value = {"external_user_id": "123"}

            send_trial_ending_reminder_email_task(checkout_intent_id=self.checkout_intent.id)

            mock_braze_instance.send_campaign_message.assert_called_once()
            trigger_props = mock_braze_instance.send_campaign_message.call_args[1]['trigger_properties']
            self.assertEqual(trigger_props['total_paid_amount'], "$0.00 USD")

    @mock.patch("enterprise_access.apps.customer_billing.tasks.stripe.PaymentMethod.retrieve")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_trialing_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_no_invoice_summary_found(
        self, mock_lms_client, mock_braze_client, mock_get_subscription, mock_payment_method
    ):
        """Test when no invoice summary is found in database."""
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            "admin_users": [{"email": "admin@example.com", "lms_user_id": 123}]
        }

        mock_get_subscription.return_value = self.mock_subscription

        mock_payment_method.return_value = mock.Mock(
            type="card",
            card=mock.Mock(brand="amex", last4="0005"),
        )

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.return_value = {
            "external_user_id": "123"
        }

        send_trial_ending_reminder_email_task(
            checkout_intent_id=self.checkout_intent.id,
        )

        mock_braze_instance.send_campaign_message.assert_called_once()
        call_args = mock_braze_instance.send_campaign_message.call_args
        trigger_props = call_args[1]["trigger_properties"]
        self.assertEqual(trigger_props["total_paid_amount"], "$0.00 USD")


class TestSendTrialEndAndSubscriptionStartedEmailTask(TestCase):
    """
    Tests for send_trial_end_and_subscription_started_email_task.
    """

    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.CheckoutIntent")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_success_sends_to_all_admins(
        self,
        mock_lms_client,
        mock_braze_client,
        mock_checkout_intent,
        mock_get_stripe_subscription
    ):
        subscription = AttrDict.wrap({
            'id': 'sub_123',
            'quantity': 5,
            'plan': {'amount': 10000},
            'items': {
                "data": [
                    {
                        'current_period_start': 1762273481,  # 05 Dec 2025
                        'current_period_end': 1793809481,  # 05 Dec 2026
                    }
                ]
            },
            'latest_invoice': {'hosted_invoice_url': 'https://invoice.url'},
        })
        checkout_intent_obj = mock.Mock()
        checkout_intent_obj.enterprise_name = 'Test Org'
        checkout_intent_obj.enterprise_slug = 'test-org'
        checkout_intent_obj.ssp_product = mock.Mock(
            slug='teams-yearly',
            academy_uuid=None,
            academy_title=None,
        )
        mock_checkout_intent.objects.select_related.return_value.get.return_value = checkout_intent_obj
        mock_get_stripe_subscription.return_value = subscription
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {
            'admin_users': [
                {'email': 'admin1@test.com'},
                {'email': 'admin2@test.com'},
            ]
        }
        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.side_effect = [
            {'external_user_id': '1'},
            {'external_user_id': '2'},
        ]
        send_trial_end_and_subscription_started_email_task('sub_123', 1)
        assert mock_braze_instance.send_campaign_message.called
        args, kwargs = mock_braze_instance.send_campaign_message.call_args
        assert args[0] == settings.BRAZE_ENTERPRISE_PROVISION_TRIAL_END_SUBSCRIPTION_STARTED_CAMPAIGN
        assert len(kwargs['recipients']) == 2
        props = kwargs['trigger_properties']
        assert props['total_license'] == 5
        assert props['billing_amount'] == '100'
        assert props['billing_amount_formatted'] == '$500'
        assert props['total_billing_amount_formatted'] == '$500'
        assert props['total_billing_amount'] == 50000
        assert 'subscription_start_period' in props
        assert 'subscription_end_period' in props
        assert 'next_payment_date' in props
        assert props['organization'] == 'Test Org'
        assert props['invoice_url'] == 'https://invoice.url'

    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.CheckoutIntent")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_no_admins_logs_and_returns(
        self,
        mock_lms_client,
        mock_braze_client,
        mock_checkout_intent,
        mock_get_stripe_subscription
    ):
        subscription = AttrDict.wrap({
            'id': 'sub_123',
            'quantity': 5,
            'plan': {'amount': 10000},
            'items': {
                "data": [
                    {
                        'current_period_start': 1762273481,  # 05 Dec 2025
                        'current_period_end': 1793809481,  # 05 Dec 2026
                    }
                ]
            },
            'latest_invoice': {'hosted_invoice_url': 'https://invoice.url'},
        })
        checkout_intent_obj = mock.Mock()
        checkout_intent_obj.enterprise_name = 'Test Org'
        checkout_intent_obj.enterprise_slug = 'test-org'
        mock_checkout_intent.objects.get.return_value = checkout_intent_obj
        mock_get_stripe_subscription.return_value = subscription
        mock_lms_instance = mock_lms_client.return_value
        mock_lms_instance.get_enterprise_customer_data.return_value = {'admin_users': []}

        with self.assertRaisesRegex(Exception, 'No admin users'):
            send_trial_end_and_subscription_started_email_task('sub_123', 1)

        assert not mock_braze_client.return_value.send_campaign_message.called

    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks._get_checkout_intent_with_product")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_no_periods_in_subscription_results_in_missing_period_fields(
        self,
        mock_lms_client,
        mock_braze_client,
        mock_get_checkout_intent,
        mock_get_stripe_subscription,
    ):
        """When subscription has no items/periods, period fields are not set."""
        subscription = AttrDict.wrap({
            'id': 'sub_123',
            'quantity': 5,
            'plan': {'amount': 10000},
            'items': {'data': []},
            'latest_invoice': None,
        })
        mock_get_stripe_subscription.return_value = subscription

        checkout_intent_obj = mock.Mock()
        checkout_intent_obj.enterprise_name = 'Test Org'
        checkout_intent_obj.enterprise_slug = 'test-org'
        checkout_intent_obj.ssp_product = mock.Mock(slug='teams-yearly', academy_uuid=None, academy_title=None)
        mock_get_checkout_intent.return_value = checkout_intent_obj

        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [
                {'email': 'admin1@test.com'},
            ]
        }

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.return_value = {'external_user_id': '1'}

        send_trial_end_and_subscription_started_email_task('sub_123', 1)

        assert mock_braze_instance.send_campaign_message.called
        args, kwargs = mock_braze_instance.send_campaign_message.call_args
        props = kwargs['trigger_properties']
        assert 'subscription_start_period' not in props
        assert 'subscription_end_period' not in props
        assert 'next_payment_date' not in props

    @mock.patch("enterprise_access.apps.customer_billing.tasks.get_stripe_subscription")
    @mock.patch("enterprise_access.apps.customer_billing.tasks._get_checkout_intent_with_product")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.BrazeApiClient")
    @mock.patch("enterprise_access.apps.customer_billing.tasks.LmsApiClient")
    def test_no_plan_amount_omits_billing_amount_fields(
        self,
        mock_lms_client,
        mock_braze_client,
        mock_get_checkout_intent,
        mock_get_stripe_subscription,
    ):
        """When the plan has no amount, billing-amount trigger properties are omitted entirely."""
        subscription = AttrDict.wrap({
            'id': 'sub_123',
            'quantity': 5,
            'plan': {'amount': 0},
            'items': {'data': []},
            'latest_invoice': None,
        })
        mock_get_stripe_subscription.return_value = subscription

        checkout_intent_obj = mock.Mock()
        checkout_intent_obj.enterprise_name = 'Test Org'
        checkout_intent_obj.enterprise_slug = 'test-org'
        checkout_intent_obj.ssp_product = mock.Mock(slug='teams-yearly', academy_uuid=None, academy_title=None)
        mock_get_checkout_intent.return_value = checkout_intent_obj

        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'admin_users': [
                {'email': 'admin1@test.com'},
            ]
        }

        mock_braze_instance = mock_braze_client.return_value
        mock_braze_instance.create_braze_recipient.return_value = {'external_user_id': '1'}

        send_trial_end_and_subscription_started_email_task('sub_123', 1)

        assert mock_braze_instance.send_campaign_message.called
        args, kwargs = mock_braze_instance.send_campaign_message.call_args
        props = kwargs['trigger_properties']
        assert 'billing_amount_formatted' not in props
        assert 'total_billing_amount' not in props
        assert 'total_billing_amount_formatted' not in props
