"""
Factories for the reseller_activations models.
"""
from datetime import datetime, timezone
from uuid import uuid4

import factory

from enterprise_access.apps.reseller_activations.constants import Reseller
from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent, ResellerOrderItem, ResellerProduct


def uhc_bill_payload(event_id='test-id', vendor_id='vendor_id', efid='member_efid', order_item_id='order-item-id'):
    """
    A UHC Store BILL event, shaped like the ones UHC sends.
    """
    return {
        'vendorId': vendor_id,
        'type': 'hc.uhcstore.transaction.external.v1',
        'subject': efid,
        'id': event_id,
        'time': '2024-12-20T19:53:09Z',
        'data': {
            'vendorId': vendor_id,
            'productId': 'vendor_product_id',
            'orderItemId': order_item_id,
            'transactionId': 'test-transaction-id',
            'transactionType': 'BILL',
            'transactionDate': '2024-10-23T20:21:19Z',
            'serviceValidUntil': '2026-01-31T20:21:19Z ',
        },
    }


class ResellerProductFactory(factory.django.DjangoModelFactory):
    """
    A UHC product and the edX setup serving it.
    """
    class Meta:
        model = ResellerProduct

    reseller = Reseller.UHC
    vendor_id = 'vendor_id'
    product_id = factory.Sequence(lambda n: f'vendor_product_id-{n}')
    enterprise_customer_uuid = factory.LazyFunction(uuid4)
    plan_title_prefix = 'UHC Full Access'
    lms_provider_id = 'saml-uhc-full-access'


class ResellerInboundEventFactory(factory.django.DjangoModelFactory):
    """
    A stored UHC BILL event.
    """
    class Meta:
        model = ResellerInboundEvent

    reseller = Reseller.UHC
    event_id = factory.Sequence(lambda n: f'test-event-{n}')
    event_type = 'hc.uhcstore.transaction.external.v1'
    vendor_id = 'vendor_id'
    subject = 'member_efid'
    event_time = datetime(2024, 12, 20, 19, 53, 9, tzinfo=timezone.utc)
    reseller_order_item_id = 'order-item-id'
    data = factory.LazyAttribute(
        lambda event: uhc_bill_payload(
            event_id=event.event_id, vendor_id=event.vendor_id, order_item_id=event.reseller_order_item_id,
        )['data']
    )


class ResellerOrderItemFactory(factory.django.DjangoModelFactory):
    """
    An order item from a BILL event.
    """
    class Meta:
        model = ResellerOrderItem

    product = factory.SubFactory(ResellerProductFactory)
    vendor_id = 'vendor_id'
    order_item_id = factory.Sequence(lambda n: f'order-item-{n}')
    efid = factory.Sequence(lambda n: f'member-efid-{n:08d}')
    purchase_date = datetime(2024, 10, 23, 20, 21, 19, tzinfo=timezone.utc)
    access_ends_at = datetime(2025, 10, 31, 23, 59, 59, tzinfo=timezone.utc)
    service_valid_until = datetime(2026, 1, 31, 20, 21, 19, tzinfo=timezone.utc)
