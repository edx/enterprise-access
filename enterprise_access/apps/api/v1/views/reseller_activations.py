"""
Endpoints that UHC's store calls: a token endpoint, and the events webhook that stores what UHC tells us about
members' purchases. See docs/references/reseller_activations.md.
"""
import base64
import binascii
import logging
from urllib.parse import unquote_plus

import requests
from django.conf import settings
from drf_spectacular.utils import OpenApiResponse, extend_schema
from edx_django_utils.monitoring import set_custom_attribute
from rest_framework import permissions, status
from rest_framework.authentication import get_authorization_header
from rest_framework.parsers import FormParser, JSONParser
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from enterprise_access.apps.api import serializers
from enterprise_access.apps.api.authentication import ServiceJwtAuthentication
from enterprise_access.apps.reseller_activations.api import normalize_uhc_event_type, record_uhc_event
from enterprise_access.apps.reseller_activations.constants import ALERT_PREFIX

logger = logging.getLogger(__name__)

RESELLER_API_TAG = 'Reseller (UHC Store)'
LMS_TOKEN_TIMEOUT_SECONDS = 10
NO_STORE_HEADERS = {'Cache-Control': 'no-store', 'Pragma': 'no-cache'}


class OAuthError(Exception):
    """
    An OAuth2 error response (RFC 6749 §5.2).
    """

    def __init__(self, error, status_code=status.HTTP_400_BAD_REQUEST):
        super().__init__(error)
        self.error = error
        self.status_code = status_code

    def response(self):
        headers = dict(NO_STORE_HEADERS)
        if self.status_code == status.HTTP_401_UNAUTHORIZED:
            headers['WWW-Authenticate'] = 'Basic realm="api"'
        return Response({'error': self.error}, status=self.status_code, headers=headers)


def _string_param(request, name):
    value = request.data.get(name) if hasattr(request.data, 'get') else None
    return value if isinstance(value, str) and value else None


def get_client_credentials(request):
    """
    Return ``(client_id, client_secret)`` from HTTP Basic authentication or from the form (RFC 6749 §2.3.1).

    Raises OAuthError if there are none, or if the request uses both methods.
    """
    body_client_id = _string_param(request, 'client_id')
    body_client_secret = _string_param(request, 'client_secret')
    authorization = get_authorization_header(request).split()

    if not authorization or authorization[0].lower() != b'basic':
        if not (body_client_id and body_client_secret):
            raise OAuthError('invalid_client', status.HTTP_401_UNAUTHORIZED)
        return body_client_id, body_client_secret

    if body_client_secret:
        raise OAuthError('invalid_request')  # Two ways of authenticating the client.
    try:
        decoded = base64.b64decode(authorization[1], validate=True).decode('utf-8')
        client_id, client_secret = (unquote_plus(part) for part in decoded.split(':', 1))
    except (IndexError, ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise OAuthError('invalid_client', status.HTTP_401_UNAUTHORIZED) from exc
    if not (client_id and client_secret) or (body_client_id and body_client_id != client_id):
        raise OAuthError('invalid_client', status.HTTP_401_UNAUTHORIZED)
    return client_id, client_secret


def get_lms_jwt(client_id, client_secret):
    """
    Ask the LMS for a client-credentials JWT, and return the LMS's JSON reply.

    Raises OAuthError with the LMS's error for refused credentials, and ``temporarily_unavailable`` (503) for
    anything else that goes wrong.
    """
    url = f"{settings.SOCIAL_AUTH_EDX_OAUTH2_URL_ROOT.rstrip('/')}/oauth2/access_token"
    try:
        response = requests.post(
            url,
            data={
                'grant_type': 'client_credentials',
                'client_id': client_id,
                'client_secret': client_secret,
                # Without this the LMS returns an opaque token, which enterprise-access can't verify.
                'token_type': 'jwt',
            },
            timeout=LMS_TOKEN_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.exception('[Reseller token] Could not reach the LMS for client %s.', client_id)
        raise OAuthError('temporarily_unavailable', status.HTTP_503_SERVICE_UNAVAILABLE) from exc

    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if response.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_401_UNAUTHORIZED):
        error = body.get('error') if isinstance(body.get('error'), str) else 'invalid_client'
        logger.warning('[Reseller token] The LMS refused client %s: %s.', client_id, error)
        raise OAuthError(error, response.status_code)
    if response.status_code != status.HTTP_200_OK or not body.get('access_token') or (
        str(body.get('token_type', '')).lower() != 'jwt'
    ):
        logger.error(
            '[Reseller token] Unexpected LMS reply for client %s: HTTP %s, token type %s.',
            client_id, response.status_code, body.get('token_type'),
        )
        raise OAuthError('temporarily_unavailable', status.HTTP_503_SERVICE_UNAVAILABLE)
    return body


class UhcTokenView(APIView):
    """
    The token endpoint UHC's store calls before sending events (OAuth2 client credentials, UHC System Manual p.34).

    The client's credentials are an LMS OAuth2 application's. The view asks the LMS for a JWT on the client's behalf
    and returns it as a Bearer token, so UHC's standard OAuth2 client works unchanged and the events endpoint can
    verify the token like any other edX JWT.
    """
    authentication_classes = ()
    permission_classes = (permissions.AllowAny,)
    parser_classes = (FormParser, JSONParser)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'reseller_uhc_token'

    @extend_schema(
        tags=[RESELLER_API_TAG],
        summary='Get an access token for the UHC events endpoint.',
        request=serializers.UhcTokenRequestSerializer,
        responses={
            status.HTTP_200_OK: serializers.UhcTokenResponseSerializer,
            status.HTTP_400_BAD_REQUEST: OpenApiResponse(description='OAuth2 error, e.g. unsupported_grant_type.'),
            status.HTTP_401_UNAUTHORIZED: OpenApiResponse(description='invalid_client: unknown client or secret.'),
            status.HTTP_503_SERVICE_UNAVAILABLE: OpenApiResponse(description='temporarily_unavailable. Retry later.'),
        },
    )
    def post(self, request):
        """
        Exchange client credentials for a JWT.
        """
        try:
            if _string_param(request, 'grant_type') != 'client_credentials':
                raise OAuthError('unsupported_grant_type')
            client_id, client_secret = get_client_credentials(request)
            if client_id not in settings.UHC_EVENTS_OAUTH2_CLIENT_IDS:
                logger.warning('[Reseller token] Refused client %s: not in UHC_EVENTS_OAUTH2_CLIENT_IDS.', client_id)
                raise OAuthError('invalid_client', status.HTTP_401_UNAUTHORIZED)
            token = get_lms_jwt(client_id, client_secret)
        except OAuthError as exc:
            set_custom_attribute('reseller_uhc_token_result', exc.error)
            return exc.response()

        set_custom_attribute('reseller_uhc_token_result', 'issued')
        logger.info('[Reseller token] Issued a token to client %s.', client_id)
        return Response(
            {'access_token': token['access_token'], 'token_type': 'Bearer', 'expires_in': token.get('expires_in')},
            headers=NO_STORE_HEADERS,
        )


class CloudEventsJSONParser(JSONParser):
    """
    Parses an event sent in CloudEvents structured mode, which has its own media type.
    """
    media_type = 'application/cloudevents+json'


class IsUhcEventsServiceUser(permissions.BasePermission):
    """
    Allows only the service users listed in ``UHC_EVENTS_SERVICE_USERNAMES``.
    """

    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.username in settings.UHC_EVENTS_SERVICE_USERNAMES)


class UhcEventsView(APIView):
    """
    The UHC Store events webhook. Every delivery of an event is stored; the first delivery of an event ID is also
    applied, so a BILL creates or updates the order item it describes. UHC authenticates with a token from
    UhcTokenView, sent as ``Authorization: Bearer``.
    """
    authentication_classes = (ServiceJwtAuthentication,)
    permission_classes = (IsUhcEventsServiceUser,)
    parser_classes = (JSONParser, CloudEventsJSONParser)

    @extend_schema(
        tags=[RESELLER_API_TAG],
        summary='Receive one UHC Store event.',
        request=serializers.UhcEventRequestSerializer,
        responses={
            status.HTTP_202_ACCEPTED: serializers.UhcEventResponseSerializer,
            status.HTTP_400_BAD_REQUEST: OpenApiResponse(description='The event is not valid. Do not resend it.'),
            status.HTTP_401_UNAUTHORIZED: OpenApiResponse(description='The access token is missing or not valid.'),
            status.HTTP_403_FORBIDDEN: OpenApiResponse(description='The token is not for the UHC service user.'),
        },
    )
    def post(self, request):
        """
        Store one UHC event. A repeated event ID is stored again but changes no order item.
        """
        serializer = serializers.UhcEventRequestSerializer(data=request.data)
        if not serializer.is_valid():
            set_custom_attribute('reseller_uhc_event_result', 'invalid')
            # Field names only: the values may hold a member's EFID.
            logger.warning('[Reseller events] Rejected a UHC event; invalid fields: %s.', sorted(serializer.errors))
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        event_type, used_legacy_prefix = normalize_uhc_event_type(data['type'])
        if used_legacy_prefix:
            logger.warning(
                '%s UHC event %s uses the undocumented "hc." type prefix; accepted as %s.',
                ALERT_PREFIX, data['id'], event_type,
            )

        event, is_new = record_uhc_event(
            event_id=data['id'],
            event_type=data['type'],
            vendor_id=data['vendorId'],
            event_time=data['time'],
            payload=request.data,
            bill=serializer.get_bill_transaction(),
        )
        result = 'accepted' if is_new else 'duplicate'
        set_custom_attribute('reseller_uhc_event_result', result)
        set_custom_attribute('reseller_uhc_event_type', event_type)
        logger.info('[Reseller events] UHC event %s (%s): %s.', event.event_id, event_type, result)
        return Response({'id': event.event_id, 'status': result}, status=status.HTTP_202_ACCEPTED)
