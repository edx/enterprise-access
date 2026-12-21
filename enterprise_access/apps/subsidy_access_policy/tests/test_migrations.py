"""
Tests for subsidy_access_policy schema migrations, using django_test_migrations.
"""
from uuid import uuid4

from django.db import connection, connections
from django.test import TransactionTestCase
from django_test_migrations.migrator import Migrator

BEFORE_MULTI_PLAN = ('subsidy_access_policy', '0032_forcedpolicyredemption_batch_uuid')
ADD_MULTI_PLAN = ('subsidy_access_policy', '0033_historicalsubsidyaccesspolicy_is_multi_plan_eligible_and_more')
POLICY_TABLES = (
    'subsidy_access_policy_subsidyaccesspolicy',
    'subsidy_access_policy_historicalsubsidyaccesspolicy',
)


def _column_names(table_name):
    with connection.cursor() as cursor:
        return {column.name for column in connection.introspection.get_table_description(cursor, table_name)}


class TestAddIsMultiPlanEligible(TransactionTestCase):
    """
    Migration 0033 adds ``is_multi_plan_eligible`` to the policy and its history (ENT-12435).
    """

    def setUp(self):
        super().setUp()
        self.migrator = Migrator(database='default')
        self.old_state = self.migrator.apply_initial_migration(BEFORE_MULTI_PLAN)

    def tearDown(self):
        connections['default'].close()
        self.migrator.reset()
        super().tearDown()

    def _create_policy_with_history(self, old_apps):
        """
        Create a budget and its history row with models that don't know about ``is_multi_plan_eligible``.
        """
        OldPolicy = old_apps.get_model('subsidy_access_policy', 'SubsidyAccessPolicy')
        OldHistoricalPolicy = old_apps.get_model('subsidy_access_policy', 'HistoricalSubsidyAccessPolicy')
        policy = OldPolicy.objects.create(
            policy_type='PerLearnerSpendCreditAccessPolicy',
            enterprise_customer_uuid=uuid4(),
            catalog_uuid=uuid4(),
            subsidy_uuid=uuid4(),
            active=True,
        )
        historical_policy = OldHistoricalPolicy.objects.create(
            uuid=policy.uuid,
            policy_type=policy.policy_type,
            enterprise_customer_uuid=policy.enterprise_customer_uuid,
            catalog_uuid=policy.catalog_uuid,
            subsidy_uuid=policy.subsidy_uuid,
            active=True,
            created=policy.created,
            modified=policy.modified,
            history_date=policy.modified,
            history_type='+',
        )
        return policy.uuid, historical_policy.history_id

    def test_existing_budgets_read_false_and_migration_reverses(self):
        """
        Budgets and history rows that exist before the migration read False after it. Code that predates the
        field (pods still on the old release during a deploy) can still insert both, because the column keeps its
        database default. Reversing the migration drops the column from both tables.
        """
        existing_rows = self._create_policy_with_history(self.old_state.apps)

        new_state = self.migrator.apply_tested_migration(ADD_MULTI_PLAN)
        rows_from_old_code = self._create_policy_with_history(self.old_state.apps)

        NewPolicy = new_state.apps.get_model('subsidy_access_policy', 'SubsidyAccessPolicy')
        NewHistoricalPolicy = new_state.apps.get_model('subsidy_access_policy', 'HistoricalSubsidyAccessPolicy')
        for policy_uuid, history_id in (existing_rows, rows_from_old_code):
            assert NewPolicy.objects.get(uuid=policy_uuid).is_multi_plan_eligible is False
            assert NewHistoricalPolicy.objects.get(history_id=history_id).is_multi_plan_eligible is False

        self.migrator.apply_tested_migration(BEFORE_MULTI_PLAN)

        for table_name in POLICY_TABLES:
            assert 'is_multi_plan_eligible' not in _column_names(table_name)
