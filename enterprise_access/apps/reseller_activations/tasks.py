"""
Celery tasks for the reseller_activations app.
"""
from celery import shared_task
from celery_utils.logged_task import LoggedTask

from enterprise_access.apps.reseller_activations.event_processing import apply_inbound_event


@shared_task(base=LoggedTask)
def apply_reseller_inbound_event_task(event_uuid):
    """
    Apply one stored reseller event. Errors don't retry here: they mark the event failed, for the replay command.
    """
    apply_inbound_event(event_uuid)
