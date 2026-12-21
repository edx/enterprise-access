# Multi-plan learner credit funding: the split planner

Introduced for **ENT-12430** (epic ENT-12102, tech spec KD-10 and KD-11). When no single budget can pay for an
enrollment, the planner decides whether two of the customer's budgets can pay for it together, which two, and how
much each pays. Code: `subsidy_access_policy/multi_plan.py`.

**Nothing calls it yet.** can-redeem (ENT-12437) and redeem (ENT-12439) call it only while
`is_multi_plan_enabled()` is on for the customer (see `multi_plan_funding_gates.md`).

## Using it

```python
from enterprise_access.apps.subsidy_access_policy.content_metadata_api import get_and_cache_content_metadata
from enterprise_access.apps.subsidy_access_policy.multi_plan import find_candidates, plan_split

_, evaluated = viewset.evaluate_policies_in_order(customer_uuid, lms_user_id, content_key)
content_metadata = get_and_cache_content_metadata(customer_uuid, content_key)  # what can_redeem() read
candidates = find_candidates(evaluated, content_metadata)
outcome = plan_split(candidates, content_metadata['content_price'])  # can_redeem()'s price, not the list price
```

| Outcome | Meaning |
|---|---|
| `SplitPlan` | Two legs in draw order: the primary pays all its `spend_available`, the secondary pays the rest. `funding_legs()` and `funding_candidates()` give the `funded` event's inputs |
| `NoSplitNeeded` | The primary's `spend_available` covers the price, so one budget can pay (KD-12) |
| `SplitRejected` | `reason_code` is `no_eligible_secondary` or `insufficient_combined_balance`, for the `rejected` event and logs. The learner still sees `not_enough_value_in_subsidy` |

## Step 1: candidates (`find_candidates()`)

A budget is a candidate only if all of these hold, checked in this order, cheapest first:

1. It failed `can_redeem()` on `not_enough_value_in_subsidy` or `policy_spend_limit_reached`. `can_redeem()` returns
   those only after its active-budget, access, catalog, enrollment deadline and active-subsidy checks pass, so the
   learner may use this budget for this content. A budget that failed on the per-learner limit is never a candidate.
2. It is opted in (`is_multi_plan_eligible`).
3. It is a `PerLearnerSpendCreditAccessPolicy` with Browse & Request off. The opt-in flag is never cleared when a
   budget stops qualifying, so these are checked again on every plan.
4. Its subsidy record was fetched (a failed fetch gives `{}`), its unit is `usd_cents` and its expiration parses.
5. Its subsidy balance and its `spend_available` are both above 0.

Exec Ed content (`source` = `2u` in the content metadata) has no candidates in V1 (OQ-19); enterprise-subsidy's split
endpoint refuses it too.

## Steps 2 to 7: the plan (`plan_split()`)

A pure function of the candidates and the price: no database or remote calls. It stops at the first outcome.

| Step | Rule | Outcome when it fails |
|---|---|---|
| 2. Draw order | Subsidy expiration, soonest first, never-expiring last; then `spend_available`, lowest first; then the **oldest** budget (`created`); then the uuid, so the order is total | — |
| 3. Primary and secondary | Primary = the first. Secondary = the next one on a different subsidy (budgets on one subsidy share its balance) | `no_eligible_secondary` |
| 4. Leg 1 | The primary's whole `spend_available` | It covers the price: `NoSplitNeeded` |
| 5. Leg 2 | The price minus leg 1 | The secondary can't cover it: `insufficient_combined_balance`. Never a third budget |
| 6. Per-learner limits (L4) | Not checked yet: ENT-12436 adds it (KD-5) | — |
| 7. Plan | The two legs, in draw order | — |

Candidates passed over before the secondary get the skip reason `same_subsidy_as_primary`; those after it get
`not_needed`.

The price must be an `int` of cents: a float or `Decimal` raises `TypeError` rather than being rounded, so the legs
always sum to the price exactly.

## Gotchas

* **The draw order differs from the redemption sort on purpose.** `sort_subsidy_access_policies_for_redemption()`
  compares the expirations as raw ISO strings and breaks exact ties toward the newest budget (architecture pattern
  26). The planner parses the expirations (an offset changes the order) and breaks ties toward the oldest (KD-11).
* **Remote calls.** The planner reuses the subsidy records can-redeem cached when it sorted the budgets. But
  `spend_available` of a budget with a `spend_limit` also needs the budget's aggregates. `can_redeem()` fetched
  them for a budget that failed on `policy_spend_limit_reached`, not for one that failed on
  `not_enough_value_in_subsidy`, because it returned before the spend-limit check. So step 1 makes at most one
  `list_subsidy_transactions` call per opted-in budget that passes the local rules with a subsidy balance above 0.
  The spec's Performance Budget row for can-redeem ("no added remote calls") needs that bound; ENT-12443 measures it.
* **A failed lookup drops one budget, never the request.** If a budget's subsidy record or aggregates can't be
  fetched (an HTTP error, timeout, dropped connection or bad JSON), step 1 skips that budget and logs a warning. A
  malformed payload (a missing key) raises instead: it is a contract break or a bug, and skipping would hide it.
* Each run logs `[MultiPlanPlanner] candidates=[...] skipped={policy uuid: rule}`, which says why each budget was
  left out.
