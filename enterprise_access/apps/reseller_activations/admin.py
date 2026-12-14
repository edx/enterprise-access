"""
Admin for the reseller_activations app.

Tenant configuration is edited here. Order items and events are view-only and never show the EFID in a list.
"""
from django.contrib import admin
from simple_history.admin import SimpleHistoryAdmin

from enterprise_access.apps.reseller_activations.models import (
    ResellerInboundEvent,
    ResellerOrderItem,
    ResellerTenantConfig
)


@admin.register(ResellerTenantConfig)
class ResellerTenantConfigAdmin(SimpleHistoryAdmin):
    """
    Edit which enterprise customer each reseller vendor ID and product ID belongs to.
    """
    list_display = ('enterprise_customer_uuid', 'reseller', 'vendor_id', 'product_ids', 'is_active', 'modified')
    list_filter = ('reseller', 'is_active')
    search_fields = ('enterprise_customer_uuid', 'vendor_id')


class ViewOnlyAdmin(admin.ModelAdmin):
    """
    Shows rows without letting anyone add, change or delete one. These models keep no history.
    """

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ResellerOrderItem)
class ResellerOrderItemAdmin(ViewOnlyAdmin):
    """
    View-only. The EFID is shown on the detail page only.
    """
    list_display = (
        'order_item_id', 'tenant', 'product_id', 'purchase_at', 'service_valid_until', 'first_seen_at', 'sources',
    )
    list_filter = ('tenant',)
    search_fields = ('order_item_id',)


@admin.register(ResellerInboundEvent)
class ResellerInboundEventAdmin(ViewOnlyAdmin):
    """
    View-only. Replay failed or ignored events with ./manage.py replay_reseller_inbound_events.
    """
    list_display = ('event_id', 'event_type', 'status', 'error', 'event_time', 'created', 'processed_at')
    list_filter = ('status', 'reseller', 'event_type')
    search_fields = ('event_id',)
