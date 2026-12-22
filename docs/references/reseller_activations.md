# Reseller activations data model (UHC)

UHC's store sends an event to enterprise-access each time something happens to a member's purchase. This app keeps
every event, one row per purchase that tracks it until its license is activated and UHC is told, and the mapping from
each UHC product to the edX setup that serves it.

Code: `enterprise_access/apps/reseller_activations/`. Epic ENT-12560; models from ENT-12589. The webhook, event
processing, licensing and Member Engagement come in later changes.

```
Member buys on UHC Store
  -> UHC sends an event (standard edX JWT)
  -> store it in resellerinboundevent (once per reseller + event_id), status received
  -> BILL: create resellerorderitem for the product (resellerproduct), status paid
  -> member logs in through the product's SSO provider -> license assigned (assigned)
  -> member activates the license in the Learner Portal (licensed)
  -> Member Engagement call tells UHC (engagement_sent_at)
```

All sales are final: a REFUND, FAILED or CANCELED event is recorded (`refunded_at`, `canceled_at`) and never stops
or takes back the license.

## Tables

### `reseller_activations_resellerproduct`: one row per reseller product (edited in admin, with history)

| Column | Type | Null | Meaning |
| --- | --- | --- | --- |
| `uuid` | char(32), primary key | no | |
| `reseller` | varchar(32) | no | `uhc` |
| `vendor_id` | varchar(64) | no | edX's vendor ID at the reseller (`vendorId`) |
| `product_id` | varchar(64) | no | the reseller's product ID (`data.productId`), e.g. `203269_edX-Full-Access` |
| `enterprise_customer_uuid` | char(32), indexed | no | the tenant whose members get this product |
| `enterprise_catalog_uuid` | char(32) | yes | the catalog the monthly plans give access to |
| `customer_agreement_uuid` | char(32) | yes | license-manager customer agreement the monthly plans are created under |
| `license_manager_product_id` | integer | yes | license-manager product; its plan type must not require a Salesforce ID |
| `plan_title_prefix` | varchar(200) | no | monthly plans are titled `<prefix> YYYY-MM` |
| `plan_desired_num_licenses` | integer, default 500 | no | licenses in each monthly plan |
| `lms_provider_id` | varchar(255) | no | LMS SSO provider members of this product log in through |
| `is_active` | bool, default true | no | inactive products are ignored |

`(reseller, vendor_id, product_id)` is unique (`unique_reseller_product`). A product with order items can't be
deleted.

### `reseller_activations_resellerorderitem`: one row per item bought (no history table)

| Column | Type | Null | Meaning |
| --- | --- | --- | --- |
| `uuid` | char(32), primary key | no | |
| `product_id` | FK to `resellerproduct` | no | the product bought |
| `vendor_id` | varchar(64) | no | `vendorId` |
| `order_item_id` | varchar(64) | no | `data.orderItemId` |
| `efid` | varchar(128) | no | `subject`, the member's EFID. **Case-sensitive**: stored exactly as received |
| `purchase_date` | datetime(6) | no | `data.transactionDate` of the first BILL, UTC; decides the monthly plan |
| `access_ends_at` | datetime(6) | no | end of the purchase-month plan; the row is deleted 90 days after it |
| `service_valid_until` | datetime(6) | yes | latest `data.serviceValidUntil`, for reference only |
| `service_valid_until_event_time` | datetime(6) | yes | time of the event that set it, so an older event can't overwrite it |
| `status` | varchar(16), default `paid` | no | `paid` → `assigned` → `licensed` |
| `refunded_at`, `canceled_at` | datetime(6) | yes | recorded only; the license is kept |
| `lms_user_id` | integer, indexed | yes | edX user matched at login |
| `subscription_plan_uuid`, `license_uuid` | char(32) | yes | the license-manager plan and license |
| `license_assigned_at`, `licensed_at` | datetime(6) | yes | when assigned and activated; `licensed_at` is sent to UHC |
| `engagement_sent_at` | datetime(6) | yes | when UHC confirmed Member Engagement |
| `engagement_attempts` | integer, default 0 | no | Member Engagement calls tried |
| `engagement_transaction_id`, `engagement_last_error` | varchar | no | UHC's transaction ID; last error, no PII |
| `needs_review`, `review_reason` | bool (indexed), varchar(64) | no | flagged to support, and why (a `ReviewReason`) |

`(vendor_id, order_item_id)` is unique (`unique_reseller_order_item`). Indexes: `(efid, status)` and
`(status, lms_user_id)`. `is_eligible_for_license` is true only while `status` is `paid`. `flag(reason)` sets
`needs_review` and keeps the first reason.

### `reseller_activations_resellerinboundevent`: every event, stored before it is processed (no history table)

| Column | Type | Null | Meaning |
| --- | --- | --- | --- |
| `uuid` | char(32), primary key | no | |
| `reseller` | varchar(32) | no | `uhc` |
| `event_id` | varchar(128) | no | `id` |
| `event_type` | varchar(128) | no | `type`, as sent (UHC sends both `uhc.` and `hc.` prefixes) |
| `vendor_id` | varchar(64) | no | `vendorId` |
| `subject` | varchar(128) | no | the member's EFID |
| `event_time` | datetime(6) | no | `time` |
| `reseller_order_item_id` | varchar(64), indexed | no | `data.orderItemId` (not `order_item_id`: that is the FK's column) |
| `data` | json | no | `data`, unchanged |
| `status` | varchar(16), indexed, default `received` | no | `received`, `applied`, `ignored` or `failed` |
| `error`, `attempt_count`, `processed_at` | | | why it was ignored or failed (no PII), tries, last processed |
| `order_item_id` | FK to `resellerorderitem` | yes | the purchase it was applied to; cleared if that is deleted |

`(reseller, event_id)` is unique (`unique_reseller_inbound_event`), so a resent event is stored once: insert with
`get_or_create(reseller=..., event_id=...)`.

## Payload quirks to handle when writing rows

- `type` may start with `hc.` instead of `uhc.`; it's stored as sent.
- Values may carry stray whitespace, e.g. `"serviceValidUntil": "2026-01-31T20:21:19Z "`. `data` keeps it; trim
  before parsing.
- The EFID is case-sensitive, and MySQL's default collation is not: after filtering on `efid`, compare exactly in
  Python.

## PII

- The member's EFID is in `resellerorderitem.efid` and `resellerinboundevent.subject`; `lms_user_id` links it to an
  edX user. Rows are deleted 90 days after the plan ends (`pii_retirement: local_api`).
- `resellerproduct` has no PII, so only it has a history table.
- Admin: order items and events are view-only and never show a raw EFID. It is left off list pages and shown as
  `****` plus its last 4 characters on detail pages. Search matches an exact order item ID, EFID or event ID only.
