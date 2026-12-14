"""
Serializers for events that resellers send us.
"""
from rest_framework import serializers

from enterprise_access.apps.reseller_activations.constants import (
    EFID_MAX_LENGTH,
    EVENT_ID_MAX_LENGTH,
    VENDOR_ID_MAX_LENGTH
)
from enterprise_access.apps.reseller_activations.uhc_events import (
    InvalidUhcEvent,
    normalize_event_type,
    parse_event_data
)


class UhcInboundEventRequestSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    One UHC Store event (UHC System Manual pp.32-37). Other envelope fields, such as CloudEvents' ``specversion``
    and ``source``, are ignored.

    ``validated_data`` uses our names: ``event_id``, ``event_type`` (normalized), ``used_legacy_type_prefix``,
    ``vendor_id``, ``subject``, ``event_time`` and ``data`` (as received).
    """
    id = serializers.CharField(max_length=EVENT_ID_MAX_LENGTH)
    type = serializers.CharField(max_length=128, required=False)
    # UHC's "Vendor's Events API" page calls the type field eventType, its field tables call it type (question E1).
    eventType = serializers.CharField(max_length=128, required=False)
    vendorId = serializers.CharField(max_length=VENDOR_ID_MAX_LENGTH)
    subject = serializers.CharField(max_length=EFID_MAX_LENGTH, help_text="UHC's member ID (EFID).")
    time = serializers.DateTimeField()
    data = serializers.DictField()

    def validate(self, attrs):
        raw_types = [value for value in (attrs.get('type'), attrs.get('eventType')) if value]
        if not raw_types:
            raise serializers.ValidationError({'type': 'This field is required.'})
        try:
            normalized = [normalize_event_type(raw_type) for raw_type in raw_types]
            event_types = {event_type for event_type, _ in normalized}
            if len(event_types) > 1:
                raise InvalidUhcEvent('type', 'type and eventType name different event types.')
            event_type = event_types.pop()
            used_legacy_type_prefix = any(used_legacy for _, used_legacy in normalized)
            parse_event_data(event_type, attrs['data'])
        except InvalidUhcEvent as exc:
            raise serializers.ValidationError({exc.field: exc.message}) from exc

        return {
            'event_id': attrs['id'],
            'event_type': event_type,
            'used_legacy_type_prefix': used_legacy_type_prefix,
            'vendor_id': attrs['vendorId'],
            'subject': attrs['subject'],
            'event_time': attrs['time'],
            'data': attrs['data'],
        }


class UhcInboundEventResponseSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    The reply to an accepted UHC event.
    """
    id = serializers.CharField(help_text="UHC's event ID.")
    status = serializers.ChoiceField(
        choices=['accepted', 'duplicate'],
        help_text='"duplicate" if we already had an event with this ID. Either way, UHC should not resend it.',
    )
