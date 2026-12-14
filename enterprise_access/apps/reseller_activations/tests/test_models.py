"""
Tests for reseller_activations models.
"""
import ddt
from django.core.exceptions import ValidationError
from django.test import TestCase

from enterprise_access.apps.reseller_activations.tests.factories import (
    TEST_EFID,
    TEST_PRODUCT_ID,
    ResellerInboundEventFactory,
    ResellerOrderItemFactory,
    ResellerTenantConfigFactory
)


@ddt.ddt
class ResellerTenantConfigTests(TestCase):
    """
    Tests for ResellerTenantConfig.clean().
    """

    def test_valid(self):
        ResellerTenantConfigFactory().full_clean()

    @ddt.data('SKU-1', ['SKU-1', ''], ['SKU-1', 7], ['x' * 65])
    def test_product_ids_must_be_list_of_strings(self, product_ids):
        tenant = ResellerTenantConfigFactory.build(product_ids=product_ids)
        with self.assertRaises(ValidationError) as context:
            tenant.full_clean()
        self.assertIn('product_ids', context.exception.message_dict)

    def test_product_belongs_to_one_tenant(self):
        ResellerTenantConfigFactory()
        tenant = ResellerTenantConfigFactory.build(product_ids=['SKU-NEW', TEST_PRODUCT_ID])
        with self.assertRaisesRegex(ValidationError, TEST_PRODUCT_ID):
            tenant.full_clean()

    def test_same_product_under_another_vendor_is_allowed(self):
        ResellerTenantConfigFactory()
        ResellerTenantConfigFactory.build(vendor_id='VID-OTHER').full_clean()

    def test_editing_a_tenant_keeps_its_own_products(self):
        tenant = ResellerTenantConfigFactory()
        tenant.product_ids = [TEST_PRODUCT_ID, 'SKU-NEW']
        tenant.full_clean()


class StrTests(TestCase):
    """
    The string forms used in the admin never include the EFID.
    """

    def test_str(self):
        item = ResellerOrderItemFactory(order_item_id='oi-1')
        event = ResellerInboundEventFactory(event_id='evt-1')
        self.assertEqual(str(item.tenant), f'uhc:{item.tenant.enterprise_customer_uuid}')
        self.assertEqual(str(item), f'{item.vendor_id}:oi-1')
        self.assertEqual(str(event), 'uhc:evt-1 (received)')
        for value in (str(item), str(event)):
            self.assertNotIn(TEST_EFID, value)
