# Multi-plan learner credit funding: the split planner

Introduced for **ENT-12430** (epic ENT-12102, tech spec KD-10 and KD-11). When no single budget can pay for an
enrollment, the planner decides whether two of the customer's budgets can pay for it together, which two, and how
much each pays. Code: `subsidy_access_policy/multi_plan.py`.

**Nothing calls it yet.** can-redeem (ENT-12437) and redeem (ENT-12439) call it only while
`is_multi_plan_enabled()` is on for the customer (see `multi_plan_funding_gates.md`).

## Using it

```python
from enterprise_access.apps.subsidy_access_policy.multi_plan import plan_split

outcome = plan_split(candidates, price_cents)  # SplitPlan, NoSplitNeeded or SplitRejected
```

| Outcome | Meaning |
|---|---|
| `SplitPlan` | Two legs in draw order: the primary pays all its `spend_available`, the secondary pays the rest |
| `NoSplitNeeded` | The primary's `spend_available` covers the price, so one budget can pay (KD-12) |
| `SplitRejected` | `reason_code` is `no_eligible_secondary` or `insufficient_combined_balance`, for the `rejected` event and logs. The learner still sees `not_enough_value_in_subsidy` |

`candidates` are `PlannerBudget` snapshots of the budgets that may pay part of the enrollment. Step 1, which finds
them, is not built yet (the next ENT-12430 change).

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

The price must be an `int` of cents: a float or `Decimal` raises `TypeError` rather than being rounded, so the legs
always sum to the price exactly.

## Gotchas

* **The draw order differs from the redemption sort on purpose.** `sort_subsidy_access_policies_for_redemption()`
  compares the expirations as raw ISO strings and breaks exact ties toward the newest budget (architecture pattern
  26). The planner parses the expirations (an offset changes the order) and breaks ties toward the oldest (KD-11).
