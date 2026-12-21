Segment Events
==============

``enterprise-access`` emits Segment events in the format: ``edx.server.enterprise-access.[model]-lifecycle.<status>``.

Following are the currently implemented Segment events:

``subsidy_request.LicenseRequest``
----------------------------------
* edx.server.enterprise-access.license-request-lifecycle.created - emitted when a license request is created
* edx.server.enterprise-access.license-request-lifecycle.approved - emitted when a license request is approved
* edx.server.enterprise-access.license-request-lifecycle.declined - emitted when a license request is declined

All events for ``subsidy_request.LicenseRequest`` contain these properties, some of which might be null:

- **uuid**: The UUID of this request

- **lms_user_id**: The LMS user id of the user who created this request

- **course_id**: The id of the course that this request is for

- **enterprise_customer_uuid**: The UUID of the enterprise that this request falls under

- **state**: The state of this request

- **reviewed_at**: ISO-8601 Date String representing when this request was reviewed

- **reviewer_lms_user_id**: The LMS user id of the user who reviewed this request

- **decline_reason**: The reason this request was declined

- **subscription_plan_uuid**: The UUID of the subscription used to fulfill this request

- **license_uuid**: The UUID of the license that was assigned for this request


``subsidy_request.CouponCodeRequest``
-------------------------------------
* edx.server.enterprise-access.coupon-code-request-lifecycle.created - emitted when a coupon code request is created
* edx.server.enterprise-access.coupon-code-request-lifecycle.approved - emitted when a coupon code request is approved
* edx.server.enterprise-access.coupon-code-request-lifecycle.declined - emitted when a coupon code request is declined

All events for ``subsidy_request.CouponCodeRequest`` contain these properties, some of which might be null:

- **uuid**: The UUID of this request

- **lms_user_id**: The LMS user id of the user who created this request

- **course_id**: The id of the course that this request is for

- **enterprise_customer_uuid**: The UUID of the enterprise that this request falls under

- **state**: The state of this request

- **reviewed_at**: ISO-8601 Date String representing when this request was reviewed

- **reviewer_lms_user_id**: The LMS user id of the user who reviewed this request

- **decline_reason**: The reason this request was declined

- **coupon_id**: The id of the coupon used to fulfill this request

- **coupon_code**: The coupon code that was assigned for this request


``subsidy_request.SubsidyRequestCustomerConfiguration``
-------------------------------------
* edx.server.enterprise-access.subsidy-request-configuration-lifecycle.created - emitted when a configuration is created
* edx.server.enterprise-access.subsidy-request-configuration-lifecycle.updated - emitted when a configuration is updated

All events for ``subsidy_request.SubsidyRequestCustomerConfiguration`` contain these properties, some of which might be null:

- **enterprise_customer_uuid**: The UUID of the enterprise the configuration is for

- **subsidy_requests_enabled**: Whether subsidy requests are for the enterprise customer

- **subsidy_type**: The subisdy type that can be requested

- **changed_by_lms_user_id**: The LMS user id of the user that changed this configuration


Multi-plan learner credit funding
---------------------------------

**Provisional:** the names and properties below are assumed until OQ-22 (multi-plan funding tech spec) confirms
them, and nothing sends these events yet. Unlike the events above, the names don't follow the
``[model]-lifecycle`` pattern. Details: ``docs/references/multi_plan_funding_events.md``.

* edx.server.enterprise-access.multi-plan-funding.funded - emitted when an enrollment paid from two learner credit
  budgets (a split) commits
* edx.server.enterprise-access.multi-plan-funding.rejected - emitted when redeem-time planning rejects a split; never
  from can-redeem

All amounts are integers in USD cents, UUIDs are strings and expirations are UTC ISO 8601 strings, e.g.
``2026-12-31T00:00:00Z`` (null for a subsidy that never expires). Both events contain:

- **enterprise_customer_uuid**: The UUID of the enterprise customer

- **lms_user_id**: The LMS user id of the learner

- **content_key**: The key of the content being redeemed

``funded`` also contains:

- **total_price_cents**: The content's price, which the legs sum to

- **split_record_uuid**: The UUID of the split record in enterprise-subsidy (``SplitEnrollmentRecord``)

- **legs**: One object per budget charged, in draw order: ``leg_order`` (1 is the primary),
  ``subsidy_access_policy_uuid``, ``subsidy_uuid``, ``quantity_cents``, ``spend_available_before_cents`` (when the
  plan was made) and ``subsidy_expiration``

- **candidates**: Every budget the planner could have drawn from, in draw order: ``subsidy_access_policy_uuid``,
  ``subsidy_uuid``, ``subsidy_expiration``, ``spend_available_cents``, ``chosen`` (true for a leg) and ``skip_reason``
  (``same_subsidy_as_primary`` or ``not_needed``; null for a leg)

- **primary_spend_available_after_cents**: The primary budget's spend available, read fresh after the split
  committed. It should be 0: the primary is always drained first

``rejected`` also contains:

- **reason_code**: ``no_eligible_secondary``, ``insufficient_combined_balance`` or ``learner_spend_limit``

- **evaluated_budget_uuids**: The UUIDs of the budgets the planner evaluated, in evaluation order
