"""
Segment events for multi-plan learner credit funding (tech spec KD-8).

``funded`` is sent once a split redemption commits.
``rejected`` is sent when redeem-time planning rejects a split (never from can-redeem). Event names and properties
are provisional until OQ-22.

The inputs are plain dataclasses, not split-planner types, so the planner maps its result onto them. Build an event
and pass it to ``send_multi_plan_funding_event()``, which never raises: an analytics failure must not fail a
redemption. See ``docs/references/multi_plan_funding_events.md``.
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import ClassVar, Sequence
from uuid import UUID

from django.utils.dateparse import parse_datetime

from enterprise_access.apps.subsidy_access_policy.constants import (
    MultiPlanFundingRejectReasons,
    MultiPlanFundingSkipReasons,
    SegmentEvents
)
from enterprise_access.apps.track.segment import track_event

logger = logging.getLogger(__name__)

UuidLike = UUID | str
# A subsidy's expiration: the subsidy record's ISO 8601 string, or a datetime parsed from it. None never expires.
Expiration = datetime | str | None


def require_cents(value: int, name: str, minimum: int | None = None, maximum: int | None = None) -> int:
    """
    Return ``value`` if it is an int of USD cents within the bounds; raise TypeError or ValueError otherwise.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f'{name} must be an int of cents, not {type(value).__name__}')
    if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        raise ValueError(f'{name} is out of range: {value}')
    return value


def parse_subsidy_expiration(value: Expiration) -> datetime | None:
    """
    Return ``value``, an ISO 8601 string or a datetime, as an aware datetime (UTC if it has no time zone), or None.
    Raise ValueError if it isn't a datetime.
    """
    if value is None:
        return None
    expiration = parse_datetime(value) if isinstance(value, str) else value
    if not isinstance(expiration, datetime):
        raise ValueError(f'subsidy_expiration {value!r} is not a datetime')
    if expiration.tzinfo is None:
        expiration = expiration.replace(tzinfo=timezone.utc)
    return expiration


def _expiration(value: Expiration) -> str | None:
    """Return ``value`` in one format, UTC ``YYYY-MM-DDTHH:MM:SSZ``, or None. See ``parse_subsidy_expiration()``."""
    expiration = parse_subsidy_expiration(value)
    return expiration and expiration.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


@dataclass(frozen=True, kw_only=True)
class FundingCandidate:
    """
    A budget that passed the split planner's candidate filter. ``funded`` lists every candidate in draw order.

    ``skip_reason`` is None for a candidate that became a leg, else a ``MultiPlanFundingSkipReasons`` value.
    """

    subsidy_access_policy_uuid: UuidLike
    subsidy_uuid: UuidLike
    subsidy_expiration: Expiration
    spend_available_cents: int
    skip_reason: str | None = None

    def properties(self) -> dict:
        """Return this candidate's entry in ``funded.candidates``."""
        if self.skip_reason is not None and self.skip_reason not in MultiPlanFundingSkipReasons.ALL:
            raise ValueError(f'Unknown skip_reason {self.skip_reason!r}')
        return {
            'subsidy_access_policy_uuid': str(self.subsidy_access_policy_uuid),
            'subsidy_uuid': str(self.subsidy_uuid),
            'subsidy_expiration': _expiration(self.subsidy_expiration),
            'spend_available_cents': require_cents(self.spend_available_cents, 'spend_available_cents'),
            'chosen': self.skip_reason is None,
            'skip_reason': self.skip_reason,
        }


@dataclass(frozen=True, kw_only=True)
class FundingLeg:
    """
    One leg of a committed split. ``spend_available_before_cents`` is its budget's when the plan was made.
    """

    subsidy_access_policy_uuid: UuidLike
    subsidy_uuid: UuidLike
    quantity_cents: int
    spend_available_before_cents: int
    subsidy_expiration: Expiration

    def properties(self, leg_order: int) -> dict:
        """Return this leg's entry in ``funded.legs``."""
        return {
            'leg_order': leg_order,
            'subsidy_access_policy_uuid': str(self.subsidy_access_policy_uuid),
            'subsidy_uuid': str(self.subsidy_uuid),
            'quantity_cents': require_cents(self.quantity_cents, 'quantity_cents'),
            'spend_available_before_cents': require_cents(self.spend_available_before_cents,
                                                          'spend_available_before_cents'),
            'subsidy_expiration': _expiration(self.subsidy_expiration),
        }


@dataclass(frozen=True, kw_only=True)
class MultiPlanFundedEvent:
    """
    ``funded``: an enrollment paid from more than one budget committed.

    ``legs`` are in draw order (the primary first); ``leg_order`` is their position, from 1. ``candidates`` are
    every candidate in draw order, the legs included: those without a skip reason must be exactly the legs' budgets.

    ``primary_spend_available_after_cents`` is the primary budget's spend available **read after commit**, fresh
    (not from the request cache). It is never derived from the plan: leg 1 is the primary's spend available by
    construction, so only a fresh read shows a plan built on stale data. It should be 0 (K-02).
    """

    event_name: ClassVar[str] = SegmentEvents.MULTI_PLAN_FUNDING_FUNDED

    enterprise_customer_uuid: UuidLike
    lms_user_id: int
    content_key: str
    total_price_cents: int
    split_record_uuid: UuidLike
    legs: Sequence[FundingLeg]
    candidates: Sequence[FundingCandidate]
    primary_spend_available_after_cents: int

    def properties(self) -> dict:
        """
        Return the Segment properties.

        Raises TypeError or ValueError if an amount isn't an int of cents, if there are no legs, if the legs don't sum
        to the price, or if they aren't the chosen candidates.
        """
        total_price_cents = require_cents(self.total_price_cents, 'total_price_cents')
        legs = [leg.properties(leg_order) for leg_order, leg in enumerate(self.legs, start=1)]
        if not legs:
            raise ValueError('funded needs at least one leg')
        legs_total = sum(leg['quantity_cents'] for leg in legs)
        if legs_total != total_price_cents:
            raise ValueError(f'The legs sum to {legs_total}, not {total_price_cents} (total_price_cents)')
        candidates = [candidate.properties() for candidate in self.candidates]
        leg_budgets = [(leg['subsidy_access_policy_uuid'], leg['subsidy_uuid']) for leg in legs]
        chosen_budgets = [(c['subsidy_access_policy_uuid'], c['subsidy_uuid']) for c in candidates if c['chosen']]
        if leg_budgets != chosen_budgets:
            raise ValueError(f'The legs {leg_budgets} are not the chosen candidates {chosen_budgets}')
        return {
            'enterprise_customer_uuid': str(self.enterprise_customer_uuid),
            'lms_user_id': self.lms_user_id,
            'content_key': self.content_key,
            'total_price_cents': total_price_cents,
            'split_record_uuid': str(self.split_record_uuid),
            'legs': legs,
            'candidates': candidates,
            'primary_spend_available_after_cents': require_cents(
                self.primary_spend_available_after_cents, 'primary_spend_available_after_cents',
            ),
        }


@dataclass(frozen=True, kw_only=True)
class MultiPlanRejectedEvent:
    """
    ``rejected``: redeem-time planning could not fund the enrollment from two budgets. Not sent from can-redeem.

    ``reason_code`` is a ``MultiPlanFundingRejectReasons`` value. ``evaluated_budget_uuids`` are the budgets the
    planner evaluated, in the order it evaluated them.
    """

    event_name: ClassVar[str] = SegmentEvents.MULTI_PLAN_FUNDING_REJECTED

    enterprise_customer_uuid: UuidLike
    lms_user_id: int
    content_key: str
    reason_code: str
    evaluated_budget_uuids: Sequence[UuidLike]

    def properties(self) -> dict:
        """Return the Segment properties. Raises ValueError for an unknown ``reason_code``."""
        if self.reason_code not in MultiPlanFundingRejectReasons.ALL:
            raise ValueError(f'Unknown reason_code {self.reason_code!r}')
        return {
            'enterprise_customer_uuid': str(self.enterprise_customer_uuid),
            'lms_user_id': self.lms_user_id,
            'content_key': self.content_key,
            'reason_code': self.reason_code,
            'evaluated_budget_uuids': [str(budget_uuid) for budget_uuid in self.evaluated_budget_uuids],
        }


def send_multi_plan_funding_event(event: MultiPlanFundedEvent | MultiPlanRejectedEvent) -> None:
    """
    Build ``event``'s properties and send them to Segment for its learner.

    Never raises: a payload the builder refuses, or any other unexpected error, is logged with the prefix
    ``[MultiPlanFundingEventNotSent]`` and the event is dropped, so the redemption carries on.

    That prefix means a bug in our code, not a Segment failure: ``track_event()`` catches and logs its own Segment
    errors, without the event name, so don't build an outage alert on it.
    """
    try:
        track_event(event.lms_user_id, event.event_name, event.properties())
    except Exception:  # pylint: disable=broad-except
        logger.exception(
            '[MultiPlanFundingEventNotSent] event=%s enterprise_customer_uuid=%s lms_user_id=%s content_key=%s',
            getattr(event, 'event_name', None),
            getattr(event, 'enterprise_customer_uuid', None),
            getattr(event, 'lms_user_id', None),
            getattr(event, 'content_key', None),
        )
