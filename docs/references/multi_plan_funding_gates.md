# Multi-plan learner credit funding: on/off controls

Introduced for **ENT-12428** (epic ENT-12102); the budget opt-in was added by **ENT-12435** and its endpoint by
**ENT-12444**. Multi-plan funding lets one enrollment be paid from more than one learner credit budget. This note
covers only the controls that turn it on; the funding logic itself ships separately.

## The controls

| Control | Where | Scope | Who sets it |
|---|---|---|---|
| `enterprise_access.multi_plan_funding` | enterprise-access Django admin → Waffle → **Switches** | Global kill switch | Engineering / release |
| `SubsidyRequestCustomerConfiguration.enable_multi_plan_funding` | enterprise-access Django admin → Subsidy request customer configurations | One customer | Enterprise Customer Success |
| `SubsidyAccessPolicy.is_multi_plan_eligible` | enterprise-access Django admin → Per learner spend credit access policies | One budget | Enterprise admins (admin portal, through the endpoint below); operators |
| `enterprise.multi_plan_funding_enabled` | LMS Django admin → Waffle → **Flags** (edx-enterprise) | Admin portal UI, per user | Engineering / release |

The first two are backend gates for the whole customer. Check both with
`subsidy_request.api.is_multi_plan_enabled(enterprise_customer_uuid)`, which is `True` only when the switch is on
**and** the customer's configuration exists with the field on. A customer with no configuration row is off. The
switch is read first, so nothing is queried while it's off.

The third picks which of the customer's budgets may fund part of an enrollment (see *The budget opt-in* below).

The fourth is not read by enterprise-access. The LMS returns it to the admin portal as
`enterprise_features.enterprise_multi_plan_funding_enabled`, and it only shows or hides the multi-plan UI.

## The customer setting in the API

`enable_multi_plan_funding` is returned by `GET /api/v1/customer-configurations/` (list and detail), because the
admin portal shows the Settings → Multi-plan funding tab only for customers who have it. It is **read-only**: a
`POST` or `PATCH` that includes it succeeds but leaves the stored value unchanged. Only Django admin changes it, and
every change is kept in the model's history with the user who made it.

The API returns the computed value: `True` only when both the global switch and the customer's field are on. Turning
the switch off makes the API return `False` for every customer, which hides the multi-plan UI in the admin portal.

## The budget opt-in

`SubsidyAccessPolicy.is_multi_plan_eligible` (default `False`, kept in the policy's history) says whether a budget may
pay part of an enrollment that no single budget can pay alone. Every budget starts out of the multi-plan pool
(`False`); migration 0033 left every existing budget out too. It only matters while `is_multi_plan_enabled()` is
`True` for the budget's customer: turning the customer or the switch off doesn't clear it, so the budgets come back in
as they were when it's turned on again. Only per-learner spend budgets with Browse & Request off can be a leg of a
split, so Django admin shows the field only on per-learner spend budgets.

**The flag is an opt-in, not an eligibility check.** Nothing clears it when a budget later stops being able to fund a
split (it is deactivated or retired, Browse & Request is turned on, or its subsidy expires), and Django admin doesn't
check those rules when an operator ticks it. The split planner must check every opted-in budget's eligibility again
when it plans, not trust the flag alone.

The policy list and detail endpoints (`GET /api/v1/subsidy-access-policies/`) return it **read-only**. The policy
`PUT`/`PATCH` rejects it with 400 (`Field(s) are not updatable`), like any other field it can't change, and the create
endpoint ignores it, so a new budget always starts out of the pool. Learner-facing responses (can-redeem,
credits-available) don't include it.

## The budget opt-in endpoint

`PATCH /api/v1/subsidy-access-policies/{uuid}/multi-plan-funding/` with `{"is_multi_plan_eligible": true|false}` is
how the admin portal (Settings → Multi-plan funding) opts a budget in or out. Checks, in order:

| Result | When |
|---|---|
| 401 | No JWT |
| 403 | The requester isn't an enterprise admin or operator of the budget's customer (`SUBSIDY_ACCESS_POLICY_MULTI_PLAN_WRITE_PERMISSION`, the same roles as allocation). Learners and admins of other customers get 403. An unknown or malformed uuid also gets 403, as on the policy `GET`, `PUT`, `PATCH` and `DELETE` (they share `policy_permission_detail_fn`), so the answer doesn't reveal whether a budget exists |
| 400 | `is_multi_plan_eligible` is missing or not a JSON boolean (`"true"`, `1` and `null` are refused) |
| 422 `multi_plan_funding_disabled` | `is_multi_plan_enabled()` is `False` for the customer (switch or customer setting off). Applies to opting out too |
| 422 `budget_not_multi_plan_eligible` | Opting **in** a budget that can't be a leg: not a `PerLearnerSpendCreditAccessPolicy`, Browse & Request on (`bnr_enabled`), inactive or retired. `detail` says which |
| 200 | The policy, in the detail response's shape. Opting out is always allowed while multi-plan funding is on |

422 bodies are `{"error_code": ..., "detail": ...}`. The admin portal treats any 422 as "multi-plan funding is off"
and any other error as generic; it hides the switch for budgets that can't join, so it shouldn't see
`budget_not_multi_plan_eligible`. A change is saved with `update_fields` and kept in the policy's history with the
requesting user (`HistoryRequestMiddleware`); sending the current value writes nothing. The endpoint doesn't check
the subsidy's dates (no Subsidy API call), so an expired budget can be opted in; the split planner never picks one.

The column keeps its database default (`db_default=False`), so pods still on the previous release can insert policies
and their history rows while the migration is deployed.

## Turning it on for a customer

1. Turn on `enterprise_access.multi_plan_funding` (once per environment).
2. Tick **Enable multi plan funding** on the customer's subsidy request customer configuration.
3. For the admin portal UI, also turn on the LMS flag `enterprise.multi_plan_funding_enabled` for the admins who
   should see it.
4. Opt in the budgets that may fund part of an enrollment (`is_multi_plan_eligible`): enterprise admins do it in
   the admin portal, operators can also use Django admin.

Turning the switch off stops multi-plan funding for every customer without touching their settings.
