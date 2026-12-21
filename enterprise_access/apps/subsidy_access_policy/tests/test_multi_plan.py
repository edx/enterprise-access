"""
Tests for the multi-plan split planner. Scenario ids (PLAN-xx, N-xx) are from the ENT-12102 functional test workbook.
"""
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock
from uuid import UUID, uuid4

import ddt
from django.test import SimpleTestCase

from enterprise_access.apps.subsidy_access_policy.constants import MultiPlanFundingRejectReasons
from enterprise_access.apps.subsidy_access_policy.multi_plan import (
    NoSplitNeeded,
    PlannerBudget,
    SplitPlan,
    SplitRejected,
    plan_split
)
from enterprise_access.apps.subsidy_access_policy.multi_plan_events import parse_subsidy_expiration

NO_SECONDARY = SplitRejected(MultiPlanFundingRejectReasons.NO_ELIGIBLE_SECONDARY)
INSUFFICIENT = SplitRejected(MultiPlanFundingRejectReasons.INSUFFICIENT_COMBINED_BALANCE)
CREATED = datetime(2026, 1, 1, tzinfo=timezone.utc)
SOONER, LATER = '2026-12-31T00:00:00Z', '2027-06-30T00:00:00Z'


def budget(spend_available_cents, expiration=LATER, subsidy_uuid=None, created_days=0, policy_uuid=None, **kwargs):
    """A candidate. ``expiration`` is as in the subsidy record; ``created_days`` counts from CREATED."""
    return PlannerBudget(
        policy_uuid=policy_uuid or uuid4(), subsidy_uuid=subsidy_uuid or uuid4(),
        subsidy_expiration=parse_subsidy_expiration(expiration), spend_available_cents=spend_available_cents,
        created=CREATED + timedelta(days=created_days), **kwargs,
    )


def legs(result):
    return [(leg.budget, leg.quantity_cents) for leg in result.legs]


@ddt.ddt
class PlanSplitTests(SimpleTestCase):
    """
    Steps 2 to 7. ``SimpleTestCase`` fails any database query and ``setUp`` fails any HTTP request, so every test
    here also shows that ``plan_split()`` calls out to nothing (AC5, PLAN-14).
    """

    def setUp(self):
        super().setUp()
        patcher = mock.patch('requests.Session.request', side_effect=AssertionError('plan_split() called out'))
        patcher.start()
        self.addCleanup(patcher.stop)

    @ddt.data(
        {'secondary_cents': 40000},   # AC4, the spec's worked example: $300 + $400
        {'secondary_cents': 100000},  # PLAN-02: $300 + $1,000
    )
    @ddt.unpack
    def test_leg_1_empties_the_primary(self, secondary_cents):
        """
        AC4 (the spec's worked example: $500 with $300 + $400) and PLAN-02 ($300 + $1,000): leg 1 is the
        primary's whole $300, leg 2 the other $200.
        """
        primary, secondary = budget(30000, SOONER), budget(secondary_cents, LATER)

        plan = plan_split([secondary, primary], 50000)

        self.assertEqual(legs(plan), [(primary, 30000), (secondary, 20000)])
        self.assertEqual((plan.primary, plan.secondary), (primary, secondary))

    @ddt.data(
        # Parsed, not compared as text: as text, the later one sorts first.
        {'sooner': '2027-01-01T03:00:00+05:00', 'later': '2026-12-31T23:00:00Z'},  # an offset changes the order
        {'sooner': '2026-12-31T00:00:00', 'later': '2026-12-31T01:00:00Z'},  # no offset means UTC
        {'sooner': '2099-12-31T00:00:00Z', 'later': None},  # a subsidy that never expires goes last
    )
    @ddt.unpack
    def test_soonest_expiry_pays_first(self, sooner, later):
        """PLAN-03 and PLAN-04: the plan expiring first is leg 1, even when it holds more."""
        first, second = budget(45000, sooner), budget(10000, later)

        self.assertEqual(legs(plan_split([second, first], 50000)), [(first, 45000), (second, 5000)])

    def test_equal_expiration_lowest_spend_available_first(self):
        """PLAN-04: on equal expirations, the budget with less spend available is the primary."""
        smaller, larger = budget(10000, created_days=5), budget(30000)

        self.assertEqual(legs(plan_split([larger, smaller], 35000)), [(smaller, 10000), (larger, 25000)])

    def test_exact_tie_goes_to_the_oldest_budget(self):
        """AC3 and PLAN-04: the oldest budget wins an exact tie, not the newest as in the redemption sort."""
        # The newest has the lower uuid, so the uuid (the last key) can't be what puts the oldest first.
        oldest = budget(20000, policy_uuid=UUID('ffffffff-0000-4000-8000-000000000000'))
        newest = budget(20000, created_days=30, policy_uuid=UUID('00000000-0000-4000-8000-000000000000'))

        for candidates in ([newest, oldest], [oldest, newest]):
            self.assertEqual(legs(plan_split(candidates, 30000)), [(oldest, 20000), (newest, 10000)])

    def test_input_order_never_changes_the_plan(self):
        subsidy = uuid4()
        candidates = [budget(5000, SOONER, subsidy), budget(6000, SOONER, subsidy, 1), budget(7000),
                      budget(7000, created_days=2), budget(9000, None)]
        expected = plan_split(candidates, 9000)
        for seed in range(10):
            random.Random(seed).shuffle(candidates)
            self.assertEqual(plan_split(candidates, 9000), expected)

    def test_budgets_on_the_same_subsidy_are_never_combined(self):
        """PLAN-06: budgets on one subsidy share its balance."""
        subsidy = uuid4()

        self.assertEqual(plan_split([budget(30000, subsidy_uuid=subsidy)] * 2, 50000), NO_SECONDARY)

    def test_secondary_is_the_next_budget_on_another_subsidy(self):
        """PLAN-06: the secondary skips the primary's subsidy."""
        subsidy = uuid4()
        primary, same_subsidy = budget(10000, SOONER, subsidy), budget(20000, SOONER, subsidy)
        secondary, spare = budget(50000, '2027-03-31T00:00:00Z'), budget(80000, LATER, subsidy)

        plan = plan_split([spare, secondary, same_subsidy, primary], 30000)

        self.assertEqual(legs(plan), [(primary, 10000), (secondary, 20000)])

    @ddt.data(
        {'count': 0},  # no candidates
        {'count': 1},  # one candidate, too small to pay alone
    )
    @ddt.unpack
    def test_fewer_than_two_candidates(self, count):
        self.assertEqual(plan_split([budget(10000)] * count, 50000), NO_SECONDARY)

    def test_one_subsidy_never_plans_even_if_it_covers_the_price(self):
        """Step 3 comes before step 4: with no secondary, the result is no_eligible_secondary, never NoSplitNeeded."""
        self.assertEqual(plan_split([budget(60000)], 50000), NO_SECONDARY)

    @ddt.data(
        {'candidates': [budget(30000, SOONER), budget(19999)]},  # PLAN-07 (planner part): together still short
        {'candidates': [budget(20000, SOONER), budget(20000), budget(20000, None)]},  # PLAN-08: needs a third
    )
    @ddt.unpack
    def test_two_budgets_must_cover_the_price(self, candidates):
        """PLAN-07 and PLAN-08: never a third budget."""
        self.assertEqual(plan_split(candidates, 50000), INSUFFICIENT)

    @ddt.data(
        {'primary': 49999, 'secondary': 1, 'price': 50000, 'expected': (49999, 1)},  # the smallest leg 2
        {'primary': 30000, 'secondary': 20000, 'price': 50000, 'expected': (30000, 20000)},  # exactly leg 2 left
        {'primary': 30000, 'secondary': 19999, 'price': 50000, 'expected': INSUFFICIENT},  # one cent short
        {'primary': 50000, 'secondary': 50000, 'price': 50000, 'expected': 'no split'},  # the primary covers it
        {'primary': 1, 'secondary': 1, 'price': 2, 'expected': (1, 1)},  # the smallest split
        {'primary': 1, 'secondary': 1, 'price': 0, 'expected': 'no split'},  # free content
    )
    @ddt.unpack
    def test_boundaries(self, primary, secondary, price, expected):
        primary_budget, secondary_budget = budget(primary, SOONER), budget(secondary, LATER)

        result = plan_split([secondary_budget, primary_budget], price)

        if expected == 'no split':
            self.assertEqual(result, NoSplitNeeded(primary_budget))
        elif expected == INSUFFICIENT:
            self.assertEqual(result, INSUFFICIENT)
        else:
            self.assertEqual(legs(result), [(primary_budget, expected[0]), (secondary_budget, expected[1])])

    @ddt.data(
        {'price_cents': 49999},  # $499.99
        {'price_cents': 50001},  # $500.01
        {'price_cents': 99999},  # leg 2 of $666.66, all the secondary has
    )
    @ddt.unpack
    def test_prices_with_cents(self, price_cents):
        """PLAN-11 and AC2: integer legs that add up to the price exactly."""
        plan = plan_split([budget(33333, SOONER), budget(66666)], price_cents)

        self.assertEqual([leg.quantity_cents for leg in plan.legs], [33333, price_cents - 33333])
        self.assertEqual({type(leg.quantity_cents) for leg in plan.legs}, {int})

    def test_a_plan_whose_legs_miss_the_price_cannot_exist(self):
        """AC2: a ``SplitPlan`` refuses legs that don't add up to its price, even by a cent."""
        plan = plan_split([budget(30000, SOONER), budget(40000)], 50000)

        with self.assertRaisesRegex(ValueError, 'sum to the price'):
            SplitPlan(price_cents=50001, legs=plan.legs)

    @ddt.data(
        {'price': 499.99, 'error': TypeError},  # dollars, as a float
        {'price': Decimal('499.99'), 'error': TypeError},  # dollars, as a Decimal
        {'price': 50000.0, 'error': TypeError},  # cents, as a float
        {'price': True, 'error': TypeError},  # a bool, which is an int in Python
        {'price': '50000', 'error': TypeError},  # a string of cents
        {'price': None, 'error': TypeError},  # missing
        {'price': -1, 'error': ValueError},  # below 0
    )
    @ddt.unpack
    def test_price_must_be_int_cents(self, price, error):
        """AC2: integer math only. A float or Decimal price is refused, not rounded."""
        with self.assertRaises(error):
            plan_split([budget(30000), budget(40000)], price)

    @ddt.data(
        {'overrides': {'spend_available_cents': 0}, 'error': ValueError},  # nothing to pay with
        {'overrides': {'spend_available_cents': 100.0}, 'error': TypeError},  # not an int of cents
        {'overrides': {'subsidy_expiration': datetime(2027, 1, 1)}, 'error': ValueError},  # naive
    )
    @ddt.unpack
    def test_candidate_must_be_valid(self, overrides, error):
        kwargs = {'policy_uuid': uuid4(), 'subsidy_uuid': uuid4(), 'subsidy_expiration': None,
                  'spend_available_cents': 100, 'created': CREATED, **overrides}
        with self.assertRaises(error):
            PlannerBudget(**kwargs)

    @ddt.data(
        {'value': 'not a date'},  # not ISO 8601
        {'value': '2027-13-01T00:00:00Z'},  # ISO 8601, but month 13
        {'value': 20270101},  # not a string or a datetime
    )
    @ddt.unpack
    def test_unreadable_expiration(self, value):
        with self.assertRaises(ValueError):
            parse_subsidy_expiration(value)
