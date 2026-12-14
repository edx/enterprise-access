"""
Tests for parsing UHC events.
"""
from datetime import datetime
from datetime import timezone as dt_timezone

import ddt
from django.test import SimpleTestCase

from enterprise_access.apps.reseller_activations.constants import UhcEventType
from enterprise_access.apps.reseller_activations.tests.factories import transaction_data
from enterprise_access.apps.reseller_activations.uhc_events import (
    InvalidUhcEvent,
    normalize_event_type,
    parse_event_data,
    parse_uhc_datetime
)


@ddt.ddt
class NormalizeEventTypeTests(SimpleTestCase):
    """
    Tests for normalize_event_type().
    """

    @ddt.data(
        ('uhc.uhcstore.transaction.external.v1', UhcEventType.TRANSACTION, False),
        ('  UHC.UHCStore.Transaction.External.V1 ', UhcEventType.TRANSACTION, False),
        ('hc.uhcstore.transaction.external.v1', UhcEventType.TRANSACTION, True),
        ('uhc.uhcstore.subscription.external.v1', UhcEventType.SUBSCRIPTION, False),
        ('hc.uhcstore.subscription.external.v1', UhcEventType.SUBSCRIPTION, True),
    )
    @ddt.unpack
    def test_documented_types(self, raw_type, expected_type, expected_legacy):
        self.assertEqual(normalize_event_type(raw_type), (expected_type, expected_legacy))

    @ddt.data('uhc.uhcstore.eligibility.external.v1', 'hc.uhcstore.other', 'transaction', '')
    def test_unknown_types(self, raw_type):
        with self.assertRaises(InvalidUhcEvent) as context:
            normalize_event_type(raw_type)
        self.assertEqual(context.exception.field, 'type')


@ddt.ddt
class ParseUhcDatetimeTests(SimpleTestCase):
    """
    Tests for parse_uhc_datetime().
    """

    @ddt.data(
        ('2026-12-01T10:00:00Z', datetime(2026, 12, 1, 10, tzinfo=dt_timezone.utc)),
        ('2026-12-01T05:00:00-05:00', datetime(2026, 12, 1, 10, tzinfo=dt_timezone.utc)),
        # No time zone: read as UTC until UHC answers question E2.
        ('2026-12-01T10:00:00', datetime(2026, 12, 1, 10, tzinfo=dt_timezone.utc)),
        ('2026-12-01', datetime(2026, 12, 1, tzinfo=dt_timezone.utc)),
        # The manual's examples have trailing spaces.
        ('2027-12-31   ', datetime(2027, 12, 31, tzinfo=dt_timezone.utc)),
    )
    @ddt.unpack
    def test_valid(self, value, expected):
        self.assertEqual(parse_uhc_datetime(value, 'transactionDate'), expected)

    @ddt.data('', '   ', 'yesterday', '2026-13-01', '2026-02-30', 1764583200000, None)
    def test_invalid(self, value):
        with self.assertRaises(InvalidUhcEvent) as context:
            parse_uhc_datetime(value, 'transactionDate')
        self.assertEqual(context.exception.field, 'transactionDate')


@ddt.ddt
class ParseEventDataTests(SimpleTestCase):
    """
    Tests for parse_event_data().
    """

    def test_transaction_normalized(self):
        parsed = parse_event_data(UhcEventType.TRANSACTION, transaction_data(
            order_item_id=' order-item-1 ', transaction_type=' bill ', productId=' SKU-1 ',
        ))
        self.assertEqual(parsed.order_item_id, 'order-item-1')
        self.assertEqual(parsed.product_id, 'SKU-1')
        self.assertEqual(parsed.transaction_type, 'BILL')
        self.assertEqual(parsed.transaction_id, 'txn-1')
        self.assertEqual(parsed.transaction_date, datetime(2026, 12, 1, 10, tzinfo=dt_timezone.utc))
        self.assertEqual(parsed.service_valid_until, datetime(2027, 12, 31, 23, 59, 59, tzinfo=dt_timezone.utc))

    def test_numeric_order_item_id(self):
        # The manual's examples include a numeric order item ID.
        parsed = parse_event_data(UhcEventType.TRANSACTION, transaction_data(order_item_id=54321))
        self.assertEqual(parsed.order_item_id, '54321')

    @ddt.data('REFUND', 'FAILED')
    def test_transaction_date_optional_unless_bill(self, transaction_type):
        parsed = parse_event_data(UhcEventType.TRANSACTION, transaction_data(
            transaction_type=transaction_type, transaction_date=None, service_valid_until=None,
        ))
        self.assertEqual(parsed.transaction_type, transaction_type)
        self.assertIsNone(parsed.transaction_date)
        self.assertIsNone(parsed.service_valid_until)

    @ddt.data(
        ({'order_item_id': None}, 'orderItemId'),
        ({'order_item_id': 'has spaces inside'}, 'orderItemId'),
        ({'order_item_id': 'x' * 65}, 'orderItemId'),
        ({'productId': None}, 'productId'),
        ({'productId': ''}, 'productId'),
        ({'productId': ['SKU']}, 'productId'),
        ({'transaction_type': None}, 'transactionType'),
        ({'transaction_type': 'CHARGEBACK'}, 'transactionType'),
        ({'transaction_date': None}, 'transactionDate'),
        ({'transaction_date': 'not a date'}, 'transactionDate'),
        ({'service_valid_until': 'not a date'}, 'serviceValidUntil'),
    )
    @ddt.unpack
    def test_invalid_transaction(self, overrides, field):
        with self.assertRaises(InvalidUhcEvent) as context:
            parse_event_data(UhcEventType.TRANSACTION, transaction_data(**overrides))
        self.assertEqual(context.exception.field, field)

    def test_subscription_without_order_item(self):
        parsed = parse_event_data(UhcEventType.SUBSCRIPTION, {'updateType': 'status', 'updateValue': 'canceled '})
        self.assertEqual((parsed.update_type, parsed.update_value), ('STATUS', 'CANCELED'))
        self.assertIsNone(parsed.order_item_id)

    def test_subscription_with_order_item(self):
        parsed = parse_event_data(UhcEventType.SUBSCRIPTION, {
            'updateType': 'STATUS', 'updateValue': 'ACTIVATED', 'orderItemId': 'oi-1', 'productId': 'SKU-1',
        })
        self.assertEqual((parsed.order_item_id, parsed.product_id), ('oi-1', 'SKU-1'))

    @ddt.data(
        ({'updateValue': 'ACTIVATED'}, 'updateType'),
        ({'updateType': 'STATUS'}, 'updateValue'),
        ({'updateType': 'STATUS', 'updateValue': 'PAUSED'}, 'updateValue'),
        ({'updateType': 'STATUS', 'updateValue': 'ACTIVATED', 'orderItemId': 'oi-1'}, 'orderItemId'),
    )
    @ddt.unpack
    def test_invalid_subscription(self, data, field):
        with self.assertRaises(InvalidUhcEvent) as context:
            parse_event_data(UhcEventType.SUBSCRIPTION, data)
        self.assertEqual(context.exception.field, field)

    @ddt.data(None, [], 'data')
    def test_data_not_an_object(self, data):
        with self.assertRaises(InvalidUhcEvent) as context:
            parse_event_data(UhcEventType.TRANSACTION, data)
        self.assertEqual(context.exception.field, 'data')

    def test_unknown_type(self):
        with self.assertRaises(InvalidUhcEvent) as context:
            parse_event_data('uhc.uhcstore.other.v1', {})
        self.assertEqual(context.exception.field, 'type')
