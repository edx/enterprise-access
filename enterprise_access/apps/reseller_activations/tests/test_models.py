"""
Tests for the reseller_activations models.
"""
import ddt
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection
from django.test import TestCase, TransactionTestCase

from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent
from enterprise_access.apps.reseller_activations.tests.factories import (
    ResellerInboundEventFactory,
    ResellerOrderItemFactory,
    uhc_bill_payload
)

TABLES = {
    'reseller_activations_resellerinboundevent',
    'reseller_activations_resellerorderitem',
}


class MigrationTests(TransactionTestCase):
    """
    ``migrate reseller_activations zero`` removes exactly this app's tables, and migrating again restores them.
    """

    def tables(self):
        return set(connection.introspection.table_names()) & TABLES

    def test_migrate_to_zero_and_back(self):
        self.assertEqual(self.tables(), TABLES)
        call_command('migrate', 'reseller_activations', 'zero', verbosity=0)
        self.assertEqual(self.tables(), set())
        call_command('migrate', 'reseller_activations', verbosity=0)
        self.assertEqual(self.tables(), TABLES)


class ResellerInboundEventTests(TestCase):
    """
    Tests for ResellerInboundEvent.
    """

    def test_stores_the_payload_as_received(self):
        payload = uhc_bill_payload()
        event = ResellerInboundEventFactory(event_id=payload['id'], payload=payload)
        event.refresh_from_db()
        self.assertEqual(event.payload, payload)
        # Kept as sent, trailing space included.
        self.assertEqual(event.payload['data']['serviceValidUntil'], '2026-01-31T20:21:19Z ')

    def test_an_event_id_is_stored_once(self):
        event = ResellerInboundEventFactory()
        with self.assertRaises(IntegrityError):
            ResellerInboundEventFactory(event_id=event.event_id)

    def test_get_or_create_by_event_id_is_idempotent(self):
        payload = uhc_bill_payload()
        defaults = {
            'event_type': payload['type'],
            'vendor_id': payload['vendorId'],
            'event_time': '2024-12-20T19:53:09Z',
            'payload': payload,
        }
        _, created = ResellerInboundEvent.objects.get_or_create(event_id=payload['id'], defaults=defaults)
        _, created_again = ResellerInboundEvent.objects.get_or_create(event_id=payload['id'], defaults=defaults)
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(ResellerInboundEvent.objects.count(), 1)

    def test_str_leaves_out_the_efid(self):
        event = ResellerInboundEventFactory(event_id='test-id')
        self.assertEqual(str(event), 'hc.uhcstore.transaction.external.v1:test-id')


@ddt.ddt
class ResellerOrderItemTests(TestCase):
    """
    Tests for ResellerOrderItem.
    """

    def test_an_order_item_is_unique_per_vendor(self):
        item = ResellerOrderItemFactory()
        with self.assertRaises(IntegrityError):
            ResellerOrderItemFactory(vendor_id=item.vendor_id, order_item_id=item.order_item_id)

    def test_vendors_can_share_an_order_item_id(self):
        item = ResellerOrderItemFactory(vendor_id='vendor-a')
        ResellerOrderItemFactory(vendor_id='vendor-b', order_item_id=item.order_item_id)

    def test_service_valid_until_is_optional(self):
        ResellerOrderItemFactory(service_valid_until=None).full_clean()

    @ddt.data('2024-01', '2024-10', '2024-12')
    def test_clean_accepts_a_cohort_month(self, cohort_month):
        ResellerOrderItemFactory.build(cohort_month=cohort_month).full_clean()

    @ddt.data('2024-00', '2024-13', '2024-1', '24-10', '2024/10', '2024-10-23')
    def test_clean_rejects_a_malformed_cohort_month(self, cohort_month):
        item = ResellerOrderItemFactory.build(cohort_month=cohort_month)
        with self.assertRaises(ValidationError) as context:
            item.full_clean()
        self.assertIn('cohort_month', context.exception.message_dict)

    def test_str_leaves_out_the_efid(self):
        item = ResellerOrderItemFactory(vendor_id='vendor_id', order_item_id='order-item-id')
        self.assertEqual(str(item), 'vendor_id:order-item-id')
