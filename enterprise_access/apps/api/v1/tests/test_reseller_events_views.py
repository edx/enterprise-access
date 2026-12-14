"""
Tests for the UHC events webhook, POST /api/v1/reseller/uhc/events/.
"""
import json
from uuid import uuid4

import ddt
from django.test import override_settings
from django.urls import reverse
from edx_rest_framework_extensions.auth.jwt.cookies import jwt_cookie_name
from edx_rest_framework_extensions.auth.jwt.tests.utils import generate_jwt_token, generate_unversioned_payload
from rest_framework import status
from rest_framework.test import APITestCase

from enterprise_access.apps.api.v1.views import reseller_events
from enterprise_access.apps.core.tests.factories import UserFactory
from enterprise_access.apps.reseller_activations.constants import InboundEventStatus, UhcEventType
from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent, ResellerOrderItem
from enterprise_access.apps.reseller_activations.tests.factories import (
    TEST_EFID,
    ResellerTenantConfigFactory,
    transaction_data,
    uhc_event_payload
)

SERVICE_USERNAME = 'uhc_events_worker'
URL = reverse('api:v1:reseller-uhc-events')


@ddt.ddt
@override_settings(RESELLER_EVENTS_SERVICE_USERNAMES={'uhc': [SERVICE_USERNAME]})
class UhcEventsViewTests(APITestCase):
    """
    Tests for UhcEventsView.
    """

    def setUp(self):
        super().setUp()
        ResellerTenantConfigFactory()
        self.service_user = UserFactory(username=SERVICE_USERNAME)

    def _token(self, user=None):
        return generate_jwt_token(generate_unversioned_payload(user or self.service_user))

    def _post(self, payload, prefix='Bearer', token=None, content_type='application/json'):
        headers = {'HTTP_AUTHORIZATION': f'{prefix} {token or self._token()}'} if prefix else {}
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(URL, data=json.dumps(payload), content_type=content_type, **headers)

    @ddt.data('Bearer', 'bearer', 'JWT')
    def test_valid_event_is_stored_and_applied(self, prefix):
        """T-V1, with either Authorization prefix."""
        payload = uhc_event_payload()
        response = self._post(payload, prefix=prefix)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.json(), {'id': payload['id'], 'status': 'accepted'})
        event = ResellerInboundEvent.objects.get(event_id=payload['id'])
        self.assertEqual(event.status, InboundEventStatus.APPLIED)
        self.assertEqual(event.subject, TEST_EFID)
        self.assertEqual(event.data, payload['data'])
        self.assertIsNotNone(event.order_item.purchase_at)

    def test_duplicate_event(self):
        """T-V2."""
        payload = uhc_event_payload()
        self._post(payload)
        response = self._post(payload)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.json(), {'id': payload['id'], 'status': 'duplicate'})
        self.assertEqual(ResellerInboundEvent.objects.count(), 1)
        self.assertEqual(ResellerOrderItem.objects.count(), 1)

    def test_cloudevents_content_type(self):
        response = self._post(uhc_event_payload(), content_type='application/cloudevents+json')
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

    def test_event_type_field_alias(self):
        """UHC's pages disagree on type vs eventType (question E1): accept either."""
        payload = uhc_event_payload(type=None, eventType=UhcEventType.TRANSACTION)
        self.assertEqual(self._post(payload).status_code, status.HTTP_202_ACCEPTED)

    def test_legacy_type_prefix_is_accepted_and_alerted(self):
        payload = uhc_event_payload(type=' hc.uhcstore.transaction.external.v1 ')
        with self.assertLogs(reseller_events.logger, level='ERROR') as logs:
            response = self._post(payload)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(ResellerInboundEvent.objects.get().event_type, UhcEventType.TRANSACTION)
        self.assertIn('"hc." type prefix', logs.output[0])

    def test_unknown_vendor_is_accepted_then_ignored(self):
        """T-V5: stored and ignored, not rejected, so the evidence is kept."""
        response = self._post(uhc_event_payload(vendorId='VID-SOMEONE-ELSE'))
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(ResellerInboundEvent.objects.get().status, InboundEventStatus.IGNORED)
        self.assertFalse(ResellerOrderItem.objects.exists())

    @ddt.data(
        ({'id': None}, 'id'),
        ({'type': None}, 'type'),
        ({'type': 'uhc.uhcstore.unknown.v1'}, 'type'),
        ({'eventType': UhcEventType.SUBSCRIPTION}, 'type'),
        ({'vendorId': ''}, 'vendorId'),
        ({'subject': None}, 'subject'),
        ({'subject': 'x' * 129}, 'subject'),
        ({'time': 'not a time'}, 'time'),
        ({'data': ['not', 'an', 'object']}, 'data'),
        ({'data': transaction_data(order_item_id=None)}, 'orderItemId'),
        ({'data': transaction_data(transaction_type='CHARGEBACK')}, 'transactionType'),
        ({'data': transaction_data(transaction_date=None)}, 'transactionDate'),
    )
    @ddt.unpack
    def test_invalid_event_is_rejected(self, overrides, field):
        with self.assertLogs(reseller_events.logger, level='WARNING') as logs:
            response = self._post(uhc_event_payload(**overrides))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(field, response.json())
        self.assertFalse(ResellerInboundEvent.objects.exists())
        self.assertNotIn(TEST_EFID, logs.output[0])

    def test_malformed_json_is_rejected(self):
        response = self.client.post(
            URL, data='{"id": ', content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self._token()}',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_list_body_is_rejected(self):
        response = self._post([uhc_event_payload()])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @ddt.data(
        {'prefix': None},
        {'prefix': 'Bearer', 'token': 'an-opaque-access-token'},
        {'prefix': 'Basic', 'token': 'dXNlcjpwYXNz'},
    )
    def test_missing_or_bad_token(self, post_kwargs):
        """T-V6."""
        response = self._post(uhc_event_payload(), **post_kwargs)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertTrue(response['WWW-Authenticate'].startswith('Bearer '))
        self.assertFalse(ResellerInboundEvent.objects.exists())

    def test_jwt_cookie_is_not_accepted(self):
        self.client.cookies[jwt_cookie_name()] = self._token()
        response = self._post(uhc_event_payload(), prefix=None)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_other_user_is_forbidden(self):
        """T-V6."""
        token = self._token(UserFactory(username=f'someone-{uuid4().hex[:8]}', is_staff=True))
        response = self._post(uhc_event_payload(), token=token)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(ResellerInboundEvent.objects.exists())

    @override_settings(RESELLER_EVENTS_SERVICE_USERNAMES={})
    def test_forbidden_when_not_configured(self):
        response = self._post(uhc_event_payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
