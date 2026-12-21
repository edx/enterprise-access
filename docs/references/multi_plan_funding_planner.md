# Multi-plan learner credit funding: the split planner

Introduced for **ENT-12430** and **ENT-12436** (epic ENT-12102, tech spec KD-5, KD-10 and KD-11). When no single
budget can pay for an enrollment, the planner decides whether two of the customer's budgets can pay for it together,
which two, and how much each pays. Code: `subsidy_access_policy/multi_plan.py`.

**Nothing calls it yet.** can-redeem (ENT-12437) and redeem (ENT-12439) call it only while
`is_multi_plan_enabled()` is on for the customer (see `multi_plan_funding_gates.md`).

## Using it

```python
from enterprise_access.apps.subsidy_access_policy.content_metadata_api import get_and_cache_content_metadata
from enterprise_access.apps.subsidy_access_policy.multi_plan import find_candidates, plan_split

_, evaluated = viewset.evaluate_policies_in_order(customer_uuid, lms_user_id, content_key)
content_metadata = get_and_cache_content_metadata(customer_uuid, content_key)  # what can_redeem() read
candidates = find_candidates(evaluated, content_metadata, lms_user_id)
outcome = plan_split(candidates, content_metadata['content_price'])  # can_redeem()'s price, not the list price
```

| Outcome | Meaning |
|---|---|
| `SplitPlan` | Two legs in draw order: the primary pays all its `spend_available`, the secondary pays the rest. `funding_legs()` and `funding_candidates()` give the `funded` event's inputs |
| `NoSplitNeeded` | The primary's `spend_available` covers the price, so one budget can pay (KD-12) |
| `SplitRejected` | `reason_code` is `no_eligible_secondary`, `insufficient_combined_balance` or `learner_spend_limit`, for the `rejected` event and logs. The learner still sees `not_enough_value_in_subsidy` |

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
| 6. Per-learner limits (L4) | Each leg fits its own budget's `per_learner_spend_limit`, given what this learner already spent from that budget, net of refunds (KD-5) | `learner_spend_limit` |
| 7. Plan | The two legs, in draw order | — |

Candidates passed over before the secondary get the skip reason `same_subsidy_as_primary`; those after it get
`not_needed`.

The price must be an `int` of cents: a float or `Decimal` raises `TypeError` rather than being rounded, so the legs
always sum to the price exactly.

## Per-learner limits (ENT-12436)

`can_redeem()` checks a per-learner spend budget's limit only after the balance checks pass, so a candidate's limit
was never checked: step 6 checks each leg against what this learner has left of its own budget's limit
(`PlannerBudget.learner_remaining_cents`, the same sum as `remaining_balance_per_user()`). A leg above it is rejected:
the rule of `content_would_exceed_limit()` (`-spent + amount > limit` is `amount > limit + spent`), which the planner
doesn't call because it is a `SubsidyAccessPolicy` method and the planner doesn't import models. A limit of 0 is a
limit. Limits are never combined across budgets, and a split is never exempt from them (the spec's L3 option, which
would bypass the cap; OQ-7 asks Product to confirm L4). A budget that failed `can_redeem()` on
`learner_max_spend_reached` is never a candidate, so running out of allowance never triggers a split.

`find_candidates()` reads the learner's spend from `transactions_for_learner()`, only for budgets with a limit. It
doesn't call `remaining_balance_per_user()`, which raises a bare `Exception` on a net spend above 0. The
can-redeem view caches those transactions for each of the customer's subsidies before it evaluates the budgets
(`get_redemptions_by_content_and_policy_for_learner()`), so there they cost nothing. The redeem view doesn't, and
`can_redeem()` reads them only after the balance checks pass: on redeem (ENT-12439) they cost at most one call per
subsidy, shared by its budgets, unless the caller fetches them first.

**Known limitation, for Product with OQ-7.** Leg 1 is always the primary's whole `spend_available` (KD-11, REQ-001),
even when this learner has less than that left of the primary's per-learner allowance. Then L4 rejects the split,
though a smaller leg 1 would fit. Example: the price is $1,500; the primary has $1,000 available but this learner has
only $500 left of its allowance; the secondary has $5,000 and no limit. The split is rejected
(`learner_spend_limit`), though $500 + $1,000 would fit both limits. Capping leg 1 at the learner's allowance would
change the spec's leg 1 rule.

The extreme case is also for Product: a primary whose allowance this learner has used up still counts as the primary,
so the whole split is rejected even when the next two budgets could pay together
(`test_used_up_primary_with_two_other_budgets`). Skipping that budget would change the spec's candidate rules.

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
* **A failed lookup drops one budget, never the request.** If a budget's subsidy record, its aggregates or the
  learner's transactions can't be fetched (an HTTP error, timeout, dropped connection or bad JSON), step 1 skips that
  budget and logs a warning. The learner transactions get their own skip reason, `learner spend unavailable`, which
  also covers a later page's error body (`get_and_cache_transactions_for_learner()` never checks a later page's
  status, so it fails as a `KeyError`). A learner spend above 0, which is bad data, skips the budget too. Any other
  malformed payload (a missing key) raises: it is a contract break or a bug, and skipping would hide it.
* Each run logs `[MultiPlanPlanner] candidates=[...] skipped={policy uuid: rule}`, which says why each budget was
  left out.
