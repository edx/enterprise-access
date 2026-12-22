"""
Admin for the reseller_activations app.

Products are editable, with history. Order items and events are view-only, and the member's EFID is never shown
on a list page and only masked on a detail page.
"""
import json

from django.contrib import admin
from django.utils.html import format_html
from simple_history.admin import SimpleHistoryAdmin

from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent, ResellerOrderItem, ResellerProduct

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


@admin.register(ResellerProduct)
class ResellerProductAdmin(SimpleHistoryAdmin):
    """
    Editable, with history: one row per reseller product and the edX setup serving it.
    """
    list_display = (
        'product_id', 'reseller', 'vendor_id', 'enterprise_customer_uuid', 'plan_title_prefix', 'lms_provider_id',
        'is_active',
    )
    list_filter = ('reseller', 'is_active')
    search_fields = ('product_id', 'enterprise_customer_uuid')


@admin.register(ResellerInboundEvent)
class ResellerInboundEventAdmin(ViewOnlyAdmin):
    """
    View-only. The subject (the EFID) is shown masked, and only on the detail page. Search matches an exact event ID.
    """
    exclude = ('subject', 'data')
    readonly_fields = ('masked_subject', 'formatted_data')
    list_display = ('event_id', 'event_type', 'status', 'error', 'event_time', 'created', 'processed_at')
    list_filter = ('status', 'reseller', 'event_type')
    search_fields = ('=event_id',)

    @admin.display(description='Subject')
    def masked_subject(self, obj):
        return mask_identifier(obj.subject)

    @admin.display(description='Data')
    def formatted_data(self, obj):
        """
        The event data as indented JSON, with any subject masked.
        """
        data = obj.data
        if isinstance(data, dict) and 'subject' in data:
            data = {**data, 'subject': mask_identifier(str(data['subject']))}
        return format_html('<pre>{}</pre>', json.dumps(data, indent=2, sort_keys=True))


@admin.register(ResellerOrderItem)
class ResellerOrderItemAdmin(ViewOnlyAdmin):
    """
    View-only. The EFID is shown masked, and only on the detail page. Search matches an exact order item ID or EFID.
    """
    exclude = ('efid',)
    readonly_fields = ('masked_efid',)
    list_display = (
        'order_item_id', 'product', 'status', 'purchase_date', 'licensed_at', 'engagement_sent_at', 'needs_review',
        'review_reason', 'refunded_at', 'canceled_at',
    )
    list_filter = ('product', 'status', 'needs_review', 'review_reason')
    search_fields = ('=order_item_id', '=efid')

    @admin.display(description='EFID')
    def masked_efid(self, obj):
        return mask_identifier(obj.efid)
