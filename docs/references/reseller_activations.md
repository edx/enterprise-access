# Reseller activations (UHC): data model, token and events API

UHC's store sends an event to enterprise-access each time something happens to a member's purchase. This app keeps
every event as received, and the purchases built from them.

Code: `enterprise_access/apps/reseller_activations/` (models, `api.py`) and `apps/api/v1/views/reseller_activations.py`.
Epic ENT-12560; models from ENT-12589, API from ENT-12590.

```
UHC Store
  -> POST /api/v1/reseller/uhc/token/   (OAuth2 client credentials)
       enterprise-access asks the LMS for a JWT, returns it as token_type Bearer
  -> POST /api/v1/reseller/uhc/events/  (Authorization: Bearer <jwt>)
       in one transaction:
       1. store the event in reseller_activations_resellerinboundevent (every delivery, a resend too)
       2. first delivery of the event_id, BILL only: create or update reseller_activations_resellerorderitem
          by (vendor_id, order_item_id)
       then 202
```

## Token endpoint: `POST /api/v1/reseller/uhc/token/`

UHC's System Manual (p.34) has UHC get a token from a *vendor* token endpoint with OAuth2 client credentials, no scope,
and expects `access_token`, `expires_in` and `token_type: Bearer` back. enterprise-access only verifies edX JWTs, and
the LMS returns an opaque token unless the request adds the non-standard `token_type=jwt`. So this endpoint takes UHC's
standard request, forwards it to the LMS's `/oauth2/access_token` (at `SOCIAL_AUTH_EDX_OAUTH2_URL_ROOT`) with
`token_type=jwt`, and returns the JWT as a Bearer token. enterprise-access stores no secret: the client is an LMS OAuth2
application.

- Request: `application/x-www-form-urlencoded` (JSON also works), `grant_type=client_credentials`, and the client ID and
  secret either in the form or with HTTP Basic (RFC 6749 §2.3.1), not both.
- `200 {"access_token": "<jwt>", "token_type": "Bearer", "expires_in": <seconds from the LMS>}`, `Cache-Control: no-store`.
- Errors follow RFC 6749 §5.2, `{"error": "..."}`: 400 `unsupported_grant_type` or `invalid_request`; 401
  `invalid_client` (with `WWW-Authenticate`), also for a client ID not in `UHC_EVENTS_OAUTH2_CLIENT_IDS`, which is
  refused without calling the LMS; the LMS's own 400/401 errors are passed on; 503 `temporarily_unavailable` if the LMS
  can't be reached, fails, or doesn't return a JWT.
- Throttled per client IP (`reseller_uhc_token`, 30/minute).
- The secret and the token are never logged; the client ID is.

## Events endpoint: `POST /api/v1/reseller/uhc/events/`

One event per request, `application/json` or `application/cloudevents+json`.

- **Authentication**: `ServiceJwtAuthentication` verifies the JWT exactly as `JwtAuthentication` does, but accepts the
  `Bearer` prefix as well as `JWT`, and never reads the JWT cookie. Only users in `UHC_EVENTS_SERVICE_USERNAMES` (the
  owner of the LMS OAuth2 application) get past the permission check: 401 without a valid JWT, 403 for anyone else.
- **Validation**: `id`, `type`, `vendorId`, `subject`, `time` and `data` (an object) are required. `type` must be
  `uhc.uhcstore.transaction.external.v1` or `uhc.uhcstore.subscription.external.v1`, compared in lower case with
  `hc.` read as `uhc.` (a `hc.` type is accepted and logged with the alert prefix). For a transaction event,
  `data.transactionType` must be BILL, FAILED or REFUND (any case), and a BILL also needs `orderItemId`, `productId`
  and `transactionDate`. Values are trimmed; a blank `serviceValidUntil` is null. Any other failure is a 400 naming
  the field, and nothing is stored.
- **Replies**: `202 {"id": "<event id>", "status": "accepted"}`, or `"duplicate"` for an event ID we already have.
  A duplicate is stored as a new row, so the audit trail shows every delivery, but it changes no order item, even if
  its content differs (that is logged). Two deliveries of a new event ID that arrive at the same moment may both be
  applied; with the same content that gives the same order item as one.
- **Processing** is synchronous, in one transaction, so an event is never stored without its order item. Events may
  arrive more than once, in any order, so a BILL is merged into an existing order item field by field:
  `purchase_at` (and `cohort_month`) only moves earlier, `service_valid_until` only moves later, `first_seen_at` is
  set once. A BILL for an order item that belongs to another EFID or product changes nothing and is logged with the
  alert prefix. FAILED, REFUND and subscription events are stored only: nothing removes access yet.
- **Monitoring**: custom attributes `reseller_uhc_event_result` (`accepted`, `duplicate`, `invalid`),
  `reseller_uhc_event_type` and `reseller_uhc_token_result`. Log lines that need an alert start with
  `[Reseller events ALERT]`. Logs never contain an EFID or a request body.

Not done yet: checking `vendorId` and `productId` against a tenant configuration (none exists yet), and purging old
events.

## Setting up a client

1. In the LMS, create a service user (e.g. `uhc_events_worker`) and an OAuth2 application it owns with the client
   credentials grant: `./manage.py lms create_dot_application uhc_events uhc_events_worker --client-id <id>
   --client-secret <secret>`.
2. In enterprise-access, set `UHC_EVENTS_OAUTH2_CLIENT_IDS = ['<id>']` and
   `UHC_EVENTS_SERVICE_USERNAMES = ['uhc_events_worker']`. Both are empty by default, so both endpoints refuse everyone.
   List only service users that already exist in the LMS, so nobody else can register the username.
3. Give UHC the token URL, the events URL, and the client ID and secret.

```
curl -X POST $EA/api/v1/reseller/uhc/token/ -u '<id>:<secret>' -d grant_type=client_credentials
curl -X POST $EA/api/v1/reseller/uhc/events/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d @event.json
```

## Tables

### `reseller_activations_resellerinboundevent`: every event, as received (the audit trail)

| Column | Type | Null | From the payload |
| --- | --- | --- | --- |
| `uuid` | char(32), primary key | no | |
| `event_id` | varchar(128), indexed | no | `id` |
| `event_type` | varchar(128) | no | `type`, as sent (UHC sends both `uhc.` and `hc.` prefixes) |
| `vendor_id` | varchar(64) | no | `vendorId` |
| `event_time` | datetime(6) | no | `time` |
| `payload` | json | no | the whole request body, unchanged |
| `created` | datetime(6) | no | when we received it |
| `modified` | datetime(6) | no | |

Rows are never changed, so this table is the audit trail and needs no history table. Each delivery is a new row, so a
resent event appears once per delivery: `event_id` is not unique, only indexed (`reseller_event_id_idx`), and the
earliest row (by `created`) is the delivery that was applied. Made non-unique in migration `0002`.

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
