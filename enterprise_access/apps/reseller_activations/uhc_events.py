"""
Parsing and normalization of UHC Store events (UHC System Manual pp.32-37, tech spec §9.4).

The manual's field tables are normative; its examples differ in case, whitespace and type prefix (spec DR-13), so
values are trimmed and upper-cased before they are checked. The view and the apply step both use these functions,
so a stored event is always read the way it was validated.
"""
import re
from dataclasses import dataclass
from datetime import datetime
from datetime import time as dt_time
from datetime import timezone as dt_timezone

from django.utils.dateparse import parse_date, parse_datetime

from enterprise_access.apps.reseller_activations.constants import (
    ORDER_ITEM_ID_PATTERN,
    PRODUCT_ID_MAX_LENGTH,
    UhcEventType,
    UhcSubscriptionUpdate,
    UhcTransactionType
)

ORDER_ITEM_ID_RE = re.compile(ORDER_ITEM_ID_PATTERN)


class InvalidUhcEvent(ValueError):
    """
    A UHC event that doesn't match the documented contract. ``field`` names the bad field.
    """

    def __init__(self, field, message):
        super().__init__(f'{field}: {message}')
        self.field = field
        self.message = message


@dataclass(frozen=True)
class UhcEventData:
    """
    The fields of a UHC event's ``data`` object that we use, normalized.
    """
    order_item_id: str | None = None
    product_id: str | None = None
    transaction_id: str | None = None
    transaction_type: str | None = None
    transaction_date: datetime | None = None
    service_valid_until: datetime | None = None
    update_type: str | None = None
    update_value: str | None = None


def normalize_event_type(raw_type):
    """
    Return ``(event_type, used_legacy_prefix)`` for a raw ``type`` value.

    Raises InvalidUhcEvent for a type UHC doesn't document.
    """
    event_type = raw_type.strip().lower()
    used_legacy_prefix = event_type.startswith(UhcEventType.LEGACY_PREFIX)
    if used_legacy_prefix:
        event_type = 'u' + event_type
    if event_type not in UhcEventType.ALL:
        raise InvalidUhcEvent('type', 'Unsupported event type.')
    return event_type, used_legacy_prefix


def parse_uhc_datetime(value, field):
    """
    Parse an ISO 8601 date or date-time. A value without a time zone is read as UTC.

    The format and time zone of UHC's dates are unconfirmed (question E2). Raises InvalidUhcEvent.
    """
    if not isinstance(value, str) or not value.strip():
        raise InvalidUhcEvent(field, 'Enter an ISO 8601 date or date-time.')
    text = value.strip()
    try:
        parsed = parse_datetime(text)
        if parsed is None:
            parsed_date = parse_date(text)
            parsed = datetime.combine(parsed_date, dt_time.min) if parsed_date else None
    except ValueError:
        parsed = None
    if parsed is None:
        raise InvalidUhcEvent(field, 'Enter an ISO 8601 date or date-time.')
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    return parsed


def parse_event_data(event_type, data):
    """
    Validate and normalize the ``data`` object of an event whose type is already normalized.

    Raises InvalidUhcEvent.
    """
    if not isinstance(data, dict):
        raise InvalidUhcEvent('data', 'Must be an object.')

    if event_type == UhcEventType.TRANSACTION:
        order_item_id = _order_item_id(data, required=True)
        product_id = _string(data, 'productId', PRODUCT_ID_MAX_LENGTH, required=True)
        transaction_type = _choice(data, 'transactionType', UhcTransactionType.ALL)
        transaction_date = _datetime(data, 'transactionDate', required=transaction_type == UhcTransactionType.BILL)
        update_type = update_value = None
    elif event_type == UhcEventType.SUBSCRIPTION:
        update_type = _choice(data, 'updateType', UhcSubscriptionUpdate.TYPES)
        update_value = _choice(data, 'updateValue', UhcSubscriptionUpdate.VALUES)
        # The manual doesn't say whether subscription events name the order item (question E3).
        order_item_id = _order_item_id(data, required=False)
        product_id = _string(data, 'productId', PRODUCT_ID_MAX_LENGTH, required=False)
        if bool(order_item_id) != bool(product_id):
            raise InvalidUhcEvent('orderItemId', 'Send orderItemId and productId together, or neither.')
        transaction_type = transaction_date = None
    else:
        raise InvalidUhcEvent('type', 'Unsupported event type.')

    return UhcEventData(
        order_item_id=order_item_id,
        product_id=product_id,
        transaction_id=_string(data, 'transactionId', 128, required=False),
        transaction_type=transaction_type,
        transaction_date=transaction_date,
        service_valid_until=_datetime(data, 'serviceValidUntil', required=False),
        update_type=update_type,
        update_value=update_value,
    )


def _present(data, field):
    """
    True if the field is there and not null or blank.
    """
    value = data.get(field)
    return value is not None and not (isinstance(value, str) and not value.strip())


def _string(data, field, max_length, required):
    """
    A trimmed string. Integers are accepted and converted, since the manual's examples use numeric IDs.
    """
    if not _present(data, field):
        if required:
            raise InvalidUhcEvent(field, 'This field is required.')
        return None
    value = data[field]
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        raise InvalidUhcEvent(field, 'Must be a string.')
    value = value.strip()
    if len(value) > max_length:
        raise InvalidUhcEvent(field, f'Must be at most {max_length} characters.')
    return value


def _order_item_id(data, required):
    """
    The order item ID, in the format the Auth0 gate also checks.
    """
    value = _string(data, 'orderItemId', 64, required)
    if value is not None and not ORDER_ITEM_ID_RE.match(value):
        raise InvalidUhcEvent('orderItemId', 'Use only letters, digits, ".", "_" and "-".')
    return value


def _choice(data, field, choices):
    """
    A required field whose value, upper-cased, must be one of ``choices``.
    """
    value = _string(data, field, 32, required=True).upper()
    if value not in choices:
        raise InvalidUhcEvent(field, f'Must be one of: {", ".join(choices)}.')
    return value


def _datetime(data, field, required):
    """
    An optional or required date or date-time field.
    """
    if not _present(data, field):
        if required:
            raise InvalidUhcEvent(field, 'This field is required.')
        return None
    return parse_uhc_datetime(data[field], field)
