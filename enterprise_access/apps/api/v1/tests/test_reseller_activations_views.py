"""
Tests for the UHC Store token and events endpoints.
"""
import base64
import copy
import json
from datetime import datetime, timezone
from unittest import mock

import ddt
import requests
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from edx_rest_framework_extensions.auth.jwt.tests.utils import generate_jwt_token, generate_unversioned_payload
from rest_framework import status
from rest_framework.test import APITestCase

from enterprise_access.apps.core.tests.factories import UserFactory
from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent, ResellerOrderItem
from enterprise_access.apps.reseller_activations.tests.factories import uhc_bill_payload

TOKEN_URL = reverse('api:v1:reseller-uhc-token')
EVENTS_URL = reverse('api:v1:reseller-uhc-events')
CLIENT_ID = 'uhc-client'
CLIENT_SECRET = 'uhc-secret'
SERVICE_USERNAME = 'uhc_events_worker'
EFID = 'member-efid-1234567890'
LMS_POST = 'enterprise_access.apps.api.v1.views.reseller_activations.requests.post'


def lms_response(status_code=200, body=None):
    """
    A reply from the LMS token endpoint; by default, a JWT.
    """
    response = mock.Mock(status_code=status_code)
    response.json.return_value = body if body is not None else {
        'access_token': 'a.jwt.token', 'token_type': 'JWT', 'expires_in': 3600, 'scope': 'read write',
    }
    return response


def basic_auth(client_id, client_secret):
    return 'Basic ' + base64.b64encode(f'{client_id}:{client_secret}'.encode()).decode()


@ddt.ddt
@override_settings(UHC_EVENTS_OAUTH2_CLIENT_IDS=[CLIENT_ID], SOCIAL_AUTH_EDX_OAUTH2_URL_ROOT='http://lms.test/')
class UhcTokenViewTests(APITestCase):
    """
    Tests for UhcTokenView.
    """

    def setUp(self):
        super().setUp()
        cache.clear()  # Throttle counts.
        self.addCleanup(cache.clear)

    def _post_form(self, data, **headers):
        return self.client.generic(
            'POST', TOKEN_URL, data='&'.join(f'{key}={value}' for key, value in data.items()),
            content_type='application/x-www-form-urlencoded', **headers,
        )

    @mock.patch(LMS_POST, return_value=lms_response())
    def test_form_credentials_get_a_bearer_jwt(self, mock_post):
        response = self._post_form(
            {'grant_type': 'client_credentials', 'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(), {'access_token': 'a.jwt.token', 'token_type': 'Bearer', 'expires_in': 3600},
        )
        self.assertEqual(response['Cache-Control'], 'no-store')
        mock_post.assert_called_once_with(
            'http://lms.test/oauth2/access_token',
            data={
                'grant_type': 'client_credentials',
                'client_id': CLIENT_ID,
                'client_secret': CLIENT_SECRET,
                'token_type': 'jwt',
            },
            timeout=10,
        )

    @mock.patch(LMS_POST, return_value=lms_response())
    def test_basic_auth_credentials_get_a_bearer_jwt(self, mock_post):
        # RFC 6749 §2.3.1: the ID and secret are form-encoded before base64.
        response = self._post_form(
            {'grant_type': 'client_credentials', 'client_id': CLIENT_ID},
            HTTP_AUTHORIZATION=basic_auth(CLIENT_ID, 'a%3Asecret+with+spaces'),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_post.call_args.kwargs['data']['client_secret'], 'a:secret with spaces')

    @mock.patch(LMS_POST, return_value=lms_response())
    def test_json_credentials_are_accepted(self, mock_post):
        response = self.client.post(
            TOKEN_URL,
            data={'grant_type': 'client_credentials', 'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_post.assert_called_once()

    @ddt.data(
        ({'grant_type': 'password', 'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET}, {},
         status.HTTP_400_BAD_REQUEST, 'unsupported_grant_type'),
        ({'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET}, {},
         status.HTTP_400_BAD_REQUEST, 'unsupported_grant_type'),
        ({'grant_type': 'client_credentials', 'client_id': CLIENT_ID}, {},
         status.HTTP_401_UNAUTHORIZED, 'invalid_client'),
        ({'grant_type': 'client_credentials', 'client_id': 'other-client', 'client_secret': CLIENT_SECRET}, {},
         status.HTTP_401_UNAUTHORIZED, 'invalid_client'),
        ({'grant_type': 'client_credentials', 'client_secret': CLIENT_SECRET},
         {'HTTP_AUTHORIZATION': basic_auth(CLIENT_ID, CLIENT_SECRET)},
         status.HTTP_400_BAD_REQUEST, 'invalid_request'),
        ({'grant_type': 'client_credentials', 'client_id': 'other-client'},
         {'HTTP_AUTHORIZATION': basic_auth(CLIENT_ID, CLIENT_SECRET)},
         status.HTTP_401_UNAUTHORIZED, 'invalid_client'),
        ({'grant_type': 'client_credentials'}, {'HTTP_AUTHORIZATION': 'Basic not-base64!'},
         status.HTTP_401_UNAUTHORIZED, 'invalid_client'),
        ({'grant_type': 'client_credentials'}, {'HTTP_AUTHORIZATION': basic_auth(CLIENT_ID, '')},
         status.HTTP_401_UNAUTHORIZED, 'invalid_client'),
    )
    @ddt.unpack
    @mock.patch(LMS_POST)
    def test_refused_without_calling_the_lms(self, data, headers, expected_status, expected_error, mock_post):
        response = self._post_form(data, **headers)

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(response.json(), {'error': expected_error})
        if expected_status == status.HTTP_401_UNAUTHORIZED:
            self.assertIn('Basic', response['WWW-Authenticate'])
        mock_post.assert_not_called()

    def test_a_json_array_is_refused(self):
        response = self.client.post(TOKEN_URL, data=json.dumps(['x']), content_type='application/json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json(), {'error': 'unsupported_grant_type'})

    @ddt.data(
        (lms_response(401, {'error': 'invalid_client'}), status.HTTP_401_UNAUTHORIZED, 'invalid_client'),
        (lms_response(400, {'error': 'invalid_grant'}), status.HTTP_400_BAD_REQUEST, 'invalid_grant'),
        (lms_response(400, ['not', 'a', 'dict']), status.HTTP_400_BAD_REQUEST, 'invalid_client'),
        (lms_response(500, {}), status.HTTP_503_SERVICE_UNAVAILABLE, 'temporarily_unavailable'),
        # An opaque token can't be verified by the events endpoint.
        (lms_response(200, {'access_token': 'opaque', 'token_type': 'Bearer', 'expires_in': 3600}),
         status.HTTP_503_SERVICE_UNAVAILABLE, 'temporarily_unavailable'),
        (lms_response(200, {'token_type': 'JWT'}), status.HTTP_503_SERVICE_UNAVAILABLE, 'temporarily_unavailable'),
    )
    @ddt.unpack
    def test_lms_reply_is_mapped(self, reply, expected_status, expected_error):
        with mock.patch(LMS_POST, return_value=reply):
            response = self._post_form(
                {'grant_type': 'client_credentials', 'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET},
            )

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(response.json(), {'error': expected_error})

    def test_lms_reply_that_is_not_json(self):
        reply = mock.Mock(status_code=502)
        reply.json.side_effect = ValueError
        with mock.patch(LMS_POST, return_value=reply):
            response = self._post_form(
                {'grant_type': 'client_credentials', 'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET},
            )
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    @mock.patch(LMS_POST, side_effect=requests.ConnectionError('down'))
    def test_lms_unreachable(self, _):
        response = self._post_form(
            {'grant_type': 'client_credentials', 'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET},
        )
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.json(), {'error': 'temporarily_unavailable'})

    @mock.patch(LMS_POST, return_value=lms_response())
    def test_secret_and_token_are_not_logged(self, _):
        with self.assertLogs('enterprise_access.apps.api.v1.views.reseller_activations', 'INFO') as logs:
            self._post_form(
                {'grant_type': 'client_credentials', 'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET},
            )
        output = '\n'.join(logs.output)
        self.assertNotIn(CLIENT_SECRET, output)
        self.assertNotIn('a.jwt.token', output)


def transaction_event(event_id='event-1', transaction_type='BILL', **data_overrides):
    payload = uhc_bill_payload(event_id=event_id, efid=EFID)
    payload['data']['transactionType'] = transaction_type
    payload['data'].update(data_overrides)
    return payload


def subscription_event(event_id='event-sub'):
    return {
        'vendorId': 'vendor_id',
        'type': 'uhc.uhcstore.subscription.external.v1',
        'subject': EFID,
        'id': event_id,
        'time': '2024-12-20T19:53:09Z',
        'data': {'orderItemId': 'order-item-id', 'updateType': 'STATUS', 'updateValue': 'CANCELED'},
    }


def without(payload, *path):
    """
    A copy of ``payload`` without the field at ``path``.
    """
    payload = copy.deepcopy(payload)
    target = payload
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    return payload


def replaced(payload, value, *path):
    """
    A copy of ``payload`` with ``value`` at ``path``.
    """
    payload = copy.deepcopy(payload)
    target = payload
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return payload


@ddt.ddt
@override_settings(UHC_EVENTS_SERVICE_USERNAMES=[SERVICE_USERNAME])
class UhcEventsViewTests(APITestCase):
    """
    Tests for UhcEventsView.
    """

    def setUp(self):
        super().setUp()
        self.service_user = UserFactory(username=SERVICE_USERNAME)

    def _token(self, user=None):
        return generate_jwt_token(generate_unversioned_payload(user or self.service_user))

    def _post(self, payload, prefix='Bearer', token=None, content_type='application/json'):
        headers = {'HTTP_AUTHORIZATION': f'{prefix} {token or self._token()}'} if prefix else {}
        return self.client.post(EVENTS_URL, data=json.dumps(payload), content_type=content_type, **headers)

    @ddt.data('Bearer', 'bearer', 'JWT')
    def test_a_bill_is_stored_and_creates_the_order_item(self, prefix):
        payload = transaction_event()

        with self.assertLogs('enterprise_access.apps.api.v1.views.reseller_activations', 'INFO') as logs:
            response = self._post(payload, prefix=prefix)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.json(), {'id': 'event-1', 'status': 'accepted'})
        event = ResellerInboundEvent.objects.get()
        self.assertEqual(event.payload, payload)
        self.assertEqual(event.event_type, 'hc.uhcstore.transaction.external.v1')
        item = ResellerOrderItem.objects.get()
        self.assertEqual(item.efid, EFID)
        self.assertEqual(item.purchase_at, datetime(2024, 10, 23, 20, 21, 19, tzinfo=timezone.utc))
        # Sent with a trailing space.
        self.assertEqual(item.service_valid_until, datetime(2026, 1, 31, 20, 21, 19, tzinfo=timezone.utc))
        self.assertEqual(item.cohort_month, '2024-10')
        output = '\n'.join(logs.output)
        self.assertIn('[Reseller events ALERT] UHC event event-1 uses the undocumented "hc." type prefix', output)
        self.assertNotIn(EFID, output)

    def test_a_repeated_event_is_stored_again_but_not_applied(self):
        self._post(transaction_event())
        # A resend with an earlier purchase date, which would move purchase_at if it were applied.
        resent = transaction_event(transactionDate='2024-01-01T00:00:00Z')
        response = self._post(resent)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.json(), {'id': 'event-1', 'status': 'duplicate'})
        self.assertEqual(ResellerInboundEvent.objects.filter(event_id='event-1').count(), 2)
        self.assertEqual(ResellerInboundEvent.objects.order_by('created').last().payload, resent)
        item = ResellerOrderItem.objects.get()
        self.assertEqual(item.purchase_at, datetime(2024, 10, 23, 20, 21, 19, tzinfo=timezone.utc))

    def test_cloudevents_content_type(self):
        response = self._post(transaction_event(), content_type='application/cloudevents+json')
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

    def test_lower_case_bill_without_service_valid_until(self):
        payload = transaction_event(transaction_type=' bill ', serviceValidUntil=' ')
        response = self._post(payload)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertIsNone(ResellerOrderItem.objects.get().service_valid_until)

    @ddt.data(
        transaction_event(transaction_type='REFUND'),
        transaction_event(transaction_type='failed', transactionDate=None),
        without(transaction_event(transaction_type='REFUND'), 'data', 'orderItemId'),
        subscription_event(),
    )
    def test_other_events_are_stored_only(self, payload):
        response = self._post(payload)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.json()['status'], 'accepted')
        self.assertEqual(ResellerInboundEvent.objects.get().payload, payload)
        self.assertFalse(ResellerOrderItem.objects.exists())

    @ddt.data(
        (replaced(transaction_event(), 'uhc.uhcstore.unknown.v1', 'type'), 'type'),
        (without(transaction_event(), 'id'), 'id'),
        (without(transaction_event(), 'subject'), 'subject'),
        (replaced(transaction_event(), 'yesterday', 'time'), 'time'),
        (replaced(transaction_event(), 'x' * 129, 'subject'), 'subject'),
        (replaced(transaction_event(), ['not', 'a', 'dict'], 'data'), 'data'),
        (without(transaction_event(), 'data', 'orderItemId'), 'data'),
        (without(transaction_event(), 'data', 'productId'), 'data'),
        (without(transaction_event(), 'data', 'transactionDate'), 'data'),
        (transaction_event(transaction_type='CHARGEBACK'), 'data'),
        (transaction_event(transactionDate='not a date'), 'data'),
        (['not', 'an', 'object'], 'non_field_errors'),
    )
    @ddt.unpack
    def test_an_invalid_event_is_refused(self, payload, invalid_field):
        response = self._post(payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(invalid_field, response.json())
        self.assertNotIn(EFID, response.content.decode())
        self.assertFalse(ResellerInboundEvent.objects.exists())

    def test_an_invalid_bill_names_the_missing_field(self):
        response = self._post(without(transaction_event(), 'data', 'transactionDate'))
        self.assertEqual(
            response.json(), {'data': {'transactionDate': ['This field is required for a BILL.']}},
        )

    def test_no_token(self):
        response = self._post(transaction_event(), prefix=None)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertTrue(response['WWW-Authenticate'].startswith('Bearer'))
        self.assertFalse(ResellerInboundEvent.objects.exists())

    def test_an_opaque_token_is_refused(self):
        response = self._post(transaction_event(), token='opaque-token')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertFalse(ResellerInboundEvent.objects.exists())

    def test_a_jwt_cookie_is_ignored(self):
        self.client.cookies['edx-jwt-cookie'] = self._token()
        response = self._post(transaction_event(), prefix=None)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_another_users_token_is_forbidden(self):
        response = self._post(transaction_event(), token=self._token(UserFactory(username='someone_else')))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(ResellerInboundEvent.objects.exists())

    @override_settings(UHC_EVENTS_SERVICE_USERNAMES=[])
    def test_nobody_is_allowed_by_default(self):
        response = self._post(transaction_event())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
