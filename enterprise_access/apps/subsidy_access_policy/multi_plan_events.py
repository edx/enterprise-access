"""
Segment events for multi-plan learner credit funding (tech spec KD-8).

``rejected`` is sent when redeem-time planning rejects a split (never from can-redeem). Event names and properties
are provisional until OQ-22.

The inputs are plain dataclasses, not split-planner types, so the planner maps its result onto them. Build an event
and pass it to ``send_multi_plan_funding_event()``, which never raises: an analytics failure must not fail a
redemption. See ``docs/references/multi_plan_funding_events.md``.
"""
import logging
from dataclasses import dataclass
from typing import ClassVar, Sequence
from uuid import UUID

from enterprise_access.apps.subsidy_access_policy.constants import MultiPlanFundingRejectReasons, SegmentEvents
from enterprise_access.apps.track.segment import track_event

logger = logging.getLogger(__name__)

UuidLike = UUID | str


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


def send_multi_plan_funding_event(event: MultiPlanRejectedEvent) -> None:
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
