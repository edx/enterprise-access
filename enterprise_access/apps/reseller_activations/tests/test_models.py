"""
Tests for the reseller_activations models.
"""
from datetime import datetime, timezone

import ddt
from django.core.management import call_command
from django.db import IntegrityError, connection
from django.db.models import ProtectedError
from django.test import TestCase, TransactionTestCase

from enterprise_access.apps.reseller_activations.constants import OrderItemStatus, Reseller, ReviewReason
from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent
from enterprise_access.apps.reseller_activations.tests.factories import (
    ResellerInboundEventFactory,
    ResellerOrderItemFactory,
    ResellerProductFactory,
    uhc_bill_payload
)

TABLES = {
    'reseller_activations_resellerproduct',
    'reseller_activations_historicalresellerproduct',
    'reseller_activations_resellerinboundevent',
    'reseller_activations_resellerorderitem',
}
NOW = datetime(2025, 1, 15, tzinfo=timezone.utc)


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


class ResellerProductTests(TestCase):
    """
    Tests for ResellerProduct.
    """

    def test_a_product_is_unique_per_reseller_and_vendor(self):
        product = ResellerProductFactory()
        with self.assertRaises(IntegrityError):
            ResellerProductFactory(product_id=product.product_id)

    def test_vendors_can_share_a_product_id(self):
        product = ResellerProductFactory(vendor_id='vendor-a')
        ResellerProductFactory(vendor_id='vendor-b', product_id=product.product_id)

    def test_changes_are_kept_in_history(self):
        product = ResellerProductFactory()
        product.plan_desired_num_licenses = 1000
        product.save()
        self.assertEqual(product.history.count(), 2)

    def test_cannot_be_deleted_while_it_has_order_items(self):
        item = ResellerOrderItemFactory()
        with self.assertRaises(ProtectedError):
            item.product.delete()

    def test_str(self):
        self.assertEqual(str(ResellerProductFactory(product_id='203269_edX-Full-Access')), 'uhc:203269_edX-Full-Access')


class ResellerInboundEventTests(TestCase):
    """
    Tests for ResellerInboundEvent.
    """

    def test_stores_the_data_as_received(self):
        data = uhc_bill_payload()['data']
        event = ResellerInboundEventFactory(data=data)
        event.refresh_from_db()
        self.assertEqual(event.data, data)
        # Kept as sent, trailing space included.
        self.assertEqual(event.data['serviceValidUntil'], '2026-01-31T20:21:19Z ')

    def test_an_event_id_is_stored_once_per_reseller(self):
        event = ResellerInboundEventFactory()
        with self.assertRaises(IntegrityError):
            ResellerInboundEventFactory(event_id=event.event_id)

    def test_get_or_create_by_event_id_is_idempotent(self):
        payload = uhc_bill_payload()
        defaults = {
            'event_type': payload['type'],
            'vendor_id': payload['vendorId'],
            'subject': payload['subject'],
            'event_time': '2024-12-20T19:53:09Z',
            'data': payload['data'],
        }
        lookup = {'reseller': Reseller.UHC, 'event_id': payload['id']}
        _, created = ResellerInboundEvent.objects.get_or_create(**lookup, defaults=defaults)
        _, created_again = ResellerInboundEvent.objects.get_or_create(**lookup, defaults=defaults)
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(ResellerInboundEvent.objects.count(), 1)

    def test_deleting_its_order_item_keeps_the_event(self):
        event = ResellerInboundEventFactory(order_item=ResellerOrderItemFactory())
        event.order_item.delete()
        event.refresh_from_db()
        self.assertIsNone(event.order_item)

    def test_str_leaves_out_the_efid(self):
        event = ResellerInboundEventFactory(event_id='test-id')
        self.assertEqual(str(event), 'uhc:test-id (received)')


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

    def test_new_items_are_paid(self):
        item = ResellerOrderItemFactory()
        self.assertEqual(item.status, OrderItemStatus.PAID)
        self.assertFalse(item.needs_review)

    @ddt.data(
        # All sales are final: refunds and cancellations never stop the license.
        (OrderItemStatus.PAID, {}, True),
        (OrderItemStatus.PAID, {'refunded_at': NOW}, True),
        (OrderItemStatus.PAID, {'canceled_at': NOW}, True),
        (OrderItemStatus.ASSIGNED, {}, False),
        (OrderItemStatus.LICENSED, {}, False),
    )
    @ddt.unpack
    def test_is_eligible_for_license(self, status, extra, expected):
        self.assertEqual(ResellerOrderItemFactory.build(status=status, **extra).is_eligible_for_license, expected)

    def test_flag_keeps_the_first_reason(self):
        item = ResellerOrderItemFactory.build()
        item.flag(ReviewReason.DUPLICATE_BILL)
        item.flag(ReviewReason.ENGAGEMENT_FAILED)
        self.assertTrue(item.needs_review)
        self.assertEqual(item.review_reason, ReviewReason.DUPLICATE_BILL)

    def test_str_leaves_out_the_efid(self):
        item = ResellerOrderItemFactory(vendor_id='vendor_id', order_item_id='order-item-id')
        self.assertEqual(str(item), 'vendor_id:order-item-id (paid)')
