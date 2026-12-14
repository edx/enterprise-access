"""
Test factories and payloads for the reseller_activations app.
"""
from uuid import uuid4

import factory
from django.utils import timezone
from factory.django import DjangoModelFactory

from enterprise_access.apps.reseller_activations.constants import (
    OrderItemSource,
    Reseller,
    UhcEventType,
    UhcTransactionType
)
from enterprise_access.apps.reseller_activations.models import (
    ResellerInboundEvent,
    ResellerOrderItem,
    ResellerTenantConfig
)

TEST_VENDOR_ID = 'VID-EDX-TEST'
TEST_PRODUCT_ID = 'SKU-EDX-SUBSCRIPTION'
TEST_EFID = 'efid-0000-test-member'


def transaction_data(
    order_item_id='order-item-1',
    transaction_type=UhcTransactionType.BILL,
    transaction_date='2026-12-01T10:00:00Z',
    service_valid_until='2027-12-31T23:59:59Z',
    **overrides,
):
    """
    The ``data`` object of a UHC transaction event, as UHC's manual documents it.
    """
    data = {
        'orderItemId': order_item_id,
        'productId': TEST_PRODUCT_ID,
        'transactionId': 'txn-1',
        'transactionType': transaction_type,
        'transactionDate': transaction_date,
        'serviceValidUntil': service_valid_until,
    }
    data.update(overrides)
    return {key: value for key, value in data.items() if value is not None}


def uhc_event_payload(event_id=None, event_type=UhcEventType.TRANSACTION, data=None, **overrides):
    """
    A whole UHC event as UHC would POST it.
    """
    payload = {
        'specversion': '1.0',
        'id': event_id or str(uuid4()),
        'type': event_type,
        'source': 'uhc.uhcstore',
        'vendorId': TEST_VENDOR_ID,
        'subject': TEST_EFID,
        'time': '2026-12-01T10:00:05Z',
        'data': transaction_data() if data is None else data,
    }
    payload.update(overrides)
    return {key: value for key, value in payload.items() if value is not None}


class ResellerTenantConfigFactory(DjangoModelFactory):
    """
    A UHC tenant selling TEST_PRODUCT_ID under TEST_VENDOR_ID.
    """
    class Meta:
        model = ResellerTenantConfig

    reseller = Reseller.UHC
    enterprise_customer_uuid = factory.LazyFunction(uuid4)
    vendor_id = TEST_VENDOR_ID
    product_ids = factory.LazyFunction(lambda: [TEST_PRODUCT_ID])


class ResellerOrderItemFactory(DjangoModelFactory):
    """
    An order item first seen at login.
    """
    class Meta:
        model = ResellerOrderItem

    tenant = factory.SubFactory(ResellerTenantConfigFactory)
    vendor_id = factory.SelfAttribute('tenant.vendor_id')
    order_item_id = factory.Sequence(lambda n: f'order-item-{n}')
    product_id = TEST_PRODUCT_ID
    efid = TEST_EFID
    first_seen_at = factory.LazyFunction(timezone.now)
    sources = factory.LazyFunction(lambda: [OrderItemSource.SSO])


class ResellerInboundEventFactory(DjangoModelFactory):
    """
    A stored BILL event, not applied yet.
    """
    class Meta:
        model = ResellerInboundEvent

    reseller = Reseller.UHC
    event_id = factory.LazyFunction(lambda: str(uuid4()))
    event_type = UhcEventType.TRANSACTION
    vendor_id = TEST_VENDOR_ID
    subject = TEST_EFID
    event_time = factory.LazyFunction(timezone.now)
    data = factory.LazyFunction(transaction_data)
