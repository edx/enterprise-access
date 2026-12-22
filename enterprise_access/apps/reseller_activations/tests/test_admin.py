"""
Tests for the reseller_activations admin.
"""
import ddt
from django.contrib import admin
from django.test import RequestFactory, TestCase
from django.urls import reverse

from enterprise_access.apps.core.tests.factories import UserFactory
from enterprise_access.apps.reseller_activations.admin import (
    ResellerInboundEventAdmin,
    ResellerOrderItemAdmin,
    ResellerProductAdmin,
    mask_identifier
)
from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent, ResellerOrderItem, ResellerProduct
from enterprise_access.apps.reseller_activations.tests.factories import (
    ResellerInboundEventFactory,
    ResellerOrderItemFactory,
    ResellerProductFactory
)

EFID = 'member-efid-1234567890'
MASKED_EFID = '****7890'


@ddt.ddt
class MaskIdentifierTests(TestCase):
    """
    Tests for mask_identifier().
    """

    @ddt.data(
        (EFID, MASKED_EFID),
        ('123456789', '****6789'),
        ('12345678', '****'),
        ('1', '****'),
        ('', ''),
        (None, ''),
    )
    @ddt.unpack
    def test_mask_identifier(self, value, expected):
        self.assertEqual(mask_identifier(value), expected)


class AdminTestCase(TestCase):
    """
    Logs in as an admin.
    """

    def setUp(self):
        super().setUp()
        self.client.force_login(UserFactory(is_staff=True, is_superuser=True))


class ResellerProductAdminTests(AdminTestCase):
    """
    Products can be edited, with history.
    """

    def test_change_page_and_history(self):
        product = ResellerProductFactory()
        for name in ('changelist', 'change', 'history'):
            args = [] if name == 'changelist' else [product.pk]
            response = self.client.get(reverse(f'admin:reseller_activations_resellerproduct_{name}', args=args))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, product.product_id)

    def test_editable(self):
        request = RequestFactory().get('/')
        request.user = UserFactory(is_staff=True, is_superuser=True)
        model_admin = ResellerProductAdmin(ResellerProduct, admin.site)
        self.assertTrue(model_admin.has_add_permission(request))
        self.assertTrue(model_admin.has_change_permission(request))


class ResellerInboundEventAdminTests(AdminTestCase):
    """
    The event admin never shows a raw subject (the EFID).
    """

    def setUp(self):
        super().setUp()
        self.event = ResellerInboundEventFactory(subject=EFID)

    def test_change_list(self):
        response = self.client.get(reverse('admin:reseller_activations_resellerinboundevent_changelist'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.event.event_id)
        self.assertNotContains(response, EFID)

    def test_change_page_masks_the_subject(self):
        response = self.client.get(
            reverse('admin:reseller_activations_resellerinboundevent_change', args=[self.event.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, MASKED_EFID)
        self.assertContains(response, 'order-item-id')
        self.assertNotContains(response, EFID)

    def test_change_page_masks_a_subject_inside_the_data(self):
        event = ResellerInboundEventFactory(data={'subject': EFID})
        response = self.client.get(
            reverse('admin:reseller_activations_resellerinboundevent_change', args=[event.pk]),
        )
        self.assertContains(response, MASKED_EFID)
        self.assertNotContains(response, EFID)

    def test_change_page_shows_data_that_is_not_an_object(self):
        event = ResellerInboundEventFactory(data=['not', 'an', 'object'])
        response = self.client.get(
            reverse('admin:reseller_activations_resellerinboundevent_change', args=[event.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '&quot;object&quot;')


class ResellerOrderItemAdminTests(AdminTestCase):
    """
    The order item admin never shows a raw EFID.
    """

    def setUp(self):
        super().setUp()
        self.item = ResellerOrderItemFactory(efid=EFID)

    def test_change_list_leaves_out_the_efid(self):
        response = self.client.get(reverse('admin:reseller_activations_resellerorderitem_changelist'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.item.order_item_id)
        self.assertNotContains(response, MASKED_EFID)
        self.assertNotContains(response, EFID)

    def test_search_finds_an_exact_efid(self):
        ResellerOrderItemFactory()
        url = reverse('admin:reseller_activations_resellerorderitem_changelist')
        self.assertEqual(list(self.client.get(url, {'q': EFID}).context['cl'].result_list), [self.item])
        self.assertEqual(list(self.client.get(url, {'q': EFID[:-1]}).context['cl'].result_list), [])

    def test_change_page_masks_the_efid(self):
        response = self.client.get(
            reverse('admin:reseller_activations_resellerorderitem_change', args=[self.item.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, MASKED_EFID)
        self.assertNotContains(response, EFID)


class ViewOnlyAdminTests(TestCase):
    """
    Events and order items can be viewed, but not added, changed or deleted.
    """

    def test_view_only(self):
        request = RequestFactory().get('/')
        request.user = UserFactory(is_staff=True, is_superuser=True)
        for model_admin in (
            ResellerInboundEventAdmin(ResellerInboundEvent, admin.site),
            ResellerOrderItemAdmin(ResellerOrderItem, admin.site),
        ):
            self.assertTrue(model_admin.has_view_permission(request))
            self.assertFalse(model_admin.has_add_permission(request))
            self.assertFalse(model_admin.has_change_permission(request))
            self.assertFalse(model_admin.has_delete_permission(request))
