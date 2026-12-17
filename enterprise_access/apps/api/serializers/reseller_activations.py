"""
Serializers for the UHC Store token and events endpoints.
"""
from rest_framework import serializers

from enterprise_access.apps.reseller_activations.api import BillTransaction, normalize_uhc_event_type
from enterprise_access.apps.reseller_activations.constants import (
    EFID_MAX_LENGTH,
    EVENT_ID_MAX_LENGTH,
    EVENT_TYPE_MAX_LENGTH,
    ORDER_ITEM_ID_MAX_LENGTH,
    PRODUCT_ID_MAX_LENGTH,
    UHC_EVENT_TYPES,
    UHC_TRANSACTION_EVENT_TYPE,
    VENDOR_ID_MAX_LENGTH,
    UhcTransactionType
)


class UhcTokenRequestSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    An OAuth2 client-credentials token request (RFC 6749 §4.4), sent as a form. Used for the API docs only: the
    view reads the fields itself, so it can answer with OAuth2 errors.
    """
    grant_type = serializers.ChoiceField(choices=['client_credentials'])
    client_id = serializers.CharField(help_text='Or send the client ID and secret with HTTP Basic authentication.')
    client_secret = serializers.CharField()


class UhcTokenResponseSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    An OAuth2 access token (RFC 6749 §5.1).
    """
    access_token = serializers.CharField(help_text='A JWT. Send it as "Authorization: Bearer <access_token>".')
    token_type = serializers.ChoiceField(choices=['Bearer'])
    expires_in = serializers.IntegerField(help_text='Seconds until the token expires.')


class TrimmedDateTimeField(serializers.DateTimeField):
    """
    A date-time that may arrive with stray whitespace, as UHC's do. A blank value is null when nulls are allowed.
    """

    def run_validation(self, data=serializers.empty):
        if isinstance(data, str):
            data = data.strip()
            if not data and self.allow_null:
                data = None
        return super().run_validation(data)


class UhcTransactionDataSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    The ``data`` of a UHC transaction event. A BILL must say which item was bought, and when.
    Other fields, such as ``transactionId``, are kept in the stored payload but not checked.
    """
    transactionType = serializers.CharField()
    orderItemId = serializers.CharField(max_length=ORDER_ITEM_ID_MAX_LENGTH, required=False)
    productId = serializers.CharField(max_length=PRODUCT_ID_MAX_LENGTH, required=False)
    transactionDate = TrimmedDateTimeField(required=False, allow_null=True)
    serviceValidUntil = TrimmedDateTimeField(required=False, allow_null=True)

    def validate_transactionType(self, value):
        normalized = value.upper()
        if normalized not in UhcTransactionType.CHOICES:
            raise serializers.ValidationError(f'Must be one of {", ".join(UhcTransactionType.CHOICES)}.')
        return normalized

    def validate(self, attrs):
        if attrs['transactionType'] == UhcTransactionType.BILL:
            missing = {
                field: 'This field is required for a BILL.'
                for field in ('orderItemId', 'productId', 'transactionDate')
                if not attrs.get(field)
            }
            if missing:
                raise serializers.ValidationError(missing)
        return attrs


class UhcEventRequestSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    One UHC Store event (UHC System Manual pp.32-37). Other envelope fields, such as CloudEvents' ``specversion``
    and ``source``, are ignored. Values are trimmed, and the event type is matched without regard to case or to
    UHC's undocumented ``hc.`` prefix.
    """
    id = serializers.CharField(max_length=EVENT_ID_MAX_LENGTH, help_text="UHC's ID for the event.")
    type = serializers.CharField(max_length=EVENT_TYPE_MAX_LENGTH)
    vendorId = serializers.CharField(max_length=VENDOR_ID_MAX_LENGTH)
    subject = serializers.CharField(max_length=EFID_MAX_LENGTH, help_text="The member's EFID.")
    time = TrimmedDateTimeField()
    data = serializers.DictField()

    def validate_type(self, value):
        normalized, _ = normalize_uhc_event_type(value)
        if normalized not in UHC_EVENT_TYPES:
            raise serializers.ValidationError(f'Must be one of {", ".join(UHC_EVENT_TYPES)}.')
        return value

    def validate(self, attrs):
        if normalize_uhc_event_type(attrs['type'])[0] == UHC_TRANSACTION_EVENT_TYPE:
            data_serializer = UhcTransactionDataSerializer(data=attrs['data'])
            if not data_serializer.is_valid():
                raise serializers.ValidationError({'data': data_serializer.errors})
            attrs['transaction'] = data_serializer.validated_data
        return attrs

    def get_bill_transaction(self):
        """
        The item bought, if this is a BILL event, or None.
        """
        transaction = self.validated_data.get('transaction')
        if not transaction or transaction['transactionType'] != UhcTransactionType.BILL:
            return None
        return BillTransaction(
            order_item_id=transaction['orderItemId'],
            product_id=transaction['productId'],
            efid=self.validated_data['subject'],
            purchase_at=transaction['transactionDate'],
            service_valid_until=transaction.get('serviceValidUntil'),
        )


class UhcEventResponseSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    The reply to a stored UHC event.
    """
    id = serializers.CharField(help_text="UHC's event ID.")
    status = serializers.ChoiceField(
        choices=['accepted', 'duplicate'],
        help_text='"duplicate" if we already had an event with this ID. Either way, do not resend it.',
    )
