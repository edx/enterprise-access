"""
Tests for the reseller_activations Python API.
"""
from datetime import datetime, timezone
from itertools import permutations

import ddt
from django.test import TestCase

from enterprise_access.apps.reseller_activations.api import (
    BillTransaction,
    cohort_month_for,
    normalize_uhc_event_type,
    record_uhc_event
)
from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent, ResellerOrderItem
from enterprise_access.apps.reseller_activations.tests.factories import ResellerOrderItemFactory, uhc_bill_payload

VENDOR_ID = 'vendor_id'
ORDER_ITEM_ID = 'order-item-id'
EFID = 'member-efid-1234567890'
OCT_23 = datetime(2024, 10, 23, 20, 21, 19, tzinfo=timezone.utc)
NOV_02 = datetime(2024, 11, 2, 8, 0, tzinfo=timezone.utc)
JAN_2026 = datetime(2026, 1, 31, 20, 21, 19, tzinfo=timezone.utc)
JAN_2027 = datetime(2027, 1, 31, 20, 21, 19, tzinfo=timezone.utc)


def bill(purchase_at=OCT_23, service_valid_until=JAN_2026, efid=EFID, product_id='vendor_product_id'):
    return BillTransaction(
        order_item_id=ORDER_ITEM_ID,
        product_id=product_id,
        efid=efid,
        purchase_at=purchase_at,
        service_valid_until=service_valid_until,
    )


def record(event_id, bill_transaction=None):
    return record_uhc_event(
        event_id=event_id,
        event_type='uhc.uhcstore.transaction.external.v1',
        vendor_id=VENDOR_ID,
        event_time=OCT_23,
        payload=uhc_bill_payload(event_id=event_id),
        bill=bill_transaction,
    )


@ddt.ddt
class HelperTests(TestCase):
    """
    Tests for normalize_uhc_event_type() and cohort_month_for().
    """

    @ddt.data(
        ('uhc.uhcstore.transaction.external.v1', ('uhc.uhcstore.transaction.external.v1', False)),
        ('hc.uhcstore.transaction.external.v1', ('uhc.uhcstore.transaction.external.v1', True)),
        (' UHC.UhcStore.Subscription.External.v1 ', ('uhc.uhcstore.subscription.external.v1', False)),
        ('other.type', ('other.type', False)),
    )
    @ddt.unpack
    def test_normalize_uhc_event_type(self, event_type, expected):
        self.assertEqual(normalize_uhc_event_type(event_type), expected)

    @ddt.data(
        (OCT_23, '2024-10'),
        # The cohort is the month in UTC, whatever zone the date was sent in.
        (datetime.fromisoformat('2024-10-31T22:00:00-05:00'), '2024-11'),
    )
    @ddt.unpack
    def test_cohort_month_for(self, purchase_at, expected):
        self.assertEqual(cohort_month_for(purchase_at), expected)


class RecordUhcEventTests(TestCase):
    """
    Tests for record_uhc_event().
    """

    def test_stores_the_event_and_creates_the_order_item(self):
        event, created = record('event-1', bill())

        self.assertTrue(created)
        self.assertEqual(event.payload, uhc_bill_payload(event_id='event-1'))
        item = ResellerOrderItem.objects.get()
        self.assertEqual(
            (item.vendor_id, item.order_item_id, item.efid, item.purchase_at, item.service_valid_until),
            (VENDOR_ID, ORDER_ITEM_ID, EFID, OCT_23, JAN_2026),
        )
        self.assertEqual(item.cohort_month, '2024-10')
        self.assertIsNotNone(item.first_seen_at)

    def test_an_event_without_a_bill_creates_no_order_item(self):
        _, created = record('event-1')

        self.assertTrue(created)
        self.assertEqual(ResellerInboundEvent.objects.count(), 1)
        self.assertFalse(ResellerOrderItem.objects.exists())

    def test_a_resent_event_is_stored_again_without_a_warning(self):
        first, _ = record('event-1', bill())
        with self.assertNoLogs('enterprise_access.apps.reseller_activations.api', 'WARNING'):
            resent, is_new = record('event-1', bill())

        self.assertFalse(is_new)
        self.assertNotEqual(resent.pk, first.pk)
        self.assertEqual(ResellerInboundEvent.objects.filter(event_id='event-1').count(), 2)
        self.assertEqual(ResellerOrderItem.objects.count(), 1)

    def test_a_resent_event_id_is_stored_but_does_not_change_the_order_item(self):
        record('event-1', bill())
        with self.assertLogs('enterprise_access.apps.reseller_activations.api', 'WARNING') as logs:
            event, is_new = record_uhc_event(
                event_id='event-1',
                event_type='uhc.uhcstore.transaction.external.v1',
                vendor_id=VENDOR_ID,
                event_time=OCT_23,
                payload={'different': 'content'},
                bill=bill(purchase_at=datetime(2020, 1, 1, tzinfo=timezone.utc), service_valid_until=JAN_2027),
            )

        self.assertFalse(is_new)
        # Both deliveries are kept, each as received.
        self.assertEqual(event.payload, {'different': 'content'})
        deliveries = ResellerInboundEvent.objects.filter(event_id='event-1').order_by('created')
        self.assertEqual(
            [delivery.payload for delivery in deliveries],
            [uhc_bill_payload(event_id='event-1'), {'different': 'content'}],
        )
        self.assertIn('resent event ID event-1 with different content', logs.output[0])
        # Only the first delivery was applied.
        item = ResellerOrderItem.objects.get()
        self.assertEqual((item.purchase_at, item.service_valid_until), (OCT_23, JAN_2026))

    def test_merge_keeps_the_earliest_purchase_and_latest_validity(self):
        """
        Each order of the same three BILLs gives the same order item.
        """
        bills = [
            bill(purchase_at=NOV_02, service_valid_until=JAN_2026),
            bill(purchase_at=OCT_23, service_valid_until=None),
            bill(purchase_at=NOV_02, service_valid_until=JAN_2027),
        ]
        for order in permutations(range(len(bills))):
            ResellerInboundEvent.objects.all().delete()
            ResellerOrderItem.objects.all().delete()
            for index in order:
                record(f'event-{index}', bills[index])

            item = ResellerOrderItem.objects.get()
            self.assertEqual(
                (item.purchase_at, item.cohort_month, item.service_valid_until),
                (OCT_23, '2024-10', JAN_2027),
                msg=f'delivery order {order}',
            )

    def test_merge_does_not_move_first_seen_at(self):
        record('event-1', bill(purchase_at=NOV_02))
        first_seen_at = ResellerOrderItem.objects.get().first_seen_at

        record('event-2', bill(purchase_at=OCT_23))

        self.assertEqual(ResellerOrderItem.objects.get().first_seen_at, first_seen_at)

    def test_a_bill_for_another_members_order_item_is_not_applied(self):
        existing = ResellerOrderItemFactory(
            vendor_id=VENDOR_ID, order_item_id=ORDER_ITEM_ID, efid='another-member', purchase_at=NOV_02,
        )

        with self.assertLogs('enterprise_access.apps.reseller_activations.api', 'ERROR') as logs:
            _, created = record('event-1', bill(purchase_at=OCT_23, service_valid_until=JAN_2027))

        self.assertTrue(created)
        self.assertIn('[Reseller events ALERT]', logs.output[0])
        self.assertNotIn(EFID, logs.output[0])
        existing.refresh_from_db()
        self.assertEqual((existing.efid, existing.purchase_at), ('another-member', NOV_02))
