# Self-service annual renewals (Teams and Essentials)

When Stripe bills a paid self-service subscription for its next year, enterprise-access moves the customer
onto next year's License Manager plan. The code is in `customer_billing/stripe_event_handlers.py`.

## Feature switch

All of this is behind the `enterprise_access.ssp_paid_renewal` WaffleSwitch (`enterprise_access/toggles.py`,
off by default; `FEATURE_SSP_PAID_RENEWAL` in the tech spec). With it off, a paid renewal invoice only sends the
payment receipt and the renewal notice and logs an error, `invoice.created` and `invoice.payment_failed` don't
touch year 1, `past_due` deactivates every renewal's plan, and a renewed term gets the first paid year's
cancellation, reinstatement and billing error emails, as before this feature. Turning it off is the rollback.

## When an invoice is an annual renewal

`_is_annual_renewal_invoice()` returns true for an invoice with `billing_reason == 'subscription_cycle'`
when the same Stripe subscription already has an earlier `invoice.paid` that charged money. The first paid
invoice at trial end also has `subscription_cycle`, but no earlier paid invoice, so it still goes through
the trial->paid path.

## Event flow

| Event | What happens |
| --- | --- |
| `invoice.created` (renewal) | Year 1 is extended to `period.start + 7 days`. Year 1 ends at the period start, before the invoice can be paid. |
| `invoice.payment_failed` (renewal) | The same extension. It is an absolute date, so Stripe's retries don't keep pushing it out. Sets `CheckoutIntent.in_renewal_grace_period = True`. |
| `customer.subscription.updated` -> `past_due` | Only renewals that haven't been processed get their plans deactivated (`cancel_all_future_plans(include_processed=False)`). Year 1 stays active for the grace period. A failed mid-term invoice (e.g. a seat change) also keeps the current plan active until its term end; `customer.subscription.deleted` ends it if Stripe cancels. |
| `invoice.paid` (renewal) | `_process_annual_renewal()` runs (see below). Once year 2 exists, `in_renewal_grace_period` is cleared. |
| `customer.subscription.deleted` | Clears `in_renewal_grace_period` (Stripe cancels the subscription after its retries of a failed renewal charge run out). In a renewal grace period, or for a paid-up `active` subscription (its current period started with a processed renewal, and not deleted for a disputed or failed payment), only unprocessed renewals' plans are deactivated: year 1 stays active until its expiration date (the grace end here), then License Manager moves enrollments to Audit (ENT-11534). Otherwise (e.g. a failed mid-term invoice) all renewed plans are deactivated, the current one included. |

`CheckoutIntent.in_renewal_grace_period` marks the rare case of a failed renewal charge: the customer is in the
grace week, still on year 1. `invoice.created` alone (the normal short gap before payment) doesn't set it.
The CheckoutIntent Django admin shows it read-only (list column, list filter and the Status section); only the
Stripe webhooks change it.

The flag is only cleared by a processed renewal or `customer.subscription.deleted`. If Stripe's dunning
settings end a failed subscription as `unpaid` or leave it `past_due` instead of canceling it, the flag stays
`True` after year 1 has expired. Anything that reads it (such as a grace banner) should also check that the
grace week (`period.start + 7 days`) hasn't passed.

## Admin portal: failed renewal payment banner

`GET /api/v1/billing-management/subscription/` returns the banner's data as `renewal_payment` (null otherwise,
and always null with the switch off). It reads only stored data: no Stripe call and no extra model field.

| `state` | When | Response |
| --- | --- | --- |
| `grace_period` | The flag is set, the subscription is `past_due` and the grace week hasn't ended | The `past_due` subscription. Any other `past_due` subscription still returns `{}` |
| `recovered` | The subscription is `active`, the flag is cleared, its history shows it was set since the renewal date, and the grace week ended less than a week ago | The subscription, as usual |

- The renewal date is the latest subscription event's `subscription_period_start`: Stripe starts the new period
  when it creates the renewal invoice, paid or not. `grace_period_ends_at` adds `ANNUAL_RENEWAL_GRACE_PERIOD`, the
  same date year 1's License Manager expiration is extended to. `current_period_end` is the new term's end.
- Don't derive these dates from `CheckoutIntent.modified`: any save moves it (the Django admin, provisioning), and
  it is when the webhook was processed, not the renewal date.
- A flag that is set while the subscription is already `active` again (paid, renewal not processed yet) returns
  no state, so the portal can't show the success state before the renewal exists.
- `payment_method_id` is the subscription's own `default_payment_method` from the stored event. It is null when
  Stripe charges the customer's default instead (`is_default` in `GET payment-methods`).
- Showing the success state once is the portal's job.

## Processing a paid renewal

1. `resolve_renewal_product()` checks the invoice's Stripe Prices: each one must resolve to the checkout
   intent's product and nothing else. There is **no fallback** to `teams-yearly`. If a Price resolves to no
   product, another product or more than one, it logs an `outcome=halted` audit line (see "Audit logs") and
   raises `AnnualRenewalError`, so Stripe retries. Inactive (grandfathered) products are accepted.
2. It creates a License Manager `SubscriptionPlanRenewal` with no renewed plan. `prior` is the renewed plan
   of the most recently processed `SelfServiceSubscriptionRenewal`. Effective date is the invoice line's
   `period.start` (year 1's original end date) and expiration is its `period.end` (Stripe's term end, which is
   also the next renewal invoice's `period.start`). The license count comes
   from the line quantity. The renewed plan's title is set by `_renewed_plan_title()` (see "Plan titles").
3. It creates a `SelfServiceSubscriptionRenewal` with `stripe_invoice_id`, then processes the renewal,
   activates year 2 and sets year 1's expiration back to the period start (undoing any grace extension).
4. Only then does it queue the renewal receipt (see "Emails in a renewed term"), and then it marks the record
   processed. A failed attempt, including a broker error while queuing the receipt, raises before the processed
   checkpoint, so Stripe's retry sends it. A replay of a processed renewal sends nothing. A retry repeats the
   receipt if it was queued and the checkpoint save then failed (see architecture pattern #27). This is an accepted
   exception to ENT-12495's "a processing retry must not send a second receipt": it needs a database error between
   queuing the receipt and the checkpoint save. Preventing it would need a durable "receipt sent" record (a
   migration), or queuing after the checkpoint, which loses the receipt on a broker error instead. A Braze frequency
   cap is no substitute: an Essentials customer can get two receipts the same day, one per academy.

If `customer.subscription.deleted` has already canceled the subscription (its renewals are `is_canceled`, or a
`customer.subscription.deleted` summary exists for its Stripe subscription id, which covers a stale
`customer.subscription.updated` that sets `is_canceled` back to False), a renewal invoice paid or delivered
afterwards is not processed: it logs `outcome=halted` and the webhook succeeds, since a retry can't change it.
The customer may have paid, so CS refunds or reinstates by hand.
A late `invoice.created` or `invoice.payment_failed` for a canceled subscription doesn't extend year 1 or set
`in_renewal_grace_period` either (`outcome=grace_skipped_canceled`).

Only subscription item lines are read (`parent.type == 'subscription_item_details'`). The term line is the first
one that isn't a proration; one-off invoice items such as adjustments never set the seats, dates or product. An
invoice without a term line halts (`outcome=halted`). Stripe lists pending invoice items before the subscription
lines, so the webhook accepts an invoice as an SSP invoice if any line is a subscription item, not just the first.

Idempotency is keyed on `stripe_invoice_id`. A processed renewal is skipped. An unprocessed one resumes at
the processing step without creating another License Manager renewal. The resume sends the License Manager
renewal unchanged, so a renewal that fails on its data (see "Runbook") needs a manual fix before a retry can
succeed.

## Emails in a renewed term

A paid subscription's trial and first paid year keep the emails they had before this feature. In a renewed term
(year 2 or later), with the switch on, the same Stripe events send the renewal Braze campaigns instead. Each is
one campaign shared by Teams and Essentials (`product_type`), configured in edx-internal PR #15172.

`is_renewed_term()` (`customer_billing/utils.py`) decides from the webhook's subscription payload alone, so the
answer doesn't depend on which earlier events we received: the first paid term starts at `trial_end`
(`start_date` without a trial), and each renewal starts a later `current_period_start`.

| Stripe event | First paid year, or switch off | Renewed term, switch on |
| --- | --- | --- |
| `customer.subscription.updated`, `cancel_at` newly set, `active` | `send_paid_cancellation_email_task` | `send_renewal_cancellation_confirmation_email_task` (`BRAZE_SSP_RENEWAL_CANCELLATION_CONFIRMATION_CAMPAIGN_UUID`) |
| `customer.subscription.updated`, `cancel_at` cleared, `active` | `send_paid_reinstatement_email_task` | `send_renewal_reinstatement_email_task` (`BRAZE_SSP_RENEWAL_REINSTATEMENT_CAMPAIGN_UUID`) |
| `customer.subscription.updated` -> `past_due` | `send_billing_error_email_task` | `send_renewal_failed_payment_email_task` (`BRAZE_SSP_RENEWAL_FAILED_PAYMENT_CAMPAIGN_UUID`) |
| `invoice.paid` (renewal) | payment receipt + renewal notice (switch off only) | `send_renewal_receipt_email_task` (`BRAZE_SSP_RENEWAL_RECEIPT_CAMPAIGN_UUID`), once next year's plan exists |

The trial's emails and the first paid year's receipt and "trial ended, subscription started" email don't change.

- **Cancellation confirmation:** `cancellation_date` (the Stripe event's `created`), `access_end_date` (Stripe's
  `cancel_at`, else the period end), `license_count`, `renewal_amount` (the renewal that won't be charged: licenses x
  the subscription item's Price `unit_amount`, before coupons and tax, as ENT-11275 defines it; left out for a Price
  without one).
- **Reinstatement:** `reinstatement_date` (the Stripe event's `created`), `renewal_date`, `new_term_end_date`,
  `license_count` and `payment_method`, as the 40-day and 72-hour reminders compute them, and `renewal_amount`
  computed as the cancellation email's (ENT-12496: "the plan's own renewal price from its Stripe Price"), so one
  subscription's two emails agree. The reminders' `renewal_amount` is Stripe's invoice preview instead, which differs
  only when a coupon or a pending invoice item was added in Stripe by hand (checkout applies neither).
- **Failed payment:** `renewal_date`, `grace_end_date` (renewal date + `ANNUAL_RENEWAL_GRACE_PERIOD`, the date year 1
  is kept active to), `new_term_end_date`, `license_count`, `renewal_amount` (what is left to pay on the unpaid
  invoice: its `amount_remaining`, so a partial payment or credit is taken off, else its `amount_due`), `invoice_url`,
  `payment_method` (the card or bank account Stripe charges). Sent once, on the status change to `past_due`; Stripe's retries during
  the week don't change the status again. If the failing invoice isn't a `subscription_cycle` invoice (e.g. a
  mid-term change in a renewed term), there is no grace week, so the task queues the billing error email instead.
  The email promises the grace week, so it is sent only once `invoice.payment_failed` has kept year 1 active
  (`CheckoutIntent.in_renewal_grace_period`). Stripe can deliver that event after the `past_due` update, so the task
  retries up to `RENEWAL_GRACE_PERIOD_WAIT_RETRIES` (3) times, `RENEWAL_GRACE_PERIOD_WAIT_SECONDS` (60) apart,
  reading Stripe again each time. If the flag still isn't set (e.g. the extension halted, so year 1 ends on the
  renewal date), it queues the billing error email instead.
- **Receipt:** `renewal_date` and `new_term_end_date` (the invoice's term line, so a renewal paid late in the grace
  week keeps the original dates), `payment_date` (the invoice's `paid_at`), `license_count`, `renewal_amount` (the
  invoice's `amount_paid`), `payment_method`, `invoice_number`, `invoice_url` (the hosted invoice page) and
  `invoice_pdf_url` (Stripe's `invoice_pdf`). `payment_method` is the one that paid the invoice, not the
  subscription's default (a grace-week payment on the hosted invoice page can use another card). Our Stripe API version
  has no `Invoice.payment_intent`, so the task reads it from the invoice's paid `InvoicePayment`. It is left out when
  no PaymentIntent paid the invoice (e.g. it was paid from the customer's credit balance), or when Stripe refuses the
  lookup with an error the task doesn't retry (`InvalidRequestError`, `PermissionError`), so the receipt still goes.
  The other renewal emails' `payment_method` (the one Stripe will charge) is left out on the same errors. An
  invoice without a subscription term line gets no receipt and logs an error: the handler only queues the receipt
  after renewing the term that line bills, so it would be a bug.

All four also send `billing_url` (the admin portal's Billing tab) and the common `product_type`,
`product_type_display`, `academy_name` and `organization`. A property with no value is left out rather than sent
empty, so each template needs a fallback (or an `{% if %}`) for `payment_method`, `academy_name` (Teams has none) and
`renewal_amount`. The cancellation, reinstatement and failed payment tasks read the subscription from Stripe again,
uncached, and send nothing if the change no longer holds (reinstated, canceled again, or paid). All four retry
transient Stripe errors.

All four are queued at most once per Stripe event (`_queue_email_once_per_event`): Stripe can deliver an event we
already handled again, e.g. when our response is lost, and the cancel, reinstate and `past_due` emails are decided
by comparing with the event before it, which the redelivery repeats. A retry after a failed handler still queues
the email (architecture pattern #27). The trial's and first paid year's emails don't have this guard, so a
redelivery repeats them.

## Audit logs and monitoring

Every renewal step logs one line in a fixed format (`_log_renewal()`), for the audit trail and for Datadog
monitors:

```
[SSPAnnualRenewal] outcome=<outcome> checkout_intent_uuid=... enterprise_slug=... invoice_id=... <details>
```

| `outcome` | Level | Meaning |
|---|---|---|
| `halted` | ERROR | Renewal stopped on purpose (missing/mismatched product, no paid plan, ...). `reason=` says why. |
| `failed` | ERROR | Unexpected error (e.g. a License Manager API error). `step=` is `process` or `grace_extension`. |
| `switch_off` | ERROR | A renewal was paid but `ssp_paid_renewal` is off, so it must be handled by hand. |
| `lm_renewal_created` | INFO | License Manager returned the renewal (`license_manager_renewal_id`, `prior_plan_uuid`), logged before the local record is saved. |
| `created` | INFO | Local `SelfServiceSubscriptionRenewal` saved (`renewal_id`, `license_manager_renewal_id`, `product`, `licenses`). |
| `processed` | INFO | Year 2 is active (`prior_plan_uuid`, `renewed_plan_uuid`). |
| `already_processed` | INFO | Replayed `invoice.paid`, skipped. |
| `grace_extended` | INFO | Year 1 kept active until `expiration_date` (renewal invoice created or charge failed). |
| `grace_skipped_already_renewed` | INFO | Grace extension skipped, the invoice is already renewed. |
| `grace_skipped_canceled` | INFO | Grace extension skipped, the subscription is already canceled. |
| `grace_period_started` / `grace_period_ended` | INFO | `in_renewal_grace_period` was set / cleared. |

`halted`, `failed` and `switch_off` all mean the customer may have paid without getting next year's plan.
Stripe retries the webhook, so the same invoice can log them more than once. A monitor on
`"[SSPAnnualRenewal]" status:error` covers all three.

## Plan titles

License Manager requires plan titles to be **unique per customer agreement**. Processing a renewal whose
title is already taken fails with a 500 (a MySQL duplicate-key error), and the customer has paid but gets no
new plan.

Both products follow the ENT-12202 naming convention used for the plans Salesforce provisions, with the
renewal invoice's seat count and the month and year the renewed term **ends**:

- **Essentials:** `[Company Name] [# licenses] SUBS [Month YYYY] - Essentials [Academy Name] PAID`
- **Teams:** `[Company Name] [# licenses] SUBS [Month YYYY] - Teams PAID`

For example, a year 2 running Nov 2027 to Nov 2028 is `Acme 10 SUBS November 2028 - Teams PAID`. The month
and year make each term unique. The end month matches what the admin portal shows: for Essentials it builds
this title itself from the Stripe billing period and ignores the License Manager title; for Teams it shows the
License Manager title. Without a title, License Manager would default to `{prior title} - Renewal {year}`,
which grows each year (`Acme - Renewal 2027 - Renewal 2028`).

## Runbook

Each case below logs `outcome=failed step=process` on every Stripe retry. The customer has paid, and year 1
expires at `period.start + 7 days`, so fix it within the grace week. After the fix, resend the `invoice.paid`
event from the Stripe dashboard (or wait for Stripe's next retry). The retry resumes the existing License
Manager renewal.

- **Duplicate plan title** (License Manager 500, MySQL duplicate-key error on the title). A plan with the same
  title already exists under the customer agreement, e.g. one created by hand. Rename the conflicting plan in
  the License Manager Django admin (subscription plans), or change the renewal's `renewed_plan_title` through
  the API below.
- **"Cannot renew for fewer than the number of original activated licenses"** (License Manager 422). The
  renewal invoice's seat count is below the licenses year 1 copies forward (assigned plus activated). Either
  the customer frees up licenses, or CS raises the renewal's `number_of_licenses` through the API below and
  adjusts the Stripe subscription quantity to match.
- **License Manager renewal created, local record missing** (`outcome=lm_renewal_created` with no
  `outcome=created` after it for the invoice, then `outcome=failed step=process`). Saving the
  `SelfServiceSubscriptionRenewal` failed. Usually no fix is needed: the retry asks License Manager again for the
  same prior plan, License Manager returns the same unprocessed renewal (an exact match, 200), and the retry links
  it. If retries fail with a 422 "Conflicting renewal" from License Manager instead, that renewal was already
  processed. Re-link it by hand in a Django shell, with the `license_manager_renewal_id` and `prior_plan_uuid`
  from the `lm_renewal_created` line, and the `invoice.paid` event's `StripeEventData`:

  ```python
  SelfServiceSubscriptionRenewal.objects.create(
      checkout_intent=checkout_intent,
      subscription_plan_renewal_id=<license_manager_renewal_id>,
      prior_subscription_plan_uuid='<prior_plan_uuid>',
      stripe_event_data=StripeEventData.objects.get(event_id='<invoice.paid event id>'),
      stripe_subscription_id='<sub_...>',
      stripe_invoice_id='<in_...>',
      effective_date=<the invoice line's period.start>,
  )
  ```

  Then resend `invoice.paid`. The retry processes the renewal again, which License Manager returns unchanged
  with year 2, and finishes the renewal.

Change an SSP renewal with `PATCH /api/v1/provisioning-admins/subscription-plan-renewals/<id>/` on License
Manager, where `<id>` is the `license_manager_renewal_id` in the `outcome=lm_renewal_created` audit line. For example,
`{"renewed_plan_title": "..."}` or `{"number_of_licenses": 15}`. It needs the `enterprise_provisioning_admin`
role, and accepts a JWT or a logged-in session (the License Manager API docs page). **Don't use the License
Manager Django admin to edit the renewal:** its form rejects every SSP renewal during the grace week, because
the effective date is in the past and before year 1's extended expiration, and SSP renewals have no
Salesforce opportunity ID.

`invoice.created` and `invoice.payment_failed` with no processed paid plan to keep active log
`outcome=halted` but don't fail the webhook, since a retry can't fix that. `invoice.paid` halts on the same
problem and does fail, so it keeps alerting.

## Trial->paid renewal (first paid invoice)

The first paid `invoice.paid` after the trial processes the provisioning-time `SelfServiceSubscriptionRenewal`
(`_handle_invoice_paid_status_updated()`):

1. It activates the first paid plan (`renewed_subscription_plan_uuid`, set at provisioning) **before** asking
   License Manager to process the renewal, so a renewal that can't be processed never leaves the customer
   without an active plan.
2. License Manager's `process/` endpoint merges into the paid plan instead of requiring it to be empty. If the
   first charge fails (e.g. a card decline) the trial ends while Stripe retries, and admins can assign licenses
   on the paid plan before the renewal runs (ENT-12568). Learners who already hold a license there keep it, and
   the rest of the trial learners are copied into its unassigned licenses.
3. If License Manager still refuses (409/422, e.g. the paid plan's assigned licenses plus the trial learners
   exceed its seats), the client raises `RenewalProcessingError`. The handler logs
   `[SSPTrialToPaidRenewal] outcome=halted checkout_intent=... renewal_id=... subscription_plan_renewal_id=...
   stripe_event_id=...` at ERROR and returns 2xx: a redelivery can't fix it, and it would page on-call and
   email the customer again. Alert on that log line. The renewal stays unprocessed: fix the seats (or the
   licenses) in License Manager, then call `process/` for `subscription_plan_renewal_id` and set the local
   record's `processed_at`. Any other error is raised, so Stripe redelivers the event.
4. The payment receipt is queued first, so it goes out even when the rest of the handler keeps failing (a
   seat-change invoice, for example, has no renewal and raises on every delivery). It's queued on the event's
   first delivery only: `persist_stripe_event()` marks the delivery that created the `StripeEventData` record,
   and `_send_payment_receipt_once()` skips Stripe redeliveries and Django admin replays. If queuing fails on the
   first delivery (a broker error), that receipt is lost; it's logged at ERROR, so resend it by hand.

## Gotchas

- **Invoice lines have no `price` object.** Since Stripe API `2025-03-31.basil`, a line only carries the
  Price ID under `pricing.price_details.price`. To read the `ssp_product_slug` metadata, the Price is
  fetched with `stripe.Price.retrieve`. A Price without that metadata is matched to an `SspProduct` by
  `stripe_price_lookup_key`.
- **Invoices have no `payment_intent` or `charge`.** Since the same API version, an invoice's payments are
  `InvoicePayment` objects, and `payments` is not in the webhook payload. To find what paid an invoice, list them
  (`stripe.InvoicePayment.list(invoice=..., status='paid', expand=['data.payment.payment_intent'])`), as
  `send_renewal_receipt_email_task` does. Code that still reads `invoice['payment_intent']` (e.g. the first paid
  year's `send_payment_receipt_email`) gets None and falls back.
- **License Manager builds year 2 from year 1.** When `renewed_subscription_plan` is null, processing
  copies year 1's `product_id`, `enterprise_catalog_uuid` (so the same catalog query and academy
  association) and `is_active`. The renewal create API has no product field; unknown fields are dropped
  without an error.
- **Provisioning doesn't link invoices.** `GetCreateSubscriptionPlanRenewalStep` leaves `stripe_invoice_id`
  empty: at provisioning the latest `invoice.paid` is the $0 trial invoice, and linking it would stop
  `invoice.created` from linking the real trial->paid invoice (tech spec KD-17). Annual renewals set the field
  when they create their row from the paid invoice.
