"""
Apply stored reseller events again: the failed ones (the dead-letter queue) by default.
"""
from django.core.management.base import BaseCommand

from enterprise_access.apps.reseller_activations.constants import InboundEventStatus, Reseller
from enterprise_access.apps.reseller_activations.event_processing import apply_inbound_event
from enterprise_access.apps.reseller_activations.models import ResellerInboundEvent


class Command(BaseCommand):
    """
    Examples:

        ./manage.py replay_reseller_inbound_events --dry-run
        ./manage.py replay_reseller_inbound_events --status ignored   # e.g. after adding a missing product ID
        ./manage.py replay_reseller_inbound_events --event-id <id> --event-id <id>
    """
    help = 'Apply stored reseller events again, oldest event time first. Applied events are never re-applied.'

    def add_arguments(self, parser):
        parser.add_argument('--reseller', default=Reseller.UHC, choices=[choice for choice, _ in Reseller.CHOICES])
        parser.add_argument(
            '--status', default=InboundEventStatus.FAILED, choices=InboundEventStatus.APPLICABLE,
            help='Replay events with this status. Default: failed.',
        )
        parser.add_argument(
            '--event-id', action='append', dest='event_ids', default=[],
            help="Only this reseller event ID. Repeat for more. Still limited to --status.",
        )
        parser.add_argument('--dry-run', action='store_true', help='List the events, change nothing.')

    def handle(self, *args, **options):
        events = ResellerInboundEvent.objects.filter(reseller=options['reseller'], status=options['status'])
        if options['event_ids']:
            events = events.filter(event_id__in=options['event_ids'])
        # Applying an event changes its status, which removes it from this filter: freeze the keys first.
        rows = list(events.order_by('event_time').values_list('uuid', 'event_id'))

        outcomes = {}
        for event_uuid, event_id in rows:
            if options['dry_run']:
                self.stdout.write(f'Would replay {event_id}')
                continue
            event = apply_inbound_event(event_uuid)
            status = event.status if event else InboundEventStatus.FAILED
            outcomes[status] = outcomes.get(status, 0) + 1
            self.stdout.write(f'{event_id}: {status}')

        summary = ', '.join(f'{status}={count}' for status, count in sorted(outcomes.items())) or 'nothing changed'
        prefix = '[DRY RUN] ' if options['dry_run'] else ''
        self.stdout.write(f'{prefix}{len(rows)} event(s) selected; {summary}.')
