"""
The multi-plan split planner (tech spec KD-10, KD-11).

When no single budget can pay for an enrollment, the planner decides whether two of the customer's budgets can pay
for it together, which two, and how much each pays. Nothing calls it yet: can-redeem (ENT-12437) and redeem
(ENT-12439) will, while ``is_multi_plan_enabled()`` is on for the customer.

``find_candidates()`` (step 1) turns the budgets ``evaluate_policies_in_order()`` found non-redeemable into
``PlannerBudget`` snapshots of those that may pay part of the enrollment. ``plan_split()`` (steps 2 to 7) is a pure
function of those snapshots and the price. See ``docs/references/multi_plan_funding_planner.md``.
"""
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import UUID

import requests

from enterprise_access.apps.content_metadata.constants import ProductSources
from enterprise_access.apps.subsidy_access_policy.constants import (
    REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY,
    REASON_POLICY_SPEND_LIMIT_REACHED,
    MultiPlanFundingRejectReasons,
    MultiPlanFundingSkipReasons,
    PolicyTypes
)
from enterprise_access.apps.subsidy_access_policy.multi_plan_events import (
    FundingCandidate,
    FundingLeg,
    parse_subsidy_expiration,
    require_cents
)

if TYPE_CHECKING:  # only type checkers import models here, so models can import the planner (ENT-12437, ENT-12439)
    from enterprise_access.apps.subsidy_access_policy.models import SubsidyAccessPolicy

logger = logging.getLogger(__name__)

# can_redeem() returns these only after its active-budget, access, catalog, enrollment deadline and active-subsidy
# checks pass, so the learner may use a budget that failed on one of them for this content (KD-10).
CANDIDATE_REASONS = (REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY, REASON_POLICY_SPEND_LIMIT_REACHED)
USD_CENTS = 'usd_cents'
# A failed subsidy lookup: an HTTP error, timeout, dropped connection or unreadable JSON (requests' JSONDecodeError is a
# RequestException). A KeyError or ValueError is a malformed payload or a bug in our code, so it isn't caught.
LOOKUP_ERRORS = (requests.exceptions.RequestException,)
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
    available, the secondary the rest. ``candidates`` are every candidate in draw order with its skip reason (None
    for the legs).
    """

    price_cents: int
    legs: tuple[PlannedLeg, PlannedLeg]
    candidates: tuple[tuple[PlannerBudget, str | None], ...]

    def __post_init__(self):
        if sum(leg.quantity_cents for leg in self.legs) != self.price_cents:
            raise ValueError('The legs must sum to the price')

    @property
    def primary(self):
        return self.legs[0].budget

    @property
    def secondary(self):
        return self.legs[1].budget

    def funding_legs(self) -> list[FundingLeg]:
        """The legs as the ``funded`` event takes them."""
        return [
            FundingLeg(
                subsidy_access_policy_uuid=leg.budget.policy_uuid, subsidy_uuid=leg.budget.subsidy_uuid,
                quantity_cents=leg.quantity_cents, spend_available_before_cents=leg.budget.spend_available_cents,
                subsidy_expiration=leg.budget.subsidy_expiration,
            )
            for leg in self.legs
        ]

    def funding_candidates(self) -> list[FundingCandidate]:
        """The candidates as the ``funded`` event takes them."""
        return [
            FundingCandidate(
                subsidy_access_policy_uuid=budget.policy_uuid, subsidy_uuid=budget.subsidy_uuid,
                subsidy_expiration=budget.subsidy_expiration, spend_available_cents=budget.spend_available_cents,
                skip_reason=skip_reason,
            )
            for budget, skip_reason in self.candidates
        ]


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


def find_candidates(
    evaluated_policies: Iterable[tuple['SubsidyAccessPolicy', str | None]], content_metadata: dict | None,
) -> list[PlannerBudget]:
    """
    Step 1: the budgets that may pay part of this enrollment, as ``PlannerBudget``, in the order given.

    ``evaluated_policies`` are ``(policy, reason)`` pairs from ``evaluate_policies_in_order()``. ``content_metadata``
    is the content's metadata from enterprise-subsidy: Exec Ed (source ``2u``) is never split in V1 (OQ-19).

    A budget is a candidate only if, checked in this order (KD-10): it failed on a balance reason; it is opted in;
    it is a per-learner spend budget with Browse & Request off (the opt-in isn't cleared when a budget stops
    qualifying); its subsidy record was fetched, is in ``usd_cents`` and has a readable
    expiration; and both its subsidy balance and its ``spend_available`` are above 0.

    The first checks are local. The rest read the request-cached subsidy record, which can-redeem has already
    fetched, and the budget's aggregates for ``spend_available``. Those are not cached for a budget with a
    ``spend_limit`` that failed on ``not_enough_value_in_subsidy``, so that costs one call. A budget whose data
    can't be fetched is skipped, so a split never fails a request that would succeed without one.
    """
    content_metadata = content_metadata or {}  # None can't rule out Exec Ed, so it gets no split either
    if not content_metadata or content_metadata.get('source') == ProductSources.TWOU.value:
        logger.info('[MultiPlanPlanner] No candidates: %s is Exec Ed or unknown', content_metadata.get('content_key'))
        return []
    candidates, skipped = [], {}
    for policy, reason in evaluated_policies:
        skip_rule, budget = _local_skip_rule(policy, reason), None
        if not skip_rule:
            skip_rule, budget = _remote_checks(policy)
        if skip_rule:
            skipped[str(policy.uuid)] = skip_rule
        else:
            candidates.append(budget)
    logger.info('[MultiPlanPlanner] candidates=%s skipped=%s', [str(c.policy_uuid) for c in candidates], skipped)
    return candidates


def _local_skip_rule(policy: 'SubsidyAccessPolicy', reason: str | None) -> str | None:
    """Why ``policy`` fails a rule that needs no remote data, or None."""
    if reason not in CANDIDATE_REASONS:
        return f'reason {reason}'
    if not policy.is_multi_plan_eligible:
        return 'not opted in'
    if policy.policy_type != PolicyTypes.PER_LEARNER_SPEND_CREDIT:
        return f'type {policy.policy_type}'
    if policy.bnr_enabled:
        return 'browse and request on'
    return None


def _remote_checks(policy: 'SubsidyAccessPolicy') -> tuple[str | None, PlannerBudget | None]:
    """``(why policy fails a rule on remote data, None)``, or ``(None, its PlannerBudget)``."""
    try:
        return _check_remote_data(policy)
    except LOOKUP_ERRORS as exc:
        logger.warning('[MultiPlanPlanner] Skipping policy %s: %r', policy.uuid, exc)
        return f'lookup failed ({type(exc).__name__})', None


def _check_remote_data(policy: 'SubsidyAccessPolicy') -> tuple[str | None, PlannerBudget | None]:
    """``_remote_checks()``, but a failed lookup raises."""
    record = policy.subsidy_record()
    if not record:
        return 'subsidy record unavailable', None
    if record.get('unit') != USD_CENTS:
        return f"unit {record.get('unit')}", None
    try:
        expiration = parse_subsidy_expiration(record.get('expiration_datetime'))
    except ValueError:
        return f"unreadable expiration {record.get('expiration_datetime')!r}", None
    if policy.subsidy_balance() <= 0:
        return 'no subsidy balance', None
    spend_available = policy.spend_available
    if spend_available <= 0:
        return 'no spend available', None
    return None, PlannerBudget(
        policy_uuid=policy.uuid, subsidy_uuid=policy.subsidy_uuid, subsidy_expiration=expiration,
        spend_available_cents=spend_available, created=policy.created,
    )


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

    # Passed over before the secondary was found: on the primary's subsidy. After it: not needed.
    skip_reasons, skip_reason = [], MultiPlanFundingSkipReasons.SAME_SUBSIDY_AS_PRIMARY
    for budget in in_draw_order:
        is_leg = budget is primary or budget is secondary
        skip_reasons.append((budget, None if is_leg else skip_reason))
        if budget is secondary:
            skip_reason = MultiPlanFundingSkipReasons.NOT_NEEDED
    return SplitPlan(price_cents=price_cents, legs=legs, candidates=tuple(skip_reasons))
