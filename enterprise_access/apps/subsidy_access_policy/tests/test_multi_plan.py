"""
Tests for the multi-plan split planner. Scenario ids (PLAN-xx, N-xx) are from the ENT-12102 functional test workbook.
"""
import itertools
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock
from uuid import UUID, uuid4

import ddt
import requests
from django.test import SimpleTestCase, TestCase

from enterprise_access.apps.subsidy_access_policy import multi_plan
from enterprise_access.apps.subsidy_access_policy.constants import (
    REASON_CONTENT_NOT_IN_CATALOG,
    REASON_LEARNER_MAX_SPEND_REACHED,
    REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY,
    REASON_POLICY_SPEND_LIMIT_REACHED,
    REASON_SUBSIDY_EXPIRED,
    MultiPlanFundingRejectReasons,
    MultiPlanFundingSkipReasons
)
from enterprise_access.apps.subsidy_access_policy.exceptions import SubsidyAPIHTTPError
from enterprise_access.apps.subsidy_access_policy.models import REQUEST_CACHE_NAMESPACE
from enterprise_access.apps.subsidy_access_policy.multi_plan import (
    NoSplitNeeded,
    PlannedLeg,
    PlannerBudget,
    SplitPlan,
    SplitRejected,
    find_candidates,
    plan_split
)
from enterprise_access.apps.subsidy_access_policy.multi_plan_events import parse_subsidy_expiration
from enterprise_access.apps.subsidy_access_policy.tests.factories import (
    AssignedLearnerCreditAccessPolicyFactory,
    PerLearnerSpendCapLearnerCreditAccessPolicyFactory
)
from enterprise_access.apps.subsidy_access_policy.tests.mixins import MockPolicyDependenciesMixin
from enterprise_access.apps.subsidy_access_policy.tests.test_multi_plan_events import worked_example_event
from enterprise_access.apps.subsidy_request.tests.factories import LearnerCreditRequestConfigurationFactory
from enterprise_access.cache_utils import request_cache

NO_SECONDARY = SplitRejected(MultiPlanFundingRejectReasons.NO_ELIGIBLE_SECONDARY)
INSUFFICIENT = SplitRejected(MultiPlanFundingRejectReasons.INSUFFICIENT_COMBINED_BALANCE)
LEARNER_LIMIT = SplitRejected(MultiPlanFundingRejectReasons.LEARNER_SPEND_LIMIT)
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
        self.assertEqual((plan.primary, plan.secondary, plan.candidates),
                         (primary, secondary, ((primary, None), (secondary, None))))

    def test_plan_feeds_the_funded_event(self):
        """ENT-12441: the worked example's plan gives the ``funded`` event the payload its own tests expect."""
        expected = worked_example_event()
        candidates = [
            budget(leg.spend_available_before_cents, leg.subsidy_expiration, leg.subsidy_uuid,
                   policy_uuid=leg.subsidy_access_policy_uuid)
            for leg in expected.legs
        ]
        plan = plan_split(candidates, expected.total_price_cents)

        event = worked_example_event(legs=plan.funding_legs(), candidates=plan.funding_candidates())

        self.assertEqual(event.properties(), expected.properties())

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
        """PLAN-06: the secondary skips the primary's subsidy; skip reasons for the funded event."""
        subsidy = uuid4()
        primary, same_subsidy = budget(10000, SOONER, subsidy), budget(20000, SOONER, subsidy)
        secondary, spare = budget(50000, '2027-03-31T00:00:00Z'), budget(80000, LATER, subsidy)

        plan = plan_split([spare, secondary, same_subsidy, primary], 30000)

        self.assertEqual(legs(plan), [(primary, 10000), (secondary, 20000)])
        self.assertEqual(plan.candidates, (
            (primary, None), (same_subsidy, MultiPlanFundingSkipReasons.SAME_SUBSIDY_AS_PRIMARY),
            (secondary, None), (spare, MultiPlanFundingSkipReasons.NOT_NEEDED),
        ))
        self.assertEqual([c.skip_reason for c in plan.funding_candidates()],
                         [None, 'same_subsidy_as_primary', None, 'not_needed'])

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
            SplitPlan(price_cents=50001, legs=plan.legs, candidates=plan.candidates)
        with self.assertRaisesRegex(ValueError, 'exactly two legs'):
            SplitPlan(price_cents=30000, legs=plan.legs[:1], candidates=plan.candidates)

    @ddt.data(
        {'quantity_cents': 0, 'error': ValueError},  # nothing to pay
        {'quantity_cents': 30001, 'error': ValueError},  # a cent more than the budget's spend available
        {'quantity_cents': 100.0, 'error': TypeError},  # a float
        {'quantity_cents': True, 'error': TypeError},  # a bool, which is an int in Python
    )
    @ddt.unpack
    def test_leg_must_be_int_cents_within_its_budget(self, quantity_cents, error):
        """A leg pays at least a cent, and no more than its budget's spend available."""
        with self.assertRaises(error):
            PlannedLeg(budget(30000), quantity_cents)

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
        {'overrides': {'created': datetime(2026, 1, 1)}, 'error': ValueError},  # naive: can't sort with an aware one
        {'overrides': {'learner_remaining_cents': 100.0}, 'error': TypeError},  # not an int of cents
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


@ddt.ddt
class LearnerLimitTests(SimpleTestCase):
    """Step 6 (ENT-12436, KD-5, L4): each leg against its own budget's per-learner limit."""

    @ddt.data(
        # What the learner has left of each budget's limit (None: no limit). Price $500: legs $300 + $200.
        {'primary_left': None, 'secondary_left': None, 'expected': 'plan'},  # no limits set
        {'primary_left': 30000, 'secondary_left': 20000, 'expected': 'plan'},  # both legs fit, each exactly
        {'primary_left': 29999, 'secondary_left': None, 'expected': LEARNER_LIMIT},  # leg 1 over by a cent
        {'primary_left': None, 'secondary_left': 19999, 'expected': LEARNER_LIMIT},  # leg 2 over by a cent (PLAN-09)
        {'primary_left': 0, 'secondary_left': 100000, 'expected': LEARNER_LIMIT},  # primary used up, or a 0 limit
        {'primary_left': -5000, 'secondary_left': None, 'expected': LEARNER_LIMIT},  # limit lowered below the spend
    )
    @ddt.unpack
    def test_each_leg_against_its_own_limit(self, primary_left, secondary_left, expected):
        """AC1 and PLAN-09: both legs fit; leg 1 over; leg 2 over; no limit set."""
        primary = budget(30000, SOONER, learner_remaining_cents=primary_left)
        secondary = budget(40000, LATER, learner_remaining_cents=secondary_left)

        result = plan_split([primary, secondary], 50000)

        if expected == 'plan':
            self.assertEqual(legs(result), [(primary, 30000), (secondary, 20000)])
        else:
            self.assertEqual(result, expected)

    def test_limit_is_checked_after_the_balance(self):
        """Step 5 comes first: a short secondary is insufficient_combined_balance even if a limit is also broken."""
        result = plan_split([budget(30000, SOONER, learner_remaining_cents=0), budget(100)], 50000)

        self.assertEqual(result, INSUFFICIENT)

    def test_used_up_primary_with_two_other_budgets(self):
        """
        Open with Product, with OQ-7: the learner has used up the primary's allowance, and the next two budgets
        could pay together. Today the whole split is rejected; if Product wants the next pair, it becomes b and c.
        """
        primary = budget(10000, SOONER, learner_remaining_cents=0)
        b, c = budget(40000, '2027-03-31T00:00:00Z'), budget(40000, LATER)

        result = plan_split([primary, b, c], 50000)

        self.assertEqual(result, LEARNER_LIMIT)  # the next pair would be: legs(result) == [(b, 40000), (c, 10000)]


CONTENT = {'content_key': 'course-v1:edx+subs987+2T2026', 'source': 'edX', 'content_price': 1200}
LEARNER = 2012102004  # the QA seed's learnerNew


@ddt.ddt
class FindCandidatesTests(MockPolicyDependenciesMixin, TestCase):
    """
    Step 1, on budgets shaped like the ENT-12102 QA seed: budgets A and B (per-learner spend, Browse & Request off,
    active) on USD subsidies S1 and S2, the assigned, inactive and Browse & Request budgets, and a seat-based
    subsidy. Subsidy records and aggregates come from the mocked subsidy client.
    """

    def setUp(self):
        super().setUp()
        self.customer = uuid4()
        self.s1, self.s2, self.seats, self.unreachable = uuid4(), uuid4(), uuid4(), uuid4()
        self.records = {
            self.s1: {'unit': 'usd_cents', 'current_balance': 30000, 'expiration_datetime': SOONER},
            self.s2: {'unit': 'usd_cents', 'current_balance': 1_000_000, 'expiration_datetime': LATER},
            self.seats: {'unit': 'seats', 'current_balance': 100, 'expiration_datetime': LATER},
        }
        self.mock_subsidy_client.retrieve_subsidy.side_effect = self._retrieve_subsidy
        self.redeemed = {}  # policy uuid: total_quantity (negative cents)
        self.mock_subsidy_client.list_subsidy_transactions.side_effect = lambda subsidy_access_policy_uuid, **_: {
            'aggregates': {'total_quantity': self.redeemed.get(subsidy_access_policy_uuid, 0)},
        }
        self.mock_transactions_cache_for_learner.return_value = {'transactions': []}
        self.addCleanup(request_cache(namespace=REQUEST_CACHE_NAMESPACE).clear)

    def _retrieve_subsidy(self, subsidy_uuid):
        if subsidy_uuid not in self.records:
            raise requests.exceptions.HTTPError('403 Client Error')
        return self.records[subsidy_uuid]

    def spend_budget(self, subsidy_uuid, spend_limit=100_000, is_multi_plan_eligible=True, **kwargs):
        """An opted-in budget like A and B. No per-learner limit unless one is given."""
        kwargs.setdefault('per_learner_spend_limit', None)
        return PerLearnerSpendCapLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.customer, subsidy_uuid=subsidy_uuid, spend_limit=spend_limit,
            is_multi_plan_eligible=is_multi_plan_eligible, **kwargs,
        )

    def calls(self):
        return (self.mock_subsidy_client.retrieve_subsidy.call_count,
                self.mock_subsidy_client.list_subsidy_transactions.call_count,
                self.mock_transactions_cache_for_learner.call_count)

    def find(self, *evaluated, content=None):
        return find_candidates(evaluated, content or CONTENT, LEARNER)

    def test_budgets_a_and_b(self):
        """The seed's two eligible budgets are candidates, in the order given, as the planner sees them."""
        budget_a = self.spend_budget(self.s1, spend_limit=None)
        budget_b = self.spend_budget(self.s2, spend_limit=40000)
        self.redeemed[budget_b.uuid] = -5000

        candidates = self.find((budget_a, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY),
                               (budget_b, REASON_POLICY_SPEND_LIMIT_REACHED))

        self.assertEqual(candidates, [
            PlannerBudget(policy_uuid=budget_a.uuid, subsidy_uuid=self.s1, spend_available_cents=30000,
                          subsidy_expiration=datetime(2026, 12, 31, tzinfo=timezone.utc), created=budget_a.created),
            PlannerBudget(policy_uuid=budget_b.uuid, subsidy_uuid=self.s2, spend_available_cents=35000,
                          subsidy_expiration=datetime(2027, 6, 30, tzinfo=timezone.utc), created=budget_b.created),
        ])
        self.assertEqual(self.mock_transactions_cache_for_learner.call_count, 0)  # no per-learner limits

    def test_only_eligible_budgets_the_learner_can_use(self):
        """
        PLAN-05 and N-01: opted-out, Browse & Request, assigned, non-USD, unreachable and no-access budgets are never
        candidates, even with the opt-in flag left on. can_redeem() fails an inactive or retired one first.
        """
        eligible = self.spend_budget(self.s2)
        bnr_config = LearnerCreditRequestConfigurationFactory(active=True)
        assigned = AssignedLearnerCreditAccessPolicyFactory(
            enterprise_customer_uuid=self.customer, subsidy_uuid=self.s1, is_multi_plan_eligible=True,
        )
        evaluated = [(policy, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY) for policy in (
            self.spend_budget(self.s1, is_multi_plan_eligible=False),
            self.spend_budget(self.s2, learner_credit_request_config=bnr_config),
            assigned,
            self.spend_budget(self.seats),
            self.spend_budget(self.unreachable),
        )] + [(self.spend_budget(self.s1), REASON_CONTENT_NOT_IN_CATALOG),
              (self.spend_budget(self.s1), REASON_SUBSIDY_EXPIRED),
              (eligible, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY)]

        self.assertEqual([c.policy_uuid for c in self.find(*evaluated)], [eligible.uuid])

    @ddt.data(
        {'content': {**CONTENT, 'source': '2u'}},  # Exec Ed
        {'content': {}},  # no metadata, so Exec Ed can't be ruled out
        {'content': None},  # the same
    )
    @ddt.unpack
    def test_exec_ed_has_no_candidates(self, content):
        """Exec Ed (source 2u) is never split in V1, and nothing is fetched to find that out."""
        evaluated = [(self.spend_budget(s), REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY) for s in (self.s1, self.s2)]

        self.assertEqual(find_candidates(evaluated, content, LEARNER), [])
        self.assertEqual(self.calls(), (0, 0, 0))

    @ddt.data(
        {'spend_limit': 40000, 'redeemed': -40000, 'balance': 30000, 'unreadable': False},  # spend limit used up
        {'spend_limit': None, 'redeemed': 0, 'balance': 0, 'unreadable': False},  # empty subsidy, no spend limit
        {'spend_limit': 40000, 'redeemed': 0, 'balance': 0, 'unreadable': False},  # empty subsidy, spend limit left
        {'spend_limit': 40000, 'redeemed': 0, 'balance': 30000, 'unreadable': True},  # unreadable expiration
    )
    @ddt.unpack
    def test_nothing_left_or_unreadable_is_skipped(self, spend_limit, redeemed, balance, unreadable):
        policy = self.spend_budget(self.s1, spend_limit=spend_limit)
        self.redeemed[policy.uuid] = redeemed
        self.records[self.s1].update(current_balance=balance, expiration_datetime='soon' if unreadable else SOONER)

        self.assertEqual(self.find((policy, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY)), [])

    @ddt.idata({'lookup': lookup, 'error': error} for lookup, error in itertools.product(
        ('retrieve_subsidy', 'list_subsidy_transactions'),  # the subsidy record, then the aggregates
        (requests.exceptions.HTTPError('500 Server Error'), requests.exceptions.Timeout('Read timed out'),
         requests.exceptions.ConnectionError('Connection reset'), requests.exceptions.JSONDecodeError('bad', '', 0)),
    ))
    @ddt.unpack
    def test_failed_lookup_skips_the_budget(self, lookup, error):
        """Any failed lookup, not only an HTTPError, drops that budget only; the planner never fails the request."""
        failing, healthy = self.spend_budget(self.s1), self.spend_budget(self.s2)
        succeed = getattr(self.mock_subsidy_client, lookup).side_effect

        def fail_for_s1(**kwargs):
            if kwargs['subsidy_uuid'] == self.s1:
                raise error
            return succeed(**kwargs)
        getattr(self.mock_subsidy_client, lookup).side_effect = fail_for_s1

        candidates = self.find((failing, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY),
                               (healthy, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY))

        self.assertEqual([c.policy_uuid for c in candidates], [healthy.uuid])

    def test_malformed_payload_raises(self):
        """A missing key is a contract break or a bug, not a failed lookup: it raises instead of skipping the budget."""
        self.mock_subsidy_client.list_subsidy_transactions.side_effect = lambda **_: {'results': []}

        with self.assertRaises(KeyError):
            self.find((self.spend_budget(self.s1), REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY))

    def test_remote_calls(self):
        """
        N-02 and finding A: with the subsidy records cached, as can-redeem leaves them, only a budget with a spend
        limit that failed on the subsidy balance costs a call (its aggregates). Budgets that fail a local rule cost
        nothing, nor does one with no subsidy balance.
        """
        balance_failed, limit_failed = self.spend_budget(self.s1), self.spend_budget(self.s2)
        no_limit = self.spend_budget(self.s2, spend_limit=None)
        drained_subsidy = self.spend_budget(uuid4())
        opted_out = self.spend_budget(self.s1, is_multi_plan_eligible=False)
        self.records[drained_subsidy.subsidy_uuid] = {**self.records[self.s1], 'current_balance': 0}
        for policy in (balance_failed, limit_failed, no_limit, drained_subsidy, opted_out):
            policy.subsidy_record()  # can-redeem's sort fetched these
        limit_failed.aggregates_for_policy()  # can_redeem() fetched these when it checked the spend limit
        before = self.calls()

        candidates = self.find(
            (opted_out, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY), (balance_failed, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY),
            (limit_failed, REASON_POLICY_SPEND_LIMIT_REACHED), (no_limit, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY),
            (drained_subsidy, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY),
        )

        self.assertEqual(len(candidates), 3)
        self.assertEqual(self.calls(), (before[0], before[1] + 1, before[2]))
        self.mock_subsidy_client.list_subsidy_transactions.assert_called_with(
            subsidy_uuid=self.s1, subsidy_access_policy_uuid=balance_failed.uuid,
        )

    @ddt.data(
        # A limit: what is left is the limit minus the learner's net spend.
        {'limit': 50000, 'expected_remaining': 38000},
        # A limit of 0 is a limit, not "no limit": no leg can fit it.
        {'limit': 0, 'expected_remaining': -12000},
    )
    @ddt.unpack
    def test_learner_spend_net_of_refunds(self, limit, expected_remaining):
        """ENT-12436: the candidate carries what the learner has left of its limit, refunds netted out."""
        policy = self.spend_budget(self.s1, per_learner_spend_limit=limit)
        self.mock_transactions_cache_for_learner.return_value = {'transactions': [
            {'subsidy_access_policy_uuid': str(policy.uuid), 'quantity': -12000, 'reversal': None},
            {'subsidy_access_policy_uuid': str(policy.uuid), 'quantity': -9000,
             'reversal': {'state': 'committed', 'quantity': 9000}},
            {'subsidy_access_policy_uuid': str(uuid4()), 'quantity': -7000, 'reversal': None},  # another budget
        ]}

        (candidate,) = self.find((policy, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY))

        self.assertEqual(candidate.learner_remaining_cents, expected_remaining)
        self.mock_transactions_cache_for_learner.assert_called_once_with(self.s1, LEARNER)

    def test_learner_over_the_limit_is_never_a_candidate(self):
        """ENT-12436 AC2: running out of per-learner allowance never triggers a split."""
        self.assertEqual(self.find((self.spend_budget(self.s1), REASON_LEARNER_MAX_SPEND_REACHED)), [])

    @ddt.data(
        {'error': SubsidyAPIHTTPError('subsidy unreachable')},  # an HTTP error on the first page
        {'error': requests.exceptions.Timeout('Read timed out')},  # a timeout
        {'error': requests.exceptions.JSONDecodeError('bad', '', 0)},  # a later page's error page, not JSON
        {'error': KeyError('results')},  # a later page's JSON error body
    )
    @ddt.unpack
    def test_failed_learner_transactions_skip_the_budget(self, error):
        """Its own skip label. A later page isn't checked for an error status, so it fails as bad JSON or a KeyError."""
        self.mock_transactions_cache_for_learner.side_effect = error
        policy = self.spend_budget(self.s1, per_learner_spend_limit=1)

        with self.assertLogs(multi_plan.logger) as logs:
            self.assertEqual(self.find((policy, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY)), [])
        self.assertIn(f"'{policy.uuid}': 'learner spend unavailable'", logs.output[-1])

    def test_learner_spend_above_zero_skips_the_budget(self):
        """Bad data: net learner spend is never above 0. That budget is skipped, and the request doesn't fail."""
        policy = self.spend_budget(self.s1, per_learner_spend_limit=50000)
        self.mock_transactions_cache_for_learner.return_value = {'transactions': [
            {'subsidy_access_policy_uuid': str(policy.uuid), 'quantity': 500, 'reversal': None},
        ]}

        with self.assertLogs(multi_plan.logger) as logs:
            self.assertEqual(self.find((policy, REASON_NOT_ENOUGH_VALUE_IN_SUBSIDY)), [])
        self.assertIn(f"'{policy.uuid}': 'learner spend 500 above 0'", logs.output[-1])
