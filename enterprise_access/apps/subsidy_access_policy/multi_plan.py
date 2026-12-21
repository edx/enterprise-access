"""
The multi-plan split planner (tech spec KD-10, KD-11).

When no single budget can pay for an enrollment, the planner decides whether two of the customer's budgets can pay
for it together, which two, and how much each pays. Nothing calls it yet: can-redeem (ENT-12437) and redeem
(ENT-12439) will, while ``is_multi_plan_enabled()`` is on for the customer.

``plan_split()`` (steps 2 to 7) is a pure function of ``PlannerBudget`` snapshots of the candidate budgets and the
price. See ``docs/references/multi_plan_funding_planner.md``.
"""
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from enterprise_access.apps.subsidy_access_policy.constants import MultiPlanFundingRejectReasons
from enterprise_access.apps.subsidy_access_policy.multi_plan_events import require_cents

_NEVER_EXPIRES = datetime.max.replace(tzinfo=timezone.utc)


@dataclass(frozen=True, kw_only=True)
class PlannerBudget:
    """
    A candidate budget: what the planner needs to know about it. ``subsidy_expiration`` is aware, or None if the
    subsidy never expires.
    """

    policy_uuid: UUID
    subsidy_uuid: UUID
    subsidy_expiration: datetime | None
    spend_available_cents: int
    created: datetime

    def __post_init__(self):
        require_cents(self.spend_available_cents, 'spend_available_cents', minimum=1)
        if self.subsidy_expiration is not None and self.subsidy_expiration.tzinfo is None:
            raise ValueError('subsidy_expiration must be timezone-aware')


@dataclass(frozen=True)
class PlannedLeg:
    budget: PlannerBudget
    quantity_cents: int


@dataclass(frozen=True, kw_only=True)
class SplitPlan:
    """
    Two budgets pay ``price_cents`` together. ``legs`` are in draw order: the primary pays its whole spend
    available, the secondary the rest.
    """

    price_cents: int
    legs: tuple[PlannedLeg, PlannedLeg]

    def __post_init__(self):
        if sum(leg.quantity_cents for leg in self.legs) != self.price_cents:
            raise ValueError('The legs must sum to the price')

    @property
    def primary(self):
        return self.legs[0].budget

    @property
    def secondary(self):
        return self.legs[1].budget


@dataclass(frozen=True)
class NoSplitNeeded:
    """The primary's spend available covers the price: one budget can pay, through today's path (KD-12)."""

    budget: PlannerBudget


@dataclass(frozen=True)
class SplitRejected:
    """
    No split can pay. ``reason_code`` (a ``MultiPlanFundingRejectReasons`` value) is for the ``rejected`` event and
    logs: the learner still sees ``not_enough_value_in_subsidy``.
    """

    reason_code: str


def draw_order_key(budget: PlannerBudget) -> tuple:
    """
    KD-11: subsidy expiration, soonest first and never-expiring last; then spend available, lowest first; then the
    oldest budget. The uuid only makes the order total.
    """
    expiration = budget.subsidy_expiration
    return (expiration is None, expiration or _NEVER_EXPIRES, budget.spend_available_cents, budget.created,
            str(budget.policy_uuid))


def plan_split(candidates: Iterable[PlannerBudget], price_cents: int) -> SplitPlan | NoSplitNeeded | SplitRejected:
    """
    Steps 2 to 7, in order; the first outcome wins. No database or remote calls.

    2. Sort the candidates into draw order (``draw_order_key()``).
    3. Primary = the first; secondary = the next one on a different subsidy (budgets on one subsidy share its
       balance). None: ``SplitRejected(no_eligible_secondary)``.
    4. Leg 1 = the primary's whole spend available. If that covers the price: ``NoSplitNeeded``.
    5. Leg 2 = the rest. If the secondary can't cover it: ``SplitRejected(insufficient_combined_balance)``. Never a
       third budget (REQ-011, REQ-012).
    6. Per-learner limits (KD-5, L4): not checked yet (ENT-12436).
    7. ``SplitPlan`` with the two legs in draw order.

    ``price_cents`` must be a non-negative int: a float or Decimal raises TypeError rather than being rounded.
    """
    require_cents(price_cents, 'price_cents', minimum=0)
    in_draw_order = sorted(candidates, key=draw_order_key)
    primary = in_draw_order[0] if in_draw_order else None
    secondary = primary and next((b for b in in_draw_order if b.subsidy_uuid != primary.subsidy_uuid), None)
    if secondary is None:
        return SplitRejected(MultiPlanFundingRejectReasons.NO_ELIGIBLE_SECONDARY)

    leg_1 = primary.spend_available_cents
    if leg_1 >= price_cents:
        return NoSplitNeeded(primary)
    leg_2 = price_cents - leg_1
    if secondary.spend_available_cents < leg_2:
        return SplitRejected(MultiPlanFundingRejectReasons.INSUFFICIENT_COMBINED_BALANCE)
    legs = (PlannedLeg(primary, leg_1), PlannedLeg(secondary, leg_2))
    return SplitPlan(price_cents=price_cents, legs=legs)
