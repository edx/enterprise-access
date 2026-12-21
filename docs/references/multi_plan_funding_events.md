# Multi-plan learner credit funding: Segment events

Introduced for **ENT-12441** (epic ENT-12102, tech spec KD-8). Two Segment events measure multi-plan funding: one
enrollment paid from two learner credit budgets (a *split*). The property list is in `docs/segment_events.rst`.

**Provisional.** The names (`edx.server.enterprise-access.multi-plan-funding.funded` / `.rejected`, in
`SegmentEvents`) and properties are assumed until OQ-22 (Data) confirms them.

**Nothing sends them yet.** [ENT-12440](https://2u-internal.atlassian.net/browse/ENT-12440), the redeem flow, owns
what is left of ENT-12441: sending both events, and reading `funded`'s `primary_spend_available_after_cents` fresh
after the split commits (AC2).

## When each event is sent

| Event | Sent | Not sent |
|---|---|---|
| `funded` | Once, when the split redemption commits at redeem (spec runtime flow step 7) | A split that reconciliation settles later; the warehouse split tables cover it |
| `rejected` | When redeem-time planning rejects a split (OQ-22) | From can-redeem, which runs on every page view (unless OQ-29 changes this, adding `evaluation_context`) |

The learner never sees the reject reason: redeem still answers `not_enough_value_in_subsidy`.

## Sending one

`subsidy_access_policy/multi_plan_events.py` takes plain dataclasses, not split-planner types. The planner
(ENT-12430, `multi_plan_funding_planner.md`) maps a plan onto them with `SplitPlan.funding_legs()` and
`SplitPlan.funding_candidates()`:

```python
from enterprise_access.apps.subsidy_access_policy.constants import MultiPlanFundingRejectReasons
from enterprise_access.apps.subsidy_access_policy.multi_plan_events import (
    MultiPlanRejectedEvent, send_multi_plan_funding_event,
)

send_multi_plan_funding_event(MultiPlanRejectedEvent(
    enterprise_customer_uuid=..., lms_user_id=..., content_key=...,
    reason_code=MultiPlanFundingRejectReasons.INSUFFICIENT_COMBINED_BALANCE,
    evaluated_budget_uuids=[...],  # in the order the planner evaluated them
))
```

* `send_multi_plan_funding_event()` **never raises**. A payload the builder refuses (e.g. an unknown reason code), or
  any other unexpected error, is logged as an error with the prefix `[MultiPlanFundingEventNotSent]`, and the event is
  dropped.
* Reason codes (`MultiPlanFundingRejectReasons`) and skip reasons (`MultiPlanFundingSkipReasons`) are constants in
  `subsidy_access_policy/constants.py`, for the planner to reuse.
* `funded` is a `MultiPlanFundedEvent` with `legs` (`FundingLeg`, in draw order; `leg_order` is the position, from 1)
  and `candidates` (`FundingCandidate`, every candidate in draw order; `skip_reason=None` for a leg). Skip reasons:
  `same_subsidy_as_primary` before the secondary was found, `not_needed` after it (V1 never adds a third budget).
  Amounts must be ints of cents, the legs must sum to `total_price_cents`, and the candidates without a skip reason
  must be the legs' budgets in the same order, or the event is dropped.
* `subsidy_expiration` takes the subsidy record's ISO 8601 string or a datetime, and is always sent as UTC
  `YYYY-MM-DDTHH:MM:SSZ` (null if the subsidy never expires).

## Gotchas

* **`[MultiPlanFundingEventNotSent]` is not a Segment outage alert.** It means a bug on our side, such as a refused
  payload. `track_event()` catches and logs its own errors, without the event name, so it never reaches that log line.
* **`primary_spend_available_after_cents` must be a fresh read after commit**, and it is a required input, never
  derived. Leg 1 is the primary's spend available by construction, so only a fresh read catches a plan built on stale
  data (K-02 alerts when it is above 0; a refund landing right after commit is benign). Clear the request cache
  first: `clear_cached_subsidy_record()` for the record; `aggregates_for_policy()` has no clear helper yet.
* **The fresh read is outside the helper's safety net**: `aggregates_for_policy()` raises `HTTPError` when the
  Subsidy API fails. Guard it too, so neither the read nor the event can fail a committed redemption.
* `track_event()` only queues the event for analytics-python's background thread, so a Segment outage loses it
  silently. Acceptable here: these events are analytics, and the split tables are the system of record.
