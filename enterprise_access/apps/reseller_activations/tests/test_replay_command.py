"""
Tests for the replay_reseller_inbound_events management command.
"""
from datetime import datetime
from datetime import timezone as dt_timezone
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from enterprise_access.apps.reseller_activations.constants import InboundEventStatus
from enterprise_access.apps.reseller_activations.tests.factories import (
    ResellerInboundEventFactory,
    ResellerTenantConfigFactory,
    transaction_data
)

COMMAND = 'replay_reseller_inbound_events'


class ReplayResellerInboundEventsTests(TestCase):
    """
    Tests for replay_reseller_inbound_events.
    """

    def setUp(self):
        super().setUp()
        ResellerTenantConfigFactory()
        self.failed = [
            ResellerInboundEventFactory(
                status=InboundEventStatus.FAILED,
                event_time=datetime(2026, 12, day, tzinfo=dt_timezone.utc),
                data=transaction_data(order_item_id=f'order-item-{day}'),
            )
            for day in (3, 1, 2)
        ]
        self.ignored = ResellerInboundEventFactory(status=InboundEventStatus.IGNORED)
        self.applied = ResellerInboundEventFactory(status=InboundEventStatus.APPLIED)

    def _call(self, *args):
        out = StringIO()
        call_command(COMMAND, *args, stdout=out)
        return out.getvalue()

    def _statuses(self):
        events = self.failed + [self.ignored, self.applied]
        for event in events:
            event.refresh_from_db()
        return {event.event_id: event.status for event in events}

    def test_replays_failed_events_oldest_first(self):
        output = self._call()
        expected_order = [event.event_id for event in sorted(self.failed, key=lambda event: event.event_time)]
        self.assertEqual(
            [line.split(':')[0] for line in output.splitlines()[:3]], expected_order,
        )
        self.assertIn('3 event(s) selected; applied=3.', output)
        statuses = self._statuses()
        self.assertTrue(all(statuses[event.event_id] == InboundEventStatus.APPLIED for event in self.failed))
        self.assertEqual(statuses[self.ignored.event_id], InboundEventStatus.IGNORED)

    def test_dry_run_changes_nothing(self):
        output = self._call('--dry-run')
        self.assertIn('[DRY RUN] 3 event(s) selected; nothing changed.', output)
        statuses = self._statuses()
        self.assertTrue(all(statuses[event.event_id] == InboundEventStatus.FAILED for event in self.failed))

    def test_event_ids_and_status(self):
        output = self._call('--status', 'ignored', '--event-id', self.ignored.event_id)
        self.assertIn('1 event(s) selected; applied=1.', output)
        self.assertEqual(self._statuses()[self.ignored.event_id], InboundEventStatus.APPLIED)

    def test_applied_events_cannot_be_selected(self):
        with self.assertRaises(CommandError):
            self._call('--status', 'applied')
