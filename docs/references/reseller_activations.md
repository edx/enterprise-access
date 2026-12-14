# Reseller activations data model (UHC)

UHC's store sends an event to enterprise-access each time something happens to a member's purchase. This app keeps
every event as received, and the purchases built from them.

Code: `enterprise_access/apps/reseller_activations/`. Epic ENT-12560; models from ENT-12589. The webhook that
writes these rows (`POST /api/v1/reseller/uhc/events/`) comes in a later change.

```
Member buys on UHC Store
  -> UHC sends an event (OAuth2 client-credentials JWT, Authorization: Bearer)
  -> POST /api/v1/reseller/uhc/events/
       1. store the event in reseller_activations_resellerinboundevent (once per event_id)
       2. BILL only: create or update reseller_activations_resellerorderitem by (vendor_id, order_item_id)
```

## Tables

### `reseller_activations_resellerinboundevent`: every event, as received (the audit trail)

| Column | Type | Null | From the payload |
| --- | --- | --- | --- |
| `uuid` | char(32), primary key | no | |
| `event_id` | varchar(128), **unique** | no | `id` |
| `event_type` | varchar(128) | no | `type`, as sent (UHC sends both `uhc.` and `hc.` prefixes) |
| `vendor_id` | varchar(64) | no | `vendorId` |
| `event_time` | datetime(6) | no | `time` |
| `payload` | json | no | the whole request body, unchanged |
| `created` | datetime(6) | no | when we received it |
| `modified` | datetime(6) | no | |

Rows are never changed, so this table is the audit trail and needs no history table. Because `event_id` is unique, a
resent event is stored once: insert with `get_or_create(event_id=...)`.

### `reseller_activations_resellerorderitem`: one row per item bought, from BILL events only

| Column | Type | Null | From the payload |
| --- | --- | --- | --- |
| `uuid` | char(32), primary key | no | |
| `vendor_id` | varchar(64) | no | `vendorId` |
| `order_item_id` | varchar(64) | no | `data.orderItemId` |
| `product_id` | varchar(64) | no | `data.productId` |
| `efid` | varchar(128), indexed | no | `subject` |
| `purchase_at` | datetime(6) | no | `data.transactionDate` |
| `service_valid_until` | datetime(6) | yes | `data.serviceValidUntil` |
| `first_seen_at` | datetime(6) | no | when we first heard of the item |
| `cohort_month` | varchar(7) | no | the month of `purchase_at`, as `YYYY-MM` |
| `created` | datetime(6) | no | |
| `modified` | datetime(6) | no | |

`(vendor_id, order_item_id)` is **unique** (`unique_reseller_order_item`), so a repeated BILL updates the item
rather than adding another. `efid` is indexed (`reseller_item_efid_idx`) to find a member's items.

`cohort_month` is checked as `YYYY-MM` by model validation, not by the database: code that writes it must compute
it from `purchase_at`.

## Payload quirks to handle when writing rows

- `type` may start with `hc.` instead of `uhc.`; it's stored as sent.
- Values may carry stray whitespace, e.g. `"serviceValidUntil": "2026-01-31T20:21:19Z "`. The raw payload keeps it;
  trim before parsing into `resellerorderitem`.

## PII

- The member's EFID is in `resellerinboundevent.payload.subject` and `resellerorderitem.efid`. Nothing purges it yet
  (`pii_retirement: retained`).
- Admin is view-only for both tables and never shows a raw EFID: `****` and its last 4 characters. Order item search
  matches an exact EFID or order item ID only.
