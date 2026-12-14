"""
Admin for the reseller_activations app.

Both models are view-only, and the member's EFID is shown only masked.
"""
import json

from django.contrib import admin
from django.utils.html import format_html

from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent, ResellerOrderItem

MASK = '****'
MASK_VISIBLE_CHARACTERS = 4


def mask_identifier(value):
    """
    Return ``value`` masked, showing only its last few characters, and none of a value too short to hide the rest.
    """
    if not value:
        return ''
    if len(value) <= MASK_VISIBLE_CHARACTERS * 2:
        return MASK
    return f'{MASK}{value[-MASK_VISIBLE_CHARACTERS:]}'


class ViewOnlyAdmin(admin.ModelAdmin):
    """
    Shows rows without letting anyone add, change or delete one.
    """

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ResellerInboundEvent)
class ResellerInboundEventAdmin(ViewOnlyAdmin):
    """
    View-only. The payload is shown with its subject (the EFID) masked. Search matches an exact event ID.
    """
    exclude = ('payload',)
    readonly_fields = ('masked_payload',)
    list_display = ('event_id', 'event_type', 'vendor_id', 'event_time', 'created')
    list_filter = ('event_type',)
    search_fields = ('=event_id',)

    @admin.display(description='Payload')
    def masked_payload(self, obj):
        """
        The payload as indented JSON, with its subject masked.
        """
        payload = obj.payload
        if isinstance(payload, dict) and 'subject' in payload:
            payload = {**payload, 'subject': mask_identifier(str(payload['subject']))}
        return format_html('<pre>{}</pre>', json.dumps(payload, indent=2, sort_keys=True))


@admin.register(ResellerOrderItem)
class ResellerOrderItemAdmin(ViewOnlyAdmin):
    """
    View-only. The EFID is shown masked. Search matches an exact order item ID or EFID.
    """
    exclude = ('efid',)
    readonly_fields = ('masked_efid',)
    list_display = (
        'order_item_id', 'vendor_id', 'product_id', 'masked_efid', 'cohort_month', 'purchase_at', 'first_seen_at',
    )
    list_filter = ('cohort_month', 'vendor_id')
    search_fields = ('=order_item_id', '=efid')

    @admin.display(description='EFID')
    def masked_efid(self, obj):
        return mask_identifier(obj.efid)
