"""
Tests for applying reseller events and their merge rules (tech spec §9.4, tests T-V4 and T-V5).
"""
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock

import ddt
from django.test import TestCase
from django.utils import timezone

from enterprise_access.apps.reseller_activations import event_processing
from enterprise_access.apps.reseller_activations.constants import (
    ALERT_PREFIX,
    IgnoredReason,
    InboundEventStatus,
    OrderItemSource,
    UhcEventType,
    UhcTransactionType
)
from enterprise_access.apps.reseller_activations.models import ResellerOrderItem
from enterprise_access.apps.reseller_activations.tests.factories import (
    TEST_EFID,
    TEST_PRODUCT_ID,
    ResellerInboundEventFactory,
    ResellerOrderItemFactory,
    ResellerTenantConfigFactory,
    transaction_data
)

UTC = dt_timezone.utc


@ddt.ddt
class ApplyInboundEventTests(TestCase):
    """
    Tests for apply_inbound_event() and its merge rules.
    """

    def setUp(self):
        super().setUp()
        self.tenant = ResellerTenantConfigFactory()

    def _apply(self, **event_kwargs):
        event = ResellerInboundEventFactory(**event_kwargs)
        return event_processing.apply_inbound_event(event.uuid)

    def test_refund_before_bill_converges(self):
        """T-V4: events merge by field rules, so delivery order doesn't matter."""
        refund = self._apply(
            event_time=datetime(2026, 12, 20, tzinfo=UTC),
            data=transaction_data(
                transaction_type='refund ', transaction_date='2026-12-20', service_valid_until='2026-12-20 ',
            ),
        )
        bill = self._apply(
            event_time=datetime(2026, 12, 1, tzinfo=UTC),
            data=transaction_data(transaction_type='bill', transaction_date='2026-12-01'),
        )

        self.assertEqual((refund.status, bill.status), (InboundEventStatus.APPLIED,) * 2)
        item = ResellerOrderItem.objects.get()
        self.assertEqual(refund.order_item, item)
        self.assertEqual(bill.order_item, item)
        self.assertEqual(item.purchase_at, datetime(2026, 12, 1, tzinfo=UTC))
        # The refund is the later event, so its serviceValidUntil wins even though it was applied first.
        self.assertEqual(item.service_valid_until, datetime(2026, 12, 20, tzinfo=UTC))
        self.assertEqual(item.service_valid_until_event_time, datetime(2026, 12, 20, tzinfo=UTC))

    def test_purchase_at_keeps_earliest_bill(self):
        self._apply(data=transaction_data(transaction_date='2026-12-05'))
        self._apply(data=transaction_data(transaction_date='2026-12-01'))
        self._apply(data=transaction_data(transaction_date='2026-12-09'))
        self.assertEqual(ResellerOrderItem.objects.get().purchase_at, datetime(2026, 12, 1, tzinfo=UTC))

    @ddt.data(UhcTransactionType.REFUND, UhcTransactionType.FAILED)
    def test_refund_and_failed_never_set_purchase_at(self, transaction_type):
        event = self._apply(data=transaction_data(transaction_type=transaction_type))
        self.assertEqual(event.status, InboundEventStatus.APPLIED)
        self.assertIsNone(event.order_item.purchase_at)

    def test_first_seen_at_never_moves_later(self):
        item = ResellerOrderItemFactory(
            tenant=self.tenant, order_item_id='order-item-1', first_seen_at=timezone.now() - timedelta(days=3),
        )
        original_first_seen_at = item.first_seen_at
        self._apply()
        item.refresh_from_db()
        self.assertEqual(item.first_seen_at, original_first_seen_at)
        self.assertEqual(item.sources, [OrderItemSource.SSO, OrderItemSource.EVENT])

    def test_first_seen_at_moves_earlier(self):
        item = ResellerOrderItemFactory(
            tenant=self.tenant, order_item_id='order-item-1', first_seen_at=timezone.now() + timedelta(hours=1),
        )
        event = self._apply()
        item.refresh_from_db()
        self.assertEqual(item.first_seen_at, event.created)

    def test_subscription_event_without_order_item_is_recorded_only(self):
        event = self._apply(
            event_type=UhcEventType.SUBSCRIPTION, data={'updateType': 'STATUS', 'updateValue': 'CANCELED'},
        )
        self.assertEqual(event.status, InboundEventStatus.APPLIED)
        self.assertIsNone(event.order_item)
        self.assertFalse(ResellerOrderItem.objects.exists())

    def test_subscription_event_with_order_item(self):
        event = self._apply(event_type=UhcEventType.SUBSCRIPTION, data={
            'updateType': 'STATUS', 'updateValue': 'ACTIVATED',
            'orderItemId': 'order-item-1', 'productId': TEST_PRODUCT_ID,
        })
        self.assertEqual(event.status, InboundEventStatus.APPLIED)
        self.assertIsNone(event.order_item.purchase_at)

    @ddt.data(
        ({'vendor_id': 'VID-SOMEONE-ELSE'}, IgnoredReason.VENDOR_UNKNOWN),
        ({'data': transaction_data(productId='SKU-UNKNOWN')}, IgnoredReason.PRODUCT_UNKNOWN),
    )
    @ddt.unpack
    def test_unknown_vendor_or_product_is_ignored(self, event_kwargs, reason):
        """T-V5."""
        with self.assertLogs(event_processing.logger, level='ERROR') as logs:
            event = self._apply(**event_kwargs)
        self.assertEqual((event.status, event.error), (InboundEventStatus.IGNORED, reason))
        self.assertFalse(ResellerOrderItem.objects.exists())
        self.assertIn(ALERT_PREFIX, logs.output[0])
        self.assertNotIn(TEST_EFID, logs.output[0])

    def test_inactive_tenant_is_ignored(self):
        self.tenant.is_active = False
        self.tenant.save()
        event = self._apply()
        self.assertEqual((event.status, event.error), (InboundEventStatus.IGNORED, IgnoredReason.VENDOR_UNKNOWN))

    def test_product_of_second_tenant(self):
        academy_tenant = ResellerTenantConfigFactory(product_ids=['SKU-ACADEMY'])
        event = self._apply(data=transaction_data(productId='SKU-ACADEMY'))
        self.assertEqual(event.order_item.tenant, academy_tenant)

    @ddt.data(
        {'efid': 'efid-another-member'},
        {'product_id': 'SKU-OTHER'},
    )
    def test_order_item_conflict_is_ignored(self, item_overrides):
        item = ResellerOrderItemFactory(tenant=self.tenant, order_item_id='order-item-1', **item_overrides)
        with self.assertLogs(event_processing.logger, level='ERROR'):
            event = self._apply()
        self.assertEqual(
            (event.status, event.error), (InboundEventStatus.IGNORED, IgnoredReason.ORDER_ITEM_CONFLICT),
        )
        item.refresh_from_db()
        self.assertIsNone(item.purchase_at)
        self.assertEqual(item.sources, [OrderItemSource.SSO])

    def test_error_marks_event_failed(self):
        event = ResellerInboundEventFactory()
        with mock.patch.object(event_processing, '_apply_locked_event', side_effect=RuntimeError('boom')):
            self.assertIsNone(event_processing.apply_inbound_event(event.uuid))
        event.refresh_from_db()
        self.assertEqual((event.status, event.error), (InboundEventStatus.FAILED, 'RuntimeError'))
        self.assertIsNotNone(event.processed_at)

    def test_failed_event_can_be_applied_again(self):
        event = ResellerInboundEventFactory(status=InboundEventStatus.FAILED, error='RuntimeError')
        event = event_processing.apply_inbound_event(event.uuid)
        self.assertEqual((event.status, event.error), (InboundEventStatus.APPLIED, ''))

    def test_ignored_event_applies_once_product_is_configured(self):
        event = self._apply(data=transaction_data(productId='SKU-LATER'))
        self.assertEqual(event.status, InboundEventStatus.IGNORED)
        self.tenant.product_ids = [TEST_PRODUCT_ID, 'SKU-LATER']
        self.tenant.save()
        event = event_processing.apply_inbound_event(event.uuid)
        self.assertEqual((event.status, event.error), (InboundEventStatus.APPLIED, ''))

    def test_applied_event_is_not_applied_again(self):
        event = self._apply()
        with mock.patch.object(event_processing, '_apply_locked_event') as mock_apply:
            again = event_processing.apply_inbound_event(event.uuid)
        mock_apply.assert_not_called()
        self.assertEqual(again.processed_at, event.processed_at)
