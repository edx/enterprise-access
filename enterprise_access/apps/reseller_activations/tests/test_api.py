"""
Tests for storing reseller events (tech spec §9.4, tests T-V1 and T-V2).
"""
from datetime import datetime
from datetime import timezone as dt_timezone
from unittest import mock

from django.test import TestCase

from enterprise_access.apps.reseller_activations import api
from enterprise_access.apps.reseller_activations.constants import (
    InboundEventStatus,
    OrderItemSource,
    Reseller,
    UhcEventType
)
from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent, ResellerOrderItem
from enterprise_access.apps.reseller_activations.tests.factories import (
    TEST_EFID,
    TEST_PRODUCT_ID,
    TEST_VENDOR_ID,
    ResellerInboundEventFactory,
    ResellerTenantConfigFactory,
    transaction_data
)

UTC = dt_timezone.utc


def _record(event_id='evt-1', event_time=None, data=None, event_type=UhcEventType.TRANSACTION, **overrides):
    """
    Call record_inbound_event() with a valid UHC BILL event.
    """
    kwargs = {
        'reseller': Reseller.UHC,
        'event_id': event_id,
        'event_type': event_type,
        'vendor_id': TEST_VENDOR_ID,
        'subject': TEST_EFID,
        'event_time': event_time or datetime(2026, 12, 1, 10, tzinfo=UTC),
        'data': transaction_data() if data is None else data,
    }
    kwargs.update(overrides)
    return api.record_inbound_event(**kwargs)


class RecordInboundEventTests(TestCase):
    """
    Tests for record_inbound_event().
    """

    def setUp(self):
        super().setUp()
        self.tenant = ResellerTenantConfigFactory()

    def test_stores_then_applies_after_commit(self):
        with mock.patch.object(api.apply_reseller_inbound_event_task, 'delay') as mock_delay:
            with self.captureOnCommitCallbacks() as callbacks:
                event, created = _record()
            mock_delay.assert_not_called()
            for callback in callbacks:
                callback()
        self.assertTrue(created)
        self.assertEqual(event.status, InboundEventStatus.RECEIVED)
        mock_delay.assert_called_once_with(str(event.uuid))

    def test_bill_event_creates_order_item(self):
        """T-V1."""
        with self.captureOnCommitCallbacks(execute=True):
            event, _ = _record()

        event.refresh_from_db()
        self.assertEqual(event.status, InboundEventStatus.APPLIED)
        self.assertIsNotNone(event.processed_at)
        item = event.order_item
        self.assertEqual(item.tenant, self.tenant)
        self.assertEqual((item.vendor_id, item.order_item_id, item.product_id), (
            TEST_VENDOR_ID, 'order-item-1', TEST_PRODUCT_ID,
        ))
        self.assertEqual(item.efid, TEST_EFID)
        self.assertEqual(item.sources, [OrderItemSource.EVENT])
        self.assertEqual(item.first_seen_at, event.created)
        self.assertEqual(item.purchase_at, datetime(2026, 12, 1, 10, tzinfo=UTC))
        self.assertEqual(item.service_valid_until, datetime(2027, 12, 31, 23, 59, 59, tzinfo=UTC))

    def test_duplicate_event_has_no_effect(self):
        """T-V2."""
        with self.captureOnCommitCallbacks(execute=True):
            first, _ = _record()
        with mock.patch.object(api.apply_reseller_inbound_event_task, 'delay') as mock_delay:
            with self.captureOnCommitCallbacks(execute=True):
                second, created = _record(data=transaction_data(transaction_date='2026-01-01'))

        self.assertFalse(created)
        self.assertEqual(second.pk, first.pk)
        mock_delay.assert_not_called()
        self.assertEqual(ResellerInboundEvent.objects.count(), 1)
        self.assertEqual(ResellerOrderItem.objects.get().purchase_at, datetime(2026, 12, 1, 10, tzinfo=UTC))

    def test_duplicate_of_unapplied_event_is_queued_again(self):
        with mock.patch.object(api.apply_reseller_inbound_event_task, 'delay') as mock_delay:
            with self.captureOnCommitCallbacks(execute=True):
                _record()
            with self.captureOnCommitCallbacks(execute=True):
                event, created = _record()
        self.assertFalse(created)
        self.assertEqual(mock_delay.call_args_list, [mock.call(str(event.uuid))] * 2)

    def test_same_event_id_from_another_reseller_is_separate(self):
        with mock.patch.object(api.apply_reseller_inbound_event_task, 'delay'):
            _record()
            ResellerInboundEventFactory(reseller='other', event_id='evt-1')
        self.assertEqual(ResellerInboundEvent.objects.filter(event_id='evt-1').count(), 2)
