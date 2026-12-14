# UHC events webhook (reseller purchase notices)

UHC's store sends us a notice each time a member buys an edX product, is refunded, has a payment fail, or (maybe)
has a subscription status change. This webhook stores each notice once and applies it to an order item, so we
learn the purchase date, which the SAML login doesn't carry.

Status: built for local and stage testing only. Whether we need it at all is still open (UHC tech spec ADR-05,
option 5c; Confluence page 4391239719). Don't configure it in production until Privacy approves retention (gate
G-11) and Cybersecurity approves the authentication (decision D-17).

Code: `enterprise_access/apps/reseller_activations/` and `apps/api/v1/views/reseller_events.py`.

## Contract

`POST /api/v1/reseller/uhc/events/`, one event per request, `application/json` or `application/cloudevents+json`.

```json
{"id": "<UHC event ID>", "type": "uhc.uhcstore.transaction.external.v1", "vendorId": "<VID>",
 "subject": "<EFID>", "time": "2026-12-01T10:00:00Z",
 "data": {"orderItemId": "...", "productId": "<SKU>", "transactionId": "...", "transactionType": "BILL",
          "transactionDate": "2026-12-01T09:59:00Z", "serviceValidUntil": "2027-12-31T23:59:59Z"}}
```

| Reply | Meaning |
| --- | --- |
| 202 `{"status": "accepted"}` | Stored. It's applied asynchronously. |
| 202 `{"status": "duplicate"}` | We already had this event ID. Nothing changed. |
| 400 | The event doesn't match the contract. Don't resend it. |
| 401 | Missing token, or not a valid JWT (e.g. an opaque token). |
| 403 | A valid JWT for a user not in `RESELLER_EVENTS_SERVICE_USERNAMES['uhc']`. |

Validation follows the field tables in UHC's manual, which its own examples contradict (spec DR-13). So:

- values are trimmed, and `transactionType`, `updateType` and `updateValue` are upper-cased;
- the type field may be called `type` or `eventType` (question E1);
- an `hc.uhcstore.…` type is accepted as `uhc.uhcstore.…` and logged with the alert prefix;
- a date without a time zone is read as UTC (question E2);
- `transactionDate` is required for BILL only.

An unknown vendor ID or product ID is **not** a 400: the event is stored, marked `ignored`, and alerted on, so it
can be replayed once the tenant is configured.

## Authentication

UHC's OAuth2 client gets a client-credentials token from the LMS and sends it as `Authorization: Bearer <token>`.
The LMS issues an opaque token unless the request adds `token_type=jwt`, and enterprise-access verifies only JWTs.
`ServiceJwtAuthentication` accepts the `Bearer` or `JWT` prefix, verifies the JWT exactly as `JwtAuthentication`
does, and never reads the JWT cookie. UHC still has to send `token_type=jwt` (questions 7g and E10).

`RESELLER_EVENTS_SERVICE_USERNAMES` lists the LMS service users allowed per reseller. It's empty by default, so the
endpoint answers 403 to everyone. List only service users that already exist in the LMS, so no one else can
register the username.

## How events are applied

Events are assumed to arrive at least once, in any order, possibly late. `record_inbound_event()` stores the
event, unique on `(reseller, event_id)`, and queues `apply_reseller_inbound_event_task` on commit.
`apply_inbound_event()` then upserts the `ResellerOrderItem` keyed by `(vendor_id, order_item_id)`, merging each
field by its own rule, so any delivery order converges:

| Field | Rule |
| --- | --- |
| `first_seen_at` | Only ever moves earlier. |
| `purchase_at` | The earliest `transactionDate` of a BILL event. |
| `service_valid_until` | From the event with the latest `time`, whatever its transaction type. |

REFUND, FAILED and CANCELED are recorded only. Nothing removes access yet (spec D-6, question I6).

| Event status | Meaning |
| --- | --- |
| `received` | Stored, not applied yet. Resending the same event ID queues it again. |
| `applied` | Done. Never applied again. |
| `ignored` | Unknown vendor (`vendor_unknown`), unknown product (`product_unknown`), or the order item already belongs to another member or product (`order_item_conflict`). |
| `failed` | An unexpected error, recorded as its class name. The dead-letter queue. |

Replay with `./manage.py replay_reseller_inbound_events [--status failed|ignored|received] [--event-id ID] [--dry-run]`.

Logs never contain EFIDs or request bodies. Lines that need an alert start with `[Reseller events ALERT]`.

## Testing locally

1. Run devstack's `mysql80`, `redis`, `enterprise-access` and `enterprise-access-worker`, then
   `python manage.py migrate reseller_activations` in the app container.
2. Add a tenant in Django admin (*Reseller tenant configurations*) with your test vendor ID and product IDs.
3. Get a token. `settings/local.py` allows the user `uhc_events_worker`.
   - **Without the LMS:** sign a JWT with devstack's shared secret (`lms-secret`, issuer
     `http://localhost:18000/oauth2`, audience `lms-key`) and `preferred_username: uhc_events_worker`.
   - **As UHC will:** in the LMS shell, create the user `uhc_events_worker`. Then run
     `./manage.py lms create_dot_application uhc_events uhc_events_worker --client-id <id> --client-secret <secret>`
     (client credentials is the default grant type), and
     `curl -X POST localhost:18000/oauth2/access_token -d grant_type=client_credentials -d client_id=<id> -d client_secret=<secret> -d token_type=jwt`.
4. `curl -X POST localhost:18270/api/v1/reseller/uhc/events/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d @event.json`
5. Check *Reseller inbound events* and *Reseller order items* in Django admin.
