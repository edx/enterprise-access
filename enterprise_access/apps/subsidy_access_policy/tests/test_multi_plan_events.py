"""
Tests for the multi-plan funding Segment events.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock
from uuid import uuid4

import ddt
from django.test import SimpleTestCase, override_settings

from enterprise_access.apps.subsidy_access_policy.constants import (
    MultiPlanFundingRejectReasons,
    MultiPlanFundingSkipReasons,
    SegmentEvents
)
from enterprise_access.apps.subsidy_access_policy.multi_plan_events import (
    FundingCandidate,
    FundingLeg,
    MultiPlanFundedEvent,
    MultiPlanRejectedEvent,
    send_multi_plan_funding_event
)

EVENTS_MODULE = 'enterprise_access.apps.subsidy_access_policy.multi_plan_events'

CUSTOMER_UUID = uuid4()
LMS_USER_ID = 42
CONTENT_KEY = 'edX+DemoX'

PRIMARY_POLICY_UUID = uuid4()
SECONDARY_POLICY_UUID = uuid4()
PRIMARY_SUBSIDY_UUID = uuid4()
SECONDARY_SUBSIDY_UUID = uuid4()
SPLIT_RECORD_UUID = uuid4()
PRIMARY = (PRIMARY_POLICY_UUID, PRIMARY_SUBSIDY_UUID)
SECONDARY = (SECONDARY_POLICY_UUID, SECONDARY_SUBSIDY_UUID)
# As in the subsidy record, and as sent.
PRIMARY_EXPIRATION = '2026-12-31T00:00:00Z'
SECONDARY_EXPIRATION = '2027-06-30T00:00:00Z'
EASTERN = timezone(timedelta(hours=-5))


def leg(policy_uuid, subsidy_uuid, quantity_cents, spend_available_before_cents, subsidy_expiration):
    """A ``FundingLeg``, positionally for brevity."""
    return FundingLeg(
        subsidy_access_policy_uuid=policy_uuid, subsidy_uuid=subsidy_uuid, quantity_cents=quantity_cents,
        spend_available_before_cents=spend_available_before_cents, subsidy_expiration=subsidy_expiration,
    )


def candidate(policy_uuid, subsidy_uuid, subsidy_expiration, spend_available_cents, skip_reason=None):
    """A ``FundingCandidate``, positionally for brevity."""
    return FundingCandidate(
        subsidy_access_policy_uuid=policy_uuid, subsidy_uuid=subsidy_uuid, subsidy_expiration=subsidy_expiration,
        spend_available_cents=spend_available_cents, skip_reason=skip_reason,
    )


def worked_example_event(**overrides):
    """
    The tech spec's worked example: a $500 course, a primary budget with $300 available on a plan expiring
    2026-12-31, and a secondary with $400 on a plan expiring 2027-06-30. Neither can pay alone.
    """
    return MultiPlanFundedEvent(**{
        'enterprise_customer_uuid': CUSTOMER_UUID,
        'lms_user_id': LMS_USER_ID,
        'content_key': CONTENT_KEY,
        'total_price_cents': 50000,
        'split_record_uuid': SPLIT_RECORD_UUID,
        'legs': [
            leg(*PRIMARY, 30000, 30000, PRIMARY_EXPIRATION),
            leg(*SECONDARY, 20000, 40000, SECONDARY_EXPIRATION),
        ],
        'candidates': [
            candidate(*PRIMARY, PRIMARY_EXPIRATION, 30000),
            candidate(*SECONDARY, SECONDARY_EXPIRATION, 40000),
        ],
        'primary_spend_available_after_cents': 0,
        **overrides,
    })


def rejected_event(**overrides):
    """A ``rejected`` event for a learner who couldn't redeem the content from two budgets."""
    kwargs = {
        'enterprise_customer_uuid': CUSTOMER_UUID,
        'lms_user_id': LMS_USER_ID,
        'content_key': CONTENT_KEY,
        'reason_code': MultiPlanFundingRejectReasons.INSUFFICIENT_COMBINED_BALANCE,
        'evaluated_budget_uuids': [PRIMARY_POLICY_UUID, SECONDARY_POLICY_UUID],
    }
    kwargs.update(overrides)
    return MultiPlanRejectedEvent(**kwargs)


@ddt.ddt
class MultiPlanFundedEventTests(SimpleTestCase):
    """The ``funded`` payload."""

    def test_worked_example(self):
        """The spec's payload exactly: legs in draw order, both candidates chosen, the primary fully drained."""
        self.assertEqual(MultiPlanFundedEvent.event_name, 'edx.server.enterprise-access.multi-plan-funding.funded')
        self.assertEqual(worked_example_event().properties(), {
            'enterprise_customer_uuid': str(CUSTOMER_UUID),
            'lms_user_id': LMS_USER_ID,
            'content_key': CONTENT_KEY,
            'total_price_cents': 50000,
            'split_record_uuid': str(SPLIT_RECORD_UUID),
            'legs': [
                {'leg_order': 1, 'subsidy_access_policy_uuid': str(PRIMARY_POLICY_UUID),
                 'subsidy_uuid': str(PRIMARY_SUBSIDY_UUID), 'quantity_cents': 30000,
                 'spend_available_before_cents': 30000, 'subsidy_expiration': PRIMARY_EXPIRATION},
                {'leg_order': 2, 'subsidy_access_policy_uuid': str(SECONDARY_POLICY_UUID),
                 'subsidy_uuid': str(SECONDARY_SUBSIDY_UUID), 'quantity_cents': 20000,
                 'spend_available_before_cents': 40000, 'subsidy_expiration': SECONDARY_EXPIRATION},
            ],
            'candidates': [
                {'subsidy_access_policy_uuid': str(PRIMARY_POLICY_UUID), 'subsidy_uuid': str(PRIMARY_SUBSIDY_UUID),
                 'subsidy_expiration': PRIMARY_EXPIRATION, 'spend_available_cents': 30000, 'chosen': True,
                 'skip_reason': None},
                {'subsidy_access_policy_uuid': str(SECONDARY_POLICY_UUID), 'subsidy_uuid': str(SECONDARY_SUBSIDY_UUID),
                 'subsidy_expiration': SECONDARY_EXPIRATION, 'spend_available_cents': 40000, 'chosen': True,
                 'skip_reason': None},
            ],
            'primary_spend_available_after_cents': 0,
        })

    def test_skipped_candidates_keep_draw_order_and_reasons(self):
        """
        The worked example with two more candidates: one on the primary's subsidy, passed over before the
        secondary, and one after the secondary, which V1 never needs.
        """
        event = worked_example_event(candidates=[
            candidate(*PRIMARY, PRIMARY_EXPIRATION, 30000),
            candidate(uuid4(), PRIMARY_SUBSIDY_UUID, PRIMARY_EXPIRATION, 35000,
                      skip_reason=MultiPlanFundingSkipReasons.SAME_SUBSIDY_AS_PRIMARY),
            candidate(*SECONDARY, SECONDARY_EXPIRATION, 40000),
            candidate(uuid4(), uuid4(), None, 45000, skip_reason=MultiPlanFundingSkipReasons.NOT_NEEDED),
        ])
        candidates = event.properties()['candidates']
        self.assertEqual([(c['spend_available_cents'], c['chosen'], c['skip_reason']) for c in candidates], [
            (30000, True, None), (35000, False, 'same_subsidy_as_primary'),
            (40000, True, None), (45000, False, 'not_needed'),
        ])

    @ddt.data(
        # A float, even a whole one.
        {'bad_amount': 30000.0},
        # Dollars, as a Decimal.
        {'bad_amount': Decimal('300.00')},
        # A string of cents.
        {'bad_amount': '30000'},
        # A bool, which is an int in Python.
        {'bad_amount': True},
        # Missing.
        {'bad_amount': None},
    )
    @ddt.unpack
    def test_non_integer_amount_is_refused(self, bad_amount):
        """An amount that isn't an int of cents is a mapping bug: refuse it rather than send a wrong number."""
        second_leg = leg(*SECONDARY, 20000, 40000, None)
        events = [
            worked_example_event(total_price_cents=bad_amount),
            worked_example_event(primary_spend_available_after_cents=bad_amount),
            worked_example_event(legs=[leg(*PRIMARY, bad_amount, 30000, None), second_leg]),
            worked_example_event(legs=[leg(*PRIMARY, 30000, bad_amount, None), second_leg]),
            worked_example_event(candidates=[candidate(*PRIMARY, None, bad_amount)]),
        ]
        for event in events:
            with self.assertRaisesRegex(TypeError, 'must be an int of cents'):
                event.properties()

    def test_post_commit_balance_is_a_required_input(self):
        """It is never derived from the plan: the caller must pass the fresh read."""
        kwargs = worked_example_event().__dict__.copy()
        del kwargs['primary_spend_available_after_cents']
        with self.assertRaisesRegex(TypeError, 'primary_spend_available_after_cents'):
            MultiPlanFundedEvent(**kwargs)

    @ddt.data(
        # The subsidy record's string.
        {'expiration': '2026-12-31T00:00:00Z', 'expected': '2026-12-31T00:00:00Z'},
        # The same with microseconds, which are dropped.
        {'expiration': '2026-12-31T00:00:00.123456Z', 'expected': '2026-12-31T00:00:00Z'},
        # A string without a time zone: UTC.
        {'expiration': '2026-12-31T00:00:00', 'expected': '2026-12-31T00:00:00Z'},
        # A datetime in another time zone.
        {'expiration': datetime(2026, 12, 30, 19, tzinfo=EASTERN), 'expected': PRIMARY_EXPIRATION},
        # A subsidy that never expires.
        {'expiration': None, 'expected': None},
    )
    @ddt.unpack
    def test_subsidy_expiration_is_sent_in_one_format(self, expiration, expected):
        event = worked_example_event(
            legs=[leg(*PRIMARY, 30000, 30000, expiration), leg(*SECONDARY, 20000, 40000, None)],
            candidates=[candidate(*PRIMARY, expiration, 30000), candidate(*SECONDARY, None, 40000)],
        )
        properties = event.properties()
        self.assertEqual(properties['legs'][0]['subsidy_expiration'], expected)
        self.assertEqual(properties['candidates'][0]['subsidy_expiration'], expected)

    @ddt.data(
        # No legs at all.
        {'legs': [], 'message': 'at least one leg'},
        # Only the primary's leg: the legs don't cover the price.
        {'legs': [leg(*PRIMARY, 30000, 30000, None)], 'message': 'sum to 30000, not 50000'},
    )
    @ddt.unpack
    def test_legs_must_pay_the_whole_price(self, legs, message):
        with self.assertRaisesRegex(ValueError, message):
            worked_example_event(legs=legs).properties()

    @ddt.data(
        # The secondary's leg has no candidate.
        {'chosen': [PRIMARY]},
        # A third candidate is marked as chosen, but has no leg.
        {'chosen': [PRIMARY, SECONDARY, (uuid4(), uuid4())]},
        # The legs' budgets, in the opposite draw order.
        {'chosen': [SECONDARY, PRIMARY]},
        # The right budgets, but the secondary's is on another subsidy.
        {'chosen': [PRIMARY, (SECONDARY_POLICY_UUID, uuid4())]},
    )
    @ddt.unpack
    def test_legs_must_be_the_chosen_candidates(self, chosen):
        event = worked_example_event(candidates=[candidate(*budget, None, 40000) for budget in chosen])
        with self.assertRaisesRegex(ValueError, 'are not the chosen candidates'):
            event.properties()

    def test_invalid_expiration_is_refused(self):
        event = worked_example_event(candidates=[candidate(*PRIMARY, 'never', 30000)])
        with self.assertRaisesRegex(ValueError, "'never' is not a datetime"):
            event.properties()

    def test_unknown_skip_reason_is_refused(self):
        event = worked_example_event(candidates=[candidate(*PRIMARY, None, 30000, skip_reason='too_small')])
        with self.assertRaisesRegex(ValueError, 'too_small'):
            event.properties()


@ddt.ddt
class MultiPlanRejectedEventTests(SimpleTestCase):
    """
    The ``rejected`` payload.
    """

    def test_event_name(self):
        self.assertEqual(MultiPlanRejectedEvent.event_name, SegmentEvents.MULTI_PLAN_FUNDING_REJECTED)
        self.assertEqual(
            SegmentEvents.MULTI_PLAN_FUNDING_REJECTED, 'edx.server.enterprise-access.multi-plan-funding.rejected',
        )

    def test_reason_codes(self):
        self.assertEqual(
            MultiPlanFundingRejectReasons.ALL,
            ('no_eligible_secondary', 'insufficient_combined_balance', 'learner_spend_limit'),
        )

    @ddt.data(*MultiPlanFundingRejectReasons.ALL)
    def test_payload_for_each_reason_code(self, reason_code):
        third_policy_uuid = uuid4()
        event = rejected_event(
            reason_code=reason_code,
            evaluated_budget_uuids=[SECONDARY_POLICY_UUID, PRIMARY_POLICY_UUID, str(third_policy_uuid)],
        )

        self.assertEqual(event.properties(), {
            'enterprise_customer_uuid': str(CUSTOMER_UUID),
            'lms_user_id': LMS_USER_ID,
            'content_key': CONTENT_KEY,
            'reason_code': reason_code,
            'evaluated_budget_uuids': [
                str(SECONDARY_POLICY_UUID), str(PRIMARY_POLICY_UUID), str(third_policy_uuid),
            ],
        })

    def test_no_budget_evaluated(self):
        event = rejected_event(
            reason_code=MultiPlanFundingRejectReasons.NO_ELIGIBLE_SECONDARY, evaluated_budget_uuids=[],
        )
        self.assertEqual(event.properties()['evaluated_budget_uuids'], [])

    @ddt.data(
        # The learner-facing reason, which is not a reject reason.
        {'reason_code': 'not_enough_value_in_subsidy'},
        # Empty.
        {'reason_code': ''},
        # Missing.
        {'reason_code': None},
    )
    @ddt.unpack
    def test_unknown_reason_code_is_refused(self, reason_code):
        with self.assertRaisesRegex(ValueError, 'reason_code'):
            rejected_event(reason_code=reason_code).properties()


@ddt.ddt
class SendMultiPlanFundingEventTests(SimpleTestCase):
    """
    The send helper never raises, so an analytics failure can't fail a redemption.
    """

    @ddt.data(
        # A split that committed.
        {'event': worked_example_event()},
        # A split that planning rejected.
        {'event': rejected_event()},
    )
    @ddt.unpack
    def test_sends_to_track_event(self, event):
        with mock.patch(f'{EVENTS_MODULE}.track_event') as mock_track_event:
            self.assertIsNone(send_multi_plan_funding_event(event))

        mock_track_event.assert_called_once_with(LMS_USER_ID, event.event_name, event.properties())

    @ddt.data(
        # A split that committed.
        {'event': worked_example_event()},
        # A split that planning rejected.
        {'event': rejected_event()},
    )
    @ddt.unpack
    def test_unexpected_error_is_logged_not_raised(self, event):
        with mock.patch(f'{EVENTS_MODULE}.track_event', side_effect=RuntimeError('unexpected')), \
                self.assertLogs(EVENTS_MODULE, level='ERROR') as logs:
            send_multi_plan_funding_event(event)

        self.assertEqual(len(logs.records), 1)
        record = logs.records[0]
        self.assertIn('[MultiPlanFundingEventNotSent]', record.getMessage())
        self.assertIn(event.event_name, record.getMessage())
        self.assertIn(str(CUSTOMER_UUID), record.getMessage())
        self.assertIsInstance(record.exc_info[1], RuntimeError)

    def test_invalid_payload_is_logged_not_raised(self):
        """A payload the builder refuses is logged and never sent."""
        event = rejected_event(reason_code='bogus')
        with mock.patch(f'{EVENTS_MODULE}.track_event') as mock_track_event, \
                self.assertLogs(EVENTS_MODULE, level='ERROR') as logs:
            send_multi_plan_funding_event(event)

        mock_track_event.assert_not_called()
        self.assertIsInstance(logs.records[0].exc_info[1], ValueError)

    def test_not_an_event_is_logged_not_raised(self):
        with mock.patch(f'{EVENTS_MODULE}.track_event') as mock_track_event, \
                self.assertLogs(EVENTS_MODULE, level='ERROR'):
            send_multi_plan_funding_event(None)

        mock_track_event.assert_not_called()

    @override_settings(SEGMENT_KEY='a-key')
    def test_segment_failure_is_logged_by_track_event_only(self):
        """``track_event`` handles Segment's own errors, so they never get this module's log prefix."""
        with mock.patch('enterprise_access.apps.track.segment.analytics.track', side_effect=RuntimeError('down')), \
                self.assertLogs('enterprise_access.apps.track.segment', level='ERROR'), \
                self.assertNoLogs(EVENTS_MODULE):
            send_multi_plan_funding_event(rejected_event())

    @override_settings(SEGMENT_KEY='a-key')
    def test_reaches_segment(self):
        """End to end through the real ``track_event``: Segment gets the learner, the event name and the payload."""
        event = rejected_event()
        with mock.patch('enterprise_access.apps.track.segment.analytics') as mock_analytics:
            send_multi_plan_funding_event(event)

        mock_analytics.track.assert_called_once_with(
            user_id=LMS_USER_ID, event=SegmentEvents.MULTI_PLAN_FUNDING_REJECTED, properties=event.properties(),
        )
