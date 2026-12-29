"""
Tests for Enterprise Access Subsidy Access Policy app API v1 views.
"""
import copy
from datetime import datetime, timedelta
from operator import itemgetter
from unittest import mock
from unittest.mock import call, patch
from uuid import UUID, uuid4

import ddt
import factory
from django.conf import settings
from django.core.exceptions import ValidationError
from edx_django_utils.cache import RequestCache
from edx_toggles.toggles.testutils import override_waffle_switch
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ConnectTimeout, HTTPError, ReadTimeout, SSLError
from rest_framework import status
from rest_framework.reverse import reverse

from enterprise_access.apps.api.serializers import SubsidyAccessPolicyCreditsAvailableResponseSerializer
from enterprise_access.apps.api.v1.views.subsidy_access_policy import (
    SubsidyAccessPolicyRedeemViewset,
    SubsidyAPIUnavailableException
)
from enterprise_access.apps.api_client.tests.test_utils import MockResponse
from enterprise_access.apps.content_assignments.constants import (
    AssignmentAutomaticExpiredReason,
    LearnerContentAssignmentStateChoices
)
from enterprise_access.apps.content_assignments.tests.factories import (
    AssignmentConfigurationFactory,
    LearnerContentAssignmentFactory
)
from enterprise_access.apps.core.constants import (
    ALL_ACCESS_CONTEXT,
    SYSTEM_ENTERPRISE_ADMIN_ROLE,
    SYSTEM_ENTERPRISE_LEARNER_ROLE,
    SYSTEM_ENTERPRISE_OPERATOR_ROLE
)
from enterprise_access.apps.subsidy_access_policy.constants import (
    REASON_BEYOND_ENROLLMENT_DEADLINE,
    REASON_CONTENT_NOT_IN_CATALOG,
    REASON_LEARNER_ASSIGNMENT_CANCELLED,
    REASON_LEARNER_ASSIGNMENT_FAILED,
    REASON_LEARNER_NOT_ASSIGNED_CONTENT,
    REASON_LEARNER_NOT_IN_ENTERPRISE_GROUP,
    REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY,
    REASON_SUBSIDY_EXPIRED,
    AccessMethods,
    MissingSubsidyAccessReasonUserMessages,
    PolicyTypes,
    TransactionStateChoices
)
from enterprise_access.apps.subsidy_access_policy.exceptions import ContentPriceNullException
from enterprise_access.apps.subsidy_access_policy.models import (
    PerLearnerSpendCreditAccessPolicy,
    PolicyGroupAssociation,
    SubsidyAccessPolicy
)
from enterprise_access.apps.subsidy_access_policy.tests.factories import (
    AssignedLearnerCreditAccessPolicyFactory,
    PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory,
    PerLearnerSpendCapLearnerCreditAccessPolicyFactory,
    PolicyGroupAssociationFactory
)
from enterprise_access.apps.subsidy_access_policy.utils import create_idempotency_key_for_transaction
from enterprise_access.apps.subsidy_request.constants import SubsidyRequestStates
from enterprise_access.apps.subsidy_request.models import LearnerCreditRequest, LearnerCreditRequestConfiguration
from enterprise_access.apps.subsidy_request.tests.factories import (
    LearnerCreditRequestConfigurationFactory,
    SubsidyRequestCustomerConfigurationFactory
)
from enterprise_access.toggles import MULTI_PLAN_FUNDING
from test_utils import TEST_ENTERPRISE_GROUP_UUID, TEST_USER_RECORD, APITestWithMocks

SUBSIDY_ACCESS_POLICY_LIST_ENDPOINT = reverse('api:v1:subsidy-access-policies-list')

TEST_ENTERPRISE_UUID = uuid4()


class CRUDViewTestMixin:
    """
    Mixin to set some basic state for test classes that cover the
    subsidy access policy CRUD views.
    """
    @classmethod
    def setUpTestData(cls):
        """
        Set up some basic state for the test class.
        """
        super().setUpTestData()

        cls.enterprise_uuid = TEST_ENTERPRISE_UUID

        cls.redeemable_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            display_name='A redeemable policy',
            enterprise_customer_uuid=cls.enterprise_uuid,
            spend_limit=3,
            active=True,
        )
        cls.non_redeemable_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            display_name='A non-redeemable policy',
            enterprise_customer_uuid=cls.enterprise_uuid,
            spend_limit=0,
            active=True,
        )

    def setUp(self):
        super().setUp()
        # Start in an unauthenticated state.
        self.client.logout()

    def setup_subsidy_mocks(self):
        """
        Setup mocks for subsidy.
        """
        self.yesterday = datetime.utcnow() - timedelta(days=1)
        self.tomorrow = datetime.utcnow() + timedelta(days=1)
        mock_subsidy = {
            'id': 123455,
            'active_datetime': self.yesterday,
            'expiration_datetime': self.tomorrow,
            'retired_at': None,
            'current_balance': 4,
            'is_active': True,
            'starting_balance': 4,
            'total_deposits': 4,
        }
        subsidy_client_patcher = patch.object(
            SubsidyAccessPolicy, 'subsidy_client'
        )
        self.mock_subsidy_client = subsidy_client_patcher.start()
        self.mock_subsidy_client.retrieve_subsidy.return_value = mock_subsidy

        self.addCleanup(subsidy_client_patcher.stop)


@ddt.ddt
class TestPolicyCRUDAuthNAndPermissionChecks(CRUDViewTestMixin, APITestWithMocks):
    """
    Tests Authentication and Permission checking for Subsidy Access Policy CRUD views.
    """
    @ddt.data(
        # A role that's not mapped to any feature perms will get you a 403.
        (
            {'system_wide_role': 'some-other-role', 'context': str(TEST_ENTERPRISE_UUID)},
            status.HTTP_403_FORBIDDEN,
        ),
        # A good admin role, but in a context/customer we're not aware of, gets you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'context': str(uuid4())},
            status.HTTP_403_FORBIDDEN,
        ),
        # A good learner role, but in a context/customer we're not aware of, gets you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE, 'context': str(uuid4())},
            status.HTTP_403_FORBIDDEN,
        ),
        # An operator role, but in a context/customer we're not aware of, gets you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(uuid4())},
            status.HTTP_403_FORBIDDEN,
        ),
        # No JWT based auth, no soup for you.
        (
            None,
            status.HTTP_401_UNAUTHORIZED,
        ),
    )
    @ddt.unpack
    def test_policy_crud_views_unauthorized_forbidden(self, role_context_dict, expected_response_code):
        """
        Tests that we get expected 40x responses for all of the policy readonly views.
        """
        # Set the JWT-based auth that we'll use for every request
        if role_context_dict:
            self.set_jwt_cookie([role_context_dict])

        request_kwargs = {'uuid': str(self.redeemable_policy.uuid)}

        detail_url = reverse('api:v1:subsidy-access-policies-detail', kwargs=request_kwargs)
        list_url = reverse('api:v1:subsidy-access-policies-list')

        # Test the retrieve endpoint
        response = self.client.get(detail_url)
        self.assertEqual(response.status_code, expected_response_code)

        # Test the list endpoint
        response = self.client.get(list_url)
        self.assertEqual(response.status_code, expected_response_code)

        # Test the create action
        response = self.client.post(list_url, data={'any': 'payload'})
        self.assertEqual(response.status_code, expected_response_code)

        # Test the patch action
        response = self.client.patch(detail_url, data={'any': 'other payload'})
        self.assertEqual(response.status_code, expected_response_code)

        # Test the destroy action
        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, expected_response_code)

    @ddt.data(
        # A role that's not mapped to any feature perms will get you a 403.
        (
            {'system_wide_role': 'some-other-role', 'context': str(TEST_ENTERPRISE_UUID)},
            status.HTTP_403_FORBIDDEN,
        ),
        # A good admin role, but in a context/customer we're not aware of, gets you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'context': str(uuid4())},
            status.HTTP_403_FORBIDDEN,
        ),
        # A good admin role, even with the correct context/customer, gets you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
            status.HTTP_403_FORBIDDEN,
        ),
        # A good learner role, but in a context/customer we're not aware of, gets you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE, 'context': str(uuid4())},
            status.HTTP_403_FORBIDDEN,
        ),
        # A good learner role, even with the correct context/customer, gets you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
            status.HTTP_403_FORBIDDEN,
        ),
        # An operator role, but in a context/customer we're not aware of, gets you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(uuid4())},
            status.HTTP_403_FORBIDDEN,
        ),
        # No JWT based auth, no soup for you.
        (
            None,
            status.HTTP_401_UNAUTHORIZED,
        ),
    )
    @ddt.unpack
    def test_policy_crud_write_views_unauthorized_forbidden(self, role_context_dict, expected_response_code):
        """
        Tests that we get expected 40x responses for all of the policy write views.
        """
        # Set the JWT-based auth that we'll use for every request
        if role_context_dict:
            self.set_jwt_cookie([role_context_dict])

        request_kwargs = {'uuid': str(self.redeemable_policy.uuid)}

        # Test the create endpoint.
        response = self.client.post(
            SUBSIDY_ACCESS_POLICY_LIST_ENDPOINT,
            data={'enterprise_customer_uuid': str(TEST_ENTERPRISE_UUID)},
        )
        self.assertEqual(response.status_code, expected_response_code)

        # Test the delete endpoint.
        response = self.client.delete(reverse('api:v1:subsidy-access-policies-detail', kwargs=request_kwargs))
        self.assertEqual(response.status_code, expected_response_code)

        # Test the update and partial_update views.
        response = self.client.put(reverse('api:v1:subsidy-access-policies-detail', kwargs=request_kwargs))
        self.assertEqual(response.status_code, expected_response_code)

        response = self.client.patch(reverse('api:v1:subsidy-access-policies-detail', kwargs=request_kwargs))
        self.assertEqual(response.status_code, expected_response_code)


@ddt.ddt
class TestAuthenticatedPolicyCRUDViews(CRUDViewTestMixin, APITestWithMocks):
    """
    Test the list and detail views for subsidy access policy records.
    """

    def setUp(self):
        self.maxDiff = None
        super().setUp()
        super().setup_subsidy_mocks()
        self.mock_subsidy_client.list_subsidy_transactions.return_value = {
            "results": [{"quantity": -1}],
            "aggregates": {"total_quantity": -1},
        }

    @ddt.data(
        # A good admin role, but for a context/customer that doesn't match anything we're aware of, gets you a 403.
        {'system_wide_role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
        # A good learner role, but for a context/customer that doesn't match anything we're aware of, gets you a 403.
        {'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
        # A good operator role, but for a context/customer that doesn't match anything we're aware of, gets you a 403.
        {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
    )
    def test_detail_view(self, role_context_dict):
        """
        Test that the detail view returns a 200 response code and the expected results of serialization.
        """
        # Set the JWT-based auth that we'll use for every request
        self.set_jwt_cookie([role_context_dict])

        request_kwargs = {'uuid': str(self.redeemable_policy.uuid)}

        enterprise_group_uuid = uuid4()
        PolicyGroupAssociationFactory(
            enterprise_group_uuid=enterprise_group_uuid,
            subsidy_access_policy=self.redeemable_policy,
        )

        # Test the retrieve endpoint
        response = self.client.get(reverse('api:v1:subsidy-access-policies-detail', kwargs=request_kwargs))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({
            'access_method': 'direct',
            'active': True,
            'retired': False,
            'retired_at': None,
            'is_multi_plan_eligible': False,
            'catalog_uuid': str(self.redeemable_policy.catalog_uuid),
            'display_name': self.redeemable_policy.display_name,
            'description': 'A generic description',
            'enterprise_customer_uuid': str(self.enterprise_uuid),
            'per_learner_enrollment_limit': self.redeemable_policy.per_learner_enrollment_limit,
            'per_learner_spend_limit': self.redeemable_policy.per_learner_spend_limit,
            'policy_type': 'PerLearnerEnrollmentCreditAccessPolicy',
            'spend_limit': 3,
            'subsidy_uuid': str(self.redeemable_policy.subsidy_uuid),
            'uuid': str(self.redeemable_policy.uuid),
            'subsidy_active_datetime': self.yesterday.isoformat(),
            'subsidy_expiration_datetime': self.tomorrow.isoformat(),
            'is_subsidy_active': True,
            'aggregates': {
                'amount_redeemed_usd_cents': 1,
                'amount_redeemed_usd': 0.01,
                'amount_allocated_usd_cents': 0,
                'amount_allocated_usd': 0.00,
                'spend_available_usd_cents': 2,
                'spend_available_usd': 0.02,
            },
            'assignment_configuration': None,
            'group_associations': [str(enterprise_group_uuid)],
            'late_redemption_allowed_until': None,
            'is_late_redemption_allowed': False,
            'created': self.redeemable_policy.created.strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
            'bnr_enabled': False,
            'total_deposits_for_subsidy': 4,
            'total_spend_limits_for_subsidy': 3,
        }, response.json())

    @ddt.data(
        # A good admin role, but for a context/customer that doesn't match anything we're aware of, gets you a 403.
        {'system_wide_role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
        # A good learner role, but for a context/customer that doesn't match anything we're aware of, gets you a 403.
        {'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
        # A good operator role, but for a context/customer that doesn't match anything we're aware of, gets you a 403.
        {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
    )
    def test_assignment_policy_detail_view(self, role_context_dict):
        """
        Test that assignment-based policies serialize their related assignment configuration record.
        """
        self.set_jwt_cookie([role_context_dict])

        # Create a pair of AssignmentConfiguration + SubsidyAccessPolicy for the main test customer.
        assignment_configuration = AssignmentConfigurationFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
        )
        assigned_learner_credit_policy = AssignedLearnerCreditAccessPolicyFactory(
            display_name='An assigned learner credit policy, for the test customer.',
            enterprise_customer_uuid=self.enterprise_uuid,
            active=True,
            assignment_configuration=assignment_configuration,
            spend_limit=1000000,
        )

        policy_kwargs = {'uuid': str(assigned_learner_credit_policy.uuid)}
        policy_detail_url = reverse('api:v1:subsidy-access-policies-detail', kwargs=policy_kwargs)

        policy_response = self.client.get(policy_detail_url)
        expected_config_response = {
            'uuid': str(assignment_configuration.uuid),
            'active': True,
            'enterprise_customer_uuid': str(self.enterprise_uuid),
            'subsidy_access_policy': str(assigned_learner_credit_policy.uuid),
        }
        assert policy_response.json()['assignment_configuration'] == expected_config_response

    @ddt.data(
        # A good admin role, but for a context/customer that doesn't match anything we're aware of, gets you a 403.
        {'system_wide_role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
        # A good learner role, but for a context/customer that doesn't match anything we're aware of, gets you a 403.
        {'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
        # A good operator role, but for a context/customer that doesn't match anything we're aware of, gets you a 403.
        {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
    )
    def test_list_view(self, role_context_dict):
        """
        Test that the list view returns a 200 response code and the expected (list) results of serialization.
        """
        # Set the JWT-based auth that we'll use for every request
        self.set_jwt_cookie([role_context_dict])
        # Test the retrieve endpoint
        response = self.client.get(
            reverse('api:v1:subsidy-access-policies-list'),
            {'enterprise_customer_uuid': str(self.enterprise_uuid),
             'active': True},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json['count'], 2)

        expected_results = [
            {
                'access_method': 'direct',
                'active': True,
                'retired': False,
                'retired_at': None,
                'is_multi_plan_eligible': False,
                'catalog_uuid': str(self.non_redeemable_policy.catalog_uuid),
                'display_name': self.non_redeemable_policy.display_name,
                'description': 'A generic description',
                'enterprise_customer_uuid': str(self.enterprise_uuid),
                'per_learner_enrollment_limit': self.non_redeemable_policy.per_learner_enrollment_limit,
                'per_learner_spend_limit': self.non_redeemable_policy.per_learner_spend_limit,
                'policy_type': 'PerLearnerEnrollmentCreditAccessPolicy',
                'spend_limit': 0,
                'subsidy_uuid': str(self.non_redeemable_policy.subsidy_uuid),
                'uuid': str(self.non_redeemable_policy.uuid),
                'subsidy_active_datetime': self.yesterday.isoformat(),
                'subsidy_expiration_datetime': self.tomorrow.isoformat(),
                'is_subsidy_active': True,
                'aggregates': {
                    'amount_redeemed_usd_cents': 1,
                    'amount_redeemed_usd': 0.01,
                    'amount_allocated_usd_cents': 0,
                    'amount_allocated_usd': 0.00,
                    'spend_available_usd_cents': 0,
                    'spend_available_usd': 0.00,
                },
                'assignment_configuration': None,
                'group_associations': [],
                'late_redemption_allowed_until': None,
                'is_late_redemption_allowed': False,
                'created': self.non_redeemable_policy.created.strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
                'bnr_enabled': False,
                'total_deposits_for_subsidy': 4,
                'total_spend_limits_for_subsidy': 0,
            },
            {
                'access_method': 'direct',
                'active': True,
                'retired': False,
                'retired_at': None,
                'is_multi_plan_eligible': False,
                'catalog_uuid': str(self.redeemable_policy.catalog_uuid),
                'display_name': self.redeemable_policy.display_name,
                'description': 'A generic description',
                'enterprise_customer_uuid': str(self.enterprise_uuid),
                'per_learner_enrollment_limit': self.redeemable_policy.per_learner_enrollment_limit,
                'per_learner_spend_limit': self.redeemable_policy.per_learner_spend_limit,
                'policy_type': 'PerLearnerEnrollmentCreditAccessPolicy',
                'spend_limit': 3,
                'subsidy_uuid': str(self.redeemable_policy.subsidy_uuid),
                'uuid': str(self.redeemable_policy.uuid),
                'subsidy_active_datetime': self.yesterday.isoformat(),
                'subsidy_expiration_datetime': self.tomorrow.isoformat(),
                'is_subsidy_active': True,
                'aggregates': {
                    'amount_redeemed_usd_cents': 1,
                    'amount_redeemed_usd': 0.01,
                    'amount_allocated_usd_cents': 0,
                    'amount_allocated_usd': 0.00,
                    'spend_available_usd_cents': 2,
                    'spend_available_usd': 0.02,
                },
                'assignment_configuration': None,
                'group_associations': [],
                'late_redemption_allowed_until': None,
                'is_late_redemption_allowed': False,
                'created': self.redeemable_policy.created.strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
                'bnr_enabled': False,
                'total_deposits_for_subsidy': 4,
                'total_spend_limits_for_subsidy': 3,
            },
        ]

        sort_key = itemgetter('spend_limit')
        self.assertEqual(
            sorted(expected_results, key=sort_key),
            sorted(response_json['results'], key=sort_key),
        )

        # Test the retrieve endpoint for inactive policies
        response = self.client.get(
            reverse('api:v1:subsidy-access-policies-list'),
            {'enterprise_customer_uuid': str(self.enterprise_uuid),
             'active': False},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json['count'], 0)
        self.assertEqual(response_json['results'], [])

        # Assert that we only call the subsidy service to list transaction
        # aggregates once per policy
        self.mock_subsidy_client.list_subsidy_transactions.assert_has_calls(
            [
                call(
                    subsidy_uuid=self.redeemable_policy.subsidy_uuid,
                    subsidy_access_policy_uuid=self.redeemable_policy.uuid
                ),
                call(
                    subsidy_uuid=self.non_redeemable_policy.subsidy_uuid,
                    subsidy_access_policy_uuid=self.non_redeemable_policy.uuid,
                ),
            ],
            any_order=True
        )

    @ddt.data(
        {
            'request_payload': {'reason': 'Peer Pressure.'},
            'expected_change_reason': 'Peer Pressure.',
        },
        {
            'request_payload': {'reason': ''},
            'expected_change_reason': None,
        },
        {
            'request_payload': {'reason': None},
            'expected_change_reason': None,
        },
        {
            'request_payload': {},
            'expected_change_reason': None,
        },
    )
    @ddt.unpack
    def test_destroy_view(self, request_payload, expected_change_reason):
        """
        Test that the destroy view performs a soft-delete and returns an appropriate response with 200 status code and
        the expected results of serialization.
        """
        # Override the mock to return no spend for this test
        self.mock_subsidy_client.list_subsidy_transactions.return_value = {
            "results": [],
            "aggregates": {"total_quantity": 0},
        }

        # Set the JWT-based auth to an operator.
        self.set_jwt_cookie([
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)}
        ])

        # Test the destroy endpoint
        response = self.client.delete(
            reverse('api:v1:subsidy-access-policies-detail', kwargs={'uuid': str(self.redeemable_policy.uuid)}),
            request_payload,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        expected_response = {
            'access_method': 'direct',
            'active': False,
            'retired': False,
            'retired_at': None,
            'is_multi_plan_eligible': False,
            'catalog_uuid': str(self.redeemable_policy.catalog_uuid),
            'display_name': self.redeemable_policy.display_name,
            'description': 'A generic description',
            'enterprise_customer_uuid': str(self.enterprise_uuid),
            'per_learner_enrollment_limit': self.redeemable_policy.per_learner_enrollment_limit,
            'per_learner_spend_limit': self.redeemable_policy.per_learner_spend_limit,
            'policy_type': 'PerLearnerEnrollmentCreditAccessPolicy',
            'spend_limit': 3,
            'subsidy_uuid': str(self.redeemable_policy.subsidy_uuid),
            'uuid': str(self.redeemable_policy.uuid),
            'subsidy_active_datetime': self.yesterday.isoformat(),
            'subsidy_expiration_datetime': self.tomorrow.isoformat(),
            'is_subsidy_active': True,
            'aggregates': {
                'amount_redeemed_usd_cents': 0,
                'amount_redeemed_usd': 0.00,
                'amount_allocated_usd_cents': 0,
                'amount_allocated_usd': 0.00,
                'spend_available_usd_cents': 3,
                'spend_available_usd': 0.03,
            },
            'assignment_configuration': None,
            'group_associations': [],
            'late_redemption_allowed_until': None,
            'is_late_redemption_allowed': False,
            'created': self.redeemable_policy.created.strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
            'bnr_enabled': False,
            'total_deposits_for_subsidy': 4,
            'total_spend_limits_for_subsidy': 0,
        }
        self.assertEqual(expected_response, response.json())

        # Check that the latest history record for this policy contains the change reason provided via the API.
        self.redeemable_policy.refresh_from_db()
        assert self.redeemable_policy.history.order_by('-history_date').first().history_change_reason \
            == expected_change_reason

        # Test idempotency of the destroy endpoint.
        response = self.client.delete(
            reverse('api:v1:subsidy-access-policies-detail', kwargs={'uuid': str(self.redeemable_policy.uuid)}),
            request_payload,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(expected_response, response.json())

    @ddt.data(
        # Test sending a bunch of updates as a PATCH.
        {
            'is_patch': True,
            'request_payload': {
                'description': 'the new description',
                'display_name': 'new display_name',
                'active': True,
                'retired': True,
                'catalog_uuid': str(uuid4()),
                'subsidy_uuid': str(uuid4()),
                'access_method': AccessMethods.ASSIGNED,
                'spend_limit': None,
                'per_learner_spend_limit': 10000,
            },
        },
        # Test sending a bunch of updates as a PUT.
        {
            'is_patch': False,
            'request_payload': {
                'description': 'the new description',
                'display_name': 'new display_name',
                'active': True,
                'retired': True,
                'catalog_uuid': str(uuid4()),
                'subsidy_uuid': str(uuid4()),
                'access_method': AccessMethods.ASSIGNED,
                'spend_limit': None,
                'per_learner_spend_limit': 10000,
            },
        },
        # Test sending an empty string for `description`.
        {
            'is_patch': True,
            'request_payload': {
                'description': '',
            },
        }
    )
    @ddt.unpack
    def test_update_views(self, is_patch, request_payload):
        """
        Test that the update and partial_update views can modify certain
        fields of a policy record.
        """
        # Set the JWT-based auth to an operator.
        self.set_jwt_cookie([
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)}
        ])

        policy_for_edit = PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            display_name='old display_name',
            spend_limit=5,
            active=True,
        )

        action = self.client.patch if is_patch else self.client.put
        url = reverse(
            'api:v1:subsidy-access-policies-detail',
            kwargs={'uuid': str(policy_for_edit.uuid)}
        )
        response = action(url, data=request_payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        expected_response = {
            # Fields that we officially support PATCHing.
            'access_method': policy_for_edit.access_method,
            'active': policy_for_edit.active,
            'retired': policy_for_edit.retired,
            'retired_at': policy_for_edit.retired_at,
            'is_multi_plan_eligible': False,
            'catalog_uuid': str(policy_for_edit.catalog_uuid),
            'display_name': policy_for_edit.display_name,
            'description': policy_for_edit.description,
            'per_learner_spend_limit': policy_for_edit.per_learner_spend_limit,
            'per_learner_enrollment_limit': policy_for_edit.per_learner_enrollment_limit,
            'spend_limit': policy_for_edit.spend_limit,
            'subsidy_uuid': str(policy_for_edit.subsidy_uuid),
            'late_redemption_allowed_until': None,

            # All the rest of the fields that we do not support PATCHing.
            'uuid': str(policy_for_edit.uuid),
            'enterprise_customer_uuid': str(self.enterprise_uuid),
            'policy_type': 'PerLearnerSpendCreditAccessPolicy',
            'subsidy_active_datetime': self.yesterday.isoformat(),
            'subsidy_expiration_datetime': self.tomorrow.isoformat(),
            'is_subsidy_active': True,
            'aggregates': {
                'amount_redeemed_usd_cents': 1,
                'amount_redeemed_usd': 0.01,
                'amount_allocated_usd_cents': 0,
                'amount_allocated_usd': 0.00,
                'spend_available_usd_cents': 4,
                'spend_available_usd': 0.04,
            },
            'assignment_configuration': None,
            'group_associations': [],
            'is_late_redemption_allowed': False,
            'created': policy_for_edit.created.strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
            'bnr_enabled': False,
            'total_deposits_for_subsidy': 4,
            'total_spend_limits_for_subsidy': 0 if 'spend_limit' in request_payload else policy_for_edit.spend_limit,
        }

        if 'retired' in request_payload:
            if request_payload['retired']:
                expected_response['retired_at'] = response.json().get('retired_at')
            else:
                expected_response['retired_at'] = None

        expected_response.update(request_payload)
        self.assertEqual(expected_response, response.json())

    def test_update_views_with_exceeding_spend_limit(self):
        """
        Test that policies cannot be updated when the sum of spend limits would exceed total deposits.
        This tests the validation that prevents the sum of all policy spend_limits from exceeding
        the subsidy's total_deposits value.
        """
        # Set the JWT-based auth to an operator.
        self.set_jwt_cookie([
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)}
        ])

        policy_for_edit = PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            display_name='old display_name',
            spend_limit=5,
            active=True,
        )

        request_payload = {
            'description': 'the new description',
            'display_name': 'new display_name',
            'active': True,
            'catalog_uuid': str(uuid4()),
            'subsidy_uuid': str(uuid4()),
            'access_method': AccessMethods.ASSIGNED,
            'spend_limit': 6,
            'per_learner_spend_limit': 10000,
        }

        url = reverse(
            'api:v1:subsidy-access-policies-detail',
            kwargs={'uuid': str(policy_for_edit.uuid)}
        )
        with self.assertRaises(ValidationError):
            self.client.patch(url, data=request_payload)

    def test_update_views_with_exceeding_spend_limit_for_inactive_policies(self):
        """
        Test that inactive policies can be updated even when the sum of spend limits would exceed total deposits.
        This tests that the spend limit validation is only applied to active policies, allowing
        inactive policies to be modified regardless of spend limit constraints.
        """
        # Override the mock to return no spend for this test
        self.mock_subsidy_client.list_subsidy_transactions.return_value = {
            "results": [],
            "aggregates": {"total_quantity": 0},
        }

        # Set the JWT-based auth to an operator.
        self.set_jwt_cookie([
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)}
        ])

        policy_for_edit = PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            display_name='old display_name',
            spend_limit=5,
            active=True,
        )

        request_payload = {
            'description': 'the new description',
            'display_name': 'new display_name',
            'catalog_uuid': str(uuid4()),
            'active': False,
            'subsidy_uuid': str(uuid4()),
            'access_method': AccessMethods.ASSIGNED,
            'spend_limit': 6,
            'per_learner_spend_limit': 10000,
        }

        url = reverse(
            'api:v1:subsidy-access-policies-detail',
            kwargs={'uuid': str(policy_for_edit.uuid)}
        )

        response = self.client.patch(url, data=request_payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @ddt.data(
        {
            'enterprise_customer_uuid': str(uuid4()),
            'uuid': str(uuid4()),
            'policy_type': 'PerLearnerEnrollmentCapCreditAccessPolicy',
            'created': '1970-01-01 12:00:00Z',
            'modified': '1970-01-01 12:00:00Z',
            'nonsense_key': 'ship arriving too late to save a drowning witch',
            'is_multi_plan_eligible': True,
        },
    )
    def test_update_views_fields_disallowed_for_update(self, request_payload):
        """
        Test that the update and partial_update views can NOT modify fields
        of a policy record that are not included in the update request serializer fields definition.
        """
        # Set the JWT-based auth to an operator.
        self.set_jwt_cookie([
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)}
        ])

        policy_for_edit = PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            spend_limit=5,
            active=True,
        )
        url = reverse(
            'api:v1:subsidy-access-policies-detail',
            kwargs={'uuid': str(policy_for_edit.uuid)}
        )

        expected_unknown_keys = ", ".join(sorted(request_payload.keys()))

        # Test the PUT view
        response = self.client.put(url, data=request_payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {'non_field_errors': [f'Field(s) are not updatable: {expected_unknown_keys}']},
        )

        # Test the PATCH view
        response = self.client.patch(url, data=request_payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        self.assertEqual(
            response.json(),
            {'non_field_errors': [f'Field(s) are not updatable: {expected_unknown_keys}']},
        )

    @ddt.data(
        # An opted-in budget, read by each role that can read budgets.
        {'role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'is_multi_plan_eligible': True},
        {'role': SYSTEM_ENTERPRISE_LEARNER_ROLE, 'is_multi_plan_eligible': True},
        {'role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'is_multi_plan_eligible': True},
        # A budget that isn't opted in.
        {'role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'is_multi_plan_eligible': False},
    )
    @ddt.unpack
    def test_list_and_detail_views_show_is_multi_plan_eligible(self, role, is_multi_plan_eligible):
        """
        The list and detail views return the budget's multi-plan opt-in.
        """
        self.set_jwt_cookie([{'system_wide_role': role, 'context': str(TEST_ENTERPRISE_UUID)}])
        policy = PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            spend_limit=1,
            active=True,
            is_multi_plan_eligible=is_multi_plan_eligible,
        )

        detail_response = self.client.get(
            reverse('api:v1:subsidy-access-policies-detail', kwargs={'uuid': str(policy.uuid)}),
        )
        list_response = self.client.get(
            reverse('api:v1:subsidy-access-policies-list'),
            {'enterprise_customer_uuid': str(self.enterprise_uuid)},
        )

        assert detail_response.status_code == status.HTTP_200_OK
        assert detail_response.json()['is_multi_plan_eligible'] is is_multi_plan_eligible
        assert list_response.status_code == status.HTTP_200_OK
        values_by_uuid = {
            result['uuid']: result['is_multi_plan_eligible'] for result in list_response.json()['results']
        }
        assert values_by_uuid == {
            str(policy.uuid): is_multi_plan_eligible,
            str(self.redeemable_policy.uuid): False,
            str(self.non_redeemable_policy.uuid): False,
        }

    @ddt.data(
        {
            'policy_class': PerLearnerSpendCapLearnerCreditAccessPolicyFactory,
            'request_payload': {
                'per_learner_enrollment_limit': 10,
            },
            'expected_error_message': 'must not define a per-learner enrollment limit',
        },
        {
            'policy_class': PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory,
            'request_payload': {
                'per_learner_spend_limit': 1000,
            },
            'expected_error_message': 'must not define a per-learner spend limit',
        },
    )
    @ddt.unpack
    def test_update_view_validates_fields_vs_policy_type(self, policy_class, request_payload, expected_error_message):
        """
        Test that the update view can NOT modify fields
        of a policy record that are relevant only to a different
        type of policy.
        """
        # Set the JWT-based auth to an operator.
        self.set_jwt_cookie([
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)}
        ])

        policy_for_edit = policy_class(
            enterprise_customer_uuid=self.enterprise_uuid,
            spend_limit=5,
            active=False,
        )
        url = reverse(
            'api:v1:subsidy-access-policies-detail',
            kwargs={'uuid': str(policy_for_edit.uuid)}
        )

        response = self.client.put(url, data=request_payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(expected_error_message, response.json()[0])


@ddt.ddt
class TestAdminPolicyCreateView(CRUDViewTestMixin, APITestWithMocks):
    """
    Test the create view for subsidy access policy records.
    This tests both the deprecated viewset and the preferred
    ``SubsidyAccessPolicyViewSet`` implementation.
    """

    def setUp(self):
        super().setUp()
        super().setup_subsidy_mocks()

    @ddt.data(
        {
            'policy_type': PolicyTypes.PER_LEARNER_ENROLLMENT_CREDIT,
            'extra_fields': {
                'per_learner_enrollment_limit': None,
            },
            'expected_response_code': status.HTTP_201_CREATED,
            'expected_error_keywords': [],
        },
        {
            'policy_type': PolicyTypes.PER_LEARNER_ENROLLMENT_CREDIT,
            'extra_fields': {
                'per_learner_enrollment_limit': 10,
            },
            'expected_response_code': status.HTTP_201_CREATED,
            'expected_error_keywords': [],
        },
        {
            'policy_type': PolicyTypes.PER_LEARNER_SPEND_CREDIT,
            'extra_fields': {
                'per_learner_spend_limit': None,
            },
            'expected_response_code': status.HTTP_201_CREATED,
            'expected_error_keywords': [],
        },
        {
            'policy_type': PolicyTypes.PER_LEARNER_SPEND_CREDIT,
            'extra_fields': {
                'per_learner_spend_limit': 30000,
            },
            'expected_response_code': status.HTTP_201_CREATED,
            'expected_error_keywords': [],
        },
        {
            'policy_type': PolicyTypes.PER_LEARNER_ENROLLMENT_CREDIT,
            'extra_fields': {
                'per_learner_spend_limit': 30000,
            },
            'expected_response_code': status.HTTP_400_BAD_REQUEST,
            'expected_error_keywords': ['must not define a per-learner spend limit'],
        },
        {
            'policy_type': PolicyTypes.PER_LEARNER_ENROLLMENT_CREDIT,
            'extra_fields': {
                'per_learner_spend_limit': 30000,
                'per_learner_enrollment_limit': 10,
            },
            'expected_response_code': status.HTTP_400_BAD_REQUEST,
            'expected_error_keywords': ['must not define a per-learner spend limit'],
        },
        {
            'policy_type': PolicyTypes.PER_LEARNER_SPEND_CREDIT,
            'extra_fields': {
                'per_learner_enrollment_limit': 10,
            },
            'expected_response_code': status.HTTP_400_BAD_REQUEST,
            'expected_error_keywords': ['must not define a per-learner enrollment limit'],
        },
        {
            'policy_type': PolicyTypes.PER_LEARNER_SPEND_CREDIT,
            'extra_fields': {
                'per_learner_enrollment_limit': 10,
                'per_learner_spend_limit': 30000,
            },
            'expected_response_code': status.HTTP_400_BAD_REQUEST,
            'expected_error_keywords': ['must not define a per-learner enrollment limit'],
        },
    )
    @ddt.unpack
    def test_create_view(self, policy_type, extra_fields, expected_response_code, expected_error_keywords):
        """
        Test the (deprecated) policy create view.  make sure "extra" fields which pertain to the specific policy type
        are correctly validated for existence/non-existence.
        """
        # Set the JWT-based auth that we'll use for every request
        self.set_jwt_cookie([
            {
                'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE,
                'context': str(TEST_ENTERPRISE_UUID),
            },
        ])

        # Test the create endpoint
        payload = {
            'policy_type': policy_type,
            'display_name': 'created policy',
            'description': 'test description',
            'active': True,
            'retired': False,
            'retired_at': None,
            'enterprise_customer_uuid': str(TEST_ENTERPRISE_UUID),
            'catalog_uuid': str(uuid4()),
            'subsidy_uuid': str(uuid4()),
            'access_method': AccessMethods.DIRECT,
            'spend_limit': None,
            'subsidy_active_datetime': self.yesterday.isoformat(),
            'subsidy_expiration_datetime': self.tomorrow.isoformat(),
            'is_subsidy_active': True,
            'group_associations': [],
        }
        payload.update(extra_fields)
        response = self.client.post(SUBSIDY_ACCESS_POLICY_LIST_ENDPOINT, payload)
        assert response.status_code == expected_response_code

        if expected_response_code == status.HTTP_201_CREATED:
            response_json = response.json()
            del response_json['uuid']
            expected_response = payload.copy()
            expected_response.setdefault("per_learner_enrollment_limit")
            expected_response.setdefault("per_learner_spend_limit")
            expected_response["late_redemption_allowed_until"] = None
            expected_response["is_late_redemption_allowed"] = False
            assert response_json == expected_response
        elif expected_response_code == status.HTTP_400_BAD_REQUEST:
            for expected_error_keyword in expected_error_keywords:
                assert expected_error_keyword in response.content.decode("utf-8")

    @ddt.data(
        {
            'policy_type': PolicyTypes.PER_LEARNER_SPEND_CREDIT,
            'extra_fields': {
                'per_learner_spend_limit': 30000,
            },
            'expected_response_code': status.HTTP_201_CREATED,
        }
    )
    @ddt.unpack
    def test_idempotent_create_view(self, policy_type, extra_fields, expected_response_code):
        """
        Test the (deprecated) policy create view's idempotency.
        """
        # Set the JWT-based auth that we'll use for every request
        self.set_jwt_cookie([
            {
                'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE,
                'context': str(TEST_ENTERPRISE_UUID),
            },
        ])

        # Test the retrieve endpoint
        enterprise_customer_uuid = str(TEST_ENTERPRISE_UUID)
        catalog_uuid = str(uuid4())
        subsidy_uuid = str(uuid4())
        payload = {
            'policy_type': policy_type,
            'display_name': 'new policy',
            'description': 'test description',
            'active': True,
            'retired': False,
            'retired_at': None,
            'enterprise_customer_uuid': enterprise_customer_uuid,
            'catalog_uuid': catalog_uuid,
            'subsidy_uuid': subsidy_uuid,
            'access_method': AccessMethods.DIRECT,
            'spend_limit': None,
            'subsidy_active_datetime': self.yesterday.isoformat(),
            'subsidy_expiration_datetime': self.tomorrow.isoformat(),
            'is_subsidy_active': True,
            'group_associations': [],
        }
        payload.update(extra_fields)
        response = self.client.post(SUBSIDY_ACCESS_POLICY_LIST_ENDPOINT, payload)
        assert response.status_code == expected_response_code

        if expected_response_code == status.HTTP_201_CREATED:
            response_json = response.json()
            del response_json['uuid']
            expected_response = payload.copy()
            expected_response.setdefault("per_learner_enrollment_limit")
            expected_response.setdefault("per_learner_spend_limit")
            expected_response["late_redemption_allowed_until"] = None
            expected_response["is_late_redemption_allowed"] = False
            assert response_json == expected_response

        # Test idempotency
        response = self.client.post(SUBSIDY_ACCESS_POLICY_LIST_ENDPOINT, payload)
        duplicate_status_code = status.HTTP_200_OK

        assert response.status_code == duplicate_status_code

        if response.status_code == status.HTTP_200_OK:
            response_json = response.json()
            del response_json['uuid']
            expected_response = payload.copy()
            expected_response.setdefault("per_learner_enrollment_limit")
            expected_response.setdefault("per_learner_spend_limit")
            expected_response["late_redemption_allowed_until"] = None
            expected_response["is_late_redemption_allowed"] = False
            assert response_json == expected_response

    @ddt.data(
        # Asks to opt the new budget in: ignored.
        {'requested_value': True},
        # Asks for the default.
        {'requested_value': False},
    )
    @ddt.unpack
    def test_create_view_ignores_is_multi_plan_eligible(self, requested_value):
        """
        A new budget starts out of the multi-plan pool even if the create request sends ``is_multi_plan_eligible``.
        """
        self.set_jwt_cookie([
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)},
        ])
        payload = {
            'policy_type': PolicyTypes.PER_LEARNER_SPEND_CREDIT,
            'display_name': 'created policy',
            'description': 'test description',
            'active': True,
            'enterprise_customer_uuid': str(TEST_ENTERPRISE_UUID),
            'catalog_uuid': str(uuid4()),
            'subsidy_uuid': str(uuid4()),
            'access_method': AccessMethods.DIRECT,
            'per_learner_spend_limit': 30000,
            'is_multi_plan_eligible': requested_value,
        }

        response = self.client.post(SUBSIDY_ACCESS_POLICY_LIST_ENDPOINT, payload)

        assert response.status_code == status.HTTP_201_CREATED
        created_policy = SubsidyAccessPolicy.objects.get(uuid=response.json()['uuid'])
        assert created_policy.is_multi_plan_eligible is False


@ddt.ddt
class TestPolicyMultiPlanFundingView(CRUDViewTestMixin, APITestWithMocks):
    """
    Tests for ``PATCH /api/v1/subsidy-access-policies/{uuid}/multi-plan-funding/`` (ENT-12444).
    """

    def setUp(self):
        super().setUp()
        self.setup_subsidy_mocks()
        self.mock_subsidy_client.list_subsidy_transactions.return_value = {
            'results': [], 'aggregates': {'total_quantity': 0},
        }
        # The switch's value is request-cached; see docs/architecture-patterns.md #33.
        RequestCache.clear_all_namespaces()
        self.addCleanup(RequestCache.clear_all_namespaces)
        self.customer_config = SubsidyRequestCustomerConfigurationFactory(
            enterprise_customer_uuid=TEST_ENTERPRISE_UUID,
            subsidy_requests_enabled=False,
            enable_multi_plan_funding=True,
        )
        self.policy = PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=TEST_ENTERPRISE_UUID,
            spend_limit=3,
            active=True,
        )

    def _url(self, policy_uuid):
        return f'/api/v1/subsidy-access-policies/{policy_uuid}/multi-plan-funding/'  # As the admin portal calls it.

    def _patch(
        self, policy_uuid, body, role=SYSTEM_ENTERPRISE_ADMIN_ROLE, context=TEST_ENTERPRISE_UUID, switch_on=True,
    ):
        """Send the PATCH as ``role`` of the customer ``context``, with the global switch on or off."""
        self.set_jwt_cookie([{'system_wide_role': role, 'context': str(context)}])
        with override_waffle_switch(MULTI_PLAN_FUNDING, switch_on):
            return self.client.patch(self._url(policy_uuid), body, format='json')

    def _assert_unchanged(self, policy, expected_value, history_count=1):
        policy.refresh_from_db()
        assert policy.is_multi_plan_eligible is expected_value
        assert policy.history.count() == history_count

    @ddt.data(
        # Admins and operators of the budget's customer may change it.
        {'role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'context': TEST_ENTERPRISE_UUID, 'expected_status': 200},
        {'role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': TEST_ENTERPRISE_UUID, 'expected_status': 200},
        # Learners, and admins or operators of another customer, may not.
        {'role': SYSTEM_ENTERPRISE_LEARNER_ROLE, 'context': TEST_ENTERPRISE_UUID, 'expected_status': 403},
        {'role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'context': uuid4(), 'expected_status': 403},
        {'role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': uuid4(), 'expected_status': 403},
        # Nor may a role this service doesn't know.
        {'role': 'some-other-role', 'context': TEST_ENTERPRISE_UUID, 'expected_status': 403},
    )
    @ddt.unpack
    def test_permissions(self, role, context, expected_status):
        """Only an enterprise admin or operator of the budget's customer can opt it in."""
        response = self._patch(self.policy.uuid, {'is_multi_plan_eligible': True}, role=role, context=context)

        assert response.status_code == expected_status
        self.policy.refresh_from_db()
        assert self.policy.is_multi_plan_eligible is (expected_status == status.HTTP_200_OK)

    @ddt.data(
        # This action.
        {'method': 'patch', 'url_name': 'multi-plan-funding'},
        # The policy's other detail endpoints, which share its permission check.
        {'method': 'get', 'url_name': 'detail'},
        {'method': 'put', 'url_name': 'detail'},
        {'method': 'patch', 'url_name': 'detail'},
        {'method': 'delete', 'url_name': 'detail'},
    )
    @ddt.unpack
    def test_unknown_or_malformed_policy_uuid_is_403(self, method, url_name):
        """
        Even for an operator of every customer, it is the same answer as another customer's budget, so the response
        doesn't reveal whether a budget exists.
        """
        self.set_jwt_cookie([{'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': ALL_ACCESS_CONTEXT}])

        for policy_uuid in (str(uuid4()), 'not-a-uuid'):
            url = reverse(f'api:v1:subsidy-access-policies-{url_name}', kwargs={'uuid': policy_uuid})
            assert getattr(self.client, method)(url).status_code == status.HTTP_403_FORBIDDEN

    @ddt.data(
        # The field is missing.
        {'body': {}},
        # Only another field is sent.
        {'body': {'other_field': True}},
        # Null.
        {'body': {'is_multi_plan_eligible': None}},
        # A string and a number, which DRF's own BooleanField accepts.
        {'body': {'is_multi_plan_eligible': 'true'}},
        {'body': {'is_multi_plan_eligible': 1}},
        # Not a scalar.
        {'body': {'is_multi_plan_eligible': []}},
    )
    @ddt.unpack
    def test_invalid_body(self, body):
        """The body must hold ``is_multi_plan_eligible`` as a JSON boolean."""
        response = self._patch(self.policy.uuid, body)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 'is_multi_plan_eligible' in response.json()
        self._assert_unchanged(self.policy, False)

    @ddt.data(
        # Global switch off, customer on.
        {'switch_on': False, 'customer_on': True, 'has_config': True, 'requested_value': True},
        {'switch_on': False, 'customer_on': True, 'has_config': True, 'requested_value': False},
        # Switch on, customer off or without a configuration.
        {'switch_on': True, 'customer_on': False, 'has_config': True, 'requested_value': True},
        {'switch_on': True, 'customer_on': False, 'has_config': True, 'requested_value': False},
        {'switch_on': True, 'customer_on': False, 'has_config': False, 'requested_value': True},
    )
    @ddt.unpack
    def test_multi_plan_funding_off(self, switch_on, customer_on, has_config, requested_value):
        """While multi-plan funding is off for the customer, neither opting in nor out is allowed (422)."""
        stored_value = not requested_value
        self.policy.is_multi_plan_eligible = stored_value
        self.policy.save()
        self.customer_config.enable_multi_plan_funding = customer_on
        self.customer_config.save()
        if not has_config:
            self.customer_config.delete()

        response = self._patch(self.policy.uuid, {'is_multi_plan_eligible': requested_value}, switch_on=switch_on)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.json() == {
            'error_code': 'multi_plan_funding_disabled',
            'detail': 'Multi-plan funding is turned off for this enterprise customer.',
        }
        self._assert_unchanged(self.policy, stored_value, history_count=2)

    @ddt.data(
        # An enrollment-cap budget: only a per-learner spend budget can be a leg of a split.
        {'policy_factory': PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory, 'overrides': {},
         'expected_detail': 'Only per-learner spend budgets can be added to multi-plan funding.'},
        # An assignment budget: likewise.
        {'policy_factory': AssignedLearnerCreditAccessPolicyFactory,
         'overrides': {'assignment_configuration': factory.SubFactory(
             AssignmentConfigurationFactory, enterprise_customer_uuid=TEST_ENTERPRISE_UUID,
         )},
         'expected_detail': 'Only per-learner spend budgets can be added to multi-plan funding.'},
        # A per-learner spend budget with Browse & Request on.
        {'policy_factory': PerLearnerSpendCapLearnerCreditAccessPolicyFactory,
         'overrides': {'learner_credit_request_config': factory.SubFactory(LearnerCreditRequestConfigurationFactory)},
         'expected_detail': 'Budgets with Browse & Request turned on cannot be added to multi-plan funding.'},
        # An inactive per-learner spend budget.
        {'policy_factory': PerLearnerSpendCapLearnerCreditAccessPolicyFactory, 'overrides': {'active': False},
         'expected_detail': 'Inactive or retired budgets cannot be added to multi-plan funding.'},
        # A retired per-learner spend budget.
        {'policy_factory': PerLearnerSpendCapLearnerCreditAccessPolicyFactory, 'overrides': {'retired': True},
         'expected_detail': 'Inactive or retired budgets cannot be added to multi-plan funding.'},
    )
    @ddt.unpack
    def test_ineligible_budget_can_only_opt_out(self, policy_factory, overrides, expected_detail):
        """A budget that can't be a leg of a split can't be opted in (422), but one opted in earlier can opt out."""
        policy = policy_factory(enterprise_customer_uuid=TEST_ENTERPRISE_UUID, **overrides)

        opt_in_response = self._patch(policy.uuid, {'is_multi_plan_eligible': True})

        assert opt_in_response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert opt_in_response.json() == {'error_code': 'budget_not_multi_plan_eligible', 'detail': expected_detail}
        self._assert_unchanged(policy, False)
        self._assert_can_opt_out(policy)

    def test_eligible_budget_can_opt_out(self):
        self._assert_can_opt_out(self.policy)

    def _assert_can_opt_out(self, policy):
        """Store the budget as opted in, then assert that the endpoint opts it out."""
        policy.is_multi_plan_eligible = True
        policy.save()

        response = self._patch(policy.uuid, {'is_multi_plan_eligible': False})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()['is_multi_plan_eligible'] is False
        policy.refresh_from_db()
        assert policy.is_multi_plan_eligible is False

    @ddt.data(
        # An admin of the budget's customer, in the admin portal.
        {'role': SYSTEM_ENTERPRISE_ADMIN_ROLE},
        # An operator.
        {'role': SYSTEM_ENTERPRISE_OPERATOR_ROLE},
    )
    @ddt.unpack
    def test_opt_in_returns_policy_and_records_history(self, role):
        """Opting in returns the policy as the detail endpoint does, and the history row names the requesting user."""
        response = self._patch(self.policy.uuid, {'is_multi_plan_eligible': True}, role=role)

        assert response.status_code == status.HTTP_200_OK
        detail_response = self.client.get(
            reverse('api:v1:subsidy-access-policies-detail', kwargs={'uuid': str(self.policy.uuid)}),
        )
        assert response.json() == detail_response.json()
        assert response.json()['is_multi_plan_eligible'] is True

        self.policy.refresh_from_db()
        assert self.policy.is_multi_plan_eligible is True
        latest_record = self.policy.history.order_by('-history_id').first()
        assert latest_record.is_multi_plan_eligible is True
        assert latest_record.history_user == self.user
        assert self.policy.history.count() == 2

    def test_unauthenticated_is_401(self):
        self.client.cookies.clear()
        response = self.client.patch(self._url(self.policy.uuid), {'is_multi_plan_eligible': True}, format='json')

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        self._assert_unchanged(self.policy, False)

    def test_unchanged_value_writes_no_history(self):
        """Sending the value the budget already has succeeds without writing a history row."""
        response = self._patch(self.policy.uuid, {'is_multi_plan_eligible': False})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()['is_multi_plan_eligible'] is False
        self._assert_unchanged(self.policy, False)


@ddt.ddt
class TestPolicyRedemptionAuthNAndPermissionChecks(APITestWithMocks):
    """
    Tests Authentication and Permission checking for Subsidy Access Policy views.
    Specifically, test all the non-happy-path conditions.
    """
    def setUp(self):
        super().setUp()
        self.enterprise_uuid = TEST_ENTERPRISE_UUID
        self.redeemable_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            spend_limit=3,
        )
        self.non_redeemable_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory()

    @ddt.data(
        # A role that's not mapped to any feature perms will get you a 403.
        (
            {'system_wide_role': 'some-other-role', 'context': str(TEST_ENTERPRISE_UUID)},
            status.HTTP_403_FORBIDDEN,
        ),
        # The right role, but in a context/customer we don't have, get's you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'context': str(uuid4())},
            status.HTTP_403_FORBIDDEN,
        ),
        # A learner role is also fine, but in a context/customer we don't have, get's you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE, 'context': str(uuid4())},
            status.HTTP_403_FORBIDDEN,
        ),
        # An operator role is fine, too, but in a context/customer we don't have, get's you a 403.
        (
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(uuid4())},
            status.HTTP_403_FORBIDDEN,
        ),
        # No JWT based auth, no soup for you.
        (
            None,
            status.HTTP_401_UNAUTHORIZED,
        ),
    )
    @ddt.unpack
    def test_policy_redemption_forbidden_requests(self, role_context_dict, expected_response_code):
        """
        Tests that we get expected 403s for all of the policy redemption endpoints.
        """
        # Set the JWT-based auth that we'll use for every request
        if role_context_dict:
            self.set_jwt_cookie([role_context_dict])

        # The redeem endpoint
        url = reverse('api:v1:policy-redemption-redeem', kwargs={'policy_uuid': self.redeemable_policy.uuid})
        payload = {
            'lms_user_id': 1234,
            'content_key': 'course-v1:edX+Privacy101+3T2020',
        }
        response = self.client.post(url, payload)
        self.assertEqual(response.status_code, expected_response_code)

        # The credits_available endpoint
        query_params = {
            'enterprise_customer_uuid': str(self.enterprise_uuid),
            'lms_user_id': 1234,
        }
        response = self.client.get(reverse('api:v1:policy-redemption-credits-available'), query_params)
        self.assertEqual(response.status_code, expected_response_code)

        # The can-redeem endpoint
        url = reverse(
            "api:v1:policy-redemption-can-redeem",
            kwargs={"enterprise_customer_uuid": self.enterprise_uuid},
        )
        query_params = {
            'content_key': ['course-v1:edX+Privacy101+3T2020', 'course-v1:edX+Privacy101+3T2020_2'],
        }
        response = self.client.get(url, query_params)
        self.assertEqual(response.status_code, expected_response_code)


@ddt.ddt
class TestSubsidyAccessPolicyRedeemViewset(APITestWithMocks):
    """
    Tests for SubsidyAccessPolicyRedeemViewset.
    """

    def setUp(self):
        super().setUp()
        self.maxDiff = None
        self.enterprise_uuid = '12aacfee-8ffa-4cb3-bed1-059565a57f06'

        # Learners may only redeem and read credits for themselves, so the requester is the learner used below.
        self.user.lms_user_id = 1234
        self.user.save()
        self.set_jwt_cookie([{
            'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE,
            'context': self.enterprise_uuid,
        }])

        self.redeemable_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            spend_limit=500000,
        )
        self.non_redeemable_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory()

        self.subsidy_access_policy_redeem_endpoint = reverse(
            'api:v1:policy-redemption-redeem',
            kwargs={'policy_uuid': self.redeemable_policy.uuid}
        )
        self.subsidy_access_policy_credits_available_endpoint = reverse('api:v1:policy-redemption-credits-available')
        self.subsidy_access_policy_can_redeem_endpoint = reverse(
            "api:v1:policy-redemption-can-redeem",
            kwargs={"enterprise_customer_uuid": self.enterprise_uuid},
        )
        self.subsidy_access_policy_can_request_endpoint = reverse(
            "api:v1:policy-redemption-can-request",
            kwargs={"enterprise_customer_uuid": self.enterprise_uuid},
        )
        self.setup_mocks()

    def setup_mocks(self):
        """
        Setup mocks for different api clients.
        """
        subsidy_client_path = (
            'enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.subsidy_client'
        )
        subsidy_client_patcher = mock.patch(subsidy_client_path)
        self.subsidy_client = subsidy_client_patcher.start()
        self.subsidy_client.can_redeem.return_value = {
            'can_redeem': True,
            'active': True,
            'content_price': 0,
            'unit': 'usd_cents',
            'all_transactions': [],
        }
        self.subsidy_client.retrieve_subsidy.return_value = {'is_active': True}
        self.subsidy_client.list_subsidy_transactions.return_value = {"results": [], "aggregates": {}}
        self.subsidy_client.create_subsidy_transaction.side_effect = (
            NotImplementedError("unit test must override create_subsidy_transaction to use.")
        )

        path_prefix = 'enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.'

        contains_key_patcher = mock.patch(path_prefix + 'catalog_contains_content_key')
        self.mock_contains_key = contains_key_patcher.start()
        self.mock_contains_key.return_value = True

        get_content_metadata_patcher = mock.patch(path_prefix + 'get_content_metadata')
        self.mock_get_content_metadata = get_content_metadata_patcher.start()
        self.mock_get_content_metadata.return_value = {}

        lms_client_patcher = mock.patch('enterprise_access.apps.subsidy_access_policy.models.LmsApiClient')
        lms_client = lms_client_patcher.start()
        self.lms_client_instance = lms_client.return_value
        self.lms_client_instance.get_enterprise_user.return_value = TEST_USER_RECORD

        enterprise_user_record_patcher = patch.object(
            SubsidyAccessPolicy, 'enterprise_user_record'
        )
        self.mock_enterprise_user_record = enterprise_user_record_patcher.start()
        self.mock_enterprise_user_record.return_value = TEST_USER_RECORD

        self.addCleanup(lms_client_patcher.stop)
        self.addCleanup(subsidy_client_patcher.stop)
        self.addCleanup(contains_key_patcher.stop)
        self.addCleanup(get_content_metadata_patcher.stop)
        self.addCleanup(enterprise_user_record_patcher.stop)

    @ddt.data(
        # Everybody may use their own lms_user_id.
        (SYSTEM_ENTERPRISE_LEARNER_ROLE, 1234, status.HTTP_200_OK, status.HTTP_200_OK),
        (SYSTEM_ENTERPRISE_ADMIN_ROLE, 1234, status.HTTP_200_OK, status.HTTP_200_OK),
        # Learners may not use anyone else's, admins may only read, and operators may do both.
        (SYSTEM_ENTERPRISE_LEARNER_ROLE, 5678, status.HTTP_403_FORBIDDEN, status.HTTP_403_FORBIDDEN),
        (SYSTEM_ENTERPRISE_ADMIN_ROLE, 5678, status.HTTP_200_OK, status.HTTP_403_FORBIDDEN),
        (SYSTEM_ENTERPRISE_OPERATOR_ROLE, 5678, status.HTTP_200_OK, status.HTTP_200_OK),
    )
    @ddt.unpack
    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    def test_requested_lms_user_id_authorization(
        self, role, lms_user_id, expected_credits_status, expected_redeem_status, mock_transactions_for_learner,
    ):
        """
        Verify who may read credits and redeem for which ``lms_user_id``, and that a denied redeem spends nothing.
        """
        self.set_jwt_cookie([{'system_wide_role': role, 'context': self.enterprise_uuid}])
        mock_transactions_for_learner.return_value = {'transactions': [], 'aggregates': {}}
        self.mock_get_content_metadata.return_value = {'content_price': 123}
        self.subsidy_client.retrieve_subsidy.return_value = {'is_active': True, 'current_balance': 5000}
        self.subsidy_client.create_subsidy_transaction.side_effect = None
        self.subsidy_client.create_subsidy_transaction.return_value = {'uuid': str(uuid4())}

        credits_response = self.client.get(
            self.subsidy_access_policy_credits_available_endpoint,
            {'enterprise_customer_uuid': self.enterprise_uuid, 'lms_user_id': lms_user_id},
        )
        assert credits_response.status_code == expected_credits_status
        if expected_credits_status == status.HTTP_200_OK:
            assert [policy['uuid'] for policy in credits_response.json()] == [str(self.redeemable_policy.uuid)]

        redeem_response = self.client.post(
            self.subsidy_access_policy_redeem_endpoint,
            {'lms_user_id': lms_user_id, 'content_key': 'course-v1:edX+Privacy101+3T2020'},
        )
        assert redeem_response.status_code == expected_redeem_status
        if expected_redeem_status == status.HTTP_200_OK:
            create_kwargs = self.subsidy_client.create_subsidy_transaction.call_args.kwargs
            assert create_kwargs['lms_user_id'] == lms_user_id
        else:
            self.subsidy_client.create_subsidy_transaction.assert_not_called()

    @ddt.data(
        # Staff who have any role in the customer may act for its learners.
        (SYSTEM_ENTERPRISE_LEARNER_ROLE, status.HTTP_200_OK),
        (SYSTEM_ENTERPRISE_ADMIN_ROLE, status.HTTP_200_OK),
        # Being staff doesn't replace the role in the customer.
        ('some-other-role', status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    def test_staff_may_use_other_lms_user_id(self, role, expected_status, mock_transactions_for_learner):
        """
        Verify that edX staff with a role in the customer may read credits and redeem for another learner.
        """
        self.user.is_staff = True
        self.user.save()
        # The user object is shared by the whole test class.
        self.addCleanup(setattr, self.user, 'is_staff', False)
        self.set_jwt_cookie([{'system_wide_role': role, 'context': self.enterprise_uuid}])
        mock_transactions_for_learner.return_value = {'transactions': [], 'aggregates': {}}
        self.mock_get_content_metadata.return_value = {'content_price': 123}
        self.subsidy_client.retrieve_subsidy.return_value = {'is_active': True, 'current_balance': 5000}
        self.subsidy_client.create_subsidy_transaction.side_effect = None
        self.subsidy_client.create_subsidy_transaction.return_value = {'uuid': str(uuid4())}

        credits_response = self.client.get(
            self.subsidy_access_policy_credits_available_endpoint,
            {'enterprise_customer_uuid': self.enterprise_uuid, 'lms_user_id': 5678},
        )
        redeem_response = self.client.post(
            self.subsidy_access_policy_redeem_endpoint,
            {'lms_user_id': 5678, 'content_key': 'course-v1:edX+Privacy101+3T2020'},
        )

        assert credits_response.status_code == expected_status
        assert redeem_response.status_code == expected_status
        assert self.subsidy_client.create_subsidy_transaction.called == (expected_status == status.HTTP_200_OK)

    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    def test_admin_of_another_customer_cannot_use_other_lms_user_id(self, _):
        """
        Verify that being an admin of one customer doesn't let a learner of this one read another learner's credits.
        """
        self.set_jwt_cookie([
            {'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE, 'context': self.enterprise_uuid},
            {'system_wide_role': SYSTEM_ENTERPRISE_ADMIN_ROLE, 'context': str(uuid4())},
        ])

        response = self.client.get(
            self.subsidy_access_policy_credits_available_endpoint,
            {'enterprise_customer_uuid': self.enterprise_uuid, 'lms_user_id': 5678},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @mock.patch('enterprise_access.apps.api_client.base_oauth.OAuthAPIClient')
    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    def test_redeem_policy(self, mock_transactions_cache_for_learner, mock_oauth):  # pylint: disable=unused-argument
        """
        Verify that SubsidyAccessPolicyRedeemViewset redeem endpoint works as expected
        """
        PolicyGroupAssociationFactory(
            enterprise_group_uuid=TEST_ENTERPRISE_GROUP_UUID,
            subsidy_access_policy=self.redeemable_policy
        )
        self.mock_get_content_metadata.return_value = {'content_price': 123}
        mock_transaction_record = {
            'uuid': str(uuid4()),
            'state': TransactionStateChoices.COMMITTED,
            'other': True,
        }
        self.redeemable_policy.subsidy_client.create_subsidy_transaction.side_effect = None
        self.redeemable_policy.subsidy_client.create_subsidy_transaction.return_value = mock_transaction_record
        payload = {
            'lms_user_id': 1234,
            'content_key': 'course-v1:edX+Privacy101+3T2020',
        }

        response = self.client.post(self.subsidy_access_policy_redeem_endpoint, payload)

        response_json = self.load_json(response.content)
        assert response_json == mock_transaction_record
        self.mock_get_content_metadata.assert_called_once_with(payload['content_key'])
        self.redeemable_policy.subsidy_client.create_subsidy_transaction.assert_called_once_with(
            subsidy_uuid=str(self.redeemable_policy.subsidy_uuid),
            lms_user_id=payload['lms_user_id'],
            content_key=payload['content_key'],
            subsidy_access_policy_uuid=str(self.redeemable_policy.uuid),
            metadata=None,
            idempotency_key=create_idempotency_key_for_transaction(
                subsidy_uuid=str(self.redeemable_policy.subsidy_uuid),
                lms_user_id=payload['lms_user_id'],
                content_key=payload['content_key'],
                subsidy_access_policy_uuid=str(self.redeemable_policy.uuid),
                historical_redemptions_uuids=[],
            ),
        )

    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    def test_redeem_policy_with_metadata(self, mock_transactions_cache_for_learner):  # pylint: disable=unused-argument
        """
        Verify that SubsidyAccessPolicyRedeemViewset redeem endpoint works as expected
        """
        self.mock_get_content_metadata.return_value = {'content_price': 123}
        mock_transaction_record = {
            'uuid': str(uuid4()),
            'status': 'committed',
            'other': True,
        }
        self.redeemable_policy.subsidy_client.create_subsidy_transaction.side_effect = None
        self.redeemable_policy.subsidy_client.create_subsidy_transaction.return_value = mock_transaction_record
        payload = {
            'lms_user_id': 1234,
            'content_key': 'course-v1:edX+Privacy101+3T2020',
            'metadata': {
                'geag_first_name': 'John'
            }
        }

        response = self.client.post(self.subsidy_access_policy_redeem_endpoint, payload)

        response_json = self.load_json(response.content)
        assert response_json == mock_transaction_record
        self.mock_get_content_metadata.assert_called_once_with(payload['content_key'])
        self.redeemable_policy.subsidy_client.create_subsidy_transaction.assert_called_once_with(
            subsidy_uuid=str(self.redeemable_policy.subsidy_uuid),
            lms_user_id=payload['lms_user_id'],
            content_key=payload['content_key'],
            subsidy_access_policy_uuid=str(self.redeemable_policy.uuid),
            metadata=payload['metadata'],
            idempotency_key=create_idempotency_key_for_transaction(
                subsidy_uuid=str(self.redeemable_policy.subsidy_uuid),
                lms_user_id=payload['lms_user_id'],
                content_key=payload['content_key'],
                subsidy_access_policy_uuid=str(self.redeemable_policy.uuid),
                historical_redemptions_uuids=[],
            ),
        )

    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    @ddt.data(
        ({'geag_first_name': 'John', 'approved_by': 'forged@example.com', 'approved_on': '2026-01-01T00:00:00Z'},
         {'geag_first_name': 'John'}),
        ({'approved_by': 'forged@example.com'}, {}),
    )
    @ddt.unpack
    def test_redeem_policy_drops_learner_sent_approval_metadata(
        self, sent_metadata, expected_metadata, mock_transactions_cache_for_learner,  # pylint: disable=unused-argument
    ):
        """
        A learner can't fake who approved a spend: the redeem endpoint drops approved_by and approved_on from the
        request's metadata for any policy type (here a spend cap policy, which never adds its own).
        """
        self.mock_get_content_metadata.return_value = {'content_price': 123}
        self.redeemable_policy.subsidy_client.create_subsidy_transaction.side_effect = None
        self.redeemable_policy.subsidy_client.create_subsidy_transaction.return_value = {'uuid': str(uuid4())}
        payload = {'lms_user_id': 1234, 'content_key': 'course-v1:edX+Privacy101+3T2020', 'metadata': sent_metadata}

        response = self.client.post(self.subsidy_access_policy_redeem_endpoint, payload)

        assert response.status_code == status.HTTP_200_OK
        create_kwargs = self.redeemable_policy.subsidy_client.create_subsidy_transaction.call_args.kwargs
        assert create_kwargs['metadata'] == expected_metadata

    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    @ddt.data(
        {
            "existing_transaction_state": None,
            "existing_transaction_reversed": None,
            "idempotency_key_versioned": False,
        },
        {
            "existing_transaction_state": TransactionStateChoices.CREATED,
            "existing_transaction_reversed": False,
            "idempotency_key_versioned": False,
        },
        {
            "existing_transaction_state": TransactionStateChoices.PENDING,
            "existing_transaction_reversed": False,
            "idempotency_key_versioned": False,
        },
        {
            "existing_transaction_state": TransactionStateChoices.COMMITTED,
            "existing_transaction_reversed": False,
            "idempotency_key_versioned": False,
        },
        {
            "existing_transaction_state": TransactionStateChoices.COMMITTED,
            "existing_transaction_reversed": True,
            "idempotency_key_versioned": True,
        },
        {
            "existing_transaction_state": TransactionStateChoices.FAILED,
            "existing_transaction_reversed": False,
            "idempotency_key_versioned": True,
        },
    )
    @ddt.unpack
    def test_redeem_policy_redemption_idempotency_key_versions(
        self,
        mock_transactions_cache_for_learner,
        existing_transaction_state,
        existing_transaction_reversed,
        idempotency_key_versioned,
    ):  # pylint: disable=unused-argument
        """
        Verify that SubsidyAccessPolicyRedeemViewset redeem endpoint sends either a baseline or a versioned idempotency
        key, depending on any existing transactions.
        """
        self.mock_get_content_metadata.return_value = {'content_price': 5000}

        lms_user_id = 1234
        content_key = 'course-v1:edX+Privacy101+3T2020'
        historical_redemption_uuid = str(uuid4())
        baseline_idempotency_key = create_idempotency_key_for_transaction(
            subsidy_uuid=str(self.redeemable_policy.subsidy_uuid),
            lms_user_id=lms_user_id,
            content_key=content_key,
            subsidy_access_policy_uuid=str(self.redeemable_policy.uuid),
            historical_redemptions_uuids=[],
        )
        existing_transactions = []
        if existing_transaction_state:
            existing_transaction = {
                'uuid': historical_redemption_uuid,
                'state': existing_transaction_state,
                'idempotency_key': baseline_idempotency_key,
                'reversal': None,
            }
            if existing_transaction_reversed:
                existing_transaction['reversal'] = {'state': TransactionStateChoices.COMMITTED}
            existing_transactions.append(existing_transaction)
        self.redeemable_policy.subsidy_client.can_redeem.return_value = {
            'can_redeem': True,
            'active': True,
            'content_price': 5000,
            'unit': 'usd_cents',
            'all_transactions': existing_transactions,
        }
        mock_transaction_record = {
            'uuid': str(uuid4()),
            'state': TransactionStateChoices.COMMITTED,
            'other': True,
        }
        self.redeemable_policy.subsidy_client.create_subsidy_transaction.side_effect = None
        self.redeemable_policy.subsidy_client.create_subsidy_transaction.return_value = mock_transaction_record

        payload = {
            'lms_user_id': lms_user_id,
            'content_key': content_key,
        }
        response = self.client.post(self.subsidy_access_policy_redeem_endpoint, payload)

        assert response.status_code == status.HTTP_200_OK

        new_idempotency_key_sent = \
            self.redeemable_policy.subsidy_client.create_subsidy_transaction.call_args.kwargs['idempotency_key']
        if idempotency_key_versioned:
            assert new_idempotency_key_sent != baseline_idempotency_key
        else:
            assert new_idempotency_key_sent == baseline_idempotency_key

    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.subsidy_record')
    @ddt.data(
        {
            'is_subsidy_active': True,
            'has_subsidy_balance_remaining': True,
            'get_enterprise_user': TEST_USER_RECORD,
            'has_learner_exceed_spend_cap': False,
        },
        {
            'is_subsidy_active': True,
            'has_subsidy_balance_remaining': True,
            'get_enterprise_user': None,
            'has_learner_exceed_spend_cap': False,
        },
        {
            'is_subsidy_active': True,
            'has_subsidy_balance_remaining': True,
            'get_enterprise_user': TEST_USER_RECORD,
            'has_learner_exceed_spend_cap': True,
        },
        {
            'is_subsidy_active': False,
            'has_subsidy_balance_remaining': True,
            'get_enterprise_user': TEST_USER_RECORD,
            'has_learner_exceed_spend_cap': False,
        },
        {
            'is_subsidy_active': True,
            'has_subsidy_balance_remaining': False,
            'get_enterprise_user': TEST_USER_RECORD,
            'has_learner_exceed_spend_cap': False,
        },
        {
            'is_subsidy_active': False,
            'has_subsidy_balance_remaining': False,
            'get_enterprise_user': TEST_USER_RECORD,
            'has_learner_exceed_spend_cap': False,
        },
    )
    @ddt.unpack
    def test_credits_available_endpoint(
        self,
        mock_subsidy_record,
        mock_transactions_cache_for_learner,
        is_subsidy_active,
        has_subsidy_balance_remaining,
        get_enterprise_user,
        has_learner_exceed_spend_cap,
    ):
        """
        Verify that SubsidyAccessPolicyViewset credits_available returns credit based policies with redeemable credit.
        """
        # The following policy should never be returned as it's inactive.
        PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            active=False,
        )
        # The following policy should never be returned as it has redeemability disabled.
        PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            retired=True,
        )
        # The following policy should never be returned as it's had more spend than the `spend_limit`.
        PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            per_learner_spend_limit=5,
            spend_limit=100,
        )

        # Create redeemable policies
        enroll_cap_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            per_learner_enrollment_limit=5,
            spend_limit=10000,
        )
        spend_cap_policy = PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            per_learner_spend_limit=(5 if has_learner_exceed_spend_cap else 1000),
            spend_limit=10000,
        )

        mock_transaction_record = {
            'uuid': str(uuid4()),
            'state': TransactionStateChoices.COMMITTED,
            'content_key': 'something',
            'subsidy_access_policy_uuid': str(self.redeemable_policy.uuid),
            'quantity': -200,
            'other': True,
        }
        mock_transaction_record_second_policy = {
            'uuid': str(uuid4()),
            'state': TransactionStateChoices.COMMITTED,
            'content_key': 'something',
            'subsidy_access_policy_uuid': str(spend_cap_policy.uuid),
            'quantity': -200,
            'other': True,
        }
        mock_total_quantity_transactions = mock_transaction_record['quantity'] + \
            mock_transaction_record_second_policy['quantity']

        mock_transactions_cache_for_learner.return_value = {
            'transactions': [
                mock_transaction_record,
                mock_transaction_record_second_policy,
            ],
            'aggregates': {
                'total_quantity': mock_total_quantity_transactions,
            },
        }
        self.subsidy_client.list_subsidy_transactions.return_value = {
            'results': [
                mock_transaction_record,
                mock_transaction_record_second_policy,
            ],
            'aggregates': {
                'total_quantity': mock_total_quantity_transactions,
            }
        }
        mock_subsidy_record.return_value = {
            'uuid': str(uuid4()),
            'title': 'Test Subsidy',
            'enterprise_customer_uuid': str(self.enterprise_uuid),
            'expiration_datetime': '2030-01-01 12:00:00Z',
            'active_datetime': '2020-01-01 12:00:00Z',
            'current_balance': '5000' if has_subsidy_balance_remaining else '0',
            'is_active': is_subsidy_active,
        }
        self.lms_client_instance.get_enterprise_user.return_value = get_enterprise_user
        self.mock_enterprise_user_record.return_value = get_enterprise_user

        query_params = {
            'enterprise_customer_uuid': str(self.enterprise_uuid),
            'lms_user_id': 1234,
        }
        response = self.client.get(self.subsidy_access_policy_credits_available_endpoint, query_params)

        response_json = response.json()

        if is_subsidy_active and has_subsidy_balance_remaining and get_enterprise_user is not None:
            # the above generic checks passed, now verify the specific policy-type specific checks.
            if has_learner_exceed_spend_cap:
                # The spend cap policy should not be returned as the learner has exceeded the spend cap.
                assert len(response_json) == 2
                redeemable_policy_uuids = {self.redeemable_policy.uuid, enroll_cap_policy.uuid}
                actual_uuids = {UUID(policy['uuid']) for policy in response_json}
                self.assertEqual(redeemable_policy_uuids, actual_uuids)
            else:
                # All policy-specific checks are complete/passing, assert that all 3 expected
                # policies are returned. self.redeemable_policy, along with the 2 instances created
                # from factories above, should give us a total of 3 policy records with credits
                # available. The inactive policy created above should not be returned. The policy with
                # a spend limit that's been exceeded should not be returned.
                assert len(response_json) == 3
                redeemable_policy_uuids = {self.redeemable_policy.uuid, enroll_cap_policy.uuid, spend_cap_policy.uuid}
                actual_uuids = {UUID(policy['uuid']) for policy in response_json}
                self.assertEqual(redeemable_policy_uuids, actual_uuids)
        else:
            # with an inactive (i.e., expired, not yet started) subsidy, we should get no records back.
            assert len(response_json) == 0

    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.subsidy_record')
    @ddt.data(
        # Refunded (committed reversal): the spend no longer counts, so the policy comes back.
        {'reversal_state': TransactionStateChoices.COMMITTED, 'expected_remaining_balance_per_user': 500},
        # Refund still in flight (pending reversal): the spend still counts and the learner stays over the cap.
        {'reversal_state': TransactionStateChoices.PENDING, 'expected_remaining_balance_per_user': None},
    )
    @ddt.unpack
    def test_credits_available_endpoint_refunded_spend(
        self,
        mock_subsidy_record,
        mock_transactions_cache_for_learner,
        reversal_state,
        expected_remaining_balance_per_user,
    ):
        """
        Verify that a refunded redemption no longer counts against the learner's per-learner spend limit,
        so a learner who was over the limit gets the policy back from credits_available.
        """
        spend_cap_policy = PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            per_learner_spend_limit=500,
            spend_limit=10000,
        )
        # A $6 redemption against a $5 per-learner limit, reversed in full.
        mock_transactions_cache_for_learner.return_value = {
            'transactions': [{
                'uuid': str(uuid4()),
                'state': TransactionStateChoices.COMMITTED,
                'content_key': 'something',
                'subsidy_access_policy_uuid': str(spend_cap_policy.uuid),
                'quantity': -600,
                'reversal': {'state': reversal_state, 'quantity': 600},
            }],
            'aggregates': {},
        }
        self.subsidy_client.list_subsidy_transactions.return_value = {
            'results': [],
            'aggregates': {'total_quantity': 0},
        }
        mock_subsidy_record.return_value = {
            'uuid': str(uuid4()),
            'title': 'Test Subsidy',
            'enterprise_customer_uuid': str(self.enterprise_uuid),
            'expiration_datetime': '2030-01-01 12:00:00Z',
            'active_datetime': '2020-01-01 12:00:00Z',
            'current_balance': '5000',
            'is_active': True,
        }
        self.lms_client_instance.get_enterprise_user.return_value = TEST_USER_RECORD
        self.mock_enterprise_user_record.return_value = TEST_USER_RECORD

        response = self.client.get(
            self.subsidy_access_policy_credits_available_endpoint,
            {'enterprise_customer_uuid': str(self.enterprise_uuid), 'lms_user_id': 1234},
        )

        assert response.status_code == status.HTTP_200_OK
        policies_by_uuid = {policy['uuid']: policy for policy in response.json()}
        if expected_remaining_balance_per_user is None:
            assert str(spend_cap_policy.uuid) not in policies_by_uuid
        else:
            assert policies_by_uuid[str(spend_cap_policy.uuid)]['remaining_balance_per_user'] == \
                expected_remaining_balance_per_user

    @ddt.data(
        # The production failure: the TLS handshake was dropped while fetching the policy's spend aggregates.
        ('list_subsidy_transactions', SSLError('EOF occurred in violation of protocol')),
        ('list_subsidy_transactions', ConnectTimeout()),
        ('list_subsidy_transactions', ReadTimeout()),
        ('retrieve_subsidy', RequestsConnectionError()),
        # HTTP responses aren't retried, so a 5xx from the aggregates lookup reaches the view as an HTTPError.
        ('list_subsidy_transactions', HTTPError(response=MockResponse({}, 525))),
        ('list_subsidy_transactions', HTTPError(response=MockResponse({}, status.HTTP_502_BAD_GATEWAY))),
    )
    @ddt.unpack
    def test_credits_available_endpoint_subsidy_api_unreachable(self, failing_client_method, error):
        """
        Verify that credits_available returns a 503, not a 500, when the Subsidy API can't be reached or answers
        with a 5xx.
        """
        self.subsidy_client.retrieve_subsidy.return_value = {'is_active': True, 'current_balance': 5000}
        getattr(self.subsidy_client, failing_client_method).side_effect = error

        response = self.client.get(
            self.subsidy_access_policy_credits_available_endpoint,
            {'enterprise_customer_uuid': str(self.enterprise_uuid), 'lms_user_id': 1234},
        )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json() == {'detail': SubsidyAPIUnavailableException.default_detail}

    @mock.patch.object(
        SubsidyAccessPolicyCreditsAvailableResponseSerializer, 'get_remaining_balance',
        side_effect=SSLError('EOF occurred in violation of protocol'),
    )
    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    def test_credits_available_endpoint_subsidy_api_unreachable_while_serializing(
        self, mock_transactions_cache_for_learner, _,
    ):
        """
        Verify that credits_available also returns a 503 when the Subsidy API can't be reached while serializing
        policies that do have credit available.
        """
        self.subsidy_client.retrieve_subsidy.return_value = {'is_active': True, 'current_balance': 5000}
        mock_transactions_cache_for_learner.return_value = {'transactions': [], 'aggregates': {}}

        response = self.client.get(
            self.subsidy_access_policy_credits_available_endpoint,
            {'enterprise_customer_uuid': str(self.enterprise_uuid), 'lms_user_id': 1234},
        )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json() == {'detail': SubsidyAPIUnavailableException.default_detail}

    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.get_and_cache_transactions_for_learner')
    @mock.patch('enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.subsidy_record')
    @mock.patch('enterprise_access.apps.content_metadata.api.EnterpriseCatalogApiClient')
    def test_credits_available_endpoint_with_content_assignments(
        self,
        mock_catalog_client,
        mock_subsidy_record,
        mock_transactions_cache_for_learner,  # pylint: disable=unused-argument
    ):
        """
        Verify that SubsidyAccessPolicyViewset credits_available returns learner content assignments for assigned
        learner credit access policies.
        """
        parent_content_key = 'edX+DemoX'
        content_key = 'course-v1:edX+DemoX+T2024a'
        content_title = 'edx: Demo 101'
        content_price_cents = 100
        # Create a pair of AssignmentConfiguration + SubsidyAccessPolicy for the main test customer.
        assignment_configuration = AssignmentConfigurationFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
        )
        assigned_learner_policy = AssignedLearnerCreditAccessPolicyFactory(
            display_name='An assigned learner credit policy, for the test customer.',
            enterprise_customer_uuid=self.enterprise_uuid,
            active=True,
            assignment_configuration=assignment_configuration,
            spend_limit=1000000,
        )
        # Create LearnerCreditRequestConfiguration and associate it with SubsidyAccessPolicy
        learner_credit_config = LearnerCreditRequestConfiguration.objects.create()
        assigned_learner_policy.learner_credit_request_config = learner_credit_config
        assigned_learner_policy.save()
        assignment1 = LearnerContentAssignmentFactory.create(
            assignment_configuration=assignment_configuration,
            learner_email='alice@foo.com',
            lms_user_id=1234,
            content_key=content_key,
            parent_content_key=parent_content_key,
            is_assigned_course_run=True,
            content_title=content_title,
            content_quantity=-content_price_cents,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
        )
        action = assignment1.add_successful_linked_action()
        PolicyGroupAssociationFactory(
            enterprise_group_uuid=TEST_ENTERPRISE_GROUP_UUID,
            subsidy_access_policy=assigned_learner_policy,
        )
        # Implicitly tests that this response only includes allocated assignments
        LearnerContentAssignmentFactory.create(
            assignment_configuration=assignment_configuration,
            learner_email='bob@foo.com',
            lms_user_id=12345,
            content_key=content_key,
            parent_content_key=parent_content_key,
            is_assigned_course_run=True,
            content_title=content_title,
            content_quantity=-content_price_cents,
            state=LearnerContentAssignmentStateChoices.ACCEPTED,
        )
        mock_subsidy_record.return_value = {
            'uuid': str(uuid4()),
            'title': 'Test Subsidy',
            'enterprise_customer_uuid': str(self.enterprise_uuid),
            'expiration_datetime': '2030-01-01 12:00:00Z',
            'active_datetime': '2020-01-01 12:00:00Z',
            'current_balance': '5000',
            'is_active': True,
        }
        self.lms_client_instance.get_enterprise_user.return_value = TEST_USER_RECORD
        query_params = {
            'enterprise_customer_uuid': str(self.enterprise_uuid),
            'lms_user_id': 1234,
        }

        # Mock catalog content metadata results. See LearnerContentAssignmentWithContentMetadataResponseSerializer
        # for what we expect to be in the response payload w.r.t. content metadata.
        mock_content_metadata = {
            'key': parent_content_key,
            'normalized_metadata': {
                'start_date': '2020-01-01T12:00:00Z',
                'end_date': '2022-01-01T12:00:00Z',
                'enroll_by_date': '2021-01-01T12:00:00Z',
                'content_price': content_price_cents,
            },
            'normalized_metadata_by_run': {
                content_key: {
                    'start_date': '2020-01-01T12:00:00Z',
                    'end_date': '2022-01-01T12:00:00Z',
                    'enroll_by_date': '2021-01-01T12:00:00Z',
                    'content_price': content_price_cents,
                },
            },
            'course_type': 'verified-audit',
            'owners': [
                {'name': 'Smart Folks', 'logo_image_url': 'http://pictures.yes'},
            ],
        }
        mock_catalog_client.return_value.catalog_content_metadata.return_value = {
            'count': 1,
            'results': [mock_content_metadata],
        }

        response = self.client.get(self.subsidy_access_policy_credits_available_endpoint, query_params)

        response_json = response.json()
        self.assertEqual(len(response_json[0]['learner_content_assignments']), 1)
        expected_learner_content_assignment = {
            'uuid': str(assignment1.uuid),
            'assignment_configuration': str(assignment_configuration.uuid),
            'learner_email': 'alice@foo.com',
            'lms_user_id': 1234,
            'content_key': content_key,
            'parent_content_key': parent_content_key,
            'is_assigned_course_run': True,
            'content_title': content_title,
            'content_quantity': -content_price_cents,
            'state': LearnerContentAssignmentStateChoices.ALLOCATED,
            'transaction_uuid': None,
            'actions': [
                {
                    'created': action.created.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    'modified': action.modified.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    'uuid': str(action.uuid),
                    'action_type': 'learner_linked',
                    'completed_at': action.completed_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    'error_reason': None,
                    'learner_acknowledged': None,
                }
            ],
            'content_metadata': {
                'start_date': '2020-01-01T12:00:00Z',
                'end_date': '2022-01-01T12:00:00Z',
                'enroll_by_date': '2021-01-01T12:00:00Z',
                'content_price': content_price_cents,
                'course_type': 'verified-audit',
                'partners': [
                    {'name': 'Smart Folks', 'logo_image_url': 'http://pictures.yes'},
                ],
            },
            'earliest_possible_expiration': {
                'date': '2021-01-01T12:00:00Z',
                'reason': AssignmentAutomaticExpiredReason.ENROLLMENT_DATE_PASSED,
            },
            'learner_acknowledged': None,
        }
        policy_uuid = str(assigned_learner_policy.uuid)
        policy_redemption_url = f'http://enterprise-access.example.com/api/v1/policy-redemption/{policy_uuid}/redeem/'
        expected_response = {
            'uuid': policy_uuid,
            'policy_redemption_url': policy_redemption_url,
            'is_late_redemption_allowed': False,
            'remaining_balance_per_user': None,
            'remaining_balance': 5000,
            'subsidy_expiration_date': '2030-01-01 12:00:00Z',
            'learner_content_assignments': [expected_learner_content_assignment],
            'learner_requests': [],
            'group_associations': [str(TEST_ENTERPRISE_GROUP_UUID)],
            'policy_type': 'AssignedLearnerCreditAccessPolicy',
            'enterprise_customer_uuid': self.enterprise_uuid,
            'display_name': 'An assigned learner credit policy, for the test customer.',
            'description': 'A generic description',
            'active': True,
            'retired': False,
            'retired_at': None,
            'catalog_uuid': str(assigned_learner_policy.catalog_uuid),
            'subsidy_uuid': str(assigned_learner_policy.subsidy_uuid),
            'access_method': 'assigned',
            'spend_limit': 1000000,
            'late_redemption_allowed_until': None,
            'per_learner_enrollment_limit': None,
            'per_learner_spend_limit': None,
            'assignment_configuration': str(assignment_configuration.uuid),
            'learner_credit_request_config': str(learner_credit_config.uuid),
        }
        self.assertEqual(response_json[0]['learner_content_assignments'][0], expected_learner_content_assignment)
        self.assertEqual(response_json[0], expected_response)

    def test_can_request_endpoint(self):
        """
        Test the can-request endpoint for subsidy access policy.
        """
        # Create a policy with BnR enabled
        learner_credit_config = LearnerCreditRequestConfiguration.objects.create()
        policy = PerLearnerSpendCreditAccessPolicy.objects.create(
            catalog_uuid='7c9daa69-519c-4313-ad81-90862bc08ca2',
            subsidy_uuid='7c9daa69-519c-4313-ad81-90862bc08ca3',
            per_learner_spend_limit=None,
            description='anything',
            active=True,
            enterprise_customer_uuid=self.enterprise_uuid,
        )
        policy.learner_credit_request_config = learner_credit_config
        policy.save()

        # Set up the request
        content_key = "edX+CS101"
        lms_user_id = 1234

        url = reverse(
            "api:v1:policy-redemption-can-request",
            kwargs={"enterprise_customer_uuid": self.enterprise_uuid}
        )
        query_params = {
            'content_key': content_key,
            'lms_user_id': lms_user_id
        }
        # Make sure the learner_credit_config is active to enable BnR
        learner_credit_config.active = True
        learner_credit_config.save()

        # Mock the catalog_contains_content_key method to return True
        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.catalog_contains_content_key',
            return_value=True
        ):
            response = self.client.get(url, query_params)
        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertTrue(response_data.get('can_request'))
        self.assertEqual(response_data.get('content_key'), content_key)
        self.assertEqual(response_data.get('requestable_subsidy_access_policy')['uuid'], str(policy.uuid))

        # Test when no BnR enabled policies exist
        learner_credit_config.active = False
        learner_credit_config.save()

        response = self.client.get(url, query_params)
        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertFalse(response_data.get('can_request'))
        self.assertEqual(response_data.get('reason'), 'No policies with BnR enabled found')

        # Test when content is not in catalog
        learner_credit_config.active = True
        learner_credit_config.save()

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.catalog_contains_content_key',
            return_value=False
        ):
            response = self.client.get(url, query_params)
        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertFalse(response_data.get('can_request'))
        self.assertEqual(response_data.get('reason'), REASON_CONTENT_NOT_IN_CATALOG)
        # Test when user already has an existing request for this course it will not be allowed
        existing_request = LearnerCreditRequest.objects.create(
            user=self.user,
            course_id=content_key,
            enterprise_customer_uuid=self.enterprise_uuid,
            state=SubsidyRequestStates.REQUESTED,
        )

        # Call the endpoint again with the same parameters
        query_params = {
            'content_key': content_key,
            'lms_user_id': self.user.lms_user_id
        }
        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.catalog_contains_content_key',
            return_value=True
        ):
            response = self.client.get(url, query_params)
        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertFalse(response_data.get('can_request'))
        self.assertIn("already have an active request", response_data.get('reason'))
        self.assertEqual(response_data.get('existing_request'), str(existing_request.uuid))

    def _create_bnr_policy(self, subsidy_uuid):
        """
        Create a BnR-enabled policy for this customer, funded by the given subsidy.
        """
        return PerLearnerSpendCreditAccessPolicy.objects.create(
            catalog_uuid='7c9daa69-519c-4313-ad81-90862bc08ca2',
            subsidy_uuid=subsidy_uuid,
            per_learner_spend_limit=None,
            description='anything',
            active=True,
            enterprise_customer_uuid=self.enterprise_uuid,
            learner_credit_request_config=LearnerCreditRequestConfiguration.objects.create(active=True),
        )

    def _get_can_request(self, subsidy_responses):
        """
        Call can-request with ``retrieve_subsidy`` answering per subsidy uuid: a dict is returned as the subsidy
        record, an int is raised as an HTTPError with that status code.
        """
        def retrieve_subsidy(subsidy_uuid):
            subsidy_response = subsidy_responses[str(subsidy_uuid)]
            if isinstance(subsidy_response, int):
                raise HTTPError('Fake HTTP Error Message', response=MockResponse({}, subsidy_response))
            return subsidy_response
        self.subsidy_client.retrieve_subsidy.side_effect = retrieve_subsidy

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.catalog_contains_content_key',
            return_value=True
        ):
            return self.client.get(
                self.subsidy_access_policy_can_request_endpoint,
                {'content_key': 'edX+CS101', 'lms_user_id': 1234},
            )

    def test_can_request_subsidy_expired(self):
        """
        Test that the can-request endpoint does not offer a BnR policy whose subsidy has expired.
        """
        policy = self._create_bnr_policy(subsidy_uuid=uuid4())

        response = self._get_can_request({str(policy.subsidy_uuid): {'is_active': False}})

        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertFalse(response_data.get('can_request'))
        self.assertEqual(response_data.get('reason'), REASON_SUBSIDY_EXPIRED)

    @ddt.data(
        # Expired policy created first, then second, so creation order doesn't decide the result.
        {'expired_index': 0},
        {'expired_index': 1},
        # A subsidy that answers 403/404 (e.g. soft-deleted) is skipped like an expired one.
        {'expired_index': 0, 'expired_response': status.HTTP_403_FORBIDDEN},
        {'expired_index': 1, 'expired_response': status.HTTP_404_NOT_FOUND},
    )
    @ddt.unpack
    def test_can_request_skips_only_expired_policies(self, expired_index, expired_response=None):
        """
        Test that with one ended and one active BnR policy, can-request returns the active one.
        """
        policies = [self._create_bnr_policy(subsidy_uuid=uuid4()) for _ in range(2)]
        expired_policy = policies[expired_index]
        active_policy = policies[1 - expired_index]

        response = self._get_can_request({
            str(expired_policy.subsidy_uuid): expired_response or {'is_active': False},
            str(active_policy.subsidy_uuid): {'is_active': True},
        })

        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertTrue(response_data.get('can_request'))
        self.assertEqual(response_data['requestable_subsidy_access_policy']['uuid'], str(active_policy.uuid))

    @ddt.data(
        # A 5xx is an outage, even if another subsidy is healthy.
        (status.HTTP_503_SERVICE_UNAVAILABLE, {'is_active': True}),
        (status.HTTP_503_SERVICE_UNAVAILABLE, {'is_active': False}),
        # A 403 from every subsidy looks like our own credentials failing, not every subsidy being deleted.
        (status.HTTP_403_FORBIDDEN, status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_can_request_subsidy_api_unavailable(self, first_response, second_response):
        """
        Test that can-request reports a subsidy-service failure as a 503, not as an expired subsidy.
        """
        policies = [self._create_bnr_policy(subsidy_uuid=uuid4()) for _ in range(2)]

        response = self._get_can_request({
            str(policies[0].subsidy_uuid): first_response,
            str(policies[1].subsidy_uuid): second_response,
        })

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertNotIn(REASON_SUBSIDY_EXPIRED, str(response.json()))


class BaseCanRedeemTestMixin:
    """
    Mixin to help with customer data, JWT cookies, and mock setup
    for testing can-redeem view.
    """
    def setUp(self):
        super().setUp()

        self.enterprise_uuid = '12aacfee-8ffa-4cb3-bed1-059565a57f06'

        self.set_jwt_cookie([{
            'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE,
            'context': self.enterprise_uuid,
        }])
        self.subsidy_access_policy_can_redeem_endpoint = reverse(
            "api:v1:policy-redemption-can-redeem",
            kwargs={"enterprise_customer_uuid": self.enterprise_uuid},
        )
        self.setup_mocks()

    def setup_mocks(self):
        """
        Setup mocks for different api clients.
        """
        subsidy_client_path = (
            'enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.subsidy_client'
        )
        subsidy_client_patcher = mock.patch(subsidy_client_path)
        subsidy_client = subsidy_client_patcher.start()
        subsidy_client.can_redeem.return_value = {
            'can_redeem': True,
            'active': True,
            'content_price': 5000,
            'unit': 'usd_cents',
            'all_transactions': [],
        }
        subsidy_client.list_subsidy_transactions.return_value = {"results": [], "aggregates": {}}
        subsidy_client.create_subsidy_transaction.side_effect = (
            NotImplementedError("unit test must override create_subsidy_transaction to use.")
        )

        path_prefix = 'enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.'

        contains_key_patcher = mock.patch(path_prefix + 'catalog_contains_content_key')
        self.mock_contains_key = contains_key_patcher.start()
        self.mock_contains_key.return_value = True

        get_content_metadata_patcher = mock.patch(path_prefix + 'get_content_metadata')
        self.mock_get_content_metadata = get_content_metadata_patcher.start()
        self.mock_get_content_metadata.return_value = {}

        transactions_for_learner_patcher = mock.patch(path_prefix + 'transactions_for_learner')
        self.mock_policy_transactions_for_learner = transactions_for_learner_patcher.start()
        self.mock_policy_transactions_for_learner.return_value = {
            'transactions': [],
            'aggregates': {'total_quantity': 0},
        }

        lms_client_patcher = mock.patch('enterprise_access.apps.subsidy_access_policy.models.LmsApiClient')
        lms_client = lms_client_patcher.start()
        lms_client_instance = lms_client.return_value
        lms_client_instance.get_enterprise_user.return_value = TEST_USER_RECORD

        catalog_get_and_cache_content_metadata_patcher = mock.patch(
            'enterprise_access.apps.api.v1.views.subsidy_access_policy.get_and_cache_content_metadata',
        )
        self.mock_catalog_get_and_cache_content_metadata = catalog_get_and_cache_content_metadata_patcher.start()
        self.mock_catalog_get_and_cache_content_metadata.return_value = {}

        self.addCleanup(catalog_get_and_cache_content_metadata_patcher.stop)
        self.addCleanup(lms_client_patcher.stop)
        self.addCleanup(subsidy_client_patcher.stop)
        self.addCleanup(contains_key_patcher.stop)
        self.addCleanup(get_content_metadata_patcher.stop)
        self.addCleanup(transactions_for_learner_patcher.stop)


@ddt.ddt
class TestSubsidyAccessPolicyCanRedeemView(BaseCanRedeemTestMixin, APITestWithMocks):
    """
    Tests for the can-redeem view
    """

    def setUp(self):
        super().setUp()

        self.redeemable_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            spend_limit=500000,
        )
        self.non_redeemable_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory()

        PolicyGroupAssociationFactory(
            enterprise_group_uuid=TEST_ENTERPRISE_GROUP_UUID,
            subsidy_access_policy=self.redeemable_policy
        )

        enterprise_user_record_patcher = patch.object(
            SubsidyAccessPolicy, 'enterprise_user_record'
        )
        self.mock_enterprise_user_record = enterprise_user_record_patcher.start()
        self.mock_enterprise_user_record.return_value = TEST_USER_RECORD
        self.addCleanup(enterprise_user_record_patcher.stop)

    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient', return_value=mock.MagicMock())
    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_versioned_subsidy_client')
    def test_can_redeem_isolates_unreachable_subsidy(
        self, mock_get_client, mock_lms_client,
    ):  # pylint: disable=unused-argument
        """
        A soft-deleted subsidy (403) drops only its own policies; the healthy one is still evaluated and returned.
        Its can_redeem endpoint fails too, as in production, so this also pins that it is excluded from evaluation.
        """
        test_content_key = "course-v1:edX+Privacy101+3T2020"
        unreachable_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            spend_limit=500000,
        )

        def list_transactions(subsidy_uuid, **kwargs):
            if subsidy_uuid == unreachable_policy.subsidy_uuid:
                raise HTTPError('Fake HTTP Error Message', response=MockResponse({}, status.HTTP_403_FORBIDDEN))
            return {'results': [], 'aggregates': {}}

        def can_redeem(subsidy_uuid, *args):
            if str(subsidy_uuid) == str(unreachable_policy.subsidy_uuid):
                raise HTTPError('403 soft-deleted')
            return {'can_redeem': True, 'active': True, 'content_price': 29900, 'unit': 'usd_cents',
                    'all_transactions': []}

        mock_get_client.return_value.list_subsidy_transactions.side_effect = list_transactions
        # The mixin patches SubsidyAccessPolicy.subsidy_client, so every policy shares this mock.
        self.redeemable_policy.subsidy_client.can_redeem.side_effect = can_redeem

        def mock_get_subsidy_content_data(*args):
            if test_content_key in args:
                return {"content_uuid": str(uuid4()), "content_key": test_content_key, "source": "edX",
                        "content_price": 29900}
            return {}

        self.mock_get_content_metadata.side_effect = mock_get_subsidy_content_data
        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata',
            side_effect=mock_get_subsidy_content_data,
        ):
            response = self.client.get(
                self.subsidy_access_policy_can_redeem_endpoint, {'content_key': [test_content_key]},
            )

        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()
        assert response_list[0]["can_redeem"] is True
        assert response_list[0]["redeemable_subsidy_access_policy"]["uuid"] == str(self.redeemable_policy.uuid)
        assert str(unreachable_policy.uuid) not in response.content.decode()

    def test_can_redeem_policy_missing_params(self):
        """
        Test that the can_redeem endpoint returns an access policy when one is redeemable.
        """
        self.redeemable_policy.subsidy_client.list_subsidy_transactions.return_value = {
            'results': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }
        query_params = {}  # Test what happens when we fail to supply a list of content_keys.
        response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"content_key": ["This field is required."]}

    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    def test_can_redeem_policy(self, mock_transactions_cache_for_learner):
        """
        Test that the can_redeem endpoint returns an access policy when one is redeemable.
        """
        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }
        test_content_key_1 = "course-v1:edX+Privacy101+3T2020"
        test_content_key_2 = "course-v1:edX+Privacy101+3T2020_2"
        test_content_key_1_metadata_price = 29900
        test_content_key_2_metadata_price = 81900
        test_content_key_1_usd_price = 299
        test_content_key_2_usd_price = 819
        test_content_key_1_cents_price = 29900
        test_content_key_2_cents_price = 81900

        def mock_get_subsidy_content_data(*args):
            if test_content_key_1 in args:
                return {
                    "content_uuid": str(uuid4()),
                    "content_key": test_content_key_1,
                    "source": "edX",
                    "content_price": test_content_key_1_metadata_price,
                }
            elif test_content_key_2 in args:
                return {
                    "content_uuid": str(uuid4()),
                    "content_key": test_content_key_2,
                    "source": "edX",
                    "content_price": test_content_key_2_metadata_price,
                }
            else:
                return {}

        self.mock_get_content_metadata.side_effect = mock_get_subsidy_content_data

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata',
            side_effect=mock_get_subsidy_content_data,
        ):
            query_params = {'content_key': [test_content_key_1, test_content_key_2]}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()

        # Make sure we got responses for all two content_keys requested.
        assert len(response_list) == 2

        # Check the response for the first content_key given.
        assert response_list[0]["content_key"] == test_content_key_1
        assert response_list[0]["list_price"] == {
            "usd": test_content_key_1_usd_price,
            "usd_cents": test_content_key_1_cents_price,
        }
        assert len(response_list[0]["redemptions"]) == 0
        assert response_list[0]["has_successful_redemption"] is False
        assert response_list[0]["redeemable_subsidy_access_policy"]["uuid"] == str(self.redeemable_policy.uuid)
        assert response_list[0]["can_redeem"] is True
        assert len(response_list[0]["reasons"]) == 0
        assert response_list[0]['display_reason'] is None

        # Check the response for the second content_key given.
        assert response_list[1]["content_key"] == test_content_key_2
        assert response_list[1]["list_price"] == {
            "usd": test_content_key_2_usd_price,
            "usd_cents": test_content_key_2_cents_price,
        }
        assert len(response_list[1]["redemptions"]) == 0
        assert response_list[1]["has_successful_redemption"] is False
        assert response_list[1]["redeemable_subsidy_access_policy"]["uuid"] == str(self.redeemable_policy.uuid)
        assert response_list[1]["can_redeem"] is True
        assert len(response_list[1]["reasons"]) == 0
        assert response_list[1]['display_reason'] is None

    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient', return_value=mock.MagicMock())
    @ddt.data(
        {"test_price": 123.0, "test_price_2": None, "final_price": 123.0},
        {"test_price": 0.0, "test_price_2": None, "final_price": 0.0},
        {"test_price": None, "test_price_2": 0.0, "final_price": 0.0},
    )
    @ddt.unpack
    def test_can_redeem_policy_content_price(
        self, mock_lms_client, mock_transactions_cache_for_learner, test_price, test_price_2, final_price,
    ):
        """
        Test that the can_redeem endpoint returns reasons for why each non-redeemable policy failed.
        """
        slug = 'sluggy'
        test_content_key_1 = "course-v1:edX+Privacy101+3T2020"
        mock_lms_client().get_enterprise_customer_data.return_value = {
            'slug': slug,
            'admin_users': [{
                "email": 'alicent@example.org',
                "lms_user_id": 12
            }],
            'contact_email': None,
        }

        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }
        self.redeemable_policy.subsidy_client.can_redeem.return_value = {
            'can_redeem': False,
            'active': True,
            'content_price': 5000,  # value is ignored.
            'unit': 'usd_cents',
            'all_transactions': [],
        }
        self.mock_catalog_get_and_cache_content_metadata.return_value = {
            'normalized_metadata': {
                'content_price': test_price,
            },
            'normalized_metadata_by_run': {
                test_content_key_1: {
                    'content_price': test_price_2,
                },
            },
        }

        def mock_get_subsidy_content_data(*args, **kwargs):
            if test_content_key_1 in args:
                return {
                    "content_uuid": str(uuid4()),
                    "content_key": test_content_key_1,
                    "source": "edX",
                }
            else:
                return {}

        self.mock_get_content_metadata.side_effect = mock_get_subsidy_content_data

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata',
            side_effect=mock_get_subsidy_content_data,
        ):
            query_params = {'content_key': [test_content_key_1]}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()

        assert response_list[0]["list_price"]["usd"] == final_price

    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient', return_value=mock.MagicMock())
    @ddt.data(
        {"has_admin_users": True,
         "contact_email": 'edx@example.org',
         "admin_users": [{
             "email": 'frodo@example.org',
             "lms_user_id": 12
         }]},
        {"has_admin_users": True,
         "contact_email": None,
         "admin_users": [{
             "email": 'frodo@example.org',
             "lms_user_id": 12,
         }]},
        {"has_admin_users": False,
         "contact_email": None,
         "admin_users": None}
    )
    @ddt.unpack
    def test_can_redeem_policy_none_redeemable(
        self, mock_lms_client, mock_transactions_cache_for_learner, has_admin_users, contact_email, admin_users
    ):
        """
        Test that the can_redeem endpoint returns reasons for why each non-redeemable policy failed.
        """
        slug = 'sluggy'
        mock_lms_client().get_enterprise_customer_data.return_value = {
            'slug': slug,
            'admin_users': admin_users if has_admin_users else [],
            'contact_email': contact_email
        }

        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }
        self.redeemable_policy.subsidy_client.can_redeem.return_value = {
            'can_redeem': False,
            'active': True,
            'content_price': 5000,  # value is ignored.
            'unit': 'usd_cents',
            'all_transactions': [],
        }
        self.mock_catalog_get_and_cache_content_metadata.return_value = {
            'normalized_metadata': {
                'content_price': 50,  # normalized_metadata always serializes USD.
            },
            'normalized_metadata_by_run': {},
        }
        test_content_key_1 = "course-v1:edX+Privacy101+3T2020"
        test_content_key_2 = "course-v1:edX+Privacy101+3T2020_2"
        test_content_key_1_metadata_price = 29900
        test_content_key_2_metadata_price = 81900

        def mock_get_subsidy_content_data(*args, **kwargs):
            if test_content_key_1 in args:
                return {
                    "content_uuid": str(uuid4()),
                    "content_key": test_content_key_1,
                    "source": "edX",
                    "content_price": test_content_key_1_metadata_price,
                }
            elif test_content_key_2 in args:
                return {
                    "content_uuid": str(uuid4()),
                    "content_key": test_content_key_2,
                    "source": "edX",
                    "content_price": test_content_key_2_metadata_price,
                }
            else:
                return {}

        self.mock_get_content_metadata.side_effect = mock_get_subsidy_content_data

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata',
            side_effect=mock_get_subsidy_content_data,
        ):
            query_params = {'content_key': [test_content_key_1, test_content_key_2]}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()

        # Make sure we got responses for all two content_keys requested.
        assert len(response_list) == 2

        # Check the response for the first content_key given.
        assert response_list[0]["content_key"] == test_content_key_1
        # When there's no redeemable policy, the price returned is the current
        # fixed price fetched directly from catalog.
        assert response_list[0]["list_price"] == {'usd': 50.0, 'usd_cents': 5000}
        assert len(response_list[0]["redemptions"]) == 0
        assert response_list[0]["has_successful_redemption"] is False
        assert response_list[0]["redeemable_subsidy_access_policy"] is None
        assert response_list[0]["can_redeem"] is False

        expected_user_message = (
            MissingSubsidyAccessReasonUserMessages.ORGANIZATION_NO_FUNDS
            if contact_email is not None or has_admin_users
            else MissingSubsidyAccessReasonUserMessages.ORGANIZATION_NO_FUNDS_NO_ADMINS
        )
        expected_enterprise_admins = []
        if contact_email is not None:
            expected_enterprise_admins = [{
                "email": contact_email,
                "lms_user_id": None,
            }]
        elif has_admin_users:
            expected_enterprise_admins = admin_users

        assert response_list[0]["reasons"] == [
            {
                "reason": REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY,
                "user_message": expected_user_message,
                "metadata": {
                    "enterprise_administrators": expected_enterprise_admins,
                },
                "policy_uuids": [str(self.redeemable_policy.uuid)],
            },
        ]
        assert response_list[0]['display_reason'] == {
            "reason": REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY,
            "user_message": expected_user_message,
            "metadata": {
                "enterprise_administrators": expected_enterprise_admins,
            },
            "policy_uuids": [str(self.redeemable_policy.uuid)],
        }

        # Check the response for the second content_key given.
        assert response_list[1]["content_key"] == test_content_key_2
        assert response_list[1]["list_price"] == {'usd': 50.0, 'usd_cents': 5000}

        assert len(response_list[1]["redemptions"]) == 0
        assert response_list[1]["has_successful_redemption"] is False
        assert response_list[1]["redeemable_subsidy_access_policy"] is None
        assert response_list[1]["can_redeem"] is False
        assert response_list[1]["reasons"] == [
            {
                "reason": REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY,
                "user_message": expected_user_message,
                "metadata": {
                    "enterprise_administrators": expected_enterprise_admins,
                },
                "policy_uuids": [str(self.redeemable_policy.uuid)],
            },
        ]
        assert response_list[1]["display_reason"] == {
            "reason": REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY,
            "user_message": expected_user_message,
            "metadata": {
                "enterprise_administrators": expected_enterprise_admins,
            },
            "policy_uuids": [str(self.redeemable_policy.uuid)],
        }

    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    def test_can_redeem_policy_existing_redemptions(self, mock_transactions_cache_for_learner):
        """
        Test that the can_redeem endpoint shows existing redemptions too.
        """
        test_transaction_uuid = str(uuid4())
        mock_transactions_cache_for_learner.return_value = {
            "transactions": [{
                "uuid": test_transaction_uuid,
                "state": TransactionStateChoices.COMMITTED,
                "idempotency_key": "the-idempotency-key",
                "lms_user_id": self.user.lms_user_id,
                "content_key": "course-v1:demox+1234+2T2023",
                "quantity": -19900,
                "unit": "USD_CENTS",
                "enterprise_fulfillment_uuid": "6ff2c1c9-d5fc-48a8-81da-e6a675263f67",
                "subsidy_access_policy_uuid": str(self.redeemable_policy.uuid),
                "metadata": {},
                "reversal": None,
            }],
            "aggregates": {
                "total_quantity": -19900,
            },
        }

        self.redeemable_policy.subsidy_client.can_redeem.return_value = {
            'can_redeem': False,
            'active': True,
        }
        self.mock_get_content_metadata.return_value = {'content_price': 19900}

        mocked_content_data_from_view = {
            "content_uuid": str(uuid4()),
            "content_key": "course-v1:demox+1234+2T2023",
            "source": "edX",
            "content_price": 19900,
        }

        metadata_api_path = 'enterprise_access.apps.subsidy_access_policy.content_metadata_api'
        with mock.patch(
            f'{metadata_api_path}.get_and_cache_content_metadata',
            return_value=mocked_content_data_from_view,
        ):
            query_params = {'content_key': 'course-v1:demox+1234+2T2023'}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()

        # Make sure we got responses containing existing redemptions.
        assert len(response_list) == 1
        assert response_list[0]["content_key"] == query_params["content_key"]
        assert response_list[0]["list_price"] == {
            "usd": 199.00,
            "usd_cents": 19900,
        }
        assert len(response_list[0]["redemptions"]) == 1
        assert response_list[0]["redemptions"][0]["uuid"] == test_transaction_uuid
        assert response_list[0]["redemptions"][0]["policy_redemption_status_url"] == \
            f"{settings.ENTERPRISE_SUBSIDY_URL}/api/v1/transactions/{test_transaction_uuid}/"
        assert response_list[0]["redemptions"][0]["courseware_url"] == \
            f"{settings.LMS_URL}/courses/course-v1:demox+1234+2T2023/courseware/"
        self.assertTrue(response_list[0]["has_successful_redemption"])
        self.assertIsNone(response_list[0]["redeemable_subsidy_access_policy"])
        self.assertFalse(response_list[0]["can_redeem"])
        self.assertEqual(response_list[0]["reasons"], [])
        assert response_list[0]["display_reason"] is None

        # We call this to fetch the list_price
        self.mock_get_content_metadata.assert_called_once_with("course-v1:demox+1234+2T2023")

    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    def test_can_redeem_policy_existing_redemptions_missing_content_metadata(
        self, mock_transactions_cache_for_learner
    ):
        """
        Test that can_redeem returns 200 with a null list_price when the learner has already redeemed content
        but the content metadata is no longer available (e.g. removed from catalog after redemption).
        """
        test_transaction_uuid = str(uuid4())
        mock_transactions_cache_for_learner.return_value = {
            "transactions": [{
                "uuid": test_transaction_uuid,
                "state": TransactionStateChoices.COMMITTED,
                "idempotency_key": "the-idempotency-key",
                "lms_user_id": self.user.lms_user_id,
                "content_key": "course-v1:demox+1234+2T2023",
                "quantity": -19900,
                "unit": "USD_CENTS",
                "enterprise_fulfillment_uuid": "6ff2c1c9-d5fc-48a8-81da-e6a675263f67",
                "subsidy_access_policy_uuid": str(self.redeemable_policy.uuid),
                "metadata": {},
                "reversal": None,
            }],
            "aggregates": {
                "total_quantity": -19900,
            },
        }

        self.redeemable_policy.subsidy_client.can_redeem.return_value = {
            'can_redeem': False,
            'active': True,
        }
        # Simulate the content no longer existing in the catalog: get_content_metadata raises HTTPError.
        self.mock_get_content_metadata.side_effect = HTTPError(
            "404 Client Error: Not Found for content-metadata endpoint"
        )

        query_params = {'content_key': 'course-v1:demox+1234+2T2023'}
        response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()

        assert len(response_list) == 1
        assert response_list[0]["content_key"] == query_params["content_key"]
        # list_price should be null: content was removed from the catalog after the learner already redeemed it.
        assert response_list[0]["list_price"] is None
        assert len(response_list[0]["redemptions"]) == 1
        assert response_list[0]["redemptions"][0]["uuid"] == test_transaction_uuid
        self.assertTrue(response_list[0]["has_successful_redemption"])
        self.assertIsNone(response_list[0]["redeemable_subsidy_access_policy"])
        self.assertFalse(response_list[0]["can_redeem"])

    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    def test_can_redeem_policy_existing_reversed_redemptions(self, mock_transactions_cache_for_learner):
        """
        Test that the can_redeem endpoint returns can_redeem=True even with an existing reversed transaction.
        """
        test_transaction_uuid = str(uuid4())
        mock_transactions_cache_for_learner.return_value = {
            "transactions": [{
                "uuid": test_transaction_uuid,
                "state": TransactionStateChoices.COMMITTED,
                "idempotency_key": "the-idempotency-key",
                "lms_user_id": self.user.lms_user_id,
                "content_key": "course-v1:demox+1234+2T2023",
                "quantity": -19900,
                "unit": "USD_CENTS",
                "enterprise_fulfillment_uuid": "6ff2c1c9-d5fc-48a8-81da-e6a675263f67",
                "subsidy_access_policy_uuid": str(self.redeemable_policy.uuid),
                "metadata": {},
                "reversal": {
                    "uuid": str(uuid4()),
                    "state": TransactionStateChoices.COMMITTED,
                    "idempotency_key": f"admin-invoked-reverse-{test_transaction_uuid}",
                    "quantity": -19900,
                },
            }],
            "aggregates": {
                "total_quantity": 0,
            },
        }

        self.redeemable_policy.subsidy_client.can_redeem.return_value = {
            'can_redeem': True,
            'active': True,
        }
        self.mock_get_content_metadata.return_value = {'content_price': 19900}

        mocked_content_data_from_view = {
            "content_uuid": str(uuid4()),
            "content_key": "course-v1:demox+1234+2T2023",
            "source": "edX",
            "content_price": 19900,
        }

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata',
            return_value=mocked_content_data_from_view,
        ):
            query_params = {'content_key': 'course-v1:demox+1234+2T2023'}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()

        # Make sure we got responses containing existing redemptions.
        assert len(response_list) == 1
        assert response_list[0]["content_key"] == query_params["content_key"]
        assert response_list[0]["list_price"] == {
            "usd": 199.00,
            "usd_cents": 19900,
        }
        assert len(response_list[0]["redemptions"]) == 1
        assert response_list[0]["redemptions"][0]["uuid"] == test_transaction_uuid
        assert response_list[0]["redemptions"][0]["policy_redemption_status_url"] == \
            f"{settings.ENTERPRISE_SUBSIDY_URL}/api/v1/transactions/{test_transaction_uuid}/"
        assert response_list[0]["redemptions"][0]["courseware_url"] == \
            f"{settings.LMS_URL}/courses/course-v1:demox+1234+2T2023/courseware/"
        assert response_list[0]["has_successful_redemption"] is False
        assert response_list[0]["redeemable_subsidy_access_policy"]["uuid"] == str(self.redeemable_policy.uuid)
        assert response_list[0]["can_redeem"] is True
        assert response_list[0]["reasons"] == []
        assert response_list[0]["display_reason"] is None

    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient')
    def test_can_redeem_policy_no_price(self, mock_lms_client, mock_transactions_cache_for_learner):
        """
        Test that the can_redeem endpoint successfully serializes a response for content that has no price.
        """
        test_content_key = "course-v1:demox+1234+2T2023"
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'slug': 'sluggy',
            'admin_users': [{'email': 'edx@example.org'}],
        }

        self.mock_get_content_metadata.return_value = {
            'content_price': None,
        }

        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }

        mocked_content_data_from_view = {
            "content_uuid": str(uuid4()),
            "content_key": test_content_key,
            "source": "edX",
            "content_price": None,
        }

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata',
            return_value=mocked_content_data_from_view,
        ):
            query_params = {'content_key': test_content_key}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.json() == {
            'detail': f'Could not determine price for content_key: {test_content_key}',
        }

    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    def test_can_redeem_redeemable_policy_get_list_price_raises(self, mock_transactions_cache_for_learner):
        """
        Test that the can_redeem endpoint returns a 422 error when a redeemable policy's
        get_list_price raises ContentPriceNullException (e.g. content metadata is not found).
        """
        test_content_key = "course-v1:demox+1234+2T2023"
        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {'total_quantity': 0},
        }
        # Provide valid content metadata so policy.can_redeem() succeeds and the policy is redeemable.
        self.mock_get_content_metadata.return_value = {'content_price': 5000}

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.models.SubsidyAccessPolicy.get_list_price',
            side_effect=ContentPriceNullException('price is null'),
        ):
            query_params = {'content_key': test_content_key}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.json() == {
            'detail': (
                f'Could not determine list price for content_key {test_content_key}'
                f' with enterprise customer {self.enterprise_uuid}'
            )
        }

    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient')
    def test_can_redeem_policy_beyond_enrollment_deadline(self, mock_lms_client, mock_transactions_cache_for_learner):
        """
        Test that the can_redeem endpoint successfully serializes a response for content whose
        enrollment deadline has passed.
        """
        test_content_key = "course-v1:demox+1234+2T2023"
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'slug': 'sluggy',
            'admin_users': [{'email': 'edx@example.org'}],
        }

        self.mock_get_content_metadata.return_value = {
            "content_price": 1234,
            "enroll_by_date": '2001-01-01T00:00:00Z',
        }

        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }

        mocked_content_data_from_view = {
            "content_uuid": str(uuid4()),
            "content_key": test_content_key,
            "source": "edX",
            "content_price": 1234,
            "enroll_by_date": '2001-01-01T00:00:00Z',
        }
        self.mock_catalog_get_and_cache_content_metadata.return_value = {
            'normalized_metadata': {
                'content_price': 12.34,  # normalized_metadata always serializes USD.
            },
            'normalized_metadata_by_run': {},
        }

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata',
            return_value=mocked_content_data_from_view,
        ):
            query_params = {'content_key': test_content_key}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)
        reason = {
            "reason": REASON_BEYOND_ENROLLMENT_DEADLINE,
            "user_message": MissingSubsidyAccessReasonUserMessages.BEYOND_ENROLLMENT_DEADLINE,
            "metadata": mock.ANY,
            "policy_uuids": [str(self.redeemable_policy.uuid)],
        }
        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()
        assert response_list[0]["reasons"] == [reason]
        assert response_list[0]["display_reason"] == reason

    @ddt.data(
        {'status_code': status.HTTP_503_SERVICE_UNAVAILABLE, 'detail': 'foobar'},
        # The customer's only subsidy answering 403/404 means *every* subsidy is unreachable, so it still fails.
        {'status_code': status.HTTP_403_FORBIDDEN, 'detail': 'forbidden'},
        {'status_code': status.HTTP_404_NOT_FOUND, 'detail': 'not found'},
    )
    @ddt.unpack
    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_versioned_subsidy_client')
    def test_can_redeem_subsidy_client_http_error(self, mock_get_client, status_code, detail):
        """
        Test that the can_redeem endpoint raises
        an expected, specific exception when the subsidy REST API raises
        an HTTPError.
        """
        test_content_key = "course-v1:demox+1234+2T2023"
        query_params = {'content_key': test_content_key}

        mock_client = mock_get_client.return_value
        mock_client.list_subsidy_transactions.side_effect = HTTPError(
            'Fake HTTP Error Message',
            response=MockResponse({'detail': detail}, status_code),
        )

        response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.json() == {
            'detail': f'Subsidy Transaction API error: {detail}',
            'subsidy_status_code': str(status_code),
        }

    @ddt.data(
        {'is_staff': True, 'lms_user_id_override': 1234, 'expected_can_redeem': False},
        {'is_staff': True, 'lms_user_id_override': None, 'expected_can_redeem': True},
        {'is_staff': False, 'lms_user_id_override': 5678, 'expected_can_redeem': True},
        {'is_staff': False, 'lms_user_id_override': None, 'expected_can_redeem': True}
    )
    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient')
    @ddt.unpack
    def test_can_redeem_lms_user_id_override_for_staff(
        self,
        mock_lms_client,
        mock_transactions_cache_for_learner,
        is_staff,
        lms_user_id_override,
        expected_can_redeem,
    ):
        """
        Test that the can_redeem endpoint allows staff to override the LMS user ID.
        """
        self.user.lms_user_id = TEST_USER_RECORD['user']['id']
        # Authenticate as a staff user
        if is_staff:
            self.user.is_staff = True
        else:
            self.user.is_staff = False
        self.user.save()
        self.set_jwt_cookie([{
            'system_wide_role': SYSTEM_ENTERPRISE_LEARNER_ROLE,
            'context': self.enterprise_uuid,
        }])

        # Setup mocks
        mock_enterprise_customer_data = {
            'uuid': self.enterprise_uuid,
            'slug': 'sluggy',
            'admin_users': [{'email': 'edx@example.org'}],
        }
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = mock_enterprise_customer_data

        if is_staff and lms_user_id_override:
            test_other_user_record = copy.deepcopy(TEST_USER_RECORD)
            test_other_user_record['user']['id'] = lms_user_id_override
            test_other_user_record['enterprise_group'] = [uuid4()]  # different group membership
            self.mock_enterprise_user_record.return_value = test_other_user_record
        else:
            self.mock_enterprise_user_record.return_value = TEST_USER_RECORD

        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }
        test_content_key = 'course-v1:demox+1234+2T2023'
        mock_subsidy_content_data = {
            'content_uuid': str(uuid4()),
            'content_key': test_content_key,
            'source': 'edX',
            'content_price': 19900,
        }
        self.mock_get_content_metadata.return_value = mock_subsidy_content_data
        self.mock_catalog_get_and_cache_content_metadata.return_value = {
            'normalized_metadata': {
                'content_price': 199.00,  # normalized_metadata always serializes USD.
            },
            'normalized_metadata_by_run': {},
        }

        query_params = {'content_key': test_content_key}
        if lms_user_id_override:
            query_params['lms_user_id'] = lms_user_id_override
        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata',
            return_value=mock_subsidy_content_data,
        ):
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_200_OK
        response_json = response.json()
        assert len(response_json) == 1
        assert response_json[0]['content_key'] == test_content_key
        assert response_json[0]['can_redeem'] == expected_can_redeem
        learner_not_in_group_reason = {
            'reason': REASON_LEARNER_NOT_IN_ENTERPRISE_GROUP,
            'user_message': MissingSubsidyAccessReasonUserMessages.LEARNER_NOT_IN_ENTERPRISE,
            'metadata': {
                'enterprise_administrators': mock_enterprise_customer_data['admin_users'],
            },
            'policy_uuids': [str(self.redeemable_policy.uuid)],
        }
        assert response_json[0]['reasons'] == [] if expected_can_redeem else [learner_not_in_group_reason]

        # Reset current user to be non-staff
        self.user.is_staff = False
        self.user.save()


# How a budget's subsidy answers its can_redeem call, which decides that budget's outcome in evaluate_policies().
REDEEMABLE = 'redeemable'
NO_BALANCE = 'no_balance'
SUBSIDY_EXPIRED = 'subsidy_expired'
SUBSIDY_CAN_REDEEM_PAYLOADS = {
    REDEEMABLE: {'can_redeem': True, 'active': True},
    NO_BALANCE: {'can_redeem': False, 'active': True},
    SUBSIDY_EXPIRED: {'can_redeem': False, 'active': False},
}


@ddt.ddt
class TestEvaluatePoliciesInOrder(BaseCanRedeemTestMixin, APITestWithMocks):
    """
    Tests for ``evaluate_policies_in_order()``, whose ordered ``(policy, reason)`` list of non-redeemable budgets is for
    the multi-plan split planner, and for ``evaluate_policies()``, which groups that list by reason.

    ``can_redeem()`` runs for real; only the remote calls (the mixin's class-level subsidy client mock, catalog and
    metadata lookups) are mocked, so the subsidy client's calls are the remote calls the evaluation makes.
    """
    lms_user_id = 12345
    content_key = 'course-v1:edX+Ordered101+3T2026'

    def setUp(self):
        super().setUp()
        RequestCache.clear_all_namespaces()
        self.addCleanup(RequestCache.clear_all_namespaces)
        # The mixin patches SubsidyAccessPolicy.subsidy_client with one mock shared by every policy.
        self.subsidy_client = SubsidyAccessPolicy.subsidy_client
        self.mock_get_content_metadata.return_value = {
            'content_uuid': str(uuid4()),
            'content_key': self.content_key,
            'source': 'edX',
            'content_price': 5000,
        }

        # Four budgets, each on its own subsidy. Their subsidy expirations make the sort's order differ from the
        # creation order and from the queryset's ``-created`` order, so the expected order below can only come
        # from the order in which they were evaluated.
        expiration_by_creation_index = [
            '2031-01-01T00:00:00Z',
            '2029-01-01T00:00:00Z',
            '2032-01-01T00:00:00Z',
            '2030-01-01T00:00:00Z',
        ]
        policies = [
            PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
                enterprise_customer_uuid=self.enterprise_uuid,
                spend_limit=500000,
                per_learner_spend_limit=None,
            )
            for _ in expiration_by_creation_index
        ]
        self.subsidy_records = {
            policy.subsidy_uuid: {'expiration_datetime': expiration, 'current_balance': 100000}
            for policy, expiration in zip(policies, expiration_by_creation_index)
        }
        self.policies_in_evaluation_order = [policies[1], policies[3], policies[0], policies[2]]
        self.subsidy_client.retrieve_subsidy.side_effect = (
            lambda subsidy_uuid: self.subsidy_records[subsidy_uuid]
        )

        self.viewset = SubsidyAccessPolicyRedeemViewset(
            action='can_redeem', kwargs={'enterprise_customer_uuid': self.enterprise_uuid},
        )

    def _set_outcomes(self, outcomes_in_evaluation_order):
        """
        Make each budget's subsidy answer can_redeem with the given outcome, by position in evaluation order.
        """
        payload_by_subsidy_uuid = {
            str(policy.subsidy_uuid): {
                **SUBSIDY_CAN_REDEEM_PAYLOADS[outcome],
                'content_price': 5000,
                'unit': 'usd_cents',
                'all_transactions': [],
            }
            for policy, outcome in zip(self.policies_in_evaluation_order, outcomes_in_evaluation_order)
        }
        self.subsidy_client.can_redeem.side_effect = (
            lambda subsidy_uuid, *args: payload_by_subsidy_uuid[str(subsidy_uuid)]
        )

    def _evaluate(self, evaluate):
        """
        Run ``evaluate``, a method of the viewset, as if in a fresh request, spying on each policy's can_redeem().

        Returns the result, the subsidy client's calls (the remote calls made), and the policies can_redeem() ran on.
        """
        RequestCache.clear_all_namespaces()
        self.subsidy_client.reset_mock()
        with mock.patch.object(
            PerLearnerSpendCreditAccessPolicy, 'can_redeem',
            autospec=True, side_effect=PerLearnerSpendCreditAccessPolicy.can_redeem,
        ) as spy_can_redeem:
            result = evaluate(
                self.enterprise_uuid, self.lms_user_id, self.content_key,
                # Not under test here: skip the LMS lookup of the learner's link to the customer.
                skip_customer_user_check=True,
            )
        evaluated_policies = [call_args.args[0] for call_args in spy_can_redeem.call_args_list]
        return result, list(self.subsidy_client.mock_calls), evaluated_policies

    def _by_index(self, indexes):
        return [self.policies_in_evaluation_order[i] for i in indexes]

    @ddt.data(
        {
            # One redeemable budget and three that are not, with two different reasons interleaved, so the
            # grouped mapping alone can't tell that the expired budget was evaluated between the other two.
            'outcomes': [NO_BALANCE, SUBSIDY_EXPIRED, REDEEMABLE, NO_BALANCE],
            'expected_redeemable': [2],
            'expected_grouped': [(REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY, [0, 3]), (REASON_SUBSIDY_EXPIRED, [1])],
            'expected_ordered': [
                (0, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY),
                (1, REASON_SUBSIDY_EXPIRED),
                (3, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY),
            ],
        },
        {
            # Every budget can redeem: nothing is listed.
            'outcomes': [REDEEMABLE, REDEEMABLE, REDEEMABLE, REDEEMABLE],
            'expected_redeemable': [0, 1, 2, 3],
            'expected_grouped': [],
            'expected_ordered': [],
        },
        {
            # No budget can redeem: every budget is listed, in evaluation order.
            'outcomes': [SUBSIDY_EXPIRED, NO_BALANCE, NO_BALANCE, SUBSIDY_EXPIRED],
            'expected_redeemable': [],
            'expected_grouped': [(REASON_SUBSIDY_EXPIRED, [0, 3]), (REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY, [1, 2])],
            'expected_ordered': [
                (0, REASON_SUBSIDY_EXPIRED),
                (1, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY),
                (2, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY),
                (3, REASON_SUBSIDY_EXPIRED),
            ],
        },
    )
    @ddt.unpack
    def test_ordered_reasons(self, outcomes, expected_redeemable, expected_grouped, expected_ordered):
        """
        The ordered list holds the non-redeemable budgets in evaluation order with their reasons.
        evaluate_policies() groups them by reason, with the same redeemable budgets and remote calls.
        """
        self._set_outcomes(outcomes)

        (redeemable, ordered), remote_calls, evaluated_policies = self._evaluate(
            self.viewset.evaluate_policies_in_order,
        )
        (grouped_redeemable, grouped), grouped_remote_calls, _ = self._evaluate(self.viewset.evaluate_policies)

        assert redeemable == grouped_redeemable == self._by_index(expected_redeemable)
        assert ordered == [
            (self.policies_in_evaluation_order[index], reason) for index, reason in expected_ordered
        ]
        # Including the order of the reason buckets, which decides the order of the response's reasons.
        assert list(grouped.items()) == [
            (reason, self._by_index(indexes)) for reason, indexes in expected_grouped
        ]

        # can_redeem() ran exactly once per budget.
        assert evaluated_policies == self.policies_in_evaluation_order
        assert [call_args.args[0] for call_args in self.subsidy_client.can_redeem.call_args_list] == [
            policy.subsidy_uuid for policy in self.policies_in_evaluation_order
        ]
        assert remote_calls == grouped_remote_calls


@ddt.ddt
class TestSubsidyAccessPolicyGroupViewset(CRUDViewTestMixin, APITestWithMocks):
    """
    Tests for the subsidy access policy group association viewset
    """

    def setUp(self):
        super().setUp()
        self.assignment_configuration = AssignmentConfigurationFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
        )
        self.assigned_learner_credit_policy = AssignedLearnerCreditAccessPolicyFactory(
            display_name='An assigned learner credit policy, for the test customer.',
            enterprise_customer_uuid=self.enterprise_uuid,
            active=True,
            assignment_configuration=self.assignment_configuration,
            spend_limit=1000000,
        )
        self.subsidy_access_policy_can_redeem_endpoint = reverse(
            "api:v1:aggregated-subsidy-enrollments",
            kwargs={"uuid": self.assigned_learner_credit_policy.uuid},
        )
        self.set_jwt_cookie([{
            'system_wide_role': SYSTEM_ENTERPRISE_ADMIN_ROLE,
            'context': self.enterprise_uuid,
        }])
        self.mock_fetch_group_members = {
            "next": None,
            "previous": None,
            "count": 1,
            "num_pages": 1,
            "current_page": 1,
            "start": 1,
            "results": [
                {
                    "lms_user_id": 1,
                    "enterprise_customer_user_id": 2,
                    "pending_enterprise_customer_user_id": None,
                    "enterprise_group_membership_uuid": uuid4(),
                    "member_details": {
                        "user_email": "foobar@example.com",
                        "user_name": "foobar"
                    },
                    "recent_action": "Accepted: April 24, 2024",
                    "status": "accepted",
                },
            ]
        }

    @staticmethod
    def _get_csv_data_rows(response):
        """
        Helper method to create list of str for each row in the CSV data
        returned from the licenses CSV endpoint. As is expected, each
        column in a given row is comma separated.
        """
        return str(response.content)[2:].split('\\r\\n')[:-1]

    def test_get_group_member_data_with_aggregates_serializer_validation(self):
        """
        Test that the `get_group_member_data_with_aggregates` endpoint will validate request params
        """
        response = self.client.get(
            self.subsidy_access_policy_can_redeem_endpoint,
            {'traverse_pagination': True, 'group_uuid': uuid4(), 'page': 1},
        )
        assert 'Can only support one param of the following at a time: `page` or `traverse_pagination`' in \
            response.data.get('non_field_errors', [])[0]

    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient')
    @mock.patch(
        'enterprise_access.apps.api.v1.views.subsidy_access_policy.get_and_cache_subsidy_learners_aggregate_data'
    )
    def test_get_group_members_data_with_aggregates_sorted_by_enrollment_count(
        self,
        mock_subsidy_learners_aggregate_data_cache,
        mock_lms_api_client,
    ):
        """
        Test that the `get_group_member_data_with_aggregates` endpoint can sort by enrollment count after fetching
        data from both subsidy and platform
        """
        mock_fetch_group_response = self.mock_fetch_group_members
        # Because this is appended to the mock response, it will ultimately come second in the endpoint's response
        # without further filtering
        LMS_USER_ID = 2
        mock_fetch_group_response.get('results').append({
            "lms_user_id": LMS_USER_ID,
            "enterprise_customer_user_id": 3,
            "pending_enterprise_customer_user_id": None,
            "enterprise_group_membership_uuid": uuid4(),
            "member_details": {
                "user_email": "ayylmao@example.com",
                "user_name": "ayylmao"
            },
            "recent_action": "Accepted: April 24, 2024",
            "status": "accepted",
        })
        # Make it so the second members result is associated with more enrollments
        mock_subsidy_learners_aggregate_data_cache.return_value = {2: 99}
        mock_lms_api_client.return_value.fetch_group_members.return_value = mock_fetch_group_response

        response = self.client.get(
            self.subsidy_access_policy_can_redeem_endpoint,
            {'group_uuid': uuid4(), 'page': 1, 'sort_by': 'enrollment_count'}
        )
        sorted_response_json = response.json()
        # Test unpaginated sorting without reversal
        assert sorted_response_json.get('results')[0].get('lms_user_id') == LMS_USER_ID
        assert sorted_response_json.get('results')[1].get('lms_user_id') == 1

        response = self.client.get(
            self.subsidy_access_policy_can_redeem_endpoint,
            {'group_uuid': uuid4(), 'page': 1, 'sort_by': 'enrollment_count', 'is_reversed': True}
        )
        sorted_response_json = response.json()
        # Test unpaginated sorting with reversal
        assert sorted_response_json.get('results')[0].get('lms_user_id') == 1
        assert sorted_response_json.get('results')[1].get('lms_user_id') == LMS_USER_ID

        # Setup some pagination data
        mock_fetch_group_response['results'] = [{
            'lms_user_id': x,
            'enterprise_customer_user_id': x,
            'enterprise_group_membership_uuid': uuid4(),
            "member_details": {
                "user_email": "ayylmao@example.com",
                "user_name": "ayylmao"
            },
            "recent_action": "Accepted: April 24, 2024",
            "status": "accepted",
        } for x in range(11)]
        mock_fetch_group_response['next'] = self.subsidy_access_policy_can_redeem_endpoint + '?page=2'

        mock_lms_api_client.return_value.fetch_group_members.return_value = mock_fetch_group_response
        mock_subsidy_learners_aggregate_data_cache.return_value = {x: x for x in range(11)}
        response = self.client.get(
            self.subsidy_access_policy_can_redeem_endpoint,
            {'group_uuid': uuid4(), 'page': 1, 'sort_by': 'enrollment_count'}
        )
        paginated_results = response.data.get('results')

        for key, result in enumerate(paginated_results[1:]):
            # With no reversal, assert any given result has a smaller enrollment count than the one before it
            assert result.get('enrollment_count') < paginated_results[key].get('enrollment_count')

        second_page_response = self.client.get(
            self.subsidy_access_policy_can_redeem_endpoint,
            {'group_uuid': uuid4(), 'page': 2, 'sort_by': 'enrollment_count'}
        )
        second_page_paginated_results = second_page_response.data.get('results')
        for second_page_result in second_page_paginated_results:
            # With no reversal, assert any given result on a page will have a lower enrollment count than
            # results on the previous page
            assert second_page_result.get('enrollment_count') < paginated_results[-1].get('enrollment_count')

        response = self.client.get(
            self.subsidy_access_policy_can_redeem_endpoint,
            {'group_uuid': uuid4(), 'page': 1, 'sort_by': 'enrollment_count', 'is_reversed': True}
        )
        paginated_results = response.data.get('results')
        for key, result in enumerate(paginated_results[1:]):
            # With reversals, assert any given result on a page will have a higher enrollment count than
            # the one before it
            assert result.get('enrollment_count') > paginated_results[key].get('enrollment_count')

        second_page_response = self.client.get(
            self.subsidy_access_policy_can_redeem_endpoint,
            {'group_uuid': uuid4(), 'page': 2, 'sort_by': 'enrollment_count', 'is_reversed': True}
        )
        second_page_paginated_results = second_page_response.data.get('results')
        for second_page_result in second_page_paginated_results:
            # With no reversal, assert any given result on a page will have a higher enrollment count than
            # results on the previous page
            assert second_page_result.get('enrollment_count') > paginated_results[-1].get('enrollment_count')

    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient')
    @mock.patch(
        'enterprise_access.apps.api.v1.views.subsidy_access_policy.get_and_cache_subsidy_learners_aggregate_data'
    )
    def test_get_group_member_data_with_aggregates_success(
        self,
        mock_subsidy_learners_aggregate_data_cache,
        mock_lms_api_client,
    ):
        """
        Test that the `get_group_member_data_with_aggregates` endpoint can zip and forward the platform enterprise
        group members list response
        """
        mock_subsidy_learners_aggregate_data_cache.return_value = {1: 99}
        mock_lms_api_client.return_value.fetch_group_members.return_value = self.mock_fetch_group_members
        response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, {'group_uuid': uuid4(), 'page': 1})
        expected_response = copy.deepcopy(self.mock_fetch_group_members)
        expected_response['results'][0]['enrollment_count'] = 99
        assert response.headers.get('Content-Type') == 'application/json'
        assert response.data == expected_response

    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient')
    @mock.patch(
        'enterprise_access.apps.api.v1.views.subsidy_access_policy.get_and_cache_subsidy_learners_aggregate_data'
    )
    def test_get_group_member_data_with_aggregates_supports_specified_learners(
        self,
        mock_subsidy_learners_aggregate_data_cache,
        mock_lms_api_client,
    ):
        """
        Test that the `get_group_member_data_with_aggregates` endpoint supports specifying individual learners
        """
        mock_subsidy_learners_aggregate_data_cache.return_value = {1: 99}
        mock_lms_api_client.return_value.fetch_group_members.return_value = self.mock_fetch_group_members
        uuid = uuid4()
        self.client.get(
            self.subsidy_access_policy_can_redeem_endpoint,
            {'group_uuid': uuid, 'learners': ["foobar@example.com"], 'page': 1}
        )
        mock_lms_api_client.return_value.fetch_group_members.assert_called_with(
            group_uuid=uuid,
            sort_by=None,
            user_query=None,
            show_removed=False,
            is_reversed=False,
            traverse_pagination=False,
            page=1,
            learners=["foobar@example.com"],
        )

    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient')
    @mock.patch(
        'enterprise_access.apps.api.v1.views.subsidy_access_policy.get_and_cache_subsidy_learners_aggregate_data'
    )
    def test_get_group_member_data_with_aggregates_csv_format(
        self,
        mock_subsidy_learners_aggregate_data_cache,
        mock_lms_api_client,
    ):
        """
        Test that the `get_group_member_data_with_aggregates` endpoint can properly format a csv formatted response.
        """
        mock_subsidy_learners_aggregate_data_cache.return_value = {1: 99}
        mock_lms_api_client.return_value.fetch_group_members.return_value = self.mock_fetch_group_members
        query_params = {'group_uuid': uuid4(), "format_csv": True, 'traverse_pagination': True}
        response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)
        rows = self._get_csv_data_rows(response)
        assert response.content_type == 'text/csv'
        assert rows[0] == 'email,name,Recent Action,Enrollment Number,Activation Date,status'
        # Make sure the `subsidy_learners_aggregate_data` has been zipped with group membership data
        assert rows[1] == 'foobar@example.com,foobar,"Accepted: April 24, 2024",99,,accepted'

    def test_delete_policy_group_association_success(self):
        """
        Test that the `delete_policy_group_association` endpoint deletes the correct record and returns
        a proper response
        """
        group_uuid = uuid4()
        self.set_jwt_cookie([
            {'system_wide_role': SYSTEM_ENTERPRISE_OPERATOR_ROLE, 'context': str(TEST_ENTERPRISE_UUID)}
        ])
        redeemable_policy = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            display_name='A redeemable policy',
            enterprise_customer_uuid=TEST_ENTERPRISE_UUID,
            spend_limit=3,
            active=True,
        )
        redeemable_policy_2 = PerLearnerEnrollmentCapLearnerCreditAccessPolicyFactory(
            display_name='Another redeemable policy!',
            enterprise_customer_uuid=TEST_ENTERPRISE_UUID,
            spend_limit=3,
            active=True,
        )
        PolicyGroupAssociation.objects.create(
            subsidy_access_policy=redeemable_policy,
            enterprise_group_uuid=group_uuid
        )
        PolicyGroupAssociation.objects.create(
            subsidy_access_policy=redeemable_policy_2,
            enterprise_group_uuid=group_uuid
        )
        assert PolicyGroupAssociation.objects.filter(
            enterprise_group_uuid=group_uuid
        ).count() == 2

        request_kwargs = {
            'enterprise_uuid': str(TEST_ENTERPRISE_UUID),
            'group_uuid': str(group_uuid),
        }
        subsidy_access_policy_delete_association_endpoint = reverse(
            "api:v1:delete-group-association", kwargs=request_kwargs
        )

        response = self.client.delete(subsidy_access_policy_delete_association_endpoint)
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert PolicyGroupAssociation.objects.filter(
            enterprise_group_uuid=group_uuid
        ).count() == 0


@ddt.ddt
class TestAssignedSubsidyAccessPolicyCanRedeemView(BaseCanRedeemTestMixin, APITestWithMocks):
    """
    Tests for the can-redeem view for assignment-based policies.
    """

    def setUp(self):
        super().setUp()
        self.assignment_configuration = AssignmentConfigurationFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
        )
        self.assigned_learner_credit_policy = AssignedLearnerCreditAccessPolicyFactory(
            display_name='An assigned learner credit policy, for the test customer.',
            enterprise_customer_uuid=self.enterprise_uuid,
            active=True,
            assignment_configuration=self.assignment_configuration,
            spend_limit=1000000,
        )
        self.content_key = 'edX+demoX'
        self.content_title = 'edx: Demo 101'
        self.assigned_price_cents = 25000
        self.assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='alice@foo.com',
            lms_user_id=self.user.lms_user_id,
            content_key=self.content_key,
            content_title=self.content_title,
            content_quantity=-self.assigned_price_cents,
            state=LearnerContentAssignmentStateChoices.ALLOCATED,
        )
        self.cancelled_content_key = 'edX+CancelledX'
        self.cancelled_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='alice@foo.com',
            lms_user_id=self.user.lms_user_id,
            content_key=self.cancelled_content_key,
            content_title='CANCELLED ASSIGNMENT',
            content_quantity=-self.assigned_price_cents,
            state=LearnerContentAssignmentStateChoices.CANCELLED,
        )
        self.failed_content_key = 'edX+FailedX'
        self.cancelled_assignment = LearnerContentAssignmentFactory.create(
            assignment_configuration=self.assignment_configuration,
            learner_email='alice@foo.com',
            lms_user_id=self.user.lms_user_id,
            content_key=self.failed_content_key,
            content_title='FAILED ASSIGNMENT',
            content_quantity=-self.assigned_price_cents,
            state=LearnerContentAssignmentStateChoices.ERRORED,
        )

    @mock.patch('enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata')
    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    def test_can_redeem_assigned_policy(
        self,
        mock_transactions_cache_for_learner,
        mock_content_get_and_cache_content_metadata
    ):
        """
        Test that the can_redeem endpoint returns an assigned access policy when one is redeemable.
        """
        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }
        test_content_key_1 = f"course-v1:{self.content_key}+3T2020"
        test_content_key_1_metadata_price = 29900

        mock_get_subsidy_content_data = {
            "content_uuid": str(uuid4()),
            "content_key": self.content_key,
            "source": "edX",
            "content_price": test_content_key_1_metadata_price,
        }
        mock_content_get_and_cache_content_metadata.return_value = mock_get_subsidy_content_data
        self.mock_get_content_metadata.return_value = mock_get_subsidy_content_data

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata',
            side_effect=mock_get_subsidy_content_data,
        ):
            query_params = {'content_key': [test_content_key_1]}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()

        assert len(response_list) == 1

        # Check the response for the first content_key given.
        assert response_list[0]["content_key"] == test_content_key_1
        assert response_list[0]["list_price"] == {
            "usd": float(self.assigned_price_cents / 100),
            "usd_cents": self.assigned_price_cents,
        }
        assert len(response_list[0]["redemptions"]) == 0
        assert response_list[0]["has_successful_redemption"] is False
        assert response_list[0]["redeemable_subsidy_access_policy"]["uuid"] == \
            str(self.assigned_learner_credit_policy.uuid)
        assert response_list[0]["can_redeem"] is True
        assert len(response_list[0]["reasons"]) == 0
        assert response_list[0]["display_reason"] is None

    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient')
    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    @ddt.data(
        # Only a cancelled assignment exists.
        {'has_cancelled_assignment': True, 'has_failed_assignment': False},
        # Only an errored assignment exists.
        {'has_cancelled_assignment': False, 'has_failed_assignment': True},
        # No assignment exists for the learner/content pair to check.
        {'has_cancelled_assignment': False, 'has_failed_assignment': False},
    )
    @ddt.unpack
    def test_can_redeem_no_assignment_for_content(
        self, mock_transactions_cache_for_learner, mock_lms_client,
        has_cancelled_assignment, has_failed_assignment,
    ):
        """
        Test that the can_redeem endpoint returns appropriate error reasons and user messages
        when checking re-deemability of unassigned/cancelled/failed assigned content.
        """
        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }
        course_content_key = "Unredeemable+Content"
        content_key_for_redemption = "course-v1:Unredeemable+Content+3T2020"
        if has_cancelled_assignment:
            course_content_key = self.cancelled_content_key
            content_key_for_redemption = f"course-v1:{self.cancelled_content_key}+1T2023"
        elif has_failed_assignment:
            course_content_key = self.failed_content_key
            content_key_for_redemption = f"course-v1:{self.failed_content_key}+1T2023"

        content_key_for_redemption_metadata_price = 29900
        mock_get_subsidy_content_data = {
            "content_uuid": str(uuid4()),
            "content_key": course_content_key,
            "source": "edX",
            "content_price": content_key_for_redemption_metadata_price,
        }
        self.mock_get_content_metadata.return_value = mock_get_subsidy_content_data
        self.mock_catalog_get_and_cache_content_metadata.return_value = {
            'normalized_metadata': {
                'content_price': content_key_for_redemption_metadata_price / 100,
            },
            'normalized_metadata_by_run': {},
        }

        # It's an unredeemable response, so mock out some admin users to return
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'slug': 'sluggy',
            'admin_users': [{'email': 'edx@example.org'}],
        }

        # @mock.patch('enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata')
        # enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata
        with mock.patch(
            'enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata',
            return_value=mock_get_subsidy_content_data,
        ):
            query_params = {'content_key': [content_key_for_redemption]}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()

        assert len(response_list) == 1

        # Check the response for the first content_key given.
        assert response_list[0]["content_key"] == content_key_for_redemption
        assert response_list[0]["list_price"] == {
            'usd': content_key_for_redemption_metadata_price / 100.0,
            'usd_cents': content_key_for_redemption_metadata_price,
        }
        assert response_list[0]["redemptions"] == []
        assert response_list[0]["has_successful_redemption"] is False
        assert response_list[0]["redeemable_subsidy_access_policy"] is None
        assert response_list[0]["can_redeem"] is False

        expected_reason = REASON_LEARNER_NOT_ASSIGNED_CONTENT
        expected_message = MissingSubsidyAccessReasonUserMessages.LEARNER_NOT_ASSIGNED_CONTENT
        if has_cancelled_assignment:
            expected_reason = REASON_LEARNER_ASSIGNMENT_CANCELLED
            expected_message = MissingSubsidyAccessReasonUserMessages.LEARNER_ASSIGNMENT_CANCELED
        elif has_failed_assignment:
            expected_reason = REASON_LEARNER_ASSIGNMENT_FAILED
            expected_message = MissingSubsidyAccessReasonUserMessages.LEARNER_NOT_ASSIGNED_CONTENT

        expected_reasons = [
            {
                "reason": expected_reason,
                "user_message": expected_message,
                "metadata": {
                    "enterprise_administrators": [{'email': 'edx@example.org'}],
                },
                "policy_uuids": [str(self.assigned_learner_credit_policy.uuid)],
            },
        ]
        assert response_list[0]["reasons"] == expected_reasons
        assert response_list[0]["display_reason"] == expected_reasons[0]

    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient')
    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    def test_can_redeem_content_not_in_catalog_service_still_200_ok(
        self, mock_transactions_cache_for_learner, mock_lms_client,
    ):
        """
        Test that the can_redeem endpoint still returns 200 OK if the content key does not exist according to
        enterprise-catalog.  This could happen if the content actually doesn't exist, or it's just restricted and not
        exposed via a catalog-agnostic endpoint.  Either way, don't throw in the towel, just say the content is
        non-redeemable and return a null price.
        """
        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }
        content_key_for_redemption = "course-v1:Unredeemable+Content+3T2020"

        self.mock_contains_key.return_value = False
        self.mock_get_content_metadata.return_value = None
        self.mock_get_content_metadata.side_effect = HTTPError(
            'Content not found',
            response=MockResponse('Content not found', status.HTTP_404_NOT_FOUND),
        )
        self.mock_catalog_get_and_cache_content_metadata.return_value = None
        self.mock_catalog_get_and_cache_content_metadata.side_effect = HTTPError(
            'No ContentMetadata matches the given query.',
            response=MockResponse(
                {'detail': 'No ContentMetadata matches the given query.'},
                status.HTTP_404_NOT_FOUND,
            ),
        )

        # It's an unredeemable response, so mock out some admin users to return
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'slug': 'sluggy',
            'admin_users': [{'email': 'edx@example.org'}],
        }

        with mock.patch(
            'enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata',
            side_effect=HTTPError(
                'Content not found',
                response=MockResponse('Content not found', status.HTTP_404_NOT_FOUND),
            ),
        ):
            query_params = {'content_key': [content_key_for_redemption]}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_200_OK
        response_list = response.json()

        assert len(response_list) == 1

        # Check the response for the first content_key given.
        assert response_list[0]["content_key"] == content_key_for_redemption
        assert response_list[0]["list_price"] is None
        assert len(response_list[0]["redemptions"]) == 0
        assert response_list[0]["has_successful_redemption"] is False
        assert response_list[0]["redeemable_subsidy_access_policy"] is None
        assert response_list[0]["can_redeem"] is False
        assert response_list[0]["reasons"][0]["reason"] == REASON_CONTENT_NOT_IN_CATALOG
        assert response_list[0]["display_reason"] == {
            "reason": REASON_CONTENT_NOT_IN_CATALOG,
            "user_message": MissingSubsidyAccessReasonUserMessages.CONTENT_NOT_IN_CATALOG,
            'policy_uuids': [str(self.assigned_learner_credit_policy.uuid)],
            'metadata': {
                'enterprise_administrators': [
                    {'email': 'edx@example.org'}
                ]
            }
        }

    @mock.patch('enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata')
    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    def test_can_redeem_content_malformed_from_downstream_subsidy_call_422_unprocessable(
        self,
        mock_transactions_cache_for_learner,
        mock_content_get_and_cache_content_metadata
    ):
        """
        Test that the can_redeem endpoint returns 422 UNPROCESSABLE if the content metatdata (for assigned content)
        fetched from enterprise-subsidy is malformed due to a regression.
        """
        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }
        test_content_key_1 = f"course-v1:{self.content_key}+3T2020"

        mock_get_subsidy_content_data = {
            "content_uuid": str(uuid4()),
            "content_key": self.content_key,
            "source": "edX",
            # Here's the meat of the test.  The `content_price` key from enterprise-subsidy should never be null.
            "content_price": None,
        }
        mock_content_get_and_cache_content_metadata.return_value = mock_get_subsidy_content_data
        self.mock_get_content_metadata.return_value = mock_get_subsidy_content_data

        with mock.patch(
            'enterprise_access.apps.subsidy_access_policy.content_metadata_api.get_and_cache_content_metadata',
            side_effect=mock_get_subsidy_content_data,
        ):
            query_params = {'content_key': [test_content_key_1]}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    @mock.patch('enterprise_access.apps.api.v1.views.subsidy_access_policy.LmsApiClient')
    @mock.patch('enterprise_access.apps.subsidy_access_policy.subsidy_api.get_and_cache_transactions_for_learner')
    def test_can_redeem_content_malformed_from_downstream_catalog_call_422_unprocessable(
        self, mock_transactions_cache_for_learner, mock_lms_client,
    ):
        """
        Test that the can_redeem endpoint return 422 UNPROCESSABLE if the content key not assigned, DOES exist, but the
        content metadata fetched from enterprise-catalog is malformed due to a regression.
        """
        mock_transactions_cache_for_learner.return_value = {
            'transactions': [],
            'aggregates': {
                'total_quantity': 0,
            },
        }
        content_key_for_redemption = "course-v1:Unredeemable+Content+3T2020"

        self.mock_contains_key.return_value = False

        # It's an unredeemable response, so mock out some admin users to return
        mock_lms_client.return_value.get_enterprise_customer_data.return_value = {
            'slug': 'sluggy',
            'admin_users': [{'email': 'edx@example.org'}],
        }

        mock_course_metadata = {
            'normalized_metadata': {
                # Here's the meat of the test.  The `content_price` key from enterprise-catalog should never be null.
                'content_price': None,
            },
            'normalized_metadata_by_run': {},
        }
        self.mock_catalog_get_and_cache_content_metadata.return_value = mock_course_metadata

        with mock.patch(
            'enterprise_access.apps.content_assignments.api.get_and_cache_content_metadata',
            return_value=mock_course_metadata,
        ):
            query_params = {'content_key': [content_key_for_redemption]}
            response = self.client.get(self.subsidy_access_policy_can_redeem_endpoint, query_params)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
