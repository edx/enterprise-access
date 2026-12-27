Subscription and Renewal Lifecycle
==================================

Overview
--------

The customer billing domain manages the complete lifecycle of self-service enterprise subscriptions,
from initial checkout through annual renewals. This system orchestrates interactions between Stripe (payments),
Salesforce (CRM), License Manager (subscription management), and Braze (email notifications)
to provide a seamless subscription experience.

**Key Principles:**

* **One CheckoutIntent per Customer**: Each enterprise customer has a single CheckoutIntent that serves as the long-lived subscription tracker
* **Event-Driven Architecture**: Stripe webhooks drive state transitions and trigger downstream processing
* **Service Orchestration**: Enterprise Access acts as the central coordinator between external systems
* **Audit Trail**: All events and state changes are persisted for debugging and compliance

Architecture Overview
---------------------

The subscription lifecycle spans five main services, each with distinct responsibilities:

**Stripe (Payment Processing)**

* Manages payment methods, invoicing, and billing cycles
* Sends webhooks for customer-driven subscription state changes
* Stores subscription metadata linking back to enterprise record (the ``CheckoutIntent`` identifier)

**Salesforce (CRM & Opportunity Management)**

* Tracks sales opportunities and revenue recognition
* Creates Opportunity Line Items (OLIs) for accounting
* Initiates provisioning requests via APIs

**Enterprise Access (Orchestration)**

* Processes Stripe webhooks and maintains customer subscription state
* Provides provisioning API for Salesforce integration
* Provides REST and BFF APIs for integration with our frontends
* Orchestrates License Manager ``SubscriptionPlan`` and renewal operations
* Triggers Braze email campaigns at key lifecycle events

**License Manager (Subscription & License Management)**

* Manages subscription plans and license allocation (i.e. the core edX Enterprise subscription domain records)
* Processes subscription renewals and transitions

**Braze (Email Notifications)**

* Handles transactional email delivery to enterprise admins
* Campaigns are triggered via API from Enterprise Access Celery tasks

Core Models and Relationships
-----------------------------

**CheckoutIntent**

The central subscription tracker that maintains the complete lifecycle of an enterprise customer's subscription.
Originally designed for checkout sessions, it has evolved into the permanent record linking all
self-service-subscription-related activities for a given customer.

Key Fields:

* ``enterprise_uuid``: Links to the enterprise customer in downstream systems
* ``stripe_customer_id``: Links to the Stripe customer record
* ``state``: Tracks the overall subscription state. Full state machine:

  .. code-block:: text

      CREATED → PAID → FULFILLED                  (happy path)
      CREATED → EXPIRED                           (24-hour timeout, no payment)
      PAID    → ERRORED_BACKOFFICE                (Salesforce integration failure)
      PAID    → ERRORED_PROVISIONING              (provisioning workflow failure)
      PAID    → ERRORED_FULFILLMENT_STALLED       (workflow never started/completed, detected by management command)
      ERRORED_* → FULFILLED                       (recovery path)

* ``workflow``: Links to the provisioning workflow that created the subscription

**StripeEventData**

Persists the raw payload from all Stripe webhook events that we handle. Ultimately facilitates core business logic,
audit, and debugging purposes.

Key Fields:

* ``event_id``: Stripe's unique event identifier
* ``event_type``: The type of Stripe event (e.g., 'invoice.paid', 'customer.subscription.updated')
* ``checkout_intent``: Links the event to the relevant subscription
* ``data``: Complete JSON payload from Stripe
* ``handled_at``: Set after all handler logic completes successfully; null means the event was
  received but not fully processed

``checkout_intent`` is resolved from Stripe subscription metadata. The lookup prefers
``checkout_intent_uuid`` (UUID field, added post-launch) and falls back to ``checkout_intent_id``
(integer PK, legacy records). Both are embedded in the Stripe subscription's metadata at checkout
session creation.

**StripeEventSummary**

Extracts and normalizes key data from Stripe events for easier querying and analysis, especially for
cross-service data-linkage.

Key Fields:

* ``subscription_plan_uuid``: Links to the License Manager subscription plan
* ``stripe_subscription_id``: Stripe's subscription identifier
* ``subscription_status``: Current Stripe subscription status (trialing, active, past_due, canceled)
* ``subscription_cancel_at``: Timestamp when subscription is scheduled to cancel (if any)

**SelfServiceSubscriptionRenewal**

Tracks the processing of subscription renewals,
particularly the transition from trial to paid and subsequent annual renewals.

Key Fields:

* ``subscription_plan_renewal_id``: UUID of the renewal record in License Manager
* ``stripe_event_data``: Links to the specific Stripe event that triggered the renewal
* ``stripe_invoice_id``: Links to the Stripe invoice for this renewal period
* ``processed_at``: Timestamp when the renewal was successfully processed
* ``is_canceled``: Whether the subscription is currently canceled
* ``subscription_cancel_at``: Timestamp when the subscription is scheduled to cancel

Subscription Lifecycle States
-----------------------------

**Trial Creation and Provisioning**

When a customer completes self-service checkout,
Stripe creates a subscription in trial status and sends an ``invoice.paid`` event (amount=$0). This triggers:

1. CheckoutIntent state transitions from CREATED -> PAID -> FULFILLED
2. Salesforce receives the webhook and creates Account/Contact/Opportunity records
3. Salesforce calls the ``/provisioning`` API to create our internal enterprise customer and subscription records
   (for both the trial and 1st paid plan) via API calls to downstream services

*Braze Emails:* Signup confirmation email sent after provisioning completes.

* ``BRAZE_ENTERPRISE_PROVISION_SIGNUP_CONFIRMATION_CAMPAIGN`` - Signup confirmation with subscription dates, amounts, and names.

**Trial Period (72 Hours Before End)**

Stripe sends a ``customer.subscription.trial_will_end`` event 72 hours before the trial ends.

*Braze Emails:* ``BRAZE_ENTERPRISE_PROVISION_TRIAL_ENDING_SOON_CAMPAIGN`` - Reminder email with
subscription details, renewal amount, and management link.

**Trial-to-Paid Transition**

When the trial period ends, Stripe automatically:

1. Transitions the subscription to ``active`` status
2. Creates the first invoice (amount > $0), sending an ``invoice.created`` event.
3. Charges the invoice, sending an ``invoice.paid`` event.

The two-event split is intentional. ``invoice.created`` pre-links the Stripe invoice ID to the
``SelfServiceSubscriptionRenewal`` record (matched by subscription ID + invoice period start date).
``invoice.paid`` then looks up the renewal directly by ``stripe_invoice_id`` rather than re-matching
by date. If ``invoice.paid`` arrives before ``invoice.created`` (Stripe delivers webhooks
out-of-order), the handler raises an exception to force a Stripe retry rather than silently
dropping the renewal.

On ``invoice.paid`` (amount > $0), Enterprise Access:

1. Looks up the ``SelfServiceSubscriptionRenewal`` by ``stripe_invoice_id`` (linked during ``invoice.created``)
2. Calls License Manager's ``/api/v1/provisioning-admins/subscription-plan-renewals/{id}/process/`` endpoint
3. License Manager processes the renewal from trial -> paid subscription plan
4. Marks the ``SelfServiceSubscriptionRenewal`` as processed
5. Activates the paid subscription plan in License Manager

*Braze Emails:*

* ``BRAZE_ENTERPRISE_PROVISION_PAYMENT_RECEIPT_CAMPAIGN`` - Payment receipt with amount, license count, billing details
* ``BRAZE_ENTERPRISE_PROVISION_TRIAL_END_SUBSCRIPTION_STARTED_CAMPAIGN`` - Confirmation that trial has ended and paid subscription is active

**Active Subscription Management**

During the active subscription period:

* Subsequent ``invoice.paid`` events (amount > $0) trigger payment receipt emails
* Salesforce creates paid Opportunity Line Items
* Salesforce calls ``/api/v1/provisioning/subscription-plan-oli-update`` API to associate the OLI with the paid subscription plan

*Braze Emails:* ``BRAZE_ENTERPRISE_PROVISION_PAYMENT_RECEIPT_CAMPAIGN`` on each successful payment.

**Payment Errors (past_due)**

We rely on Stripe's Pending Updates feature to help prevent subscriptions from becoming active
before a payment is *successfully* processed. When a payment fails, the Stripe subscription enters a ``past_due``
state via ``customer.subscription.updated``. When we observe this state:

* *Future* License Manager subscription plans related to the Stripe subscription are deactivated
  (``is_active=False``) via ``cancel_all_future_plans()``. Which plans count as future depends on the
  ``enterprise_access.ssp_paid_renewal`` WaffleSwitch:

  * **Switch off** (original MVP rule): the renewed plan of *every* renewal, processed or not. A processed
    renewal's renewed plan is the *current* paid plan, so access ends at once.
  * **Switch on** (``include_processed=False``): only the renewed plans of renewals that have **not been
    processed** (e.g. the first paid plan while the customer is still in trial). Plans of processed renewals
    are current or past plans; they stay active and end on their ``expiration_date``, when License Manager's
    daily ``expire_subscriptions`` job moves enrollments to Audit.

*Braze Emails:* ``BRAZE_BILLING_ERROR_CAMPAIGN`` - Notifies admins of payment failure with link to update payment method.
In a renewed term (year 2 or later) with ``ssp_paid_renewal`` on, ``BRAZE_SSP_RENEWAL_FAILED_PAYMENT_CAMPAIGN_UUID``
is sent instead: the renewal charge failed and the grace week started (see "Emails in a Renewed Term" below). It is
sent only once ``invoice.payment_failed`` has kept the current plan active (``in_renewal_grace_period``); if that
never happens, the billing error email is sent, since the plan then ends on the renewal date.

**Subscription Cancellation (Scheduled)**

When a customer schedules cancellation (e.g., via Stripe billing portal), Stripe sends
``customer.subscription.updated`` with ``cancel_at`` set to a future timestamp.

On cancellation scheduling:

* ``SelfServiceSubscriptionRenewal`` records are updated with ``subscription_cancel_at`` timestamp
* **Note:** License Manager subscription plans are NOT modified at this point - the subscription
  remains active until the actual cancellation date

*Braze Emails:*

* **Trial subscriptions:** ``BRAZE_TRIAL_CANCELLATION_CAMPAIGN`` - Confirms scheduled cancellation during trial with end date
* **Active subscriptions:** ``BRAZE_PAID_CANCELLATION_CAMPAIGN`` - Confirms scheduled cancellation during paid plan with end date
* **Active subscriptions in a renewed term, with ssp_paid_renewal on:**
  ``BRAZE_SSP_RENEWAL_CANCELLATION_CONFIRMATION_CAMPAIGN_UUID`` instead

**Subscription Reinstatement**

When a customer reverses a scheduled cancellation (removes the ``cancel_at`` date), Stripe sends
``customer.subscription.updated`` with ``cancel_at`` cleared to ``null``.

On reinstatement:

* ``SelfServiceSubscriptionRenewal`` records are updated: ``is_canceled=False``, ``subscription_cancel_at=None``
* **Note:** Because License Manager plans were never modified during cancellation scheduling,
  no License Manager changes are needed on reinstatement

*Braze Emails:*

* **Trial subscriptions:** ``BRAZE_ENTERPRISE_SSP_TRIAL_SUBSCRIPTION_REINSTATED_CAMPAIGN`` - Confirms trial subscription has been restored.
* **Active subscriptions:** ``BRAZE_ENTERPRISE_SSP_PAID_SUBSCRIPTION_REINSTATED_CAMPAIGN`` - Confirms paid subscription has been restored.
* **Active subscriptions in a renewed term, with ssp_paid_renewal on:**
  ``BRAZE_SSP_RENEWAL_REINSTATEMENT_CAMPAIGN_UUID`` instead

**Subscription Termination (Finalized)**

When the subscription actually ends (either at the scheduled ``cancel_at`` date or immediately),
Stripe sends ``customer.subscription.deleted``.

On subscription deletion:

* License Manager subscription plans are deactivated via ``cancel_all_future_plans()``. With the
  ``ssp_paid_renewal`` switch on, the current paid plan is kept (``include_processed=False``) only if the
  subscription was paid up or in a renewal grace period. Paid up means ``active``, not in a renewal grace period,
  not deleted for a ``payment_disputed`` or ``payment_failed`` reason, and with a processed renewal for the same
  Stripe subscription whose ``effective_date`` is on the UTC date of the item's ``current_period_start`` (the same
  match ``invoice.created`` uses, see ADR 0035). That last check matters because
  Stripe moves the period to the next term before charging it (about an hour before a renewal charge, and at
  trial end), so ``active`` alone can mean an unpaid period. Otherwise, e.g. a ``past_due`` subscription after a
  failed mid-term invoice, every renewed plan is deactivated, as with the switch off. The same safe default applies
  when EA has no earlier subscription event for it (unknown last status) or the payload has no subscription items
  (unknown current period). Without ``ended_at``, the deletion time is when the webhook is processed.
* ``SelfServiceSubscriptionRenewal`` records are updated: ``is_canceled=True``, ``subscription_cancel_at=None``
  (switch off). With the ``ssp_paid_renewal`` switch on, a subscription that was paid up (as defined above) keeps a
  cancel date instead: Stripe's ``ended_at`` for a deletion at the period end, or the period end for an early deletion (below).
  The admin portal card reads it as ``canceled_date`` and shows the expired paid plan as *Canceled*; clearing it
  would show *Ended*, as if the plan had never been cancelled.
* Cancellation reason/feedback is tracked to Segment analytics

**Early deletion** (ENT-11534; switch on only). Stripe can delete a subscription before its
``current_period_end``, e.g. an immediate cancel in the Stripe Dashboard. When the subscription was paid up (as
defined above) before the deletion:

* The current paid plan is **not** deactivated: its renewal was processed, so ``cancel_all_future_plans()``
  leaves it alone. Learners keep access until the plan's ``expiration_date``, then License Manager moves
  enrollments to Audit.
* ``subscription_cancel_at`` is set to ``current_period_end`` instead of ``None``, so the admin portal (which reads
  it as ``canceled_date`` from ``get-stripe-subscription-plan-info``) shows the plan as *Pending Cancellation*
  until then, not as Active.
* The finalization and "subscription ended" emails give ``current_period_end`` as the end date, not the moment of
  deletion.

The cancel date and email date above do not apply to a trial, or to a ``past_due`` subscription whose renewal grace
period lapsed: by then Stripe has moved ``current_period_end`` to the unpaid next term, so ``subscription_cancel_at``
is cleared as before. In the lapsed-grace case year 1 is still not deactivated; its ``expiration_date`` is already
the grace end (see ``docs/references/ssp_annual_renewals.md``), and License Manager expires it then.

*Gotcha:* "keeps access until period end" relies on the License Manager plan's ``expiration_date`` matching Stripe's
``current_period_end``. EA does not write it on cancellation; it matches because of how the plans are created:

* First paid plan: provisioning starts it at the trial plan's expiration (Stripe's ``trial_end``, from the trial
  invoice's line period) and ends it at the ``expiration_date`` Salesforce sends, or one year later when none is sent.
  Stripe's first paid period is the year after ``trial_end``.
* Later paid plans: ``_process_annual_renewal()`` sets ``renewed_expiration_date`` to the renewal invoice line's
  ``period.end``, i.e. Stripe's ``current_period_end``.
* A mid-term seat change is invoiced with ``proration_behavior='always_invoice'``, which does not move the billing
  cycle anchor, so ``current_period_end`` stays the same; EA does not change the plan's dates for it either.

If they ever differ, access ends on the plan's ``expiration_date``, while the portal and emails show Stripe's date.

*Braze Emails:*

* **Previously active subscriptions only:** ``BRAZE_SSP_CANCELATION_FINALIZATION_CAMPAIGN`` - Final confirmation that subscription has ended
* **Trial subscriptions:** No finalization email (they already received the trial cancellation email)
* **Previously active subscriptions the customer cancelled** (Stripe ``cancellation_details.reason`` is
  ``cancellation_requested``): ``BRAZE_ENTERPRISE_PROVISION_SUBSCRIPTION_ENDED_AND_CANCELLED_CAMPAIGN`` - Paid
  subscription ended notice, sent in addition to the finalization email. Subscriptions ended by a failed payment
  do not get it. One campaign serves Teams and Essentials, told apart by the ``product_type`` trigger property.

**Annual Renewals**

i.e. the second and ensuing paid periods. See ``docs/references/ssp_annual_renewals.md`` for the full flow.

When a paid ``invoice.paid`` (amount > $0) has ``billing_reason == 'subscription_cycle'`` and the same Stripe
subscription was already paid by an earlier invoice, it is an annual renewal. With ``ssp_paid_renewal`` on, the
handler creates and processes next year's License Manager plan, then admins get
``BRAZE_SSP_RENEWAL_RECEIPT_CAMPAIGN_UUID``. With it off, nothing is renewed and admins get the payment receipt plus
``BRAZE_ENTERPRISE_PROVISION_SUBSCRIPTION_RENEWAL_NOTICE_CAMPAIGN`` (shared by Teams and Essentials via ``product_type``).

*Gotcha:* the first paid invoice at the end of the trial also has ``billing_reason == 'subscription_cycle'``; the
"earlier paid invoice" check is what keeps it on the trial→paid path.

**Renewal Reminders (paid-to-paid)**

Admins get a reminder 40 days and 72 hours before a paid subscription renews, so they can cancel before they are
charged. The once-daily ``send_renewal_reminder_emails`` management command sends them. There is no Stripe event for
this: ``invoice.upcoming`` fires at a single lead time set in the Stripe dashboard, so it can't serve two reminders.

* For each lead time in ``RENEWAL_REMINDER_LEAD_TIMES``, the command picks the subscriptions whose term ends between
  ``lead time`` and one day later, measured from the start of the hour the run began in, not the exact start time
  (architecture pattern 29). Back-to-back daily windows then give each renewal exactly one of each reminder, at most
  that start delay late, as long as every run starts within its scheduled hour. So the "72-hour" reminder goes out
  between 72 and 96 hours before the renewal, and the "40-day" one between 40 and 41 days before.
* A missed run is not made up, and a second run on the same day sends again, so turn Braze re-eligibility on for both
  campaigns, with a window of a few days. With it off, an admin only ever gets each reminder for the first renewal.
  *Known limitation:* the window is per admin, not per subscription. When a company has two plans (e.g. two Essentials
  academies) renewing within it, each admin gets only the first plan's reminder, and Braze silently drops the other.
* Candidates come from ``StripeEventSummary``: an ``invoice.paid`` above $0 must exist for the subscription (trials
  are left to the trial ending reminder), and its latest subscription event must show it ``active``, with no
  ``cancel_at`` and the period end in the window.
* ``send_renewal_reminder_email_task`` reads the subscription from Stripe again, uncached, and sends nothing if it is
  no longer active or a cancellation is scheduled. The command passes it the period end it selected the subscription
  by; if Stripe's differs (a summary left stale by a missed webhook), the task logs a warning and sends nothing, since
  the email would give the wrong renewal date. The renewal amount is the ``amount_due`` of Stripe's preview of the
  next invoice (``get_upcoming_invoice``), so coupons and pending invoice items (e.g. a CS adjustment) count. The
  payment method is the subscription's, else the Stripe Customer's default, described as e.g. "Visa ending in 4242" or
  "Bank account ending in 6789". Transient Stripe and Braze errors retry.
* Campaigns: ``BRAZE_SSP_RENEWAL_REMINDER_40_DAY_CAMPAIGN_UUID`` and ``BRAZE_SSP_RENEWAL_REMINDER_72_HOUR_CAMPAIGN_UUID``,
  each shared by Teams and Essentials via ``product_type``. Trigger properties: ``renewal_date``, ``new_term_end_date``,
  ``license_count``, ``renewal_amount``, ``payment_method``, and the ones every paid lifecycle email gets:
  ``product_type``, ``product_type_display``, ``academy_name``, ``organization`` and ``billing_url`` (the admin
  portal's Billing tab).
* The Braze templates need fallback text for two values that can be missing. ``payment_method`` is left out when
  there is no payment method, Stripe can't find it, or it is neither a card nor a US bank account. The admin's first
  name isn't sent: Braze reads it from the user profile, and an admin without an LMS account has no name there.

**Emails in a Renewed Term**

A paid subscription's trial and first paid year keep the emails above. In a renewed term (year 2 or later), with
``ssp_paid_renewal`` on, the same Stripe events send the renewal campaigns instead, one each, shared by Teams and
Essentials. ``is_renewed_term()`` decides from the webhook's subscription payload alone: the first paid term starts at
``trial_end`` (``start_date`` without a trial), so a ``current_period_start`` after it is a renewed term. See
"Emails in a renewed term" in ``docs/references/ssp_annual_renewals.md`` for each email's trigger and properties.

Braze Campaign Summary
----------------------

Key: ``[BEP] = BRAZE_ENTERPRISE_PROVISION``

+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Event/Trigger                        | Braze Campaign Setting                                          | Description                                            |
+======================================+=================================================================+========================================================+
| Provisioning complete                | ``[BEP]_SIGNUP_CONFIRMATION_CAMPAIGN``                          | Signup confirmation with trial details                 |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| 72 hours before trial ends           | ``[BEP]_TRIAL_ENDING_SOON_CAMPAIGN``                            | Trial ending reminder with renewal info                |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Trial ends, paid subscription starts | ``[BEP]_TRIAL_END_SUBSCRIPTION_STARTED_CAMPAIGN``               | Confirmation of paid subscription start                |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Invoice paid (amount > $0)           | ``[BEP]_PAYMENT_RECEIPT_CAMPAIGN``                              | Payment receipt with billing details                   |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Subscription becomes past_due        | ``BRAZE_BILLING_ERROR_CAMPAIGN``                                | Payment failure notification                           |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Trial cancellation scheduled         | ``BRAZE_TRIAL_CANCELLATION_CAMPAIGN``                           | Scheduled cancellation confirmation during trial       |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Paid plan cancellation scheduled     | ``BRAZE_PAID_CANCELLATION_CAMPAIGN``                            | Scheduled cancellation confirmation during paid period |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Trial cancellation reversed          | ``BRAZE_ENTERPRISE_SSP_TRIAL_SUBSCRIPTION_REINSTATED_CAMPAIGN`` | Trial subscription restored confirmation               |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Paid plan cancellation reversed      | ``BRAZE_ENTERPRISE_SSP_PAID_SUBSCRIPTION_REINSTATED_CAMPAIGN``  | Paid subscription restored confirmation                |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Active subscription deleted          | ``BRAZE_SSP_CANCELATION_FINALIZATION_CAMPAIGN``                 | Final cancellation confirmation                        |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Cancelled paid subscription ends     | ``[BEP]_SUBSCRIPTION_ENDED_AND_CANCELLED_CAMPAIGN``             | Paid subscription ended notice                         |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Annual renewal invoice paid          | ``[BEP]_SUBSCRIPTION_RENEWAL_NOTICE_CAMPAIGN``                  | Renewal notice, with ssp_paid_renewal off              |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Renewed term: cancellation scheduled | ``BRAZE_SSP_RENEWAL_CANCELLATION_CONFIRMATION_CAMPAIGN_UUID``   | Renewal cancellation confirmation (switch on)          |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Renewed term: cancellation reversed  | ``BRAZE_SSP_RENEWAL_REINSTATEMENT_CAMPAIGN_UUID``               | Renewal reinstatement, next renewal (switch on)        |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Renewed term becomes past_due        | ``BRAZE_SSP_RENEWAL_FAILED_PAYMENT_CAMPAIGN_UUID``              | Failed renewal payment, grace week (switch on)         |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| Annual renewal processed             | ``BRAZE_SSP_RENEWAL_RECEIPT_CAMPAIGN_UUID``                     | Renewal receipt once next year exists (switch on)      |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| 40 days before a paid term ends      | ``BRAZE_SSP_RENEWAL_REMINDER_40_DAY_CAMPAIGN_UUID``             | Paid-to-paid renewal reminder (daily command)          |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+
| 72 hours before a paid term ends     | ``BRAZE_SSP_RENEWAL_REMINDER_72_HOUR_CAMPAIGN_UUID``            | Final paid-to-paid renewal reminder (daily command)    |
+--------------------------------------+-----------------------------------------------------------------+--------------------------------------------------------+

Event Processing Flows
----------------------

**Stripe Webhook Handlers**

See ``stripe_event_handlers.py`` for implementation details:

* ``invoice.created``: Links Stripe invoice to ``SelfServiceSubscriptionRenewal`` by matching subscription ID and effective date
* ``invoice.paid``: Triggers payment receipt, trial-to-paid processing (for amount > $0), or CheckoutIntent state update (for amount = $0)
* ``customer.subscription.created``: Enables pending updates, initializes cancellation state
* ``customer.subscription.updated``: Handles status changes, cancellation scheduling/reinstatement, payment method changes
* ``customer.subscription.deleted``: Deactivates plans, tracks cancellation analytics
* ``customer.subscription.trial_will_end``: Triggers trial ending reminder email

**Salesforce API Integration**

``POST /provisioning``:

* Initiates enterprise customer provisioning workflow
* Creates initial trial subscription plan in License Manager
* Links Salesforce Opportunity Line Item to trial subscription plan

``POST /oli-update``:

* Updates existing paid subscription plan with Salesforce OLI references
* Used when Salesforce creates paid OLIs

Data Relationships Across Services
----------------------------------

The table below documents the primary cross-domain join keys that link objects across services.
These are widely consumed by many of our APIs, and often stored and passed to 3rd party systems.

.. list-table::
   :header-rows: 1
   :widths: 35 65

   * - Join Key
     - Purpose
   * - Price Lookup Key
     - These are special slow-changing strings (provisioned via terraform) which represent Stripe
       Price objects. These help identify the correct Stripe Price to pay for, and can also be used
       to find its associated Stripe Product.
   * - CheckoutIntent UUID
     - This is the primary lifecycle record for a customer's self-service checkout flow, but also a
       long-lived record which is essentially a proxy for the long-lived Stripe Subscription.
   * - Stripe Subscription ID
     - Long-lived record which globally represents a customer's recurring subscription.
   * - Stripe Customer ID
     - Represents the Customer object in Stripe. Should be 1:1 with the EnterpriseCustomer.
   * - EnterpriseCustomer UUID
     - Represents the customer record in the LMS. Linked with the long-lived records (Stripe
       Subscription, CheckoutIntent) to help find the EnterpriseCustomer provisioned after initial
       payment.
   * - EnterpriseCustomer Slug
     - Also globally represents the customer record in the LMS. Stripe passes this to Salesforce to
       quickly identify the enterprise customer internally.
   * - LMS User ID
     - Identifies the admin user who initiated checkout.
   * - Stripe Invoice ID
     - Globally represents a specific payment due for renewing a subscription.
   * - SubscriptionPlanRenewal ID
     - Used by the renewal tracker in enterprise-access to find a SubscriptionPlanRenewal in
       license-manager.
   * - Salesforce Opportunity Line Item ID
     - The primary Salesforce accounting records for revenue recognition. Also used as an
       idempotency key during provisioning.
   * - Salesforce Product2 ID
     - Used in Salesforce to attribute an incoming invoice payment to a specific product to
       provision.

The following ERD diagram provides a visual overview of these inter-domain relationships.

.. image:: ../images/ssp_erd_2026-04.png
   :alt: Entity-relationship diagram (ERD) of self-service subscription objects across Stripe, Enterprise Access, License Manager, LMS, and Salesforce

Error Scenarios
---------------

**API Integration Failures**

* License Manager API timeouts during renewal processing
* Salesforce API failures during provisioning requests
* Braze API failures during email sending (retried via Celery)

**Data Consistency Issues**

* Missing CheckoutIntent records for webhook events
* Failed renewal processing leaving ``SelfServiceSubscriptionRenewal`` records in unprocessed state
* Out-of-order webhook delivery (e.g., ``invoice.paid`` before ``invoice.created``)

Management Commands
-------------------

Operational commands for routine maintenance and data recovery:

+------------------------------------+------------------------------------------------------------------+
| Command                            | Purpose                                                          |
+====================================+==================================================================+
| ``cleanup_checkout_intents``       | Expire ``CREATED`` intents past ``expires_at``                   |
+------------------------------------+------------------------------------------------------------------+
| ``mark_stalled_checkout_intents``  | Flag ``PAID`` intents stuck > 3 min as                           |
|                                    | ``ERRORED_FULFILLMENT_STALLED``                                  |
+------------------------------------+------------------------------------------------------------------+
| ``fetch_and_handle_stripe_events`` | Backfill/replay Stripe events by fetching from the Stripe API    |
+------------------------------------+------------------------------------------------------------------+
| ``backfill_subscription_renewals`` | Data migration helper for ``SelfServiceSubscriptionRenewal``     |
+------------------------------------+------------------------------------------------------------------+
| ``populate_stripe_event_summaries``| Backfill ``StripeEventSummary`` records from existing event data |
+------------------------------------+------------------------------------------------------------------+

Future Considerations
---------------------

**Database Normalization Improvements**

Pros of Better Normalization:

* Cleaner separation of concerns between checkout sessions and long-lived subscriptions
* More explicit modeling of subscription lifecycle states
* Easier querying and reporting on subscription metrics

Cons of Current Approach:

* ``CheckoutIntent`` serves dual purposes (checkout + subscription tracking)
* Some fields may be irrelevant for long-lived subscription management
* Potential confusion about the model's primary purpose

Potential Improvements:

* Create dedicated ``Subscription`` model linked to CheckoutIntent
* Normalize subscription state tracking separate from checkout state
* Consider separating audit/event data from operational data

**Consolidated External System Integration**

Currently, two external systems (Salesforce, Stripe)
can trigger actions in enterprise-access through webhooks and API calls.
Furthermore, Stripe can trigger Salesforce record creation and other actions prior
to Salesforce, in turn, triggering actions in enterprise-access.

**Email Campaign Gaps**

* Payment recovery success email (when payment succeeds after past_due)
