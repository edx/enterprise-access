"""
Tests for the multi-plan funding Segment events.
"""
from unittest import mock
from uuid import uuid4

import ddt
from django.test import SimpleTestCase, override_settings

from enterprise_access.apps.subsidy_access_policy.constants import MultiPlanFundingRejectReasons, SegmentEvents
from enterprise_access.apps.subsidy_access_policy.multi_plan_events import (
    MultiPlanRejectedEvent,
    send_multi_plan_funding_event
)

EVENTS_MODULE = 'enterprise_access.apps.subsidy_access_policy.multi_plan_events'

CUSTOMER_UUID = uuid4()
LMS_USER_ID = 42
CONTENT_KEY = 'edX+DemoX'

PRIMARY_POLICY_UUID = uuid4()
SECONDARY_POLICY_UUID = uuid4()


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


class SendMultiPlanFundingEventTests(SimpleTestCase):
    """
    The send helper never raises, so an analytics failure can't fail a redemption.
    """

    def test_sends_to_track_event(self):
        event = rejected_event()
        with mock.patch(f'{EVENTS_MODULE}.track_event') as mock_track_event:
            self.assertIsNone(send_multi_plan_funding_event(event))

        mock_track_event.assert_called_once_with(LMS_USER_ID, event.event_name, event.properties())

    def test_unexpected_error_is_logged_not_raised(self):
        event = rejected_event()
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
