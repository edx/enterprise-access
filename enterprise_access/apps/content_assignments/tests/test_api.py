"""
Tests for the ``api.py`` module of the content_assignments app.
"""
from unittest import mock
from uuid import uuid4

import ddt
from django.db import DatabaseError, transaction
from django.test import TestCase
from django.utils import timezone
from edx_toggles.toggles.testutils import override_waffle_switch
from requests.exceptions import HTTPError

from enterprise_access.apps.core.tests.factories import UserFactory
from enterprise_access.apps.subsidy_access_policy.tests.factories import AssignedLearnerCreditAccessPolicyFactory
from enterprise_access.apps.subsidy_request.constants import SubsidyRequestStates
from enterprise_access.apps.subsidy_request.tests.factories import (
    LearnerCreditRequestConfigurationFactory,
    LearnerCreditRequestFactory
)
from enterprise_access.toggles import ASSIGNMENT_COURSE_RUN_ENDED_EXPIRATION
from enterprise_access.utils import get_automatic_expiration_date_and_reason

from ..api import (
    AllocationException,
    _expire_assignment_and_notify,
    allocate_assignment_for_requests,
    allocate_assignments,
    cancel_assignments,
    expire_assignment,
    get_allocated_quantity_for_configuration,
    get_assignment_for_learner,
    get_assignments_for_configuration,
    remind_assignments
)
from ..constants import (
    NUM_DAYS_BEFORE_AUTO_EXPIRATION,
    AssignmentActions,
    AssignmentActorTypes,
    AssignmentAutomaticExpiredReason,
    AssignmentSources,
    LearnerContentAssignmentStateChoices
)
from ..models import AssignmentConfiguration, LearnerContentAssignment, LearnerContentAssignmentAction
from .factories import AssignmentConfigurationFactory, LearnerContentAssignmentFactory

# This is normally much larger (350), but that blows up the test duration.
TEST_USER_EMAIL_READ_BATCH_SIZE = 4


def delta_t(as_string=False, **kwargs):
    """
    Convenience function for getting a datetime different from the current time.
    """
    datetime_obj = timezone.now() + timezone.timedelta(**kwargs)
    if as_string:
        return datetime_obj.strftime('%Y-%m-%d %H:%M:%SZ')
    return datetime_obj


def expirable_assignments_with_content_type():
    """
    Returns a list of tuples containing expirable assignment states and the corresponding
    assignment content type (course-level or run-based).

    Each tuple contains:
    - expirable_assignment_state: The current state of the assignment.
    - is_assigned_course_run: Boolean indicating if the assignment is course-level (True) or run-based (False).
    """
    return [
        (expirable_assignment_state, is_assigned_course_run)
        for expirable_assignment_state in LearnerContentAssignmentStateChoices.EXPIRABLE_STATES
        for is_assigned_course_run in [True, False]
    ]


@ddt.ddt
class TestContentAssignmentApi(TestCase):
    """
    Tests functions of the ``content_assignment.api`` module.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.assignment_configuration = AssignmentConfiguration.objects.create()
        cls.other_assignment_configuration = AssignmentConfiguration.objects.create()

    def test_get_assignments_for_configuration(self):
        """
        Simple test to fetch assignment records related to a given configuration.
        """
        expected_assignments = [
            LearnerContentAssignmentFactory.create(
                assignment_configuration=self.assignment_configuration,
            ) for _ in range(10)
        ]

        with self.assertNumQueries(1):
            actual_assignments = list(get_assignments_for_configuration(self.assignment_configuration))

        self.assertEqual(
            sorted(actual_assignments, key=lambda record: record.uuid),
            sorted(expected_assignments, key=lambda record: record.uuid),
        )

    def test_get_assignments_for_configuration_different_states(self):
        """
        Simple test to fetch assignment records related to a given configuration,
        filtered among different states
        """
        expected_assignments = {
            LearnerContentAssignmentStateChoices.CANCELLED: [],
            LearnerContentAssignmentStateChoices.ACCEPTED: [],
        }
        for index in range(10):
            if index % 2:
                state = LearnerContentAssignmentStateChoices.CANCELLED
            else:
                state = LearnerContentAssignmentStateChoices.ACCEPTED

            expected_assignments[state].append(
                LearnerContentAssignmentFactory.create(
                    assignment_configuration=self.assignment_configuration,
                    state=state,
                )
            )

        for filter_state in (
            LearnerContentAssignmentStateChoices.CANCELLED,
            LearnerContentAssignmentStateChoices.ACCEPTED,
        ):
            with self.assertNumQueries(1):
                actual_assignments = list(
                    get_assignments_for_configuration(
                        self.assignment_configuration,
                        state=filter_state
                    )
                )

            self.assertEqual(
                sorted(actual_assignments, key=lambda record: record.uuid),
                sorted(expected_assignments[filter_state], key=lambda record: record.uuid),
            )

    @mock.patch(
        'enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata',
        return_value=mock.MagicMock(),
    )
    @ddt.data(
        # [course run] Standard happy path.
        {
            'assignment_content_key': 'course-v1:test+course+run',
            'assignment_parent_content_key': 'test+course',
            'assignment_is_course_run': True,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': True,
            'request_lms_user_id': 1,
            'request_content_key': 'course-v1:test+course+run',
            'expect_assignment_found': True,
        },
        # [course] Standard happy path.
        {
            'assignment_content_key': 'test+course',
            'assignment_parent_content_key': None,
            'assignment_is_course_run': False,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': True,
            'request_lms_user_id': 1,
            'request_content_key': 'course-v1:test+course+run',
            'expect_assignment_found': True,
        },
        # [course run] Happy path, requested content is a course
        {
            'assignment_content_key': 'course-v1:test+course+run',
            'assignment_parent_content_key': 'test+course',
            'assignment_is_course_run': True,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': True,
            'request_lms_user_id': 1,
            'request_content_key': 'test+course',
            'expect_assignment_found': True,
        },
        # [course] Happy path, requested content is a course
        {
            'assignment_content_key': 'test+course',
            'assignment_parent_content_key': None,
            'assignment_is_course_run': False,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': True,
            'request_lms_user_id': 1,
            'request_content_key': 'test+course',
            'expect_assignment_found': True,
        },
        # [course run] Different lms_user_id, requested content is a course
        {
            'assignment_content_key': 'course-v1:test+course+run',
            'assignment_parent_content_key': 'test+course',
            'assignment_is_course_run': True,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': True,
            'request_lms_user_id': 2,  # Different lms_user_id!
            'request_content_key': 'test+course',
            'expect_assignment_found': False,
        },
        # [course] Different lms_user_id, requested content is a course
        {
            'assignment_content_key': 'test+course',
            'assignment_parent_content_key': None,
            'assignment_is_course_run': False,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': True,
            'request_lms_user_id': 2,  # Different lms_user_id!
            'request_content_key': 'test+course',
            'expect_assignment_found': False,
        },
        # [course run] Different lms_user_id
        {
            'assignment_content_key': 'course-v1:test+course+run',
            'assignment_parent_content_key': 'test+course',
            'assignment_is_course_run': True,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': True,
            'request_lms_user_id': 2,  # Different lms_user_id!
            'request_content_key': 'course-v1:test+course+run',
            'expect_assignment_found': False,
        },
        # [course] Different lms_user_id
        {
            'assignment_content_key': 'test+course',
            'assignment_parent_content_key': None,
            'assignment_is_course_run': False,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': True,
            'request_lms_user_id': 2,  # Different lms_user_id!
            'request_content_key': 'course-v1:test+course+run',
            'expect_assignment_found': False,
        },
        # [course run] Different customer, requested content is a course
        {
            'assignment_content_key': 'course-v1:test+course+run',
            'assignment_parent_content_key': 'test+course',
            'assignment_is_course_run': True,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': False,  # Different customer!
            'request_lms_user_id': 1,
            'request_content_key': 'test+course',
            'expect_assignment_found': False,
        },
        # [course] Different customer, requested content is a course
        {
            'assignment_content_key': 'test+course',
            'assignment_parent_content_key': None,
            'assignment_is_course_run': False,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': False,  # Different customer!
            'request_lms_user_id': 1,
            'request_content_key': 'test+course',
            'expect_assignment_found': False,
        },
        # [course run] Different customer
        {
            'assignment_content_key': 'course-v1:test+course+run',
            'assignment_parent_content_key': 'test+course',
            'assignment_is_course_run': True,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': False,  # Different customer!
            'request_lms_user_id': 1,
            'request_content_key': 'course-v1:test+course+run',
            'expect_assignment_found': False,
        },
        # [course] Different customer
        {
            'assignment_content_key': 'test+course',
            'assignment_parent_content_key': None,
            'assignment_is_course_run': False,
            'assignment_lms_user_id': 1,
            'request_default_assignment_configuration': False,  # Different customer!
            'request_lms_user_id': 1,
            'request_content_key': 'course-v1:test+course+run',
            'expect_assignment_found': False,
        },
    )
    @ddt.unpack
    def test_get_assignment_for_learner(
        self,
        mock_get_and_cache_content_metadata,
        assignment_content_key,
        assignment_parent_content_key,
        assignment_is_course_run,
        assignment_lms_user_id,
        request_default_assignment_configuration,
        request_lms_user_id,
        request_content_key,
        expect_assignment_found,
    ):
        """
        Test get_assignment_for_learner().
        """
        mock_get_and_cache_content_metadata.return_value = {
            'content_key': assignment_content_key,
        }
        LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            content_key=assignment_content_key,
            parent_content_key=assignment_parent_content_key,
            is_assigned_course_run=assignment_is_course_run,
            lms_user_id=assignment_lms_user_id,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
        )
        actual_assignment = get_assignment_for_learner(
            (
                self.assignment_configuration
                if request_default_assignment_configuration
                else self.other_assignment_configuration
            ),
            request_lms_user_id,
            request_content_key,
        )
        assert (actual_assignment is not None) == expect_assignment_found

    def test_get_allocated_quantity_for_configuration(self):
        """
        Tests to verify that we can fetch the total allocated quantity across a set of assignments
        related to some configuration.
        """
        for amount in (-1000, -2000, -3000):
            LearnerContentAssignmentFactory.create(
                assignment_configuration=self.assignment_configuration,
                content_quantity=amount,
            )

        with self.assertNumQueries(1):
            actual_amount = get_allocated_quantity_for_configuration(self.assignment_configuration)
            self.assertEqual(actual_amount, -6000)

    def test_get_allocated_quantity_zero(self):
        """
        Tests to verify that the total allocation amount is zero for a given
        configuration if no assignments relate to it.
        """
        other_config = AssignmentConfiguration.objects.create()

        with self.assertNumQueries(1):
            actual_amount = get_allocated_quantity_for_configuration(other_config)
            self.assertEqual(actual_amount, 0)

    def test_allocate_assignments_negative_quantity(self):
        """
        Tests the allocation of new assignments for a price < 0
        raises an exception.
        """
        content_key = 'demoX'
        content_price_cents = -1
        admin_lms_user_id = 3
        learners_to_assign = [
            f'{name}@foo.com' for name in ('alice', 'bob', 'carol', 'david', 'eugene')
        ]

        with self.assertRaisesRegex(AllocationException, 'price must be >= 0'):
            allocate_assignments(
                self.assignment_configuration,
                learners_to_assign,
                content_key,
                content_price_cents,
                admin_lms_user_id,
            )


@ddt.ddt
class TestAssignmentAllocationAndCancellation(TestCase):
    """
    Tests for assignment allocation and cancellation in the ``content_assignments.api`` module.
    These tests create/mutate assignment data and need isolated assignment configurations.
    """

    def setUp(self):
        super().setUp()
        self.assignment_configuration = AssignmentConfiguration.objects.create()

    # pylint: disable=too-many-statements
    @mock.patch('enterprise_access.apps.content_assignments.api.send_email_for_new_assignment')
    @mock.patch('enterprise_access.apps.content_assignments.api.create_pending_enterprise_learner_for_assignment_task')
    @mock.patch(
        'enterprise_access.apps.content_assignments.api.LearnerContentAssignmentAction.objects.bulk_create',
        wraps=LearnerContentAssignmentAction.objects.bulk_create,
    )
    @mock.patch(
        'enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata',
        return_value=mock.MagicMock(),
    )
    @ddt.data(
        {'is_assigned_course_run': False},
        {'is_assigned_course_run': True},
    )
    @ddt.unpack
    def test_allocate_assignments_happy_path(
        self,
        mock_get_and_cache_content_metadata,
        mock_bulk_create,
        mock_pending_learner_task,
        mock_new_assignment_email_task,
        is_assigned_course_run,
    ):
        """
        Tests the allocation of new assignments against a given configuration.
        """
        course_key = 'edX+DemoX'
        content_title = 'edx: Demo 101'
        content_price_cents = 100

        # Course-level assignments
        content_key = course_key
        parent_content_key = None
        course_run_key_old = 'course-v1:edX+DemoX+1T2022'
        course_run_key = 'course-v1:edX+DemoX+2T2023'

        # Course run-level assignments
        if is_assigned_course_run:
            content_key = course_run_key
            parent_content_key = course_key

        # add a duplicate email to the input list to ensure only one
        # allocation occurs.
        # We throw a couple ALL UPPER CASE emails into the requested emails to allocate
        # to verify that we filter for pre-existing assignments in a case-insensitive manner.
        learners_to_assign = [
            f'{name}@foo.com' for name in (
                'ALICE',
                'bob',
                'CAROL',
                'david',
                'eugene',
                'eugene',
                'BOB',
                'eugene',
                'faythe',
                'erin',
                'mary',
                'grace',
                'xavier',
                'steve',
                'kian',
            )
        ]
        admin_lms_user_id = 3
        mock_get_and_cache_content_metadata.return_value = {
            'content_title': content_title,
            'content_key': course_key,
            'course_run_key': course_run_key,
        }

        default_factory_options = {
            'assignment_configuration': self.assignment_configuration,
            'content_key': content_key,
            'parent_content_key': parent_content_key,
            'is_assigned_course_run': is_assigned_course_run,
            'preferred_course_run_key': content_key if is_assigned_course_run else course_run_key,
            'content_title': content_title,
            'content_quantity': -content_price_cents,
        }

        # Allocated assignment should not be updated.
        allocated_assignment = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'alice@foo.com',
            'state': LearnerContentAssignmentStateChoices.ALLOCATED,
        })
        # Allocated assignment SHOULD be updated because it had an outdated run.
        allocated_assignment_old_run = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'erin@foo.com',
            'state': LearnerContentAssignmentStateChoices.ALLOCATED,
            # outdated run should trigger update.
            'preferred_course_run_key': course_run_key_old,
        })
        # Allocated assignment SHOULD be updated because it had an outdated parent_content_key.
        allocated_assignment_old_parent_content_key = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'mary@foo.com',
            'state': LearnerContentAssignmentStateChoices.ALLOCATED,
            # outdated parent_content_key should trigger update.
            'parent_content_key': None,
        })
        # Allocated assignment SHOULD be updated because it had an outdated is_assigned_course_run.
        allocated_assignment_old_run_based = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'xavier@foo.com',
            'state': LearnerContentAssignmentStateChoices.ALLOCATED,
            # outdated is_assigned_course_run should trigger update.
            'is_assigned_course_run': False,
        })
        # Allocated assignment SHOULD be updated because it had a NULL run.
        allocated_assignment_null_run = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'faythe@foo.com',
            'state': LearnerContentAssignmentStateChoices.ALLOCATED,
            # outdated run should trigger update.
            'preferred_course_run_key': None,
        })
        # Accepted assignment should not be updated.
        accepted_assignment = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'BOB@foo.com',
            'state': LearnerContentAssignmentStateChoices.ACCEPTED,
        })
        # Cancelled assignment should be updated/re-allocated.
        cancelled_assignment = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'carol@foo.com',
            'state': LearnerContentAssignmentStateChoices.CANCELLED,
        })
        # Cancelled assignment should be updated/re-allocated (including recieving a new run).
        cancelled_assignment_old_run = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'grace@foo.com',
            'state': LearnerContentAssignmentStateChoices.CANCELLED,
            # outdated run should trigger update.
            'preferred_course_run_key': course_run_key_old,
        })
        # Cancelled assignment should be updated/re-allocated (including recieving new parent_content_key).
        cancelled_assignment_old_parent_content_key = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'steve@foo.com',
            'state': LearnerContentAssignmentStateChoices.CANCELLED,
            # outdated parent_content_key should trigger update.
            'parent_content_key': None,
        })
        # Cancelled assignment should be updated/re-allocated (including recieving new is_assigned_course_run).
        cancelled_assignment_old_run_based = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'kian@foo.com',
            'state': LearnerContentAssignmentStateChoices.CANCELLED,
            # outdated is_assigned_course_run should trigger update.
            'is_assigned_course_run': False,
        })
        # Errored assignment should be updated/re-allocated.
        errored_assignment = LearnerContentAssignmentFactory.create(**{
            **default_factory_options,
            'learner_email': 'david@foo.com',
            'state': LearnerContentAssignmentStateChoices.ERRORED,
        })

        with self.captureOnCommitCallbacks(execute=True):
            allocation_results = allocate_assignments(
                self.assignment_configuration,
                learners_to_assign,
                content_key,
                content_price_cents,
                admin_lms_user_id,
            )

        # Refresh from db to get any updates reflected in the python objects.
        assignments_to_refresh = (
            allocated_assignment,
            allocated_assignment_old_run,
            allocated_assignment_null_run,
            accepted_assignment,
            cancelled_assignment,
            cancelled_assignment_old_run,
            cancelled_assignment_old_parent_content_key,
            cancelled_assignment_old_run_based,
            errored_assignment,
        )
        if is_assigned_course_run:
            assignments_to_refresh += (
                allocated_assignment_old_parent_content_key,
                allocated_assignment_old_run_based,
            )

        for record in assignments_to_refresh:
            record.refresh_from_db()

        # Create list of assignments expected to be updated, including:
        #   - The allocated assignments with outdated: preferred course run, parent_content_key, is_assigned_course_run.
        #   - Errored assignments
        #   - Cancelled assignments
        expected_updated_assignments = (
            allocated_assignment_old_run,
            allocated_assignment_null_run,
            cancelled_assignment,
            cancelled_assignment_old_run,
            cancelled_assignment_old_parent_content_key,
            cancelled_assignment_old_run_based,
            errored_assignment,
        )

        if is_assigned_course_run:
            expected_updated_assignments += (
                allocated_assignment_old_parent_content_key,
                allocated_assignment_old_run_based,
            )

        if is_assigned_course_run:
            expected_updated_assignments += (
                allocated_assignment_old_parent_content_key,
                allocated_assignment_old_run_based,
            )

        self.assertEqual(
            {record.uuid for record in allocation_results['updated']},
            {assignment.uuid for assignment in expected_updated_assignments},
        )
        for assignment in expected_updated_assignments:
            self.assertEqual(len(assignment.history.all()), 2)

        # The allocated assignment (with latest run) and accepted assignment should be the only things with no change.
        expected_no_change_assignments = (
            allocated_assignment,
            accepted_assignment,
        )
        if not is_assigned_course_run:
            expected_no_change_assignments += (
                allocated_assignment_old_parent_content_key,
                allocated_assignment_old_run_based,
            )
        self.assertEqual(
            {record.uuid for record in allocation_results['no_change']},
            {assignment.uuid for assignment in expected_no_change_assignments},
        )
        for record in expected_no_change_assignments:
            self.assertEqual(len(record.history.all()), 1)

        # The existing assignments should be 'allocated' now, except for the already accepted one
        self.assertEqual(cancelled_assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(cancelled_assignment_old_run.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(
            cancelled_assignment_old_parent_content_key.state, LearnerContentAssignmentStateChoices.ALLOCATED
        )
        self.assertEqual(cancelled_assignment_old_run_based.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(errored_assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(allocated_assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(allocated_assignment_old_run.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(allocated_assignment_null_run.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(
            allocated_assignment_old_parent_content_key.state, LearnerContentAssignmentStateChoices.ALLOCATED
        )
        self.assertEqual(allocated_assignment_old_run_based.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(accepted_assignment.state, LearnerContentAssignmentStateChoices.ACCEPTED)

        # Assignments that were reallocated from a terminal state get an audit row.
        expected_reallocated_assignments = (
            cancelled_assignment,
            cancelled_assignment_old_run,
            cancelled_assignment_old_parent_content_key,
            cancelled_assignment_old_run_based,
            errored_assignment,
        )
        for assignment in expected_reallocated_assignments:
            action = LearnerContentAssignmentAction.objects.get(assignment=assignment)
            self.assertEqual(action.action_type, AssignmentActions.REALLOCATED)
            self.assertIsNotNone(action.completed_at)
            self.assertIsNone(action.error_reason)
            self.assertEqual(action.actor_lms_user_id, admin_lms_user_id)
            self.assertEqual(action.actor_type, AssignmentActorTypes.ADMIN)
            self.assertEqual(action.source, AssignmentSources.API)
            self.assertEqual(action.learner_lms_user_id, assignment.lms_user_id)
            self.assertEqual(action.learner_email, assignment.learner_email)
            self.assertEqual(action.enterprise_customer_uuid, self.assignment_configuration.enterprise_customer_uuid)
            self.assertEqual(action.metadata['allocation_batch_id'], str(assignment.allocation_batch_id))
            self.assertIsNotNone(action.metadata['correlation_id'])
            self.assertEqual(
                action.metadata['policy_or_config_uuid'],
                str(self.assignment_configuration.uuid),
            )
            self.assertNotIn('policy_uuid', action.metadata)
            self.assertEqual(action.metadata['state_after'], assignment.state)

        # Field-only updates (e.g. stale run key) and no-change records must not get audit rows.
        expected_no_audit_assignments = (
            allocated_assignment_old_run,
            allocated_assignment_null_run,
            allocated_assignment,
            accepted_assignment,
        )
        if is_assigned_course_run:
            expected_no_audit_assignments += (
                allocated_assignment_old_parent_content_key,
                allocated_assignment_old_run_based,
            )
        for assignment in expected_no_audit_assignments:
            self.assertFalse(
                LearnerContentAssignmentAction.objects.filter(assignment=assignment).exists()
            )

        # We should have created only one new, allocated assignment for eugene@foo.com
        self.assertEqual(len(allocation_results['created']), 1)
        created_assignment = allocation_results['created'][0]
        self.assertEqual(created_assignment.assignment_configuration, self.assignment_configuration)
        self.assertEqual(created_assignment.learner_email, 'eugene@foo.com')
        self.assertEqual(created_assignment.lms_user_id, None)
        self.assertEqual(created_assignment.content_key, content_key)
        self.assertEqual(created_assignment.preferred_course_run_key, course_run_key)
        self.assertEqual(created_assignment.content_title, content_title)
        self.assertEqual(created_assignment.content_quantity, -1 * content_price_cents)
        self.assertEqual(created_assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(created_assignment.admin_lms_user_id, 3)

        created_action = LearnerContentAssignmentAction.objects.get(assignment=created_assignment)
        self.assertEqual(created_action.action_type, AssignmentActions.ALLOCATED)
        self.assertIsNotNone(created_action.completed_at)
        self.assertIsNone(created_action.error_reason)
        self.assertEqual(created_action.actor_lms_user_id, admin_lms_user_id)
        self.assertEqual(created_action.actor_type, AssignmentActorTypes.ADMIN)
        self.assertEqual(created_action.source, AssignmentSources.API)
        self.assertEqual(created_action.learner_lms_user_id, created_assignment.lms_user_id)
        self.assertEqual(created_action.learner_email, created_assignment.learner_email)
        self.assertEqual(
            created_action.enterprise_customer_uuid,
            self.assignment_configuration.enterprise_customer_uuid,
        )
        self.assertEqual(created_action.metadata['allocation_batch_id'], str(created_assignment.allocation_batch_id))
        self.assertIsNotNone(created_action.metadata['correlation_id'])
        self.assertEqual(
            created_action.metadata['policy_or_config_uuid'],
            str(self.assignment_configuration.uuid),
        )
        self.assertNotIn('policy_uuid', created_action.metadata)
        self.assertEqual(created_action.metadata['state_after'], created_assignment.state)

        mock_bulk_create.assert_called_once()
        created_action_rows = mock_bulk_create.call_args[0][0]
        self.assertEqual(
            len(created_action_rows),
            len(expected_reallocated_assignments) + len(allocation_results['created'])
        )

        prefetched_created_actions = list(created_assignment.actions.all())
        self.assertEqual(len(prefetched_created_actions), 1)
        self.assertEqual(prefetched_created_actions[0].action_type, AssignmentActions.ALLOCATED)

        reallocated_assignment_by_uuid = {
            assignment.uuid: assignment for assignment in allocation_results['updated']
        }
        sample_reallocated_assignment = reallocated_assignment_by_uuid[cancelled_assignment.uuid]
        prefetched_reallocated_actions = list(sample_reallocated_assignment.actions.all())
        self.assertEqual(len(prefetched_reallocated_actions), 1)
        self.assertEqual(prefetched_reallocated_actions[0].action_type, AssignmentActions.REALLOCATED)

        # Assert that an async task was enqueued for each of the updated and created assignments
        mock_pending_learner_task.delay.assert_has_calls([
            mock.call(assignment.uuid) for assignment in
            (
                cancelled_assignment,
                cancelled_assignment_old_run,
                errored_assignment,
                created_assignment
            )
        ], any_order=True)
        # Assert that an async task to send notification emails was enqueued
        # for each of the updated and created assignments
        mock_new_assignment_email_task.delay.assert_has_calls([
            mock.call(assignment.uuid) for assignment in
            (
                cancelled_assignment,
                cancelled_assignment_old_run,
                errored_assignment,
                created_assignment,
            )
        ], any_order=True)

    @mock.patch('enterprise_access.apps.content_assignments.api.send_email_for_new_assignment')
    @mock.patch(
        'enterprise_access.apps.content_assignments.api.create_pending_enterprise_learner_for_assignment_task'
    )
    @mock.patch(
        'enterprise_access.apps.content_assignments.api.LearnerContentAssignmentAction.objects.bulk_create',
        wraps=LearnerContentAssignmentAction.objects.bulk_create,
    )
    @mock.patch(
        'enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata',
        return_value=mock.MagicMock(),
    )
    def test_allocate_assignments_audit_policy_uuid_when_policy_exists(
        self,
        mock_get_and_cache_content_metadata,
        mock_bulk_create,
        _mock_pending_learner_task,
        _mock_new_assignment_email_task,
    ):
        """Allocation audit metadata uses policy_uuid when a policy relation exists."""
        content_key = 'edX+DemoX'
        content_price_cents = 100
        learner_email = 'alice@foo.com'
        admin_lms_user_id = 3
        assignment_configuration = AssignmentConfigurationFactory.create()
        policy = AssignedLearnerCreditAccessPolicyFactory.create(
            assignment_configuration=assignment_configuration,
            enterprise_customer_uuid=assignment_configuration.enterprise_customer_uuid,
        )
        mock_get_and_cache_content_metadata.return_value = {
            'content_title': 'edx: Demo 101',
            'content_key': content_key,
            'course_run_key': 'course-v1:edX+DemoX+2T2023',
        }

        with self.captureOnCommitCallbacks(execute=True):
            allocation_results = allocate_assignments(
                assignment_configuration,
                [learner_email],
                content_key,
                content_price_cents,
                admin_lms_user_id,
            )

        created_assignment = allocation_results['created'][0]
        action = LearnerContentAssignmentAction.objects.get(assignment=created_assignment)
        self.assertEqual(action.action_type, AssignmentActions.ALLOCATED)
        self.assertIsNotNone(action.completed_at)
        self.assertIsNone(action.error_reason)
        self.assertEqual(action.actor_type, AssignmentActorTypes.ADMIN)
        self.assertEqual(action.actor_lms_user_id, 3)
        self.assertEqual(action.metadata['policy_uuid'], str(policy.uuid))
        self.assertNotIn('policy_or_config_uuid', action.metadata)

        mock_bulk_create.assert_called_once()
        self.assertEqual(len(mock_bulk_create.call_args[0][0]), 1)

        with self.captureOnCommitCallbacks(execute=True):
            system_results = allocate_assignments(
                assignment_configuration,
                ['system-actor@example.com'],
                content_key,
                content_price_cents,
                admin_lms_user_id=None,
            )

        system_assignment = system_results['created'][0]
        system_action = LearnerContentAssignmentAction.objects.get(assignment=system_assignment)
        self.assertEqual(system_action.actor_type, AssignmentActorTypes.SYSTEM)
        self.assertIsNone(system_action.actor_lms_user_id)

    @mock.patch('enterprise_access.apps.content_assignments.api.send_email_for_new_assignment')
    @mock.patch(
        'enterprise_access.apps.content_assignments.api.create_pending_enterprise_learner_for_assignment_task'
    )
    @mock.patch(
        'enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata',
        return_value=mock.MagicMock(),
    )
    @ddt.data(
        {
            'user_exists': True,
            'existing_assignment_state': None,
        },
        {
            'user_exists': False,
            'existing_assignment_state': None,
        },
        {
            'user_exists': True,
            'existing_assignment_state': LearnerContentAssignmentStateChoices.ALLOCATED,
        },
        {
            'user_exists': False,
            'existing_assignment_state': LearnerContentAssignmentStateChoices.ALLOCATED,
        },
        {
            'user_exists': True,
            'existing_assignment_state': LearnerContentAssignmentStateChoices.ACCEPTED,
        },
        {
            'user_exists': False,
            'existing_assignment_state': LearnerContentAssignmentStateChoices.ACCEPTED,
        },
        {
            'user_exists': True,
            'existing_assignment_state': LearnerContentAssignmentStateChoices.CANCELLED,
        },
        {
            'user_exists': False,
            'existing_assignment_state': LearnerContentAssignmentStateChoices.CANCELLED,
        },
        {
            'user_exists': True,
            'existing_assignment_state': LearnerContentAssignmentStateChoices.ERRORED,
        },
        {
            'user_exists': False,
            'existing_assignment_state': LearnerContentAssignmentStateChoices.ERRORED,
        },
    )
    @ddt.unpack
    def test_allocate_assignments_set_lms_user_id(
        self,
        mock_get_and_cache_content_metadata,
        mock_pending_learner_task,
        _mock_send_email_for_new_assignment,
        user_exists,
        existing_assignment_state,
    ):
        """
        Tests that allocating assignments correctly sets the lms_user_id when a user pre-exists with a matching email.
        """
        content_key = 'demoX'
        course_run_key = 'demoX+1T2022'
        content_title = 'edx: Demo 101'
        content_price_cents = 100
        learner_email = 'alice@foo.com'
        lms_user_id = 999
        mock_get_and_cache_content_metadata.return_value = {
            'content_title': content_title,
            'content_key': content_key,
            'content_price': content_price_cents,
            'course_run_key': course_run_key,
        }

        if user_exists:
            UserFactory(username='alice', email=learner_email.upper(), lms_user_id=lms_user_id)

        assignment = None
        if existing_assignment_state:
            assignment = LearnerContentAssignmentFactory.create(
                assignment_configuration=self.assignment_configuration,
                learner_email=learner_email,
                lms_user_id=None,
                content_key=content_key,
                content_title=content_title,
                content_quantity=-content_price_cents,
                state=existing_assignment_state,
            )

        with self.captureOnCommitCallbacks(execute=True):
            allocate_assignments(
                self.assignment_configuration,
                [learner_email],
                content_key,
                content_price_cents,
            )

        # Get the latest assignment from the db.
        assignment = LearnerContentAssignment.objects.get(learner_email=learner_email)

        # We should have updated the lms_user_id of the assignment IFF a user pre-existed.
        if user_exists:
            assert assignment.lms_user_id == lms_user_id
        else:
            assert assignment.lms_user_id is None

        if not existing_assignment_state or (
            existing_assignment_state in (LearnerContentAssignmentStateChoices.REALLOCATE_STATES)
        ):
            mock_pending_learner_task.delay.assert_called_once_with(assignment.uuid)

    @mock.patch('enterprise_access.apps.content_assignments.tasks.send_cancel_email_for_pending_assignment')
    def test_cancel_assignments_happy_path(self, mock_notify):
        """
        Tests cancelling assignments with various states and identifies which are cancelable.
        """
        allocated_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='alice@foo.com',
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
        )
        accepted_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='bob@foo.com',
            state=LearnerContentAssignmentStateChoices.ACCEPTED,
        )
        cancelled_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='carol@foo.com',
            state=LearnerContentAssignmentStateChoices.CANCELLED,
        )
        errored_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='david@foo.com',
            state=LearnerContentAssignmentStateChoices.ERRORED,
        )

        # Cancel all the test assignments we just created.
        assignments_to_cancel = [
            allocated_assignment,
            accepted_assignment,
            cancelled_assignment,
            errored_assignment,
        ]
        cancellation_info = cancel_assignments(assignments_to_cancel)

        # Refresh from db to get any updates reflected in the python objects.
        for record in (allocated_assignment, accepted_assignment, cancelled_assignment, errored_assignment):
            record.refresh_from_db()

        # The two updated assignments PLUS the already cancelled assignment should be considered "cancelled" in the
        # return value.
        assert set(cancellation_info['cancelled']) == set([
            allocated_assignment,
            cancelled_assignment,
            errored_assignment,
        ])
        assert set(cancellation_info['non_cancelable']) == set([
            accepted_assignment,
        ])

        # The allocated and errored assignments should be the only things updated.
        for record in (allocated_assignment, errored_assignment):
            assert len(record.history.all()) == 2

        # The accepted and canceled assignments should be the only things with no change.
        for record in (accepted_assignment, cancelled_assignment):
            assert len(record.history.all()) == 1

        # All but the accepted assignment should be 'canceled' now.
        self.assertEqual(allocated_assignment.state, LearnerContentAssignmentStateChoices.CANCELLED)
        self.assertEqual(accepted_assignment.state, LearnerContentAssignmentStateChoices.ACCEPTED)
        self.assertEqual(cancelled_assignment.state, LearnerContentAssignmentStateChoices.CANCELLED)
        self.assertEqual(errored_assignment.state, LearnerContentAssignmentStateChoices.CANCELLED)
        mock_notify.delay.assert_has_calls([
            mock.call(assignment.uuid, actor_lms_user_id=None, actor_type=None, source=None)
            for assignment in (allocated_assignment, errored_assignment)
        ], any_order=True)

    @mock.patch('enterprise_access.apps.content_assignments.tasks.send_cancel_email_for_pending_assignment')
    def test_cancel_assignments_writes_audit_action_with_admin_actor_attribution(self, mock_notify):
        """
        Cancelling an assignment should synchronously write a CANCELLED audit action row
        attributing the cancellation to the requesting admin, independent of whether the
        (async, best-effort) learner notification email succeeds.
        """
        allocated_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='alice@foo.com',
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
        )
        admin_lms_user_id = 8675309

        cancel_assignments(
            [allocated_assignment],
            actor_lms_user_id=admin_lms_user_id,
            actor_type=AssignmentActorTypes.ADMIN,
            source=AssignmentSources.API,
        )

        cancel_action = allocated_assignment.actions.get(action_type=AssignmentActions.CANCELLED)
        assert cancel_action.actor_lms_user_id == admin_lms_user_id
        assert cancel_action.actor_type == AssignmentActorTypes.ADMIN
        assert cancel_action.source == AssignmentSources.API
        assert cancel_action.enterprise_customer_uuid == self.assignment_configuration.enterprise_customer_uuid
        assert cancel_action.error_reason is None
        assert cancel_action.learner_lms_user_id == allocated_assignment.lms_user_id
        assert cancel_action.learner_email == 'alice@foo.com'
        mock_notify.delay.assert_called_once_with(
            allocated_assignment.uuid,
            actor_lms_user_id=admin_lms_user_id,
            actor_type=AssignmentActorTypes.ADMIN,
            source=AssignmentSources.API,
        )

    @mock.patch('enterprise_access.apps.content_assignments.api.send_reminder_email_for_pending_assignment')
    def test_remind_assignments_propagates_actor_attribution_to_async_task(self, mock_reminder_task):
        """
        Reminding an assignment happens via an async Celery task, so the requesting admin's
        actor attribution must be passed through the task payload/kwargs to survive the hop.
        """
        allocated_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='alice@foo.com',
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
        )
        admin_lms_user_id = 42

        remind_assignments(
            [allocated_assignment],
            actor_lms_user_id=admin_lms_user_id,
            actor_type=AssignmentActorTypes.ADMIN,
            source=AssignmentSources.API,
        )

        mock_reminder_task.delay.assert_called_once_with(
            allocated_assignment.uuid,
            actor_lms_user_id=admin_lms_user_id,
            actor_type=AssignmentActorTypes.ADMIN,
            source=AssignmentSources.API,
        )

    @mock.patch('enterprise_access.apps.content_assignments.api.send_reminder_email_for_pending_assignment')
    def test_remind_assignments_skips_email_suppressed_assignments(self, mock_reminder_task):
        """
        An admin who chose not to email the learner when assigning (``suppress_email``) shouldn't have
        the reminder email sent either, including when the assignment is part of a bulk reminder.
        The skipped assignment is reported separately and left untouched.
        """
        remindable_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='alice@foo.com',
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
        )
        suppressed_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='bob@foo.com',
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
            suppress_email=True,
        )
        accepted_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='carol@foo.com',
            state=LearnerContentAssignmentStateChoices.ACCEPTED,
        )
        suppressed_history_count = suppressed_assignment.history.count()

        result = remind_assignments(
            [remindable_assignment, suppressed_assignment, accepted_assignment],
            actor_lms_user_id=42,
            actor_type=AssignmentActorTypes.ADMIN,
            source=AssignmentSources.API,
        )

        mock_reminder_task.delay.assert_called_once_with(
            remindable_assignment.uuid,
            actor_lms_user_id=42,
            actor_type=AssignmentActorTypes.ADMIN,
            source=AssignmentSources.API,
        )
        assert result['reminded'] == [remindable_assignment]
        assert result['email_suppressed'] == [suppressed_assignment]
        assert result['non_remindable'] == [accepted_assignment]
        assert suppressed_assignment.history.count() == suppressed_history_count

    @mock.patch('enterprise_access.apps.content_assignments.api.send_email_for_new_assignment')
    @mock.patch('enterprise_access.apps.content_assignments.api.create_pending_enterprise_learner_for_assignment_task')
    @mock.patch('enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata')
    @ddt.data(
        # A new assignment stores the admin's choice.
        {'existing_state': None, 'suppress_email': True, 'expected_suppress_email': True},
        {'existing_state': None, 'suppress_email': False, 'expected_suppress_email': False},
        # Re-allocating a cancelled assignment emails the learner again (or doesn't), so the new choice replaces
        # the old one in both directions.
        {
            'existing_state': LearnerContentAssignmentStateChoices.CANCELLED,
            'existing_suppress_email': True,
            'suppress_email': False,
            'expected_suppress_email': False,
        },
        {
            'existing_state': LearnerContentAssignmentStateChoices.CANCELLED,
            'existing_suppress_email': False,
            'suppress_email': True,
            'expected_suppress_email': True,
        },
        # An allocated assignment whose course run changed is updated and emailed again, so it takes the new choice.
        {
            'existing_state': LearnerContentAssignmentStateChoices.ALLOCATED,
            'existing_run_is_stale': True,
            'existing_suppress_email': False,
            'suppress_email': True,
            'expected_suppress_email': True,
        },
        # An allocated assignment that needs no change isn't emailed again, so it keeps the choice it was sent with.
        {
            'existing_state': LearnerContentAssignmentStateChoices.ALLOCATED,
            'existing_suppress_email': True,
            'suppress_email': False,
            'expected_suppress_email': True,
        },
    )
    @ddt.unpack
    def test_allocate_assignments_stores_suppress_email(
        self,
        mock_get_and_cache_content_metadata,
        mock_pending_learner_task,  # pylint: disable=unused-argument
        mock_send_email,  # pylint: disable=unused-argument
        existing_state,
        suppress_email,
        expected_suppress_email,
        existing_suppress_email=False,
        existing_run_is_stale=False,
    ):
        """
        ``allocate_assignments()`` stores ``suppress_email`` on every assignment it creates or updates, so that
        later reminders can honour it.
        """
        content_key = 'demoX'
        course_run_key = 'course-v1:demoX+2T2026'
        learner_email = 'alice@foo.com'
        mock_get_and_cache_content_metadata.return_value = {
            'content_title': 'edx: Demo 101',
            'content_key': content_key,
            'content_price': 100,
            'course_run_key': course_run_key,
        }
        if existing_state:
            LearnerContentAssignmentFactory.create(
                assignment_configuration=self.assignment_configuration,
                learner_email=learner_email,
                lms_user_id=None,
                content_key=content_key,
                parent_content_key=None,
                is_assigned_course_run=False,
                preferred_course_run_key='course-v1:demoX+1T2026' if existing_run_is_stale else course_run_key,
                content_quantity=-100,
                state=existing_state,
                suppress_email=existing_suppress_email,
            )

        with self.captureOnCommitCallbacks(execute=True):
            allocate_assignments(
                self.assignment_configuration,
                [learner_email],
                content_key,
                100,
                suppress_email=suppress_email,
            )

        assignment = LearnerContentAssignment.objects.get(learner_email=learner_email)
        assert assignment.suppress_email is expected_suppress_email


@ddt.ddt
@override_waffle_switch(ASSIGNMENT_COURSE_RUN_ENDED_EXPIRATION, True)
class TestAssignmentExpiration(TestCase):
    """
    Tests of the following API methods:
      - ``api.expire_assignment()``
      - ``api.get_automatic_expiration_date_and_reason()``
      - ``api.get_subsidy_expiration()``
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.assignment_configuration = AssignmentConfiguration.objects.create()
        cls.policy = AssignedLearnerCreditAccessPolicyFactory.create(
            assignment_configuration=cls.assignment_configuration,
            spend_limit=1000000,
        )

    def mock_content_metadata(
        self,
        content_key,
        course_run_key,
        enroll_by_date,
        end_date=None,
    ):
        """
        Helper to produce content metadata with a given enroll_by_date.
        """
        normalized_run_metadata = {
            'enroll_by_date': enroll_by_date,
        }
        if end_date is not None:
            normalized_run_metadata['end_date'] = end_date

        return {
            'key': content_key,
            'normalized_metadata': {
                'enroll_by_date': enroll_by_date,
            },
            'normalized_metadata_by_run': {
                course_run_key: normalized_run_metadata,
            },
        }

    def test_dont_expire_accepted_assignment(self):
        """
        Don't expire an accepted assignment, even if one of the key dates has passed.
        """
        assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            state=LearnerContentAssignmentStateChoices.ACCEPTED,
        )
        original_modified_time = assignment.modified

        # set a policy-subsidy expiration date in the past
        mock_subsidy_record = {'expiration_datetime': delta_t(days=-100, as_string=True)}
        with mock.patch.object(self.policy, 'subsidy_record', return_value=mock_subsidy_record):
            self._expire_committed(
                assignment,
                content_metadata=self.mock_content_metadata('edX+DemoX', 'course-v1:edX+DemoX+T2024', None),
                modify_assignment=True,
            )

        assignment.refresh_from_db()
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.ACCEPTED)
        self.assertEqual(assignment.modified, original_modified_time)

    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    @ddt.data(
        *LearnerContentAssignmentStateChoices.EXPIRABLE_STATES
    )
    def test_dont_expire_assignments_with_future_expiration_dates(self, assignment_state, mock_expired_email):
        """
        Tests that we don't expire assignments with all types of expiration dates in the future.
        """
        assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            state=assignment_state,
            learner_email='larry@stooges.com',
            lms_user_id=12345,
        )
        original_modified_time = assignment.modified
        assignment.add_successful_notified_action()

        # set a policy-subsidy expiration date in the future
        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        with mock.patch.object(self.policy, 'subsidy_record', return_value=mock_subsidy_record):
            self._expire_committed(
                assignment,
                content_metadata=self.mock_content_metadata(
                    'edX+DemoX',
                    'course-v1:edX+DemoX+T2024',
                    delta_t(days=100, as_string=True)
                ),
                modify_assignment=True,
            )

        assignment.refresh_from_db()
        self.assertEqual(assignment.state, assignment_state)
        self.assertFalse(mock_expired_email.delay.called)
        self.assertEqual(assignment.modified, original_modified_time)

    @ddt.data(
        *LearnerContentAssignmentStateChoices.EXPIRABLE_STATES
    )
    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_expire_one_assignment_automatically(
        self,
        assignment_state,
        mock_expired_email,
    ):
        """
        Test that we expire an assignment due to 90-day timeout.
        PII is NOT cleared immediately - it is handled by a separate daily task
        (clear_pii_for_expired_assignments) to ensure expiration emails are sent
        to the actual learner email address first.
        """
        # set the allocation time to be more than the threshold number of days ago
        enough_days_to_be_cancelled = NUM_DAYS_BEFORE_AUTO_EXPIRATION + 1
        assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            state=assignment_state,
            learner_email='larry@stooges.com',
            lms_user_id=12345,
            allocated_at=delta_t(days=-enough_days_to_be_cancelled),
        )

        # set a policy-subsidy expiration date in the future
        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        with mock.patch.object(self.policy, 'subsidy_record', return_value=mock_subsidy_record):
            self._expire_committed(
                assignment,
                content_metadata=self.mock_content_metadata('edX+DemoX', 'course-v1:edX+DemoX+T2024', None),
                modify_assignment=True,
            )

        assignment.refresh_from_db()
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.EXPIRED)
        self.assertEqual(12345, assignment.lms_user_id)
        # PII is NOT cleared immediately - verify original email is retained
        # so that expiration email can be sent to the actual learner
        self.assertEqual(assignment.learner_email, 'larry@stooges.com')

        mock_expired_email.delay.assert_called_once_with(assignment.uuid)

    @ddt.data(
        # assigned to a specific course run
        {
            'content_key': 'course-v1:edX+DemoX+T2024',
            'parent_content_key': 'edX+DemoX',
            'is_assigned_course_run': True,
        },
        # course-level assignment (not assigned to a specific run)
        {
            'content_key': 'edX+DemoX',
            'parent_content_key': None,
            'is_assigned_course_run': False,
        },
    )
    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_expire_assignment_when_all_known_course_runs_have_ended(
        self,
        assignment_kwargs,
        mock_expired_email,
    ):
        """
        Tests that assignments (of a course run, or of a course) expire when all known course runs have ended.
        """
        course_key = 'edX+DemoX'
        first_run_key = 'course-v1:edX+DemoX+T2023'
        second_run_key = 'course-v1:edX+DemoX+T2024'
        assignment = LearnerContentAssignmentFactory.create(
            **assignment_kwargs,
            assignment_configuration=self.assignment_configuration,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
            learner_email='larry@stooges.com',
            lms_user_id=12345,
        )
        assignment.add_successful_notified_action()

        content_metadata = {
            'key': course_key,
            'normalized_metadata': {
                'enroll_by_date': None,
            },
            'normalized_metadata_by_run': {
                first_run_key: {'end_date': delta_t(days=-10, as_string=True)},
                second_run_key: {'end_date': delta_t(days=-1, as_string=True)},
            },
        }

        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        # Patched on the class (not the `self.policy` instance) because `assignment.refresh_from_db()`
        # below clears the assignment's cached `assignment_configuration`/`policy` relations, so a
        # later `.policy` lookup returns a freshly-queried instance that an instance-level patch
        # wouldn't cover.
        with mock.patch.object(type(self.policy), 'subsidy_record', return_value=mock_subsidy_record):
            self._expire_committed(
                assignment,
                content_metadata=content_metadata,
                modify_assignment=True,
            )

            assignment.refresh_from_db()

            self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.EXPIRED)
            self.assertEqual(
                assignment.actions.get(
                    action_type=AssignmentActions.EXPIRED,
                    source=AssignmentSources.SCHEDULED_JOB,
                ).metadata['expiration_reason'],
                AssignmentAutomaticExpiredReason.COURSE_RUN_ENDED,
            )
            mock_expired_email.delay.assert_called_once_with(assignment.uuid)

    def test_course_run_ended_reason_loses_to_earlier_enrollment_date_passed(self):
        """
        When a course's runs have all ended, but its enrollment deadline passed even earlier,
        ``ENROLLMENT_DATE_PASSED`` should win, since it's the earliest of the two dates.
        """
        course_key = 'edX+DemoX'
        run_key = 'course-v1:edX+DemoX+T2024'
        assignment = LearnerContentAssignmentFactory.create(
            content_key=run_key,
            parent_content_key=course_key,
            is_assigned_course_run=True,
            assignment_configuration=self.assignment_configuration,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
        )

        content_metadata = self.mock_content_metadata(
            course_key,
            run_key,
            enroll_by_date=delta_t(days=-10, as_string=True),
            end_date=delta_t(days=-1, as_string=True),
        )

        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        with mock.patch.object(self.policy, 'subsidy_record', return_value=mock_subsidy_record):
            expiration = get_automatic_expiration_date_and_reason(assignment, content_metadata)

        self.assertEqual(expiration['reason'], AssignmentAutomaticExpiredReason.ENROLLMENT_DATE_PASSED)

    def test_course_run_ended_reason_loses_to_earlier_ninety_days_passed(self):
        """
        When a course's runs have all ended, but the 90-day allocation timeout passed even
        earlier, ``NINETY_DAYS_PASSED`` should win, since it's the earliest of the two dates.
        """
        course_key = 'edX+DemoX'
        run_key = 'course-v1:edX+DemoX+T2024'
        # Allocated far enough in the past that the 90-day timeout (~10 days ago) lands well
        # before the course run's end date (1 day ago), so the timeout should win.
        enough_days_to_be_cancelled = NUM_DAYS_BEFORE_AUTO_EXPIRATION + 10
        assignment = LearnerContentAssignmentFactory.create(
            content_key=run_key,
            parent_content_key=course_key,
            is_assigned_course_run=True,
            assignment_configuration=self.assignment_configuration,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
            allocated_at=delta_t(days=-enough_days_to_be_cancelled),
        )

        content_metadata = self.mock_content_metadata(
            course_key,
            run_key,
            enroll_by_date=None,
            end_date=delta_t(days=-1, as_string=True),
        )

        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        with mock.patch.object(self.policy, 'subsidy_record', return_value=mock_subsidy_record):
            expiration = get_automatic_expiration_date_and_reason(assignment, content_metadata)

        self.assertEqual(expiration['reason'], AssignmentAutomaticExpiredReason.NINETY_DAYS_PASSED)

    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_does_not_expire_assignment_when_a_run_is_still_active(self, mock_expired_email):
        """
        Tests that assignments stay active if at least one course run is still active.
        """
        course_key = 'edX+DemoX'
        first_run_key = 'course-v1:edX+DemoX+T2023'
        second_run_key = 'course-v1:edX+DemoX+T2024'
        assignment = LearnerContentAssignmentFactory.create(
            content_key=second_run_key,
            parent_content_key=course_key,
            is_assigned_course_run=True,
            assignment_configuration=self.assignment_configuration,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
            learner_email='larry@stooges.com',
            lms_user_id=12345,
        )
        assignment.add_successful_notified_action()

        content_metadata = {
            'key': course_key,
            'normalized_metadata': {'enroll_by_date': None},
            'normalized_metadata_by_run': {
                first_run_key: {'end_date': delta_t(days=-10, as_string=True)},
                second_run_key: {'end_date': delta_t(days=10, as_string=True)},
            },
        }

        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        # Patched on the class (not the `self.policy` instance) because `assignment.refresh_from_db()`
        # below clears the assignment's cached `assignment_configuration`/`policy` relations, so a
        # later `.policy` lookup returns a freshly-queried instance that an instance-level patch
        # wouldn't cover.
        with mock.patch.object(type(self.policy), 'subsidy_record', return_value=mock_subsidy_record):
            self._expire_committed(
                assignment,
                content_metadata=content_metadata,
                modify_assignment=True,
            )

            assignment.refresh_from_db()

            self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)
            # The latest run ends in the future, so that (future) date is reported but not yet acted on.
            expiration = get_automatic_expiration_date_and_reason(assignment, content_metadata)
            self.assertEqual(expiration['reason'], AssignmentAutomaticExpiredReason.COURSE_RUN_ENDED)
            self.assertGreater(expiration['date'], timezone.now())
            mock_expired_email.delay.assert_not_called()

    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    @mock.patch(
        'enterprise_access.apps.content_assignments.content_metadata_api.get_and_cache_content_metadata'
    )
    @mock.patch('enterprise_access.apps.content_metadata.api.EnterpriseCatalogApiClient')
    def test_expire_assignment_when_course_runs_ended_without_active_catalog_metadata(
        self,
        mock_catalog_client,
        mock_get_and_cache_content_metadata,
        mock_expired_email,
    ):
        """
        Tests that course-run ended checks can work even if the active catalog no longer contains metadata.
        """
        course_key = 'edX+DemoX'
        run_key = 'course-v1:edX+DemoX+T2024'
        assignment = LearnerContentAssignmentFactory.create(
            content_key=run_key,
            parent_content_key=course_key,
            is_assigned_course_run=True,
            assignment_configuration=self.assignment_configuration,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
            learner_email='larry@stooges.com',
            lms_user_id=12345,
        )
        assignment.add_successful_notified_action()

        # Simulate the active catalog no longer containing metadata for this content.
        mock_catalog_client.return_value.catalog_content_metadata.return_value = {'count': 0, 'results': []}

        mock_get_and_cache_content_metadata.return_value = {
            'key': course_key,
            'normalized_metadata': {'enroll_by_date': None},
            'normalized_metadata_by_run': {
                run_key: {'end_date': delta_t(days=-1, as_string=True)},
            },
        }

        subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        # Patched on the class (not the `self.policy` instance) because `assignment.refresh_from_db()`
        # below clears the assignment's cached `assignment_configuration`/`policy` relations, so a
        # later `.policy` lookup returns a freshly-queried instance that an instance-level patch
        # wouldn't cover.
        with mock.patch.object(type(self.policy), 'subsidy_record', return_value=subsidy_record):
            self._expire_committed(assignment, content_metadata={}, modify_assignment=True)

        assignment.refresh_from_db()
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.EXPIRED)
        self.assertEqual(
            assignment.actions.get(
                action_type=AssignmentActions.EXPIRED,
                source=AssignmentSources.SCHEDULED_JOB,
            ).metadata['expiration_reason'],
            AssignmentAutomaticExpiredReason.COURSE_RUN_ENDED,
        )
        mock_expired_email.delay.assert_called_once_with(assignment.uuid)

    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    @mock.patch(
        'enterprise_access.apps.content_assignments.content_metadata_api.get_and_cache_content_metadata'
    )
    @mock.patch('enterprise_access.apps.content_metadata.api.EnterpriseCatalogApiClient')
    def test_catalog_agnostic_fallback_does_not_supply_enrollment_deadline(
        self,
        mock_catalog_client,
        mock_get_and_cache_content_metadata,
        mock_expired_email,
    ):
        """
        Content that left the policy catalog is expired as COURSE_RUN_ENDED, even when the fallback metadata
        also carries a (realistic) past ``enroll_by_date``. The fallback must not supply the enrollment
        deadline, otherwise the assignment would expire as ENROLLMENT_DATE_PASSED and never have PII cleared.
        """
        course_key = 'edX+DemoX'
        run_key = 'course-v1:edX+DemoX+T2024'
        assignment = LearnerContentAssignmentFactory.create(
            content_key=run_key,
            parent_content_key=course_key,
            is_assigned_course_run=True,
            assignment_configuration=self.assignment_configuration,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
            learner_email='larry@stooges.com',
            lms_user_id=12345,
        )
        assignment.add_successful_notified_action()

        mock_catalog_client.return_value.catalog_content_metadata.return_value = {'count': 0, 'results': []}
        mock_get_and_cache_content_metadata.return_value = {
            'key': course_key,
            'normalized_metadata': {'enroll_by_date': delta_t(days=-5, as_string=True)},
            'normalized_metadata_by_run': {
                run_key: {
                    'enroll_by_date': delta_t(days=-5, as_string=True),
                    'end_date': delta_t(days=-1, as_string=True),
                },
            },
        }

        subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        with mock.patch.object(type(self.policy), 'subsidy_record', return_value=subsidy_record):
            self._expire_committed(assignment, content_metadata={}, modify_assignment=True)

        assignment.refresh_from_db()
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.EXPIRED)
        self.assertEqual(
            assignment.actions.get(
                action_type=AssignmentActions.EXPIRED,
                source=AssignmentSources.SCHEDULED_JOB,
            ).metadata['expiration_reason'],
            AssignmentAutomaticExpiredReason.COURSE_RUN_ENDED,
        )
        mock_expired_email.delay.assert_called_once_with(assignment.uuid)

    @ddt.data(
        *expirable_assignments_with_content_type()
    )
    @ddt.unpack
    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_expire_assignments_with_passed_enroll_by_date(
        self,
        expirable_assignment_state,
        is_assigned_course_run,
        mock_expired_email,
    ):
        """
        Tests that we expire assignments with a passed enroll_by_date
        """
        course_key = 'edX+DemoX'
        course_run_key = 'course-v1:edX+DemoX+T2024'
        content_key = course_key
        parent_content_key = None
        if is_assigned_course_run:
            content_key = course_run_key
            parent_content_key = course_key

        assignment = LearnerContentAssignmentFactory.create(
            content_key=content_key,
            parent_content_key=parent_content_key,
            is_assigned_course_run=is_assigned_course_run,
            assignment_configuration=self.assignment_configuration,
            state=expirable_assignment_state,
            learner_email='larry@stooges.com',
            lms_user_id=12345,
        )
        assignment.add_successful_notified_action()

        # create expired content metadata
        mock_content_metadata = self.mock_content_metadata(
            content_key=content_key,
            course_run_key=course_run_key,
            enroll_by_date=delta_t(days=-1, as_string=True),
        )

        # set a policy-subsidy expiration date in the future
        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        with mock.patch.object(self.policy, 'subsidy_record', return_value=mock_subsidy_record):
            self._expire_committed(
                assignment,
                content_metadata=mock_content_metadata,
                modify_assignment=True,
            )

        assignment.refresh_from_db()

        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.EXPIRED)
        # we don't clear PII in this case
        self.assertEqual(assignment.learner_email, 'larry@stooges.com')
        self.assertEqual(assignment.lms_user_id, 12345)
        mock_expired_email.delay.assert_called_once_with(assignment.uuid)

    @ddt.data(
        *expirable_assignments_with_content_type()
    )
    @ddt.unpack
    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_expire_assignments_with_expired_subsidy(
        self,
        expirable_assignment_state,
        is_assigned_course_run,
        mock_expired_email,
    ):
        """
        Tests that we expire assignments with an underlying subsidy that has expired.
        """
        course_key = 'edX+DemoX'
        course_run_key = 'course-v1:edX+DemoX+T2024'
        content_key = course_key
        parent_content_key = None
        if is_assigned_course_run:
            content_key = course_run_key
            parent_content_key = course_key

        assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            content_key=content_key,
            parent_content_key=parent_content_key,
            is_assigned_course_run=is_assigned_course_run,
            state=expirable_assignment_state,
            learner_email='larry@stooges.com',
            lms_user_id=12345,
        )
        assignment.add_successful_notified_action()

        # create non-expired content metadata
        mock_content_metadata = self.mock_content_metadata(
            content_key=content_key,
            course_run_key=course_run_key,
            enroll_by_date=delta_t(days=100, as_string=True),
        )

        # set a policy-subsidy expiration date in the past
        mock_subsidy_record = {'expiration_datetime': delta_t(days=-1, as_string=True)}
        with mock.patch.object(self.policy, 'subsidy_record', return_value=mock_subsidy_record):
            self._expire_committed(
                assignment,
                content_metadata=mock_content_metadata,
                modify_assignment=True,
            )

        assignment.refresh_from_db()

        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.EXPIRED)
        # we don't clear PII in this case
        self.assertEqual(assignment.learner_email, 'larry@stooges.com')
        self.assertEqual(assignment.lms_user_id, 12345)
        mock_expired_email.delay.assert_called_once_with(assignment.uuid)

    @ddt.data(
        *LearnerContentAssignmentStateChoices.EXPIRABLE_STATES
    )
    @mock.patch('enterprise_access.apps.content_assignments.api.send_bnr_automatically_expired_email')
    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_expire_credit_request_when_assigment_expires(
        self,
        expirable_assignment_state,
        mock_assignment_expired_email,
        mock_bnr_expired_email,
    ):
        """
        Tests that we expire any open credit requests when we expire an assignment.
        """
        course_key = 'edX+DemoX'
        course_run_key = 'course-v1:edX+DemoX+T2024'
        content_key = course_key

        assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            content_key=content_key,
            parent_content_key=content_key,
            is_assigned_course_run=True,
            state=expirable_assignment_state,
            learner_email='larry@stooges.com',
            lms_user_id=12345,
        )

        credit_request = LearnerCreditRequestFactory.create(
            assignment=assignment
        )

        assignment.add_successful_notified_action()

        # create non-expired content metadata
        mock_content_metadata = self.mock_content_metadata(
            content_key=content_key,
            course_run_key=course_run_key,
            enroll_by_date=delta_t(days=100, as_string=True),
        )

        # set a policy-subsidy expiration date in the past
        mock_subsidy_record = {'expiration_datetime': delta_t(days=-1, as_string=True)}
        with mock.patch.object(self.policy, 'subsidy_record', return_value=mock_subsidy_record):
            self._expire_committed(
                assignment,
                content_metadata=mock_content_metadata,
                modify_assignment=True,
            )

        credit_request.refresh_from_db()
        assignment.refresh_from_db()

        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.EXPIRED)
        self.assertEqual(credit_request.state, SubsidyRequestStates.EXPIRED)
        # When a credit request exists, the BnR email should be sent instead of the assignment email
        mock_bnr_expired_email.delay.assert_called_once_with(credit_request.uuid)
        mock_assignment_expired_email.delay.assert_not_called()

    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_expire_assignment_creates_audit_action(self, mock_expired_email):  # pylint: disable=unused-argument
        """expire_assignment creates an EXPIRED audit action row with actor_type=SYSTEM, source=SCHEDULED_JOB."""
        enough_days_to_be_expired = NUM_DAYS_BEFORE_AUTO_EXPIRATION + 1
        assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
            learner_email='test@example.com',
            lms_user_id=12345,
            allocated_at=delta_t(days=-enough_days_to_be_expired),
        )

        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        with mock.patch.object(self.policy, 'subsidy_record', return_value=mock_subsidy_record):
            self._expire_committed(
                assignment,
                content_metadata=self.mock_content_metadata('edX+DemoX', 'course-v1:edX+DemoX+T2024', None),
                modify_assignment=True,
            )

        assignment.refresh_from_db()

        audit_actions = assignment.actions.filter(action_type=AssignmentActions.EXPIRED)
        assert audit_actions.exists(), "No EXPIRED audit action created"

        action = audit_actions.first()
        assert action.actor_type == AssignmentActorTypes.SYSTEM
        assert action.source == AssignmentSources.SCHEDULED_JOB
        assert action.completed_at is not None
        assert action.error_reason is None

        assert assignment.get_last_successful_expiration_action() is None

    def _expirable_assignment(self, **kwargs):
        """An ALLOCATED assignment old enough to expire as NINETY_DAYS_PASSED."""
        return LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
            learner_email='rollback@example.com',
            lms_user_id=12345,
            allocated_at=delta_t(days=-(NUM_DAYS_BEFORE_AUTO_EXPIRATION + 1)),
            **kwargs,
        )

    def _expire_committed(self, *args, **kwargs):
        """Run ``expire_assignment()`` and execute the on-commit callbacks (the expiration email) it registers."""
        with self.captureOnCommitCallbacks(execute=True):
            return expire_assignment(*args, **kwargs)

    def _expire(self, assignment):
        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        with mock.patch.object(type(self.policy), 'subsidy_record', return_value=mock_subsidy_record):
            return self._expire_committed(
                assignment,
                content_metadata=self.mock_content_metadata('edX+DemoX', 'course-v1:edX+DemoX+T2024', None),
                modify_assignment=True,
            )

    def _assert_nothing_persisted(self, assignment, credit_request=None):
        """Assert a rolled-back expiration left the assignment (and credit request) untouched in the database."""
        assignment.refresh_from_db()
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertIsNone(assignment.expired_at)
        self.assertFalse(assignment.actions.filter(action_type=AssignmentActions.EXPIRED).exists())
        if credit_request:
            credit_request.refresh_from_db()
            self.assertNotEqual(credit_request.state, SubsidyRequestStates.EXPIRED)

    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_email_is_queued_only_after_commit(self, mock_expired_email):
        """The email is not queued while the expiration transaction is open, only when it commits."""
        assignment = self._expirable_assignment()

        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            with mock.patch.object(type(self.policy), 'subsidy_record', return_value=mock_subsidy_record):
                expire_assignment(
                    assignment,
                    content_metadata=self.mock_content_metadata('edX+DemoX', 'course-v1:edX+DemoX+T2024', None),
                    modify_assignment=True,
                )
            mock_expired_email.delay.assert_not_called()

        assert len(callbacks) == 1
        callbacks[0]()
        mock_expired_email.delay.assert_called_once_with(assignment.uuid)

    @ddt.data(False, True)
    @mock.patch('enterprise_access.apps.content_assignments.api.send_bnr_automatically_expired_email')
    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_no_email_is_queued_when_expiration_rolls_back(
        self, with_credit_request, mock_expired_email, mock_bnr_expired_email,
    ):
        """A failed write rolls everything back and leaves no email callback behind."""
        assignment = self._expirable_assignment()
        credit_request = LearnerCreditRequestFactory.create(assignment=assignment) if with_credit_request else None

        with mock.patch.object(
            LearnerContentAssignmentAction.objects.__class__, 'create', side_effect=DatabaseError('insert failed'),
        ):
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                with self.assertRaises(DatabaseError):
                    self._expire(assignment)

        assert not callbacks
        self._assert_nothing_persisted(assignment, credit_request)
        mock_expired_email.delay.assert_not_called()
        mock_bnr_expired_email.delay.assert_not_called()

    @ddt.data(
        (False, 'BUDGET_RETIRED', False),
        (True, 'BUDGET_RETIRED', False),
        (False, AssignmentAutomaticExpiredReason.NINETY_DAYS_PASSED, True),
        (True, AssignmentAutomaticExpiredReason.NINETY_DAYS_PASSED, True),
    )
    @ddt.unpack
    @mock.patch('enterprise_access.apps.content_assignments.api.send_bnr_automatically_expired_email')
    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_no_expiry_email_for_budget_retired(
        self, with_credit_request, reason, expect_email, mock_expired_email, mock_bnr_expired_email,
    ):
        """A retired budget expires its assignments silently; other reasons still email the learner."""
        assignment = self._expirable_assignment()
        credit_request = LearnerCreditRequestFactory.create(assignment=assignment) if with_credit_request else None

        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            assert _expire_assignment_and_notify(assignment, credit_request, reason)

        assignment.refresh_from_db()
        assert assignment.state == LearnerContentAssignmentStateChoices.EXPIRED
        email, other_email = mock_expired_email.delay, mock_bnr_expired_email.delay
        if with_credit_request:
            email, other_email = other_email, email
        assert email.called is expect_email
        other_email.assert_not_called()

    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_audit_action_write_failure_rolls_back_assignment_save(self, mock_expired_email):
        """
        Reproduces a real partial write: ``assignment.save()`` has already hit the database when the audit
        action insert fails. Neither the state change nor the email may survive.
        """
        assignment = self._expirable_assignment()

        with mock.patch.object(
            LearnerContentAssignmentAction.objects.__class__, 'create', side_effect=DatabaseError('insert failed'),
        ):
            with self.assertRaises(DatabaseError):
                self._expire(assignment)

        self._assert_nothing_persisted(assignment)
        mock_expired_email.delay.assert_not_called()

    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_expiration_is_retried_cleanly_after_a_failed_attempt(self, mock_expired_email):
        """After a rolled-back attempt, the next run's retry expires once: one audit action and one email."""
        assignment = self._expirable_assignment()
        with mock.patch.object(
            LearnerContentAssignmentAction.objects.__class__, 'create', side_effect=DatabaseError('insert failed'),
        ):
            with self.assertRaises(DatabaseError):
                self._expire(assignment)

        # The next nightly run loads the assignment afresh, as here; the failed attempt's in-memory copy is discarded.
        assignment = LearnerContentAssignment.objects.get(pk=assignment.pk)
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertIsNone(assignment.expired_at)
        self._expire(assignment)

        assignment.refresh_from_db()
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.EXPIRED)
        self.assertEqual(
            assignment.actions.filter(
                action_type=AssignmentActions.EXPIRED, source=AssignmentSources.SCHEDULED_JOB,
            ).count(),
            1,
        )
        mock_expired_email.delay.assert_called_once_with(assignment.uuid)

    @mock.patch('enterprise_access.apps.content_assignments.api.assignment_course_run_ended_expiration_enabled')
    @mock.patch('enterprise_access.apps.content_assignments.api.get_catalog_agnostic_content_metadata_for_assignment')
    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_no_catalog_agnostic_lookup_while_switch_is_off(
        self, mock_expired_email, mock_agnostic_lookup, mock_switch,  # pylint: disable=unused-argument
    ):
        """With the switch off a catalog outage must not matter: no lookup, and expiry proceeds as before."""
        mock_switch.return_value = False
        mock_agnostic_lookup.side_effect = HTTPError(response=mock.Mock(status_code=503))
        assignment = self._expirable_assignment()
        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}

        no_policy_metadata = mock.patch(
            'enterprise_access.apps.content_assignments.content_metadata_api.get_content_metadata_for_assignments',
            return_value={},
        )
        with mock.patch.object(type(self.policy), 'subsidy_record', return_value=mock_subsidy_record):
            with no_policy_metadata:
                reason = self._expire_committed(assignment, content_metadata={}, modify_assignment=True)

        mock_agnostic_lookup.assert_not_called()
        assert reason == AssignmentAutomaticExpiredReason.NINETY_DAYS_PASSED

    @mock.patch('enterprise_access.apps.content_assignments.api.get_catalog_agnostic_content_metadata_for_assignment')
    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_catalog_agnostic_lookup_failure_leaves_assignment_retryable(
        self, mock_expired_email, mock_agnostic_lookup,
    ):
        """With the switch on, a catalog failure skips the assignment rather than expiring it without run dates."""
        mock_agnostic_lookup.side_effect = HTTPError(response=mock.Mock(status_code=503))
        assignment = self._expirable_assignment()

        with self.assertRaises(HTTPError):
            self._expire_committed(assignment, content_metadata={}, modify_assignment=True)

        self._assert_nothing_persisted(assignment)
        mock_expired_email.delay.assert_not_called()

    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_assignment_accepted_after_it_was_loaded_is_not_expired(self, mock_expired_email):
        """The learner accepts between the command loading the assignment and the expiration write."""
        assignment = self._expirable_assignment()
        LearnerContentAssignment.objects.filter(pk=assignment.pk).update(
            state=LearnerContentAssignmentStateChoices.ACCEPTED,
        )

        reason = self._expire(assignment)

        assert reason is None
        assignment.refresh_from_db()
        assert assignment.state == LearnerContentAssignmentStateChoices.ACCEPTED
        assert assignment.expired_at is None
        assert not assignment.actions.filter(action_type=AssignmentActions.EXPIRED).exists()
        mock_expired_email.delay.assert_not_called()

    @mock.patch('enterprise_access.apps.content_assignments.api.get_automatic_expiration_date_and_reason')
    def test_resolved_empty_metadata_is_not_refetched(self, mock_get_expiration):
        """An empty dict means the caller's lookup found nothing; it is passed through, not looked up again."""
        mock_get_expiration.return_value = {'date': None, 'reason': None}
        assignment = self._expirable_assignment()

        with mock.patch(
            'enterprise_access.apps.content_assignments.api.assignment_course_run_ended_expiration_enabled',
            return_value=False,
        ):
            expire_assignment(assignment, content_metadata={}, modify_assignment=False)

        assert mock_get_expiration.call_args.args[1] == {}

    @mock.patch('enterprise_access.apps.content_assignments.api.get_catalog_agnostic_content_metadata_for_assignment')
    @mock.patch('enterprise_access.apps.content_assignments.api.send_assignment_automatically_expired_email')
    def test_catalog_agnostic_lookup_only_when_policy_catalog_has_no_metadata(
        self, mock_expired_email, mock_agnostic_lookup,  # pylint: disable=unused-argument
    ):
        mock_agnostic_lookup.return_value = {}
        assignment = self._expirable_assignment()
        self._expire(assignment)  # policy catalog metadata supplied: no extra lookup
        mock_agnostic_lookup.assert_not_called()

        other = self._expirable_assignment()
        mock_subsidy_record = {'expiration_datetime': delta_t(days=100, as_string=True)}
        with mock.patch.object(
            type(self.policy), 'subsidy_record', return_value=mock_subsidy_record,
        ), mock.patch(
            'enterprise_access.apps.content_assignments.content_metadata_api.get_content_metadata_for_assignments',
            return_value={},
        ):
            self._expire_committed(other, content_metadata={}, modify_assignment=True)
        mock_agnostic_lookup.assert_called_once_with(other)


class AllocateAssignmentForRequestsTests(TestCase):
    """
    Unit tests for allocate_assignment_for_requests.

    These tests verify that assignments are correctly created or reallocated
    for valid LearnerCreditRequest objects, using mocked catalog metadata.
    """

    def setUp(self):
        self.enterprise_customer_uuid = uuid4()
        self.learner_credit_config = LearnerCreditRequestConfigurationFactory(active=True)
        self.assignment_config = AssignmentConfigurationFactory(
            enterprise_customer_uuid=self.enterprise_customer_uuid
        )
        self.policy = AssignedLearnerCreditAccessPolicyFactory(
            learner_credit_request_config=self.learner_credit_config,
            assignment_configuration=self.assignment_config,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
            retired=False,
            per_learner_spend_limit=None,
            spend_limit=100000,
            active=True,
        )
        self.user = UserFactory(email='testuser@example.com', lms_user_id=123)
        self.course_id = 'edX+DemoX'
        self.course_price = 1000

    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_allocate_assignment_for_requests_happy_path(self, mock_catalog_content_metadata):
        mock_catalog_content_metadata.return_value = {
            'results': [{
                'key': self.course_id,
                'title': 'Demo Course',
                'course_run_key': 'course-v1:edX+DemoX+Demo_Course',
                'parent_content_key': None,
                'content_price': self.course_price,
                'uuid': 'mock-uuid',
                'content_type': 'courserun',
            }]
        }
        request = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=self.user,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        with self.captureOnCommitCallbacks(execute=True):
            result, _ = allocate_assignment_for_requests(self.assignment_config, [request])
        assignment = result[request.uuid]
        self.assertIsNotNone(assignment)
        self.assertEqual(assignment.learner_email, self.user.email)
        self.assertEqual(assignment.lms_user_id, self.user.lms_user_id)
        self.assertEqual(assignment.content_key, self.course_id)
        self.assertEqual(assignment.content_quantity, -self.course_price)
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(assignment.content_title, 'Demo Course')
        self.assertEqual(assignment.assignment_configuration, self.assignment_config)
        self.assertIsNotNone(assignment.allocation_batch_id)

    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_reallocate_existing_assignment(self, mock_catalog_content_metadata):
        mock_catalog_content_metadata.return_value = {
            'results': [{
                'key': self.course_id,
                'title': 'Demo Course',
                'course_run_key': 'course-v1:edX+DemoX+Demo_Course',
                'parent_content_key': None,
                'content_price': self.course_price,
                'uuid': 'mock-uuid',
                'content_type': 'courserun',
            }]
        }
        existing_assignment = LearnerContentAssignmentFactory(
            assignment_configuration=self.assignment_config,
            learner_email=self.user.email,
            lms_user_id=self.user.lms_user_id,
            content_key=self.course_id,
            content_quantity=-500,
            state=LearnerContentAssignmentStateChoices.CANCELLED,
        )
        request = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=self.user,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        with self.captureOnCommitCallbacks(execute=True):
            result, _ = allocate_assignment_for_requests(self.assignment_config, [request])
        assignment = result[request.uuid]
        self.assertEqual(assignment.uuid, existing_assignment.uuid)
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(assignment.content_quantity, -self.course_price)
        self.assertEqual(assignment.content_key, self.course_id)

    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_allocate_multiple_requests_mixed(self, mock_catalog_content_metadata):
        mock_catalog_content_metadata.return_value = {
            'results': [{
                'key': self.course_id,
                'title': 'Demo Course',
                'course_run_key': 'course-v1:edX+DemoX+Demo_Course',
                'parent_content_key': None,
                'content_price': self.course_price,
                'uuid': 'mock-uuid',
                'content_type': 'courserun',
            }]
        }
        user2 = UserFactory(email='user2@example.com', lms_user_id=456)
        existing_assignment = LearnerContentAssignmentFactory(
            assignment_configuration=self.assignment_config,
            learner_email=self.user.email,
            lms_user_id=self.user.lms_user_id,
            content_key=self.course_id,
            content_quantity=-500,
            state=LearnerContentAssignmentStateChoices.CANCELLED,
        )
        request1 = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=self.user,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        request2 = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=user2,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        with self.captureOnCommitCallbacks(execute=True):
            result, _ = allocate_assignment_for_requests(self.assignment_config, [request1, request2])
        assignment1 = result[request1.uuid]
        assignment2 = result[request2.uuid]
        self.assertEqual(assignment1.uuid, existing_assignment.uuid)
        self.assertEqual(assignment2.learner_email, user2.email)
        self.assertEqual(assignment2.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertEqual(assignment2.content_quantity, -self.course_price)

    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_allocate_assignment_no_requests(self, mock_catalog_content_metadata):
        mock_catalog_content_metadata.return_value = {'results': []}
        with self.captureOnCommitCallbacks(execute=True):
            result, _ = allocate_assignment_for_requests(self.assignment_config, [])
        self.assertEqual(result, {})

    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_allocate_assignment_user_without_lms_id(self, mock_catalog_content_metadata):
        mock_catalog_content_metadata.return_value = {
            'results': [{
                'key': self.course_id,
                'title': 'Demo Course',
                'course_run_key': 'course-v1:edX+DemoX+Demo_Course',
                'parent_content_key': None,
                'content_price': self.course_price,
                'uuid': 'mock-uuid',
                'content_type': 'courserun',
            }]
        }
        user_no_lms = UserFactory(email='nolms@example.com', lms_user_id=None)
        request = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=user_no_lms,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        with self.captureOnCommitCallbacks(execute=True):
            result, _ = allocate_assignment_for_requests(self.assignment_config, [request])
        assignment = result[request.uuid]
        self.assertIsNotNone(assignment)
        self.assertEqual(assignment.learner_email, user_no_lms.email)
        self.assertIsNone(assignment.lms_user_id)
        self.assertEqual(assignment.content_quantity, -self.course_price)
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)

    @mock.patch('enterprise_access.apps.content_assignments.api._create_new_assignments_for_requests')
    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_allocate_assignment_for_requests_skips_unmatched_request(
        self, mock_catalog_content_metadata, mock_create_new_assignments,
    ):
        """
        If a request has no corresponding assignment after the create/update step
        (e.g. its assignment failed to materialize), it should be skipped rather
        than raising, and no pending action should be built for it.
        """
        mock_catalog_content_metadata.return_value = {
            'results': [{
                'key': self.course_id,
                'title': 'Demo Course',
                'course_run_key': 'course-v1:edX+DemoX+Demo_Course',
                'parent_content_key': None,
                'content_price': self.course_price,
                'uuid': 'mock-uuid',
                'content_type': 'courserun',
            }]
        }
        # Simulate the new-assignment creation step producing no assignments,
        # so the request below has nothing to map to.
        mock_create_new_assignments.return_value = []
        request = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=self.user,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        with self.captureOnCommitCallbacks(execute=True):
            result, pending_actions = allocate_assignment_for_requests(self.assignment_config, [request])
        self.assertIsNone(result[request.uuid])
        self.assertEqual(pending_actions, [])

    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_allocate_assignment_for_requests_writes_allocated_action(self, mock_catalog_content_metadata):
        mock_catalog_content_metadata.return_value = {
            'results': [{
                'key': self.course_id,
                'title': 'Demo Course',
                'course_run_key': 'course-v1:edX+DemoX+Demo_Course',
                'parent_content_key': None,
                'content_price': self.course_price,
                'uuid': 'mock-uuid',
                'content_type': 'courserun',
            }]
        }
        request = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=self.user,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        admin_lms_user_id = 987
        correlation_id = str(uuid4())
        with self.captureOnCommitCallbacks(execute=True):
            result, pending_actions = allocate_assignment_for_requests(
                self.assignment_config,
                [request],
                actor_lms_user_id=admin_lms_user_id,
                source=AssignmentSources.BROWSE_REQUEST_APPROVE,
                correlation_id=correlation_id,
            )
        LearnerContentAssignmentAction.objects.bulk_create(pending_actions)
        assignment = result[request.uuid]

        action = LearnerContentAssignmentAction.objects.get(
            assignment=assignment, action_type=AssignmentActions.ALLOCATED,
        )
        self.assertEqual(action.actor_lms_user_id, admin_lms_user_id)
        self.assertEqual(action.actor_type, AssignmentActorTypes.ADMIN)
        self.assertEqual(action.source, AssignmentSources.BROWSE_REQUEST_APPROVE)
        self.assertEqual(action.learner_lms_user_id, assignment.lms_user_id)
        self.assertEqual(action.learner_email, assignment.learner_email)
        self.assertEqual(action.enterprise_customer_uuid, self.assignment_config.enterprise_customer_uuid)
        self.assertEqual(action.metadata['correlation_id'], correlation_id)
        self.assertEqual(action.metadata['allocation_batch_id'], str(assignment.allocation_batch_id))
        self.assertEqual(action.metadata['request_uuid'], str(request.uuid))

    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_allocate_assignment_for_requests_defaults_actor_type_to_system(self, mock_catalog_content_metadata):
        """When no actor_lms_user_id is supplied, the audit row must be attributed to SYSTEM,
        not ADMIN, matching the convention used elsewhere for actor-less audit rows."""
        mock_catalog_content_metadata.return_value = {
            'results': [{
                'key': self.course_id,
                'title': 'Demo Course',
                'course_run_key': 'course-v1:edX+DemoX+Demo_Course',
                'parent_content_key': None,
                'content_price': self.course_price,
                'uuid': 'mock-uuid',
                'content_type': 'courserun',
            }]
        }
        request = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=self.user,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        with self.captureOnCommitCallbacks(execute=True):
            result, pending_actions = allocate_assignment_for_requests(
                self.assignment_config,
                [request],
            )
        LearnerContentAssignmentAction.objects.bulk_create(pending_actions)
        assignment = result[request.uuid]

        action = LearnerContentAssignmentAction.objects.get(
            assignment=assignment, action_type=AssignmentActions.ALLOCATED,
        )
        self.assertIsNone(action.actor_lms_user_id)
        self.assertEqual(action.actor_type, AssignmentActorTypes.SYSTEM)
        self.assertEqual(action.source, AssignmentSources.API)

    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_allocate_assignment_for_requests_writes_reallocated_action(self, mock_catalog_content_metadata):
        mock_catalog_content_metadata.return_value = {
            'results': [{
                'key': self.course_id,
                'title': 'Demo Course',
                'course_run_key': 'course-v1:edX+DemoX+Demo_Course',
                'parent_content_key': None,
                'content_price': self.course_price,
                'uuid': 'mock-uuid',
                'content_type': 'courserun',
            }]
        }
        LearnerContentAssignmentFactory(
            assignment_configuration=self.assignment_config,
            learner_email=self.user.email,
            lms_user_id=self.user.lms_user_id,
            content_key=self.course_id,
            content_quantity=-500,
            state=LearnerContentAssignmentStateChoices.CANCELLED,
        )
        request = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=self.user,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        admin_lms_user_id = 654
        correlation_id = str(uuid4())
        with self.captureOnCommitCallbacks(execute=True):
            result, pending_actions = allocate_assignment_for_requests(
                self.assignment_config,
                [request],
                actor_lms_user_id=admin_lms_user_id,
                source=AssignmentSources.BROWSE_REQUEST_APPROVE_ALL,
                correlation_id=correlation_id,
            )
        LearnerContentAssignmentAction.objects.bulk_create(pending_actions)
        assignment = result[request.uuid]

        action = LearnerContentAssignmentAction.objects.get(
            assignment=assignment, action_type=AssignmentActions.REALLOCATED,
        )
        self.assertEqual(action.actor_lms_user_id, admin_lms_user_id)
        self.assertEqual(action.source, AssignmentSources.BROWSE_REQUEST_APPROVE_ALL)
        self.assertEqual(action.metadata['correlation_id'], correlation_id)
        self.assertEqual(action.metadata['request_uuid'], str(request.uuid))

    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_allocate_assignment_for_requests_clears_suppress_email(self, mock_catalog_content_metadata):
        """
        An assignment last allocated with the email suppressed, then re-allocated by approving the learner's
        request, should be remindable again: the admin didn't opt out of emailing the learner this time.
        """
        mock_catalog_content_metadata.return_value = {
            'results': [{
                'key': self.course_id,
                'title': 'Demo Course',
                'course_run_key': 'course-v1:edX+DemoX+Demo_Course',
                'parent_content_key': None,
                'content_price': self.course_price,
                'uuid': 'mock-uuid',
                'content_type': 'courserun',
            }]
        }
        LearnerContentAssignmentFactory(
            assignment_configuration=self.assignment_config,
            learner_email=self.user.email,
            lms_user_id=self.user.lms_user_id,
            content_key=self.course_id,
            content_quantity=-500,
            state=LearnerContentAssignmentStateChoices.CANCELLED,
            suppress_email=True,
        )
        request = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=self.user,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )

        with self.captureOnCommitCallbacks(execute=True):
            result, _ = allocate_assignment_for_requests(self.assignment_config, [request])

        assignment = result[request.uuid]
        assignment.refresh_from_db()
        self.assertEqual(assignment.state, LearnerContentAssignmentStateChoices.ALLOCATED)
        self.assertFalse(assignment.suppress_email)

    @mock.patch(
        'enterprise_access.apps.api_client.enterprise_catalog_client.'
        'EnterpriseCatalogApiClient.catalog_content_metadata'
    )
    def test_allocate_assignment_for_requests_bulk_shares_correlation_id(self, mock_catalog_content_metadata):
        mock_catalog_content_metadata.return_value = {
            'results': [{
                'key': self.course_id,
                'title': 'Demo Course',
                'course_run_key': 'course-v1:edX+DemoX+Demo_Course',
                'parent_content_key': None,
                'content_price': self.course_price,
                'uuid': 'mock-uuid',
                'content_type': 'courserun',
            }]
        }
        user2 = UserFactory(email='user2@example.com', lms_user_id=456)
        request1 = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=self.user,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        request2 = LearnerCreditRequestFactory(
            learner_credit_request_config=self.learner_credit_config,
            user=user2,
            course_id=self.course_id,
            course_price=self.course_price,
            assignment=None,
            state=SubsidyRequestStates.REQUESTED,
            enterprise_customer_uuid=self.enterprise_customer_uuid,
        )
        admin_lms_user_id = 111
        correlation_id = str(uuid4())
        with self.captureOnCommitCallbacks(execute=True):
            result, pending_actions = allocate_assignment_for_requests(
                self.assignment_config,
                [request1, request2],
                actor_lms_user_id=admin_lms_user_id,
                source=AssignmentSources.BROWSE_REQUEST_APPROVE_ALL,
                correlation_id=correlation_id,
            )
        LearnerContentAssignmentAction.objects.bulk_create(pending_actions)
        assignment1 = result[request1.uuid]
        assignment2 = result[request2.uuid]

        action1 = LearnerContentAssignmentAction.objects.get(assignment=assignment1)
        action2 = LearnerContentAssignmentAction.objects.get(assignment=assignment2)
        self.assertEqual(action1.metadata['correlation_id'], correlation_id)
        self.assertEqual(action2.metadata['correlation_id'], correlation_id)
        self.assertEqual(action1.actor_lms_user_id, admin_lms_user_id)
        self.assertEqual(action2.actor_lms_user_id, admin_lms_user_id)
