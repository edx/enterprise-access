"""
Webhook views for events that resellers send us.
"""
import logging

from django.conf import settings
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import permissions, status
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from enterprise_access.apps.api import serializers
from enterprise_access.apps.api.authentication import ServiceJwtAuthentication
from enterprise_access.apps.reseller_activations.api import record_inbound_event
from enterprise_access.apps.reseller_activations.constants import ALERT_PREFIX, Reseller

logger = logging.getLogger(__name__)

RESELLER_EVENTS_API_TAG = 'Reseller events'


class CloudEventsJSONParser(JSONParser):
    """
    Parses a CloudEvents event sent in structured mode, which uses its own media type.
    """
    media_type = 'application/cloudevents+json'


class IsResellerEventsServiceUser(permissions.BasePermission):
    """
    Allows only the service users listed for the view's reseller in ``RESELLER_EVENTS_SERVICE_USERNAMES``.
    """

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated):
            return False
        allowed_usernames = settings.RESELLER_EVENTS_SERVICE_USERNAMES.get(view.reseller) or ()
        return user.username in allowed_usernames


class UhcEventsView(APIView):
    """
    Receives UHC Store purchase notices: purchases, refunds, failed payments and subscription status changes.

    UHC's system authenticates with a JWT from the LMS's OAuth2 client-credentials flow, sent as
    ``Authorization: Bearer <jwt>`` or ``Authorization: JWT <jwt>``. The event is stored, then applied
    asynchronously; the 202 is sent only after it is stored.
    """
    reseller = Reseller.UHC
    authentication_classes = (ServiceJwtAuthentication,)
    permission_classes = (IsResellerEventsServiceUser,)
    parser_classes = (JSONParser, CloudEventsJSONParser)

    @extend_schema(
        tags=[RESELLER_EVENTS_API_TAG],
        summary='Receive one UHC Store event.',
        request=serializers.UhcInboundEventRequestSerializer,
        responses={
            status.HTTP_202_ACCEPTED: serializers.UhcInboundEventResponseSerializer,
            status.HTTP_400_BAD_REQUEST: OpenApiResponse(description='The event is not valid. Do not resend it.'),
            status.HTTP_401_UNAUTHORIZED: OpenApiResponse(description='The access token is missing or not valid.'),
            status.HTTP_403_FORBIDDEN: OpenApiResponse(description='The token is not for the UHC service user.'),
        },
    )
    def post(self, request):
        """
        Store one UHC event and queue it to be applied. A repeated event ID changes nothing.
        """
        serializer = serializers.UhcInboundEventRequestSerializer(data=request.data)
        if not serializer.is_valid():
            # Field names only: the values may hold a member ID.
            logger.warning(
                '[Reseller events] Rejected a %s event; invalid fields: %s',
                self.reseller, sorted(serializer.errors),
            )
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        validated = dict(serializer.validated_data)
        if validated.pop('used_legacy_type_prefix'):
            logger.error(
                '%s %s event %s uses the undocumented "hc." type prefix; accepted as %s.',
                ALERT_PREFIX, self.reseller, validated['event_id'], validated['event_type'],
            )

        event, created = record_inbound_event(reseller=self.reseller, **validated)
        return Response(
            {'id': event.event_id, 'status': 'accepted' if created else 'duplicate'},
            status=status.HTTP_202_ACCEPTED,
        )
